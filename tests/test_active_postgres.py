"""Recording the active Postgres package and resolving the old cluster
from it (docs/decisions/0012)."""

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from collation_guard.active_postgres import (
    NoOldPackageError,
    OldCluster,
    RecordedPackageMissingError,
    read_active_postgres,
    record_active_postgres,
    resolve_old_cluster,
)

NOW = datetime(2026, 12, 11, 19, 0, tzinfo=UTC)


def _fake_package(tmp_path: Path, name: str = "postgresql-15") -> str:
    package = tmp_path / name
    (package / "bin").mkdir(parents=True)
    return str(package)


def test_read_returns_none_when_nothing_was_ever_recorded(tmp_path: Path) -> None:
    assert read_active_postgres(str(tmp_path / "active-postgres.json")) is None


def test_record_then_read_roundtrips_every_field(tmp_path: Path) -> None:
    state = str(tmp_path / "active-postgres.json")
    record_active_postgres(
        state,
        package="/nix/store/x-postgresql-15",
        schema="15",
        datadir="/var/lib/postgresql/15",
        now=NOW,
    )
    active = read_active_postgres(state)
    assert active is not None
    assert active.package == "/nix/store/x-postgresql-15"
    assert active.schema == "15"
    assert active.datadir == "/var/lib/postgresql/15"
    assert active.recorded_at == NOW


def test_record_overwrites_the_previous_record(tmp_path: Path) -> None:
    state = str(tmp_path / "active-postgres.json")
    record_active_postgres(state, package="/p15", schema="15", datadir="/d15", now=NOW)
    record_active_postgres(state, package="/p16", schema="16", datadir="/d16", now=NOW)
    active = read_active_postgres(state)
    assert active is not None
    assert (active.schema, active.package) == ("16", "/p16")


def test_resolve_prefers_the_explicit_option_over_the_record(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state = str(tmp_path / "active-postgres.json")
    record_active_postgres(
        state, package=_fake_package(tmp_path), schema="15", datadir="/d15", now=NOW
    )
    explicit = OldCluster(bindir="/opt/pg14/bin", datadir="/d14", schema="14", source="option")
    with caplog.at_level(logging.INFO):
        resolved = resolve_old_cluster(state_file=state, new_schema="16", explicit=explicit)
    assert resolved == explicit
    assert "upgrade.oldPackage" in caplog.text


def test_resolve_uses_the_record_when_its_schema_differs_from_the_new_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state = str(tmp_path / "active-postgres.json")
    package = _fake_package(tmp_path)
    record_active_postgres(
        state, package=package, schema="15", datadir="/var/lib/postgresql/15", now=NOW
    )
    with caplog.at_level(logging.INFO):
        resolved = resolve_old_cluster(state_file=state, new_schema="16", explicit=None)
    assert resolved == OldCluster(
        bindir=f"{package}/bin", datadir="/var/lib/postgresql/15", schema="15", source="record"
    )
    # The journal alone must show where the old package came from.
    assert package in caplog.text
    assert "recorded" in caplog.text


def test_resolve_returns_none_when_the_record_already_matches_the_new_schema(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state = str(tmp_path / "active-postgres.json")
    record_active_postgres(
        state, package=_fake_package(tmp_path), schema="16", datadir="/d16", now=NOW
    )
    with caplog.at_level(logging.INFO):
        assert resolve_old_cluster(state_file=state, new_schema="16", explicit=None) is None
    assert "already" in caplog.text
    assert "16" in caplog.text


def test_resolve_without_a_record_or_option_fails_with_the_fix(tmp_path: Path) -> None:
    with pytest.raises(NoOldPackageError, match=r"upgrade\.oldPackage"):
        resolve_old_cluster(
            state_file=str(tmp_path / "active-postgres.json"), new_schema="16", explicit=None
        )


def test_resolve_fails_loudly_when_the_recorded_package_is_gone(tmp_path: Path) -> None:
    state = str(tmp_path / "active-postgres.json")
    gone = str(tmp_path / "garbage-collected-postgresql-15")
    record_active_postgres(state, package=gone, schema="15", datadir="/d15", now=NOW)
    with pytest.raises(RecordedPackageMissingError, match=gone):
        resolve_old_cluster(state_file=state, new_schema="16", explicit=None)

