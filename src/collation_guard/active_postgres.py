"""Record which Postgres package is actively running the cluster, and
resolve the OLD cluster for pg_upgrade from that record when
upgrade.oldPackage is unset (docs/decisions/0012)."""

import json
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

logger = logging.getLogger(__name__)


class NoOldPackageError(Exception):
    """upgrade.oldPackage is unset and nothing was ever recorded."""


class RecordedPackageMissingError(Exception):
    """The recorded package's store path no longer exists."""


@dataclass(frozen=True, slots=True)
class ActivePostgres:
    package: str
    schema: str
    datadir: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class ActiveTarget:
    """What run() records once the cluster is proven up: where to write
    and what the running postgresql.service was built with."""

    state_file: str
    package: str
    schema: str
    datadir: str
    gc_root: str | None = None


@dataclass(frozen=True, slots=True)
class OldCluster:
    bindir: str
    datadir: str
    schema: str
    source: Literal["option", "record"]


def record_active_postgres(
    state_file: str, *, package: str, schema: str, datadir: str, now: datetime | None = None
) -> None:
    """Atomic write (temp file + os.replace, same directory), same
    reasoning as upgrade._write_state_atomically(): a process killed
    mid-write must never leave a corrupt record for the next boot."""
    moment = now if now is not None else datetime.now(UTC)
    state_dir = os.path.dirname(state_file) or "."
    fd, tmp_path = tempfile.mkstemp(dir=state_dir, prefix=".active-postgres-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(
                {
                    "package": package,
                    "schema": schema,
                    "datadir": datadir,
                    "recorded_at": moment.isoformat(),
                },
                f,
            )
        os.replace(tmp_path, state_file)
    except BaseException:
        os.remove(tmp_path)
        raise
    logger.info(
        "recorded active postgres %s (%s, datadir %s) in %s", schema, package, datadir, state_file
    )


def read_active_postgres(state_file: str) -> ActivePostgres | None:
    """None when nothing was ever recorded -- not an error, same
    "missing means nothing to report yet" shape as
    upgrade.read_upgrade_attempt()."""
    try:
        with open(state_file) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    return ActivePostgres(
        package=data["package"],
        schema=data["schema"],
        datadir=data["datadir"],
        recorded_at=datetime.fromisoformat(data["recorded_at"]),
    )


def resolve_old_cluster(
    *, state_file: str, new_schema: str, explicit: OldCluster | None
) -> OldCluster | None:
    """The OLD cluster pg_upgrade should migrate from, or None when the
    record says the active cluster is already the new major (nothing to
    upgrade from). An explicit upgrade.oldPackage always wins."""
    if explicit is not None:
        logger.info(
            "old postgres %s taken from upgrade.oldPackage (%s, datadir %s)",
            explicit.schema,
            explicit.bindir,
            explicit.datadir,
        )
        return explicit

    active = read_active_postgres(state_file)
    if active is None:
        raise NoOldPackageError(
            f"upgrade.oldPackage is unset and {state_file} has no recorded active postgres "
            "(nothing has recorded one yet, e.g. the first major hop after enabling this "
            "feature): set upgrade.oldPackage explicitly for this hop."
        )

    if active.schema == new_schema:
        logger.info(
            "recorded active postgres is already %s (recorded %s) -- nothing to upgrade from",
            active.schema,
            active.recorded_at.isoformat(),
        )
        return None

    bindir = os.path.join(active.package, "bin")
    if not os.path.isdir(bindir):
        raise RecordedPackageMissingError(
            f"the recorded postgres {active.schema} package {active.package} no longer exists "
            "(garbage-collected?): set upgrade.oldPackage explicitly, or restore it with "
            f"`nix-store --realise {active.package}` if it is still available from a cache."
        )

    logger.info(
        "old postgres %s taken from the recorded active postgres (%s, datadir %s, recorded %s)",
        active.schema,
        active.package,
        active.datadir,
        active.recorded_at.isoformat(),
    )
    return OldCluster(bindir=bindir, datadir=active.datadir, schema=active.schema, source="record")


def protect_package(gc_root: str, package: str) -> None:
    """Keep `package` from being garbage-collected, via ONE indirect GC root
    at the fixed path `gc_root` (a symlink to the package, not the whole
    system). Re-running with a new package re-points the same link, so the
    previous package is released and roots never accumulate. Unprivileged:
    the nix daemon registers the root.

    Best-effort by design: the record is the primary mechanism, this is a
    safety net, and the guard's real job (repairing collations) must not
    fail because the net could not be cast. A failure is logged as a
    WARNING stating what is at risk, never swallowed silently."""
    try:
        result = subprocess.run(
            ["nix-store", "--add-root", gc_root, "--indirect", "--realise", package],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        logger.warning(
            "could not protect %s from garbage collection: nix-store is not on PATH. "
            "If the old generation is garbage-collected before the next major upgrade, "
            "set upgrade.oldPackage explicitly.",
            package,
        )
        return
    if result.returncode != 0:
        logger.warning(
            "could not protect %s from garbage collection via %s (nix-store exit %d: %s). "
            "If the old generation is garbage-collected before the next major upgrade, "
            "set upgrade.oldPackage explicitly.",
            package,
            gc_root,
            result.returncode,
            result.stderr.strip(),
        )
        return
    logger.info("protected %s from garbage collection via GC root %s", package, gc_root)
