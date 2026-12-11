# Heavy-tier test for docs/decisions/0013: a cluster WITHOUT data
# checksums upgrading to a major whose initdb enables them by default
# (18) must succeed, because the module runs pg_checksums --enable on
# the old cluster before pg_upgrade -- this is the failure first hit on
# a real 17 -> 18 upgrade ("old cluster does not use data checksums but
# the new one does").
#
# Not wired into `checks`; run by hand via
# `nix build .#pgUpgradeChecksumsTest -L`.
{
  postgresqlOld,
  postgresqlNew,
  nixosModule,
}:
{
  name = "collation-guard-pg-upgrade-checksums";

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

      systemd.targets.postgresql.wantedBy = lib.mkForce [ ];
    };

  testScript = ''
    start_all()

    old_datadir = "/var/lib/postgresql/${postgresqlOld.psqlSchema}"
    new_datadir = "/var/lib/postgresql/${postgresqlNew.psqlSchema}"
    pg_old = "${postgresqlOld}"
    pg_new = "${postgresqlNew}"

    machine.succeed("mkdir -p /var/lib/postgresql && chown postgres:postgres /var/lib/postgresql")
    # postgres 17's initdb has no --no-data-checksums: checksums are simply off by default.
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
        """-c "INSERT INTO upgrade_probe VALUES (1, 'migrated-with-checksums');" """
    )
    machine.succeed(f"runuser -u postgres -- {pg_old}/bin/pg_ctl -D {old_datadir} -m fast stop")
    assert "0" == machine.succeed(
        f"{pg_old}/bin/pg_controldata -D {old_datadir} | awk -F: '/checksum version/ {{gsub(/ /,\"\",$2); print $2}}'"
    ).strip()

    # A leftover target from an earlier failed attempt (started, never
    # completed) must be renamed aside by the real, sandboxed unit
    # (User=postgres, ProtectSystem=strict) and the upgrade retried
    # (docs/decisions/0013).
    machine.succeed(
        f"runuser -u postgres -- sh -c 'mkdir {new_datadir} && echo leftover > {new_datadir}/marker'"
    )
    machine.succeed(
        "mkdir -p /var/lib/postgresql-collation-guard && "
        f"""echo '{{"old_datadir": "{old_datadir}", "started_at": "2026-12-11T21:44:28+00:00", "completed_at": null}}' """
        "> /var/lib/postgresql-collation-guard/upgrade-completed.json"
    )

    machine.succeed("systemctl start postgresql.target")
    machine.wait_for_unit("postgresql.target")

    row = machine.succeed(
        """runuser -u postgres -- psql -tAc "SELECT note FROM upgrade_probe WHERE id = 1;" """
    ).strip()
    assert row == "migrated-with-checksums", row

    machine.succeed("test -f /var/lib/postgresql/*.failed-20261211T214428Z/marker".replace("*", "${postgresqlNew.psqlSchema}"))

    for datadir, bindir in ((new_datadir, pg_new), (old_datadir, pg_old)):
        version = machine.succeed(
            f"{bindir}/bin/pg_controldata -D {datadir} | awk -F: '/checksum version/ {{gsub(/ /,\"\",$2); print $2}}'"
        ).strip()
        assert version == "1", (datadir, version)
  '';
}
