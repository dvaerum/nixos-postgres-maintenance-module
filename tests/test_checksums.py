"""Data-checksum alignment between the old and new cluster
(docs/decisions/0013). pg_upgrade refuses to run unless both clusters
agree, and PostgreSQL 18's initdb turns checksums on by default."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from collation_guard import checksums


def _controldata(enabled: bool, state: str = "shut down") -> checksums.ControlData:
    return checksums.ControlData(checksums_enabled=enabled, shut_down_cleanly=state == "shut down")


def _patch_controldata(monkeypatch: pytest.MonkeyPatch, data: checksums.ControlData) -> None:
    monkeypatch.setattr(checksums, "read_control_data", lambda bindir, datadir: data)


def _bindir_with_pg_checksums(tmp_path: Path) -> str:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "pg_checksums").write_text("#!/bin/sh\n")
    return str(bindir)


# -- pg_controldata parsing

_CONTROLDATA = """\
pg_control version number:            1700
Database cluster state:               {state}
Data page checksum version:           {version}
"""


def _fake_controldata_run(
    monkeypatch: pytest.MonkeyPatch, *, state: str, version: int
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(
            args, 0, stdout=_CONTROLDATA.format(state=state, version=version), stderr=""
        )

    monkeypatch.setattr(checksums.subprocess, "run", fake_run)
    return calls


def test_read_control_data_parses_enabled_and_clean_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_controldata_run(monkeypatch, state="shut down", version=1)
    data = checksums.read_control_data("/old/bin", "/old/data")
    assert data == checksums.ControlData(checksums_enabled=True, shut_down_cleanly=True)
    assert calls[0]["args"] == ["/old/bin/pg_controldata", "-D", "/old/data"]
    # pg_controldata's labels are translated -- must run in the C locale.
    assert calls[0]["env"]["LC_ALL"] == "C"  # type: ignore[index]


def test_read_control_data_parses_disabled_and_unclean_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_controldata_run(monkeypatch, state="in production", version=0)
    data = checksums.read_control_data("/old/bin", "/old/data")
    assert data == checksums.ControlData(checksums_enabled=False, shut_down_cleanly=False)


def test_read_control_data_raises_when_output_lacks_the_checksum_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        checksums.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout="nonsense\n", stderr=""),
    )
    with pytest.raises(checksums.ChecksumsError, match="Data page checksum version"):
        checksums.read_control_data("/old/bin", "/old/data")


# -- plan_alignment: which side has to change

_PLAN = dict(old_datadir="/old/data", old_schema="17", new_schema="18")


def test_plan_is_a_noop_when_both_sides_already_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=False))
    plan = checksums.plan_alignment(
        old_bindir=_bindir_with_pg_checksums(tmp_path),
        initdb_args=["--no-data-checksums"],
        **_PLAN,
    )
    assert plan == checksums.ChecksumPlan(initdb_args=["--no-data-checksums"], enable_on_old=False)


def test_plan_enables_checksums_on_old_when_new_defaults_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported failure: 17 without checksums -> 18, whose initdb
    defaults them on."""
    _patch_controldata(monkeypatch, _controldata(enabled=False))
    plan = checksums.plan_alignment(
        old_bindir=_bindir_with_pg_checksums(tmp_path), initdb_args=None, **_PLAN
    )
    assert plan.enable_on_old is True
    assert plan.initdb_args == []


def test_plan_noop_when_old_already_has_checksums_and_new_defaults_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=True))
    plan = checksums.plan_alignment(
        old_bindir=_bindir_with_pg_checksums(tmp_path), initdb_args=None, **_PLAN
    )
    assert plan == checksums.ChecksumPlan(initdb_args=[], enable_on_old=False)


def test_plan_adds_data_checksums_to_initdb_when_old_has_them_and_new_defaults_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirror case (e.g. 15 with checksums -> 16): the new cluster must
    be initdb'd with --data-checksums, nothing touched on the old one."""
    _patch_controldata(monkeypatch, _controldata(enabled=True))
    plan = checksums.plan_alignment(
        old_bindir=_bindir_with_pg_checksums(tmp_path),
        initdb_args=["--locale=C"],
        old_datadir="/old/data",
        old_schema="15",
        new_schema="16",
    )
    assert plan == checksums.ChecksumPlan(
        initdb_args=["--locale=C", "--data-checksums"], enable_on_old=False
    )


