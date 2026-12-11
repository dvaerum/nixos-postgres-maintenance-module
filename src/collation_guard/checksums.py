"""Data-checksum alignment between the old and new cluster before
pg_upgrade (docs/decisions/0013).

pg_upgrade refuses to run unless the old and new cluster agree on data
checksums, and PostgreSQL 18's initdb enables them by default. The
module therefore moves the OLD cluster to the new default
(pg_checksums --enable, offline, PostgreSQL 12+) instead of asking the
operator to opt out, and blocks -- before anything is touched -- when
that is not possible.
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# initdb enables data checksums by default from this major version on.
CHECKSUMS_DEFAULT_ON_FROM_MAJOR = 18
# pg_checksums --enable (and --disable) exist from this major version on;
# 11's pg_verify_checksums can only verify.
CHECKSUMS_ENABLE_MIN_MAJOR = 12


class ChecksumsError(Exception):
    """Base class for every data-checksum alignment failure."""


class ChecksumsBlockedError(ChecksumsError):
    """The upgrade cannot proceed because the old and new cluster cannot
    be brought to the same data-checksum setting. Raised from the
    preflight, before the new data directory or the old cluster is
    touched."""


class ChecksumEnableFailedError(ChecksumsError):
    """pg_checksums --enable exited non-zero on the old cluster. An
    interrupted run leaves that cluster unstartable until it is re-run
    to completion, so the message carries everything pg_checksums
    printed."""


@dataclass(frozen=True, slots=True)
class ControlData:
    checksums_enabled: bool
    shut_down_cleanly: bool


@dataclass(frozen=True, slots=True)
class ChecksumPlan:
    initdb_args: list[str]
    enable_on_old: bool


def _major(schema: str) -> int:
    """psqlSchema is "17" for modern releases but "9.6" for old ones."""
    return int(schema.split(".")[0])


def read_control_data(bindir: str, datadir: str) -> ControlData:
    result = subprocess.run(
        [os.path.join(bindir, "pg_controldata"), "-D", datadir],
        capture_output=True,
        text=True,
        # The field labels are translated; parse them in the C locale.
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode != 0:
        raise ChecksumsError(
            f"pg_controldata on {datadir} failed (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )
    fields = {
        key.strip(): value.strip()
        for key, _, value in (line.partition(":") for line in result.stdout.splitlines())
    }
    try:
        version = fields["Data page checksum version"]
        state = fields["Database cluster state"]
    except KeyError as exc:
        raise ChecksumsError(
            f"pg_controldata output for {datadir} has no {exc.args[0]!r} line:\n{result.stdout}"
        ) from None
    return ControlData(checksums_enabled=version != "0", shut_down_cleanly=state == "shut down")


def _explicit_setting(initdb_args: list[str]) -> bool | None:
    """What the operator's own initdbArgs ask for; the last flag wins."""
    setting: bool | None = None
    for arg in initdb_args:
        if arg in ("--data-checksums", "-k"):
            setting = True
        elif arg == "--no-data-checksums":
            setting = False
    return setting


def plan_alignment(
    *,
    old_bindir: str,
    old_datadir: str,
    old_schema: str,
    new_schema: str,
    initdb_args: list[str] | None,
) -> ChecksumPlan:
    """Decides which side has to change so pg_upgrade sees matching
    checksum settings, and raises ChecksumsBlockedError when it cannot be
    done. Read-only."""
    args = list(initdb_args or [])
    explicit = _explicit_setting(args)
    new_on = (
        explicit if explicit is not None else _major(new_schema) >= CHECKSUMS_DEFAULT_ON_FROM_MAJOR
    )
    old = read_control_data(old_bindir, old_datadir)

    if old.checksums_enabled == new_on:
        return ChecksumPlan(initdb_args=args, enable_on_old=False)

    if old.checksums_enabled:
        if explicit is False:
            raise ChecksumsBlockedError(
                f"the old cluster at {old_datadir} has data checksums but "
                "upgrade.initdbArgs contains --no-data-checksums; pg_upgrade needs both "
                "clusters to match. Remove --no-data-checksums (or run pg_checksums "
                "--disable on the old cluster)."
            )
        return ChecksumPlan(initdb_args=[*args, "--data-checksums"], enable_on_old=False)

    # Old has no checksums, new will have them: enable them on the old cluster.
    opt_out = (
        "To upgrade without checksums instead, set "
        'services.postgresqlCollationGuard.upgrade.initdbArgs = [ "--no-data-checksums" ].'
        if explicit is None
        else ""
    )
    if _major(old_schema) < CHECKSUMS_ENABLE_MIN_MAJOR:
        raise ChecksumsBlockedError(
            f"postgres {new_schema} needs data checksums but the old postgres {old_schema} "
            f"cluster at {old_datadir} has none and cannot enable them (pg_checksums --enable "
            f"exists from postgres {CHECKSUMS_ENABLE_MIN_MAJOR}). {opt_out}".strip()
        )
    if not os.path.exists(os.path.join(old_bindir, "pg_checksums")):
        raise ChecksumsBlockedError(
            f"cannot enable data checksums on {old_datadir}: no pg_checksums in {old_bindir}. "
            f"{opt_out}".strip()
        )
    if not old.shut_down_cleanly:
        raise ChecksumsBlockedError(
            f"cannot enable data checksums on {old_datadir}: the old cluster was not shut "
            "down cleanly. Start it with the old postgres package and stop it again "
            "cleanly, then retry."
        )
    return ChecksumPlan(initdb_args=args, enable_on_old=True)


def enable_checksums(bindir: str, datadir: str) -> None:
    result = subprocess.run(
        [os.path.join(bindir, "pg_checksums"), "--enable", "-D", datadir],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ChecksumEnableFailedError(
            f"pg_checksums --enable on {datadir} failed (exit {result.returncode}); the "
            "cluster cannot start until it is re-run to completion.\n"
            f"stdout:\n{result.stdout.strip()}\nstderr:\n{result.stderr.strip()}"
        )
    logger.info("enabled data checksums on %s", datadir)
