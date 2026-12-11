# End to end proof of docs/decisions/0012's resolution half: with
# upgrade.oldPackage unset, the upgrade unit takes the old Postgres from the
# active-postgres.json record and migrates for real, through the real
# systemd chain.
#
# The record is seeded by hand (what an earlier healthy boot of the old
# version would have left): nspawn tests cannot switch generations
# (`specialisation` needs SUID wrappers, which the build sandbox forbids).
# The recording half is covered by fresh-cluster.nix, which asserts the
# guard writes the record on a normal boot.
#
# Not wired into `checks` -- same reasoning as pg-upgrade.nix. Run by hand
# via `nix build .#pgUpgradeAutoDetectTest -L`.
{
  postgresqlOld,
  postgresqlNew,
  nixosModule,
}:
{
  name = "collation-guard-pg-upgrade-auto-detect";

  containers.machine =
    { lib, ... }:
    {
      imports = [ nixosModule.nixosModules.default ];
      services.postgresql.enable = true;
      services.postgresql.package = postgresqlNew;
      services.postgresqlCollationGuard.enable = true;
      # oldPackage deliberately left unset.
      services.postgresqlCollationGuard.upgrade.enable = true;

      # Same manual-start arrangement as pg-upgrade.nix.
      systemd.targets.postgresql.wantedBy = lib.mkForce [ ];
    };

  testScript = ''
    import json

    start_all()

    old_datadir = "/var/lib/postgresql/${postgresqlOld.psqlSchema}"
    pg_old = "${postgresqlOld}"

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
        """-c "INSERT INTO upgrade_probe VALUES (1, 'migrated-by-auto-detect');" """
    )
    machine.succeed(f"runuser -u postgres -- {pg_old}/bin/pg_ctl -D {old_datadir} -m fast stop")

    # What a healthy boot of the old version would have recorded.
    record = {
        "package": pg_old,
        "schema": "${postgresqlOld.psqlSchema}",
        "datadir": old_datadir,
        "recorded_at": "2026-01-01T00:00:00+00:00",
    }
    machine.succeed("mkdir -p /var/lib/postgresql-collation-guard")
    machine.succeed(
        "cat > /var/lib/postgresql-collation-guard/active-postgres.json <<'EOF'\n"
        + json.dumps(record)
        + "\nEOF"
    )
    machine.succeed("chown -R postgres:postgres /var/lib/postgresql-collation-guard")

    machine.succeed("systemctl start postgresql.target")
    machine.wait_for_unit("postgresql.target")

    row = machine.succeed(
        """runuser -u postgres -- psql -tAc "SELECT note FROM upgrade_probe WHERE id = 1;" """
    ).strip()
    assert row == "migrated-by-auto-detect", row

    # The journal alone says where the old package came from and that the
    # migration ran and was recorded.
    upgrade_log = machine.succeed("journalctl -u postgresql-collation-guard-upgrade --no-pager")
    assert "taken from the recorded active postgres" in upgrade_log, upgrade_log
    assert "starting pg_upgrade ${postgresqlOld.psqlSchema} -> ${postgresqlNew.psqlSchema}" in upgrade_log, upgrade_log
    assert "recorded upgrade attempt as completed" in upgrade_log, upgrade_log

    # After the new cluster is up, the guard re-records: the record now
    # describes the NEW version, ready for the hop after this one.
    machine.wait_for_unit("postgresql-collation-guard.service")
    after = json.loads(machine.succeed("cat /var/lib/postgresql-collation-guard/active-postgres.json"))
    assert after["schema"] == "${postgresqlNew.psqlSchema}", after
  '';
}
