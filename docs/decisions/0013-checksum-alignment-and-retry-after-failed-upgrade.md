# 0013: Align data checksums before `pg_upgrade`; retry after a failed attempt

## Context

A real 17 → 18 upgrade failed with `old cluster does not use data
checksums but the new one does`. `pg_upgrade` requires both clusters to
agree on data checksums, and PostgreSQL 18's `initdb` enables them by
default ([release notes](https://www.postgresql.org/docs/18/release-18.html)).
Fixing the config then hit a second wall: ADR 0011 made a leftover new
data directory from a failed attempt raise `IncompleteUpgradeError` on
every boot until an operator deleted it by hand.

## Decision

**Checksums.** Before anything is touched, `checksums.plan_alignment()`
reads the old cluster's `pg_controldata` and compares it with what the
new `initdb` will produce (the last of the operator's
`--data-checksums` / `--no-data-checksums` in `upgrade.initdbArgs`,
else the new major's default: on from 18).

- Same → nothing to do.
- Old off, new on → run `pg_checksums --enable` on the **old** cluster
  after the new `initdb` and before `pg_upgrade` (moving to the new
  default, rather than asking the operator to opt out).
- Old on, new off → add `--data-checksums` to the new `initdb`.
- Blocked, before anything is touched, with a message naming the way
  out: old major below 12 (`pg_checksums --enable` appeared in 12; 11's
  `pg_verify_checksums` only verifies), no `pg_checksums` in the old
  bindir, the old cluster not shut down cleanly, or `initdbArgs`
  forbidding checksums on a cluster that has them.

`pg_checksums --enable` rewrites every data file in place, so it needs
time proportional to the cluster size, and an interrupted run leaves the
old cluster unstartable until it is re-run (`ChecksumEnableFailedError`
says so). The old cluster stays a valid, startable rollback target
afterward, now with checksums. `--no-data-checksums` exists from `initdb` 18 on
(not in 17 or earlier, whose default is already off), which is exactly
where it is needed.

**Retry.** An attempt that was recorded as started but never completed
no longer blocks the next run: its leftover new data directory is renamed
to `<newdatadir>.failed-<UTC start time>` (kept for the `pg_upgrade`
logs in `pg_upgrade_output.d/`) and a fresh attempt runs. Only the most
recent `.failed-*` directory is kept, so repeated boots cannot pile up
copies. This also covers a directory left by an `initdb` that died before
writing `PG_VERSION`. ADR 0011's actual guarantee is unchanged: a failed
attempt is never treated as a successful migration, and the old data
directory of an incomplete attempt is never cleaned up. Only the
"operator must delete it" step is gone, and `IncompleteUpgradeError`
with it.

## Alternatives considered

- **Default `--no-data-checksums` for the new cluster.** Smaller, but
  silently keeps clusters on the weaker setting forever and does not
  exist on pre-18 `initdb`. It stays available as the explicit opt-out.
- **Delete the failed directory.** Loses the only copy of the failure
  logs, which were precisely what diagnosed this problem.
- **Keep every failed directory.** A `copy`-mode leftover can be the size
  of the cluster; a persistent failure retried every boot would fill the
  disk.
