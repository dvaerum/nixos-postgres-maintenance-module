# Cycle 0 (scaffold smoke: module wired, postgresql.target reaches
# active) folded into cycle 1 (fresh cluster writes the C.UTF-8 stamp
# on first boot) -- both need the same single fresh boot, no reason to
# pay for two separate container boots.
#
# systemd-nspawn container backend (not a QEMU VM): confirmed safe for
# services.postgresql by nixpkgs' own CI (nixos/tests/hedgedoc.nix runs
# the same Type=notify unit + UNIX socket this way). `sudo` does not
# work inside the container (confirmed open constraint from the
# feature's own PR discussion) -- `runuser -u postgres --` is used
# instead throughout.
{ nixosModule }:
{
  name = "collation-guard-fresh-cluster";

  containers.machine =
    { ... }:
    {
      imports = [ nixosModule.nixosModules.default ];
      services.postgresql.enable = true;
      services.postgresqlCollationGuard.enable = true;
    };

  testScript = ''
    start_all()

    # Cycle 0: the module is wired correctly and the whole chain
    # (postgresql-collation-guard -> postgresql-setup -> postgresql.target)
    # actually reaches active on a real boot -- if the guard's ExecStart
    # failed, postgresql-setup (which requires+after it) and
    # postgresql.target would never come up, so this alone already
    # proves the ordering/wiring, not just that the guard ran.
    machine.wait_for_unit("postgresql.target")
    machine.wait_for_unit("postgresql-collation-guard.service")

    # Cycle 1: the glibc locale store path actually substituted into
    # the unit (config.i18n.glibcLocales) reached the script and got
    # written as the stamp. Checked by containment, not startswith --
    # NixOS's own postgresql module already sets a default comment
    # ("default administrative connection database") on this database,
    # and the guard correctly appends its own line after it rather than
    # clobbering it (see docs/decisions/0006's COMMENT ON preserve/
    # append fix).
    stamp = machine.succeed(
        """runuser -u postgres -- psql -tAc "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = 'postgres';" """
    ).strip()
    assert "collation-guard:glibcLocales=/nix/store/" in stamp, f"unexpected stamp: {stamp!r}"

    # Cycle 2 (docs/decisions/0012): a healthy boot records which Postgres
    # package is running the cluster -- with no upgrade configured at all --
    # so the next major hop's pg_upgrade can find its old binaries, and the
    # journal says so.
    import json

    record = json.loads(machine.succeed("cat /var/lib/postgresql-collation-guard/active-postgres.json"))
    assert record["package"].startswith("/nix/store/"), record
    assert record["datadir"] == "/var/lib/postgresql/" + record["schema"], record
    machine.succeed(
        "journalctl -u postgresql-collation-guard --no-pager | grep -F 'recorded active postgres'"
    )

    # ...and a root unit keeps that package from being garbage-collected via
    # ONE fixed, readably named GC root: a symlink to the package itself.
    # The guard (user postgres) never writes under /nix/var/nix/gcroots.
    root = "/nix/var/nix/gcroots/postgresql-collation-guard/active-postgres"
    # A oneshot is inactive once done, so wait for its effect, not "active".
    machine.wait_until_succeeds(f"test -L {root}")
    assert machine.succeed(f"readlink {root}").strip() == record["package"]
    machine.succeed(
        "journalctl -u postgresql-collation-guard-gcroot --no-pager | grep -F 'protected'"
    )

    # Re-running re-points the same link instead of adding another root.
    machine.succeed(f"ln -sfn /nix/store/not-the-package {root}")
    machine.succeed("systemctl restart postgresql-collation-guard-gcroot.service")
    assert machine.succeed(f"readlink {root}").strip() == record["package"]
    machine.succeed("test $(ls /nix/var/nix/gcroots/postgresql-collation-guard | wc -l) -eq 1")
  '';
}
