"""The journal alone must show what the upgrade did or skipped and why
(docs/decisions/0012, points 6 and 7): every state write and every
decision leaves a log line."""

import logging
from pathlib import Path

import pytest

from collation_guard import checksums, upgrade


@pytest.fixture(autouse=True)
def _no_real_checksum_alignment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        upgrade.checksums,
        "plan_alignment",
        lambda **kw: checksums.ChecksumPlan(
            initdb_args=list(kw["initdb_args"] or []), enable_on_old=False
        ),
    )


def _make_cluster(path: Path, schema: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "PG_VERSION").write_text(f"{schema}\n")


def _run(tmp_path: Path, **overrides: object) -> bool:
    kwargs: dict[str, object] = {
        "old_bindir": "/old/bin",
        "new_bindir": "/new/bin",
        "old_datadir": str(tmp_path / "old"),
        "new_datadir": str(tmp_path / "new"),
        "old_schema": "15",
        "new_schema": "16",
        "superuser": "postgres",
        "completion_state_file": str(tmp_path / "attempt.json"),
    }
    kwargs.update(overrides)
    return upgrade.run_upgrade(**kwargs)  # type: ignore[arg-type]


def test_happy_path_logs_every_step_and_the_state_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _make_cluster(tmp_path / "old", "15")
    monkeypatch.setattr(upgrade, "resolve_transfer_mode", lambda requested, **k: "clone")
    monkeypatch.setattr(upgrade, "initdb_new_cluster", lambda *a, **k: None)
    monkeypatch.setattr(upgrade, "run_pg_upgrade", lambda *a, **k: None)

    with caplog.at_level(logging.INFO):
        assert _run(tmp_path) is True

    log = caplog.text
    state_file = str(tmp_path / "attempt.json")
    assert "starting pg_upgrade 15 -> 16" in log
    assert "transfer mode clone" in log
    assert f"recorded upgrade attempt as started in {state_file}" in log
    assert "initdb" in log
    assert "running pg_upgrade" in log
    assert f"recorded upgrade attempt as completed in {state_file}" in log
    assert "pg_upgrade finished" in log


def test_skip_because_the_upgrade_already_completed_says_when(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _make_cluster(tmp_path / "old", "15")
    _make_cluster(tmp_path / "new", "16")
    state_file = str(tmp_path / "attempt.json")
    upgrade.record_upgrade_attempt_started(state_file, str(tmp_path / "old"))
    upgrade.record_upgrade_attempt_completed(state_file)

    with caplog.at_level(logging.INFO):
        assert _run(tmp_path) is False

    assert "already completed" in caplog.text
    assert "skipping" in caplog.text


def test_existing_new_cluster_with_no_attempt_and_an_older_old_cluster_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The exact state that silently did nothing in production: a version
    bump with no opt-in initdb'd an empty new cluster, then upgrade.enable
    was set."""
    _make_cluster(tmp_path / "old", "15")
    _make_cluster(tmp_path / "new", "16")

    with caplog.at_level(logging.INFO):
        assert _run(tmp_path) is False

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert str(tmp_path / "old") in message
    assert str(tmp_path / "new") in message
    assert "no upgrade attempt on record" in message
    assert "move" in message  # tells the operator the fix


def test_existing_new_cluster_with_no_attempt_and_no_old_cluster_is_only_info(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _make_cluster(tmp_path / "new", "16")

    with caplog.at_level(logging.INFO):
        assert _run(tmp_path) is False

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "skipping" in caplog.text
    assert str(tmp_path / "new") in caplog.text


def test_skip_because_there_is_no_old_cluster_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        assert _run(tmp_path) is False

    assert "no old cluster" in caplog.text
    assert str(tmp_path / "old") in caplog.text


def test_skip_because_old_and_new_schema_match_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _make_cluster(tmp_path / "old", "16")

    with caplog.at_level(logging.INFO):
        assert _run(tmp_path, old_schema="16") is False

    assert "same major" in caplog.text
    assert "16" in caplog.text
