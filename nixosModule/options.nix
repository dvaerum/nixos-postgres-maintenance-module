{ lib, ... }:
let
  inherit (lib) mkOption mkEnableOption types;

  hookType = types.submodule {
    options = {
      path = mkOption {
        type = types.path;
        description = ''
          Executable to run, e.g. `lib.getExe pkgs.curl` or an explicit
          path into a derivation's own `/bin` directory.
        '';
      };

      args = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Extra arguments passed to the hook executable.";
      };

      environment = mkOption {
        type = types.attrsOf types.str;
        default = { };
        description = ''
          Inline environment variables for this hook. Merged with
          `environmentFile` and the stage's own default variables
          (`COLLATION_GUARD_STAGE`/`DATABASE`/`CONTEXT`/`ERROR`) -- a key
          defined by more than one of those three sources is a hard
          error at run time (`EnvironmentCollisionError`), never a
          silent override. `COLLATION_GUARD_CONTEXT` is always present
          and always valid JSON, on every stage (an empty `{}` where
          there's nothing yet to report) -- no need to check whether it
          exists before parsing it. See docs/decisions/0006.

          **Never put a secret (token, password, API key) in here.**
          Every value is serialized by this module into a JSON file
          built into the Nix store -- world-readable, and pushed to any
          configured binary cache -- regardless of `connectionLockdown`
          or anything else. Use `environmentFile` below for anything
          sensitive.
        '';
      };

      environmentFile = mkOption {
        type = types.nullOr types.path;
        default = null;
        description = ''
          `EnvironmentFile`-style `KEY=VALUE` file, merged with
          `environment` and the stage's own default variables under the
          same no-collision rule. This is where a secret belongs: only
          the *path* is written into the Nix store, never the file's
          contents, so point it at a decrypted sops-nix/agenix secret
          (e.g. `config.sops.secrets."my-hook-token".path`) or
          equivalent -- never at a plain file checked into this
          repository or a Nix store path itself (which would defeat the
          whole point, since store paths are world-readable).
        '';
      };

      blockOnFailure = mkOption {
        type = types.nullOr types.bool;
        default = null;
        description = ''
          Whether a non-zero exit from this hook should be treated as a
          failure of whatever it's attached to -- aborting the whole run
          immediately for `preStart`; skipping just that one database
          for `perDatabase.preStart`; adding an extra failure entry
          (which can flip an otherwise-successful run's exit code) for
          every other stage, including the `onFailure` companion unit's
          own reported status. No default -- must be set explicitly, or
          evaluation throws naming the option path. See the hook-point
          descriptions below for exactly what each stage blocks.
        '';
      };
    };
  };
in
{
  options.services.postgresqlCollationGuard = {
    enable = mkEnableOption "the Postgres collation-drift guard";

    package = mkOption {
      type = types.package;
      description = ''
        The `collation-guard` package to run. Wired automatically to this
        flake's own `packages.<system>.default` by `nixosModules.default` --
        override only to test a different build.
      '';
    };

    onFailureService = {
      user = mkOption {
        type = types.str;
        default = "postgres";
        description = ''
          OS user the `postgresql-collation-guard-on-failure` companion
          unit (triggered via the main unit's `OnFailure=`) runs as.
          Defaults to match `services.postgresql.superUser` (also
          "postgres" unless overridden) -- the same Postgres superuser
          the main unit itself runs as, since this unit's job is
          identical in kind (running the exact same hook mechanism,
          plus the crash-recovery lockdown-file cleanup, which connects
          to Postgres as this user) -- override only for a deployment-
          specific reason, e.g. a hardened setup that runs `onFailure`
          hooks under a dedicated, more restricted account.
        '';
      };

      group = mkOption {
        type = types.str;
        default = "postgres";
        description = ''
          OS group the `postgresql-collation-guard-on-failure` companion
          unit runs as. See `user` above for why it defaults to match
          the main unit.
        '';
      };
    };

    maxParallelDatabases = mkOption {
      type = types.ints.positive;
      default = 4;
      description = ''
        How many databases to process concurrently (bounded, not
        unbounded -- all databases share the same Postgres instance's
        disk I/O, shared buffers, and WAL writer, so an unbounded
        parallelism could make things slower, not faster, on a cluster
        with many databases).
      '';
    };

    connectionLockdown = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = ''
          Reject new connections to a database for exactly the
          duration it's actively being reindexed/repaired, and
          terminate any session already connected to it at that
          moment -- closing the gap where a client not itself ordered
          after `postgresql-setup.service`/`postgresql.target` (local
          or remote, since `postgresql.service` is already accepting
          connections by the time this guard runs) could otherwise
          connect against inconsistent state. A database with no stale
          collation and no partition-repair-eligible table is never
          locked -- eligibility is a structural applicability check,
          not proof a row is actually misplaced, so an eligible
          database can still be locked and found clean. Default `true`
          since this closes a real correctness gap, but every existing
          deployment gets this behavior on the next upgrade with no
          config change -- turn it off here if there's a specific
          reason to allow concurrent connections during the guard's
          run. See
          docs/decisions/0007-connection-lockdown-during-repair.md.

          The underlying mechanism is chosen automatically from the
          configured `services.postgresql.package` version, with no
          option change required: PostgreSQL 16+ uses a `pg_hba.conf`
          rule (the above); PostgreSQL < 16 -- which predates the
          `pg_hba.conf` directive that mechanism depends on -- falls
          back to `ALTER DATABASE ... CONNECTION LIMIT`, which does
          *not* reject a superuser connection (a narrower, but real and
          clearly surfaced, guarantee). See
          docs/decisions/0009-connection-limit-fallback-for-pg-lt-16.md.
        '';
      };
    };

    partitionRepair = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = ''
          Also check text-keyed, non-`C`/`POSIX`-collated partition bounds
          and repair any row that's drifted into the wrong physical
          partition under the new collation. See
          docs/decisions/0004-cross-partition-update-for-partition-repair.md.
        '';
      };

      maxRepairAttempts = mkOption {
        type = types.ints.positive;
        default = 3;
        description = ''
          Safety cap on the repair loop for one partitioned table, where
          each attempt is a full pass over every leaf partition, repeated
          until a pass moves nothing. Two passes provably suffice given
          `connectionLockdown` excludes every other writer during repair
          (the default) -- see
          docs/learnings/partition-repair-convergence.md for the full
          reasoning. The default of 3 is that proven bound plus one
          pass of margin: hitting the cap is a signal something
          unexpected is happening, not evidence the table just needed
          more time, so it fails loudly rather than retrying up to some
          much larger number.
        '';
      };
    };

    hooks = {
      timeoutSec = mkOption {
        type = types.ints.positive;
        default = 90;
        description = ''
          Per-hook timeout, applied to every one of the seven hook
          points uniformly. A hook has no inherent bound on how long
          it can run, and every hook-running call in this project
          blocks synchronously on it -- a hung hook (a stuck webhook
          script, a misconfigured notifier) would otherwise stall this
          oneshot unit, and hence `postgresql.target`, indefinitely.
          Defaults to systemd's own `DefaultTimeoutStartSec` (90s) --
          the bound a hung hook was already implicitly subject to via
          the unit's own start timeout, now enforced per-hook instead
          and explicit rather than relying on that systemd default.
        '';
      };

      preStart = mkOption {
        type = types.listOf hookType;
        default = [ ];
        description = ''
          Run, in order, before the guard examines any database (e.g. to
          take a pre-emptive backup). `blockOnFailure = true` + a
          non-zero exit aborts the whole run immediately, before
          enumerating or connecting to any database.
        '';
      };

      onSuccess = mkOption {
        type = types.listOf hookType;
        default = [ ];
        description = ''
          Run, in order, once -- only when every database processed with
          zero failures (unlike `postRun`, which always runs regardless
          of outcome). `blockOnFailure = true` + a non-zero exit adds a
          failure to an otherwise-clean run, flipping its exit code to 1.
        '';
      };

      onFailure = mkOption {
        type = types.listOf hookType;
        default = [ ];
        description = ''
          Run after the guard fails or crashes outright -- even if the
          guard's own process is killed, via the unit's `OnFailure=`
          dependency, not just a clean non-zero exit (the one guarantee
          a dead process can't arrange for itself). The *trigger* stays
          systemd-native; the hooks themselves use the exact same
          mechanism as every other stage. `blockOnFailure = true` + a
          non-zero exit makes the companion unit itself report failed
          status (visible to `systemctl --failed` and anything
          monitoring systemd unit health) -- there's nothing left to
          block booting at this point, the main run has already failed.
        '';
      };

      postRun = mkOption {
        type = types.listOf hookType;
        default = [ ];
        description = ''
          Run, in order, after the guard finishes -- always, whether it
          succeeded or failed, and after `onSuccess` if that also ran.
          `blockOnFailure = true` + a non-zero exit adds a failure even
          after every database already finished cleanly, which can flip
          an otherwise-clean run's exit code to 1.
        '';
      };

      perDatabase = {
        preStart = mkOption {
          type = types.listOf hookType;
          default = [ ];
          description = ''
            Run, in order, before the guard examines *each* database
            (e.g. a per-database backup) -- `COLLATION_GUARD_DATABASE`
            names which one. `blockOnFailure = true` + a non-zero exit
            skips processing of that one database entirely (no reindex,
            no partition repair, not counted as processed); every other
            database in the same run is unaffected.
          '';
        };

        onSuccess = mkOption {
          type = types.listOf hookType;
          default = [ ];
          description = ''
            Run after a database's own processing succeeds.
            `blockOnFailure = true` + a non-zero exit adds a failure for
            that database even though its actual Postgres processing was
            clean -- for a notification that's itself load-bearing.
          '';
        };

        onFailure = mkOption {
          type = types.listOf hookType;
          default = [ ];
          description = ''
            Run after a database's own processing fails.
            `COLLATION_GUARD_ERROR` carries a summary of what failed.
            `blockOnFailure = true` + a non-zero exit adds a second,
            distinct failure entry alongside the database's original one
            -- both visible independently.
          '';
        };
      };
    };

    upgrade = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Whether to orchestrate a PostgreSQL major-version upgrade
          (`pg_upgrade`) on the next boot, before `postgresql.service`
          starts. Must be set explicitly -- never triggered
          automatically just because `services.postgresql.package`'s
          major version differs from what's on disk, unlike the
          always-on collation guard above (see
          docs/decisions/0011-upgrade-trigger-and-old-datadir-retention.md).
          Idempotent by construction: safe to leave `true` indefinitely
          across any number of subsequent boots once the upgrade has
          completed, since the only gate is whether the *new* data
          directory already has its own cluster.
        '';
      };

      oldPackage = mkOption {
        type = types.nullOr types.package;
        default = null;
        example = lib.literalExpression "pkgs.postgresql_15";
        description = ''
          The PostgreSQL package the on-disk cluster at `oldDataDir`
          is currently running. `null` (default) resolves it at run
          time from the record the collation guard writes on every
          healthy boot (`/var/lib/postgresql-collation-guard/active-postgres.json`):
          the exact store path that ran the old cluster, plus its data
          directory (docs/decisions/0012). Set it explicitly for the
          first hop after this feature is enabled (nothing has been
          recorded yet), or if the recorded package is no longer in the
          Nix store. Either way it is validated against the real
          on-disk `PG_VERSION` before anything irreversible runs, see
          docs/decisions/0010-pg-upgrade-preflight-before-orchestration.md.
          If the old cluster has extensions installed (e.g. PostGIS)
          and you set this explicitly, pass the same
          `.withPackages`-wrapped package it was originally configured
          with -- `pg_upgrade` needs their shared libraries available
          to briefly start the old cluster.
        '';
      };

      oldDataDir = mkOption {
        type = types.nullOr types.path;
        default = null;
        defaultText = lib.literalExpression ''"/var/lib/postgresql/''${oldPackage.psqlSchema}"'';
        example = "/var/lib/postgresql/15";
        description = ''
          The on-disk data directory for the OLD cluster referenced by
          `oldPackage` above. Defaults to the same convention
          `services.postgresql.dataDir` itself uses -- override only
          if the old cluster lives somewhere nonstandard. Only valid
          together with an explicit `oldPackage`; when `oldPackage` is
          `null` the recorded data directory is used.
        '';
      };

      transferMode = mkOption {
        type = types.enum [
          "auto"
          "copy"
          "clone"
          "link"
        ];
        default = "auto";
        description = ''
          How `pg_upgrade` transfers data from the old cluster into
          the new one. `"auto"` picks `"clone"` (copy-on-write, same
          filesystem) when available, falling back to `"copy"` (a full
          independent duplicate, needs roughly 2x disk space)
          otherwise -- but never `"link"` (hard links: the old
          cluster's files are silently corrupted the moment the new
          cluster starts writing, so it only ever runs on an explicit,
          deliberate request, never a substitution `"auto"` makes on
          the caller's behalf). See
          docs/decisions/0010-pg-upgrade-preflight-before-orchestration.md.
        '';
      };

      jobs = mkOption {
        type = types.nullOr types.ints.positive;
        default = null;
        description = ''
          `pg_upgrade`'s own `--jobs` -- parallelizes per-database
          dump/restore and file transfer. `null` leaves it unset
          (`pg_upgrade`'s own single-job default).
        '';
      };

      initdbArgs = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "--no-data-checksums" ];
        description = ''
          Extra arguments passed to the new cluster's own `initdb`,
          run before `pg_upgrade` migrates data into it -- mirrors
          `services.postgresql.initdbArgs` so the resulting fresh
          cluster matches what a normal first boot under the new
          package would have produced. Not read from
          `services.postgresql.initdbArgs` automatically (that option
          is evaluated against the NEW package already, for the normal
          non-upgrade path) -- set the same value here explicitly if
          needed.

          Data checksums are aligned automatically (see
          docs/decisions/0013): by default the old cluster gets
          `pg_checksums --enable` when the new `initdb` would enable
          them (PostgreSQL 18+). Pass `--no-data-checksums` here to keep
          them off instead.
        '';
      };

      oldDataDirRetentionDays = mkOption {
        type = types.nullOr types.ints.unsigned;
        default = null;
        description = ''
          Automatic cleanup of the old data directory after a
          successful upgrade. `null` (default) keeps it forever -- the
          safe default, since `pg_upgrade`'s own documentation
          recommends keeping the old cluster until the new one is
          verified in production. `0` deletes it immediately once the
          upgrade completes. A positive N deletes it N days later, via
          a separate
          `postgresql-collation-guard-upgrade-cleanup.timer` that
          checks once a day -- independent of any particular boot,
          since this is calendar time elapsing, not a repeat upgrade
          run. See
          docs/decisions/0011-upgrade-trigger-and-old-datadir-retention.md.
        '';
      };
    };
  };
}
