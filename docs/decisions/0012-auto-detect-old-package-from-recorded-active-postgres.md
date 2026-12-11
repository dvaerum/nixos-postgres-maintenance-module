# 0012: Auto-detect the old Postgres package from a recorded active-version state file

## Decision

`upgrade.oldPackage` becomes optional (`null` by default). When it is
`null`, the upgrade unit resolves the old package at run time from a
state file the always-on collation guard writes on every healthy boot:

`/var/lib/postgresql-collation-guard/active-postgres.json`

```json
{"package": "/nix/store/...-postgresql-15.x", "schema": "15",
 "datadir": "/var/lib/postgresql/15", "recorded_at": "..."}
```

1. **Recording.** `main.run()` writes the file once its first live
   connection to the cluster has succeeded (the same "the cluster really
   is up" point `0011` already uses for retention-0 cleanup), from the
   package, schema and data directory the running `postgresql.service`
   was built with. It records on every boot regardless of
   `upgrade.enable`, so the record already exists by the time someone
   enables the upgrade for the next major hop.
2. **Resolution.** With `upgrade.oldPackage = null`, the upgrade unit
   reads the record. A record whose `schema` equals the configured new
   package's schema means there is nothing to upgrade from. A different
   `schema` means the record is the old cluster: its `package` supplies
   `pg_upgrade`'s old bindir and its `datadir` the old data directory.
3. **Validation unchanged.** The resolved old schema is still checked
   against the on-disk `PG_VERSION` before anything irreversible runs
   (`0010`); a stale or wrong record fails loudly, never guesses.
4. **Override.** Setting `upgrade.oldPackage` explicitly wins over the
   record, for hosts with no record yet (first hop after this feature
   ships) or an unusual setup.
5. **`upgrade.enable` stays the explicit opt-in** (`0011`). Only the
   *which old package* question becomes automatic; a version difference
   alone still never triggers a migration.
6. **Every decision is logged, with its reason.** A run must be
   verifiable from the journal alone: what was recorded (package,
   schema, datadir), where the old package came from (option or
   record), why an upgrade was skipped (already completed, new cluster
   already exists with no attempt on record, schema equal), and for each
   failure what failed, why, and the operator action that fixes it
   (e.g. "no active-postgres record and `upgrade.oldPackage` unset: set
   it explicitly for this hop"; "recorded package path is no longer in
   the Nix store"; "record says schema 15 but the data directory says
   16").
7. **A skipped upgrade that looks like a mistake is a warning, not
   silence.** `upgrade.enable` set, a new cluster already present with no
   upgrade attempt on record, and an old cluster of an older major still
   on disk is the exact state that silently did nothing in production
   (the empty cluster `initdb`'d by a version bump with no opt-in). The
   guard logs a warning naming both directories and the fix instead of
   the current bare "nothing to do".

## Phasing

- **Phase 1** (this ADR's first implementation): recording, resolution,
  logging, the warning in point 7.
- **Phase 2**: a GC root for the recorded package. Adding a Nix GC root
  needs root, while the guard units run as the Postgres superuser, so it
  needs its own privileged step (e.g. a `+`-prefixed `ExecStartPost`).
  While a previous boot entry still references the old package it
  cannot be collected, so this is a safety net, not the primary
  mechanism; until it ships, a missing recorded package fails loudly
  per point 6.

## Alternatives considered

- **`nix run nixpkgs/<rev>#postgresql_<N>` at upgrade time.** Needs the
  network or a build inside a unit that must finish before Postgres
  starts, needs the nix daemon and flake settings in a locked-down unit,
  and can produce a different package than the one that wrote the data
  (overlays, patches, `.withPackages` extensions). Offline boots would
  fail. Rejected as the primary mechanism.
- **Reading the previous system generation's unit files for the old
  binary.** Works only while that generation exists and depends on
  NixOS profile layout; the recorded store path carries the same
  information from the unit that actually ran.
- **Evaluating the old version at build time from `PG_VERSION`.** Nix
  evaluation cannot read `/var/lib` on the target.

## Why

`pg_upgrade` needs the old *binaries*, not just the old major number;
`PG_VERSION` on disk only says "15". The only thing that reliably knows
which exact package ran the cluster is the unit that ran it, so that is
where the path is recorded. A record written once the cluster is proven
up cannot describe a half-migrated state: it is updated only after the
new cluster accepts a connection.
