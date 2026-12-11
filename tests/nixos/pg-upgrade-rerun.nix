# Regression test for the upgrade unit re-running on a later
# postgresql.service start: an earlier no-op run (upgrade.enable set while
# the NEW cluster already existed -- docs/decisions/0011) must not stop a
# later start from running the real migration once the cause is fixed.
# With RemainAfterExit=true the no-op run left the unit `active` for the
# rest of the boot, so postgresql.service's Requires= never re-ran it and
# the next start initdb'd an empty cluster instead.
#
# Not wired into `checks` -- same reasoning as pg-upgrade.nix. Run by hand
# via `nix build .#pgUpgradeRerunTest -L`.
{
  postgresqlOld,
  postgresqlNew,
  nixosModule,
}:
{
  name = "collation-guard-pg-upgrade-rerun";

  containers.machine =
    { lib, ... }:
    {
      imports = [ nixosModule.nixosModules.default ];
      services.postgresql.enable = true;
      services.postgresql.package = postgresqlNew;
      services.postgresqlCollationGuard.enable = true;
      services.postgresqlCollationGuard.upgrade = {
        enable = true;
        oldPackage = postgresqlOld;
      };

      # Same manual-start arrangement as pg-upgrade.nix.
      systemd.targets.postgresql.wantedBy = lib.mkForce [ ];
    };

  testScript = ''
    start_all()

    old_datadir = "/var/lib/postgresql/${postgresqlOld.psqlSchema}"
    new_datadir = "/var/lib/postgresql/${postgresqlNew.psqlSchema}"
    pg_old = "${postgresqlOld}"
    pg_new = "${postgresqlNew}"

    # Real OLD cluster holding a probe row.
    machine.succeed("mkdir -p /var/lib/postgresql && chown postgres:postgres /var/lib/postgresql")
    machine.succeed(
        f"runuser -u postgres -- {pg_old}/bin/initdb --pgdata={old_datadir} "
        "--locale=en_US.UTF-8 --encoding=UTF8 --auth=trust --no-sync -U postgres"
    )
    machine.succeed(
        f"runuser -u postgres -- {pg_old}/bin/pg_ctl -D {old_datadir} "
        f"-l {old_datadir}.log -o '-c unix_socket_directories=/tmp' start"
    )
    machine.succeed(
        f"""runuser -u postgres -- {pg_old}/bin/psql -h /tmp -d postgres -U postgres """
        """-v ON_ERROR_STOP=1 -c "CREATE TABLE upgrade_probe (id int, note text);" """
        """-c "INSERT INTO upgrade_probe VALUES (1, 'migrated-by-pg-upgrade');" """
    )
    machine.succeed(f"runuser -u postgres -- {pg_old}/bin/pg_ctl -D {old_datadir} -m fast stop")

    # A pre-existing, empty NEW cluster with no upgrade record: the
    # upgrade unit's first run is a legitimate no-op (docs/decisions/0011).
    machine.succeed(
        f"runuser -u postgres -- {pg_new}/bin/initdb --pgdata={new_datadir} "
        "--locale=en_US.UTF-8 --encoding=UTF8 --auth=trust --no-sync -U postgres"
    )
    machine.succeed("systemctl start postgresql.target")
    machine.wait_for_unit("postgresql.target")
    machine.fail(
        """runuser -u postgres -- psql -tAc "SELECT 1 FROM upgrade_probe;" """
    )

    # Operator fixes the cause (removes the empty new cluster) and starts
    # postgresql again, WITHOUT touching the upgrade unit by hand.
    machine.succeed("systemctl stop postgresql.target postgresql.service")
    machine.succeed(f"rm -rf {new_datadir}")
    machine.succeed("systemctl start postgresql.service")
    machine.wait_for_unit("postgresql.service")

    row = machine.succeed(
        """runuser -u postgres -- psql -tAc "SELECT note FROM upgrade_probe WHERE id = 1;" """
    ).strip()
    assert row == "migrated-by-pg-upgrade", row
  '';
}