def test_plan_blocks_when_old_has_checksums_but_initdb_args_forbid_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=True))
    with pytest.raises(checksums.ChecksumsBlockedError, match="--no-data-checksums"):
        checksums.plan_alignment(
            old_bindir=_bindir_with_pg_checksums(tmp_path),
            initdb_args=["--no-data-checksums"],
            **_PLAN,
        )


def test_plan_enables_on_old_when_user_explicitly_asks_for_checksums_on_a_pre_18_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=False))
    plan = checksums.plan_alignment(
        old_bindir=_bindir_with_pg_checksums(tmp_path),
        initdb_args=["--data-checksums"],
        old_datadir="/old/data",
        old_schema="15",
        new_schema="16",
    )
    assert plan == checksums.ChecksumPlan(initdb_args=["--data-checksums"], enable_on_old=True)


@pytest.mark.parametrize("old_schema", ["11", "10", "9.6"])
def test_plan_blocks_when_old_version_cannot_enable_checksums(
    old_schema: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pg_checksums --enable only exists from PostgreSQL 12."""
    _patch_controldata(monkeypatch, _controldata(enabled=False))
    with pytest.raises(checksums.ChecksumsBlockedError, match="12") as excinfo:
        checksums.plan_alignment(
            old_bindir=_bindir_with_pg_checksums(tmp_path),
            initdb_args=None,
            old_datadir="/old/data",
            old_schema=old_schema,
            new_schema="18",
        )
    assert "--no-data-checksums" in str(excinfo.value)


def test_plan_does_not_block_old_version_below_12_when_checksums_are_not_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=False))
    plan = checksums.plan_alignment(
        old_bindir=_bindir_with_pg_checksums(tmp_path),
        initdb_args=["--no-data-checksums"],
        old_datadir="/old/data",
        old_schema="11",
        new_schema="18",
    )
    assert plan.enable_on_old is False


def test_plan_blocks_when_old_cluster_was_not_shut_down_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=False, state="in production"))
    with pytest.raises(checksums.ChecksumsBlockedError, match="shut down cleanly"):
        checksums.plan_alignment(
            old_bindir=_bindir_with_pg_checksums(tmp_path), initdb_args=None, **_PLAN
        )


def test_plan_blocks_when_old_bindir_has_no_pg_checksums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_controldata(monkeypatch, _controldata(enabled=False))
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    with pytest.raises(checksums.ChecksumsBlockedError, match="pg_checksums"):
        checksums.plan_alignment(old_bindir=str(empty), initdb_args=None, **_PLAN)


# -- enable_checksums


def test_enable_checksums_runs_pg_checksums_enable_against_the_old_datadir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        recorded["args"] = args
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(checksums.subprocess, "run", fake_run)
    checksums.enable_checksums("/old/bin", "/old/data")
    assert recorded["args"] == ["/old/bin/pg_checksums", "--enable", "-D", "/old/data"]


def test_enable_checksums_failure_carries_stdout_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        checksums.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(
            args, 1, stdout="out-text", stderr="err-text"
        ),
    )
    with pytest.raises(checksums.ChecksumEnableFailedError) as excinfo:
        checksums.enable_checksums("/old/bin", "/old/data")
    assert "out-text" in str(excinfo.value)
    assert "err-text" in str(excinfo.value)


# -- real binaries (initdb/pg_controldata/pg_checksums from PATH, as in conftest.py)


@pytest.mark.skipif(shutil.which("pg_checksums") is None, reason="no postgres binaries on PATH")
def test_real_cluster_round_trip_enable_checksums(tmp_path: Path) -> None:
    initdb = shutil.which("initdb")
    assert initdb is not None
    bindir = str(Path(initdb).parent)
    datadir = str(tmp_path / "data")
    subprocess.run(
        [initdb, "-D", datadir, "-U", "postgres", "--no-data-checksums"],
        check=True,
        capture_output=True,
    )
    before = checksums.read_control_data(bindir, datadir)
    assert before == checksums.ControlData(checksums_enabled=False, shut_down_cleanly=True)

    checksums.enable_checksums(bindir, datadir)

    after = checksums.read_control_data(bindir, datadir)
    assert after.checksums_enabled is True
