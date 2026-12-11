"""Fast tier: main.run() orchestration end-to-end against the real
ephemeral cluster -- collation.py + partitions.py wired together, same
as the real systemd ExecStart does, just without systemd itself.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from collation_guard import active_postgres, collation, main, partitions, upgrade
from collation_guard.hooks import Hook, HooksConfig, PerDatabaseHooks
from conftest import _host_port


@pytest.fixture
def failing_database(admin_conn: psycopg.Connection, pg_dsn: str) -> Iterator[str]:
    """A real database with a genuine REINDEX failure -- the same
    indisready duplicate-key reproduction used throughout this project
    (see test_collation.py's cycle 4)."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_failing_database"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, name text UNIQUE)")
            conn.execute("INSERT INTO widgets (name) VALUES ('alpha')")
            conn.commit()
            conn.execute(
                "UPDATE pg_index SET indisready = false "
                "WHERE indexrelid = 'widgets_name_key'::regclass"
            )
            conn.commit()
            conn.execute("INSERT INTO widgets (name) VALUES ('alpha')")
            conn.commit()
            conn.execute(
                "UPDATE pg_index SET indisready = true "
                "WHERE indexrelid = 'widgets_name_key'::regclass"
            )
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()
        yield name
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_connect_tags_the_connection_with_application_name(pg_dsn: str) -> None:
    """Every connection the guard opens is tagged -- this is what lets
    the lockdown termination sweep tell "another guard connection to
    the same database" apart from "someone else's connection," instead
    of relying on a single PID (see docs/decisions/0007)."""
    host, port = _host_port(pg_dsn)
    with main._connect(host, port, "postgres") as conn:
        row = conn.execute("SELECT current_setting('application_name')").fetchone()
    assert row == ("collation-guard",)


def test_connect_handles_a_database_name_that_would_break_a_raw_conninfo_string(
    pg_dsn: str, admin_conn: psycopg.Connection
) -> None:
    """Security regression: dbname is runtime-discovered catalog data
    (pg_database.datname), not a trusted literal -- a database legally
    named with a space and a single quote (e.g. one crafted to inject
    extra libpq connection parameters via `options='...'`) must connect
    to exactly that database, not have its name re-tokenized as part of
    the conninfo string. Before the fix (f-string interpolation into a
    single conninfo string), this name would either fail to parse or
    silently alter the connection's own parameters instead of
    connecting to the named database."""
    host, port = _host_port(pg_dsn)
    tricky_name = "cg_connect_test db options='-c foo=bar'"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{tricky_name}"')
    admin_conn.execute(f'CREATE DATABASE "{tricky_name}"')
    try:
        with main._connect(host, port, tricky_name) as conn:
            row = conn.execute("SELECT current_database()").fetchone()
        assert row == (tricky_name,)
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{tricky_name}"')


def test_run_is_a_clean_success_on_an_unremarkable_cluster(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
    )

    assert report.success
    assert "postgres" in report.databases_processed
    assert report.failures == []


def test_run_calls_upgrade_cleanup_after_a_successful_connection(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only reached once the first real connection to THIS cluster has
    actually succeeded -- the verification oldDataDirRetentionDays=0's
    "delete immediately" promise depends on (docs/decisions/0011's fix:
    the original design deleted the old cluster inline inside
    upgrade.run_upgrade(), which runs strictly BEFORE postgresql.service
    ever starts and so could never prove the new cluster actually
    comes up)."""
    host, port = _host_port(pg_dsn)
    state_file = str(tmp_path / "upgrade-attempt.json")

    recorded: dict[str, object] = {}
    monkeypatch.setattr(
        main.upgrade,
        "cleanup_old_datadir_now_if_zero_retention",
        lambda state_file, retention_days: recorded.update(
            state_file=state_file, retention_days=retention_days
        ),
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        upgrade_completion_state_file=state_file,
        upgrade_old_datadir_retention_days=0,
    )

    assert report.success
    assert recorded == {"state_file": state_file, "retention_days": 0}


def test_run_does_not_call_upgrade_cleanup_when_not_configured(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case -- upgrade.enable was never turned on, so
    upgrade_completion_state_file is None."""
    host, port = _host_port(pg_dsn)

    called: list[str] = []
    monkeypatch.setattr(
        main.upgrade,
        "cleanup_old_datadir_now_if_zero_retention",
        lambda *a, **k: called.append("called"),
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
    )

    assert report.success
    assert called == []


def test_run_is_idempotent_once_the_glibc_stamp_is_set(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    kwargs = dict(
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
    )

    first = main.run(host, port, **kwargs)
    second = main.run(host, port, **kwargs)

    assert first.success
    assert second.success
    assert second.databases_repaired == []


def test_run_fixes_a_genuine_postgres_tracked_mismatch(
    pg_dsn: str, admin_conn: psycopg.Connection
) -> None:
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_mismatch"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, label text)")
            conn.execute("INSERT INTO widgets (label) VALUES ('a'), ('b')")
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()

        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
        )

        assert report.success
        assert name in report.databases_repaired
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_records_a_database_repaired_only_once_across_collation_and_partition_fixes(
    pg_dsn: str, admin_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database can be repaired twice in one run -- once for a stale
    named collation, once for a partition fix -- but
    report.databases_repaired must record it only once (see
    _mark_repaired in main.py)."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_double_repair"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE COLLATION cg_double_repair_collation (locale = 'en_US.UTF-8')")
            conn.execute("CREATE TABLE parent (id serial, k text) PARTITION BY RANGE (k)")
            conn.execute(
                "CREATE TABLE child_a PARTITION OF parent FOR VALUES FROM (MINVALUE) TO ('m')"
            )
            conn.execute(
                "CREATE TABLE child_b PARTITION OF parent FOR VALUES FROM ('m') TO (MAXVALUE)"
            )
            conn.execute("INSERT INTO parent (k) VALUES ('apple')")
            conn.commit()
            conn.execute(
                "UPDATE pg_collation SET collversion = 'not-the-real-version' "
                "WHERE collname = 'cg_double_repair_collation'"
            )
            conn.commit()

        # Simulate one misplaced row being found and repaired -- a
        # *genuinely* misplaced row can't be constructed in this
        # single-locale fast tier (same constraint documented in
        # tests/test_partitions.py above partitioned_db); the real
        # multi-build drift is covered by tests/nixos/icu-drift.nix.
        call_state = {"done": False}
        real_misplaced_rows = partitions.misplaced_rows

        def fake_misplaced_rows(conn: psycopg.Connection, schema: str, child: str) -> list[object]:
            if not call_state["done"] and child == "child_a":
                call_state["done"] = True
                (ctid,) = conn.execute("SELECT ctid FROM child_a WHERE k = 'apple'").fetchone()
                return [ctid]
            return real_misplaced_rows(conn, schema, child)

        monkeypatch.setattr(partitions, "misplaced_rows", fake_misplaced_rows)

        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
        )

        assert report.success
        assert report.databases_repaired.count(name) == 1
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_dry_run_lists_partition_candidates_without_repairing(
    pg_dsn: str, admin_conn: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_dry_run"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE events (id serial, k text) PARTITION BY RANGE (k)")
            conn.commit()

        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
            dry_run=True,
        )

        assert report.databases_processed == []
        out = capsys.readouterr().out
        assert f"{name}.public.events" in out
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_prestart_hook_blocking_failure_aborts_before_any_database(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    failing_hook = Hook(
        path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=True
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(pre_start=[failing_hook]),
    )

    assert not report.success
    assert report.databases_processed == []


def test_run_onsuccess_hook_fires_on_a_clean_run_and_blocking_failure_flips_exit(
    pg_dsn: str,
) -> None:
    host, port = _host_port(pg_dsn)
    failing_hook = Hook(
        path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=True
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(on_success=[failing_hook]),
    )

    # the actual database work was clean -- only the onSuccess hook
    # itself failed, and that alone flips the overall result
    assert "postgres" in report.databases_processed
    assert not report.success


def test_run_onsuccess_hook_does_not_fire_when_a_database_already_failed(
    pg_dsn: str, failing_database: str, tmp_path
) -> None:
    host, port = _host_port(pg_dsn)
    marker = tmp_path / "onsuccess-fired"
    onsuccess_hook = Hook(path=sys.executable, args=["-c", f"open({str(marker)!r}, 'w')"])

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(on_success=[onsuccess_hook]),
    )

    assert not report.success
    assert not marker.exists(), "onSuccess hook must not fire when a database failed"


def test_run_prestart_hook_non_blocking_failure_still_processes_databases(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    failing_hook = Hook(
        path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=False
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(pre_start=[failing_hook]),
    )

    assert report.success
    assert "postgres" in report.databases_processed


_FAIL_FOR_TEMPLATE1 = (
    "import os, sys; sys.exit(1 if os.environ['COLLATION_GUARD_DATABASE'] == 'template1' else 0)"
)


def test_run_per_database_prestart_blocking_failure_skips_only_that_database(
    pg_dsn: str,
) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", _FAIL_FOR_TEMPLATE1], block_on_failure=True)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(pre_start=[hook])),
    )

    assert not report.success
    assert "template1" not in report.databases_processed
    assert "postgres" in report.databases_processed


def test_run_per_database_prestart_non_blocking_failure_still_processes_it(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", _FAIL_FOR_TEMPLATE1], block_on_failure=False)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(pre_start=[hook])),
    )

    assert report.success
    assert "template1" in report.databases_processed
    assert "postgres" in report.databases_processed


def test_run_per_database_onsuccess_blocking_failure_adds_failure_despite_clean_processing(
    pg_dsn: str,
) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", _FAIL_FOR_TEMPLATE1], block_on_failure=True)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_success=[hook])),
    )

    # template1's own Postgres processing was perfectly clean -- it's
    # still "processed," just not "success" overall, because its
    # onSuccess hook itself failed.
    assert "template1" in report.databases_processed
    assert not report.success
    assert any(f.database == "template1" for f in report.failures)


def test_run_per_database_onsuccess_non_blocking_failure_leaves_database_successful(
    pg_dsn: str,
) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", _FAIL_FOR_TEMPLATE1], block_on_failure=False)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_success=[hook])),
    )

    assert "template1" in report.databases_processed
    assert report.success


def test_run_per_database_onsuccess_hook_crash_does_not_lose_the_already_completed_work(
    pg_dsn: str,
) -> None:
    """A hook that RAISES (not just exits non-zero) -- here, a bad
    path raising FileNotFoundError from subprocess.run -- in the
    on_success stage, after this database's real collation/partition
    processing already completed, must not crash the whole run and
    must not lose that already-completed database from
    databases_processed. Regression test: _run_hooks previously let
    any exception from run_hook() propagate all the way out of
    run()."""
    host, port = _host_port(pg_dsn)
    crashing_hook = Hook(path="/nonexistent/collation-guard-test-hook", block_on_failure=True)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_success=[crashing_hook])),
    )

    assert not report.success
    assert "postgres" in report.databases_processed


def test_run_per_database_onfailure_blocking_failure_adds_a_second_distinct_failure(
    pg_dsn: str, failing_database: str
) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=True)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_failure=[hook])),
    )

    db_failures = [f for f in report.failures if f.database == failing_database]
    # the original REINDEX failure, plus a second, distinct entry for
    # the failed onFailure hook itself -- both visible independently.
    assert len(db_failures) == 2
    assert any(f.relation == "database_failure" for f in db_failures)


def test_run_per_database_onfailure_non_blocking_failure_leaves_just_the_original(
    pg_dsn: str, failing_database: str
) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=False)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_failure=[hook])),
    )

    db_failures = [f for f in report.failures if f.database == failing_database]
    assert len(db_failures) == 1


def test_run_per_database_onfailure_does_not_fire_on_a_successful_database(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=True)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_failure=[hook])),
    )

    assert report.success


def test_run_postrun_hook_blocking_failure_flips_an_otherwise_clean_run(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(
        path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=True
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(post_run=[hook]),
    )

    assert "postgres" in report.databases_processed
    assert not report.success


def test_run_postrun_hook_non_blocking_failure_leaves_clean_run_clean(pg_dsn: str) -> None:
    host, port = _host_port(pg_dsn)
    hook = Hook(
        path=sys.executable, args=["-c", "import sys; sys.exit(1)"], block_on_failure=False
    )

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(post_run=[hook]),
    )

    assert report.success


def test_run_postrun_hook_fires_even_when_a_database_already_failed(
    pg_dsn: str, failing_database: str, tmp_path
) -> None:
    host, port = _host_port(pg_dsn)
    marker = tmp_path / "postrun-fired"
    hook = Hook(path=sys.executable, args=["-c", f"open({str(marker)!r}, 'w')"])

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(post_run=[hook]),
    )

    assert not report.success
    assert marker.exists(), "postRun must fire regardless of outcome, unlike onSuccess"


def _hooks_file_with_one_on_failure_hook(tmp_path, hook_path: str, *hook_args: str) -> str:
    path = tmp_path / "hooks.json"
    path.write_text(
        json.dumps(
            {
                "onFailure": [
                    {
                        "path": hook_path,
                        "args": list(hook_args),
                        "environment": {},
                        "environmentFile": None,
                        "blockOnFailure": True,
                    }
                ]
            }
        )
    )
    return str(path)


def test_run_on_failure_reads_last_context_and_fires_hooks(tmp_path) -> None:
    context_file = tmp_path / "context.json"
    context_file.write_text(
        json.dumps(
            {
                "databases_processed": ["postgres"],
                "databases_repaired": [],
                "failures": [
                    {"database": "mydb", "relation": "widgets", "error": "REINDEX failed"}
                ],
                "success": False,
            }
        )
    )
    out = tmp_path / "recorded-error.txt"
    script = (
        "import os, sys; open(sys.argv[1], 'w').write(os.environ['COLLATION_GUARD_ERROR'])"
    )
    hooks_file = _hooks_file_with_one_on_failure_hook(
        tmp_path, sys.executable, "-c", script, str(out)
    )

    exit_code = main.run_on_failure(hooks_file, str(context_file))

    assert exit_code == 0
    assert "mydb.widgets: REINDEX failed" in out.read_text()


def test_run_on_failure_falls_back_to_a_generic_error_when_no_context_file_exists(
    tmp_path,
) -> None:
    """A crash on the very first-ever run, before anything was ever
    written -- must not itself crash."""
    missing_context_file = tmp_path / "does-not-exist.json"
    out = tmp_path / "recorded-error.txt"
    script = (
        "import os, sys; open(sys.argv[1], 'w').write(os.environ['COLLATION_GUARD_ERROR'])"
    )
    hooks_file = _hooks_file_with_one_on_failure_hook(
        tmp_path, sys.executable, "-c", script, str(out)
    )

    exit_code = main.run_on_failure(hooks_file, str(missing_context_file))

    assert exit_code == 0
    assert out.read_text()  # some generic, non-empty message


def test_run_on_failure_blocking_hook_failure_makes_the_process_exit_nonzero(tmp_path) -> None:
    context_file = tmp_path / "context.json"
    context_file.write_text(
        json.dumps(
            {"databases_processed": [], "databases_repaired": [], "failures": [], "success": False}
        )
    )
    hooks_file = _hooks_file_with_one_on_failure_hook(
        tmp_path, sys.executable, "-c", "import sys; sys.exit(1)"
    )

    exit_code = main.run_on_failure(hooks_file, str(context_file))

    assert exit_code == 1


def _context_dump_hook(out_path, *, block_on_failure: bool = False) -> Hook:
    """A hook that dumps its own COLLATION_GUARD_CONTEXT verbatim --
    proves run_hook() actually receives it, not just that main.py built
    a dict somewhere."""
    script = "import os, sys; open(sys.argv[1], 'w').write(os.environ['COLLATION_GUARD_CONTEXT'])"
    return Hook(
        path=sys.executable, args=["-c", script, str(out_path)], block_on_failure=block_on_failure
    )


def test_run_prestart_context_is_the_empty_report_shape(pg_dsn: str, tmp_path) -> None:
    host, port = _host_port(pg_dsn)
    out = tmp_path / "context.json"

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(pre_start=[_context_dump_hook(out)]),
    )

    assert json.loads(out.read_text()) == {
        "databases_processed": [],
        "databases_repaired": [],
        "failures": [],
        "success": True,
    }


def test_run_onsuccess_context_reflects_the_completed_run(pg_dsn: str, tmp_path) -> None:
    host, port = _host_port(pg_dsn)
    out = tmp_path / "context.json"

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(on_success=[_context_dump_hook(out)]),
    )

    context = json.loads(out.read_text())
    assert "postgres" in context["databases_processed"]
    assert context["failures"] == []
    assert context["success"] is True


def test_run_postrun_context_reflects_failures_when_the_run_failed(
    pg_dsn: str, failing_database: str, tmp_path
) -> None:
    host, port = _host_port(pg_dsn)
    out = tmp_path / "context.json"

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(post_run=[_context_dump_hook(out)]),
    )

    context = json.loads(out.read_text())
    assert context["success"] is False
    assert any(f["database"] == failing_database for f in context["failures"])


def test_run_per_database_prestart_context_is_empty(pg_dsn: str, tmp_path) -> None:
    host, port = _host_port(pg_dsn)
    out = tmp_path / "context.json"

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(pre_start=[_context_dump_hook(out)])),
    )

    assert json.loads(out.read_text()) == {}


def test_run_per_database_success_context_lists_reindexed_relations(
    pg_dsn: str, admin_conn: psycopg.Connection, tmp_path
) -> None:
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_context_success"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    # Every database's per-database onSuccess hook fires in this run
    # (none of them fail), concurrently across worker threads -- write
    # one file per database (named from COLLATION_GUARD_DATABASE) so
    # concurrent hook subprocesses never race on the same path.
    script = (
        "import os; "
        "open(os.path.join(os.environ['OUT_DIR'], os.environ['COLLATION_GUARD_DATABASE']), 'w')"
        ".write(os.environ['COLLATION_GUARD_CONTEXT'])"
    )
    hook = Hook(path=sys.executable, args=["-c", script], environment={"OUT_DIR": str(tmp_path)})
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, label text)")
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()

        main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
            hooks=HooksConfig(per_database=PerDatabaseHooks(on_success=[hook])),
        )

        context = json.loads((tmp_path / name).read_text())
        assert context == {"reindexed": ["widgets"]}
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_per_database_failure_context_lists_the_failed_relation(
    pg_dsn: str, failing_database: str, tmp_path
) -> None:
    host, port = _host_port(pg_dsn)
    out = tmp_path / "context.json"

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        hooks=HooksConfig(per_database=PerDatabaseHooks(on_failure=[_context_dump_hook(out)])),
    )

    assert json.loads(out.read_text()) == {
        "failures": [{"relation": "widgets", "error": "REINDEX failed"}]
    }


def test_run_on_failure_context_is_the_recovered_report_shape(tmp_path) -> None:
    context_file = tmp_path / "context.json"
    context_file.write_text(
        json.dumps(
            {
                "databases_processed": ["postgres"],
                "databases_repaired": [],
                "failures": [{"database": "mydb", "relation": "widgets", "error": "boom"}],
                "success": False,
            }
        )
    )
    out = tmp_path / "recorded-context.json"
    hooks_file = _hooks_file_with_one_on_failure_hook(
        tmp_path,
        sys.executable,
        "-c",
        "import os, sys; open(sys.argv[1], 'w').write(os.environ['COLLATION_GUARD_CONTEXT'])",
        str(out),
    )

    main.run_on_failure(hooks_file, str(context_file))

    assert json.loads(out.read_text())["databases_processed"] == ["postgres"]


def test_run_on_failure_context_falls_back_to_empty_dict_with_no_context_file(tmp_path) -> None:
    missing_context_file = tmp_path / "does-not-exist.json"
    out = tmp_path / "recorded-context.json"
    hooks_file = _hooks_file_with_one_on_failure_hook(
        tmp_path,
        sys.executable,
        "-c",
        "import os, sys; open(sys.argv[1], 'w').write(os.environ['COLLATION_GUARD_CONTEXT'])",
        str(out),
    )

    main.run_on_failure(hooks_file, str(missing_context_file))

    assert json.loads(out.read_text()) == {}


def test_run_restores_a_stale_connection_limit_state_before_doing_new_work(
    pg_dsn: str, admin_conn: psycopg.Connection, tmp_path
) -> None:
    """The actual guarantee docs/decisions/0009 depends on for a
    genuine machine-level crash (power loss, kernel panic -- nothing
    graceful enough for the OnFailure= companion unit to ever fire at
    all): main.run() itself must self-heal any stale lockdown state
    left behind by a *previous* process, before doing any new work of
    its own, on every single invocation -- not only via
    run_on_failure(). Non-superuser role throughout -- CONNECTION
    LIMIT never rejects a superuser (see
    tests/test_connection_limit_lockdown.py)."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_stale_connection_limit"
    state_path = tmp_path / "connection-limit-lockdown.json"
    admin_conn.execute("DROP ROLE IF EXISTS cg_main_test_role_stale_cl")
    admin_conn.execute("CREATE ROLE cg_main_test_role_stale_cl LOGIN")
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(f'CREATE DATABASE "{name}"')
    admin_conn.execute(f'GRANT CONNECT ON DATABASE "{name}" TO cg_main_test_role_stale_cl')
    # simulates a crash-while-locked state that survived a reboot
    admin_conn.execute(f'ALTER DATABASE "{name}" CONNECTION LIMIT 0')
    state_path.write_text(json.dumps({name: -1}))
    try:
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(
                f"host={host} port={port} dbname={name} user=cg_main_test_role_stale_cl",
                prepare_threshold=None,
            )

        main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
            connection_limit_state_path=str(state_path),
        )

        assert not state_path.exists()
        with psycopg.connect(
            f"host={host} port={port} dbname={name} user=cg_main_test_role_stale_cl",
            prepare_threshold=None,
        ):
            pass
    finally:
        admin_conn.execute(f'ALTER DATABASE "{name}" CONNECTION LIMIT -1')
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin_conn.execute("DROP ROLE IF EXISTS cg_main_test_role_stale_cl")


def test_run_restores_a_stale_pg_hba_lockdown_file_before_doing_new_work(
    pg_dsn: str, admin_conn: psycopg.Connection, lockdown_conf_path
) -> None:
    """Same self-heal guarantee as the connection_limit test above,
    applied to the pg_hba.conf mechanism -- defense in depth alongside
    its own free tmpfs-wipe self-heal (docs/decisions/0009's own
    explanation of why that one doesn't strictly need this, but gets
    it anyway for consistency)."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_stale_pg_hba"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(f'CREATE DATABASE "{name}"')
    lockdown_conf_path.write_text(f"local   {name}   all   reject\n")
    admin_conn.execute("SELECT pg_reload_conf()")
    try:
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None)

        main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
            lockdown_path=str(lockdown_conf_path),
        )

        assert not lockdown_conf_path.exists()
        with psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None):
            pass
    finally:
        lockdown_conf_path.unlink(missing_ok=True)
        admin_conn.execute("SELECT pg_reload_conf()")
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_locks_only_a_database_that_actually_needs_a_fix(
    pg_dsn: str, admin_conn: psycopg.Connection, lockdown_conf_path
) -> None:
    """A clean database's pre-existing connection must never be touched
    -- proves lock() is never called for a database with nothing to
    fix, via real connection survival, not internal state."""
    host, port = _host_port(pg_dsn)
    clean_name = "cg_main_test_lockdown_clean"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{clean_name}"')
    admin_conn.execute(f'CREATE DATABASE "{clean_name}"')
    try:
        clean_conn = psycopg.connect(
            f"host={host} port={port} dbname={clean_name}", prepare_threshold=None
        )
        try:
            main.run(
                host,
                port,
                glibc_locales_path="/nix/store/test-glibc-locales",
                partition_repair_enabled=True,
                max_repair_attempts=10,
                lockdown_path=str(lockdown_conf_path),
            )
            # never terminated: the clean database was never locked
            assert clean_conn.execute("SELECT 1").fetchone() == (1,)
        finally:
            clean_conn.close()
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{clean_name}"')


def test_run_locks_and_unlocks_a_database_that_needs_a_fix(
    pg_dsn: str, admin_conn: psycopg.Connection, lockdown_conf_path
) -> None:
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_lockdown_needs_fix"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, label text)")
            conn.execute("INSERT INTO widgets (label) VALUES ('a'), ('b')")
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()

        untagged = psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None)
        try:
            main.run(
                host,
                port,
                glibc_locales_path="/nix/store/test-glibc-locales",
                partition_repair_enabled=True,
                max_repair_attempts=10,
                lockdown_path=str(lockdown_conf_path),
            )

            # terminated at some point during the run (locked, since a
            # fix was genuinely needed), and immediately reconnectable
            # again once the run (and this database's own unlock)
            # finished
            with pytest.raises(psycopg.OperationalError):
                untagged.execute("SELECT 1")
            with psycopg.connect(
                f"host={host} port={port} dbname={name}", prepare_threshold=None
            ):
                pass
        finally:
            # already terminated server-side in the real (green) case
            # -- closing a dead connection is a safe no-op
            untagged.close()
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_glibc_stamp_phase_locks_postgres_itself_without_self_harm(
    c_utf8_pg_dsn: str, c_utf8_lockdown_conf_path
) -> None:
    """The direct regression test for the bug this plan's design review
    caught: `postgres` itself is C.UTF-8 on this cluster, so the
    glibc-stamp phase locks it -- a naive pid <> pg_backend_pid()
    exclusion would have killed either admin_conn (held open for the
    whole phase) or the per-database conn opened for "postgres"
    specifically, both alive at once. The run must still complete
    successfully."""
    host, port = _host_port(c_utf8_pg_dsn)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        lockdown_path=str(c_utf8_lockdown_conf_path),
    )

    assert report.success
    assert "postgres" in report.databases_processed


def test_run_connection_lockdown_disabled_is_a_true_no_op(
    pg_dsn: str, admin_conn: psycopg.Connection, lockdown_conf_path
) -> None:
    """connectionLockdown.enable = false: even with a real
    lockdown_path configured (as the Nix module always would), and a
    database that genuinely needs a fix, NullLockdownManager must be a
    true no-op -- no file ever written, no pg_terminate_backend call,
    not just "disabled but still probed." Proven the same way as the
    other lockdown behaviors: via a real, untagged connection that must
    survive untouched throughout."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_lockdown_disabled"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, label text)")
            conn.execute("INSERT INTO widgets (label) VALUES ('a'), ('b')")
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()

        untagged = psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None)
        try:
            report = main.run(
                host,
                port,
                glibc_locales_path="/nix/store/test-glibc-locales",
                partition_repair_enabled=True,
                max_repair_attempts=10,
                lockdown_path=str(lockdown_conf_path),
                connection_lockdown_enabled=False,
            )

            assert report.success
            assert name in report.databases_repaired
            assert not lockdown_conf_path.exists()
            # never terminated -- the lock was never actually requested
            assert untagged.execute("SELECT 1").fetchone() == (1,)
        finally:
            untagged.close()
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_locks_and_unlocks_via_the_connection_limit_fallback(
    pg_dsn: str, admin_conn: psycopg.Connection, tmp_path
) -> None:
    """End-to-end wiring proof for lockdown_mechanism="connection_limit"
    (docs/decisions/0009, the PostgreSQL < 16 fallback the Nix module
    selects automatically) -- same scenario as
    test_run_locks_and_unlocks_a_database_that_needs_a_fix, but through
    main.run()'s mechanism-selection branch rather than the default
    pg_hba one, and proven via a non-superuser role (CONNECTION LIMIT
    never rejects a superuser -- see
    tests/test_connection_limit_lockdown.py)."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_connection_limit_needs_fix"
    state_path = tmp_path / "connection-limit-lockdown.json"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(
        f'CREATE DATABASE "{name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
        f"TEMPLATE template0"
    )
    admin_conn.execute("DROP ROLE IF EXISTS cg_main_test_role_connection_limit")
    admin_conn.execute("CREATE ROLE cg_main_test_role_connection_limit LOGIN")
    admin_conn.execute(f'GRANT CONNECT ON DATABASE "{name}" TO cg_main_test_role_connection_limit')
    try:
        with psycopg.connect(
            f"host={host} port={port} dbname={name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, label text)")
            conn.execute("INSERT INTO widgets (label) VALUES ('a'), ('b')")
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()

        untagged = psycopg.connect(
            f"host={host} port={port} dbname={name} user=cg_main_test_role_connection_limit",
            prepare_threshold=None,
        )
        try:
            main.run(
                host,
                port,
                glibc_locales_path="/nix/store/test-glibc-locales",
                partition_repair_enabled=True,
                max_repair_attempts=10,
                lockdown_mechanism="connection_limit",
                connection_limit_state_path=str(state_path),
            )

            # terminated at some point during the run (locked, since a
            # fix was genuinely needed), and immediately reconnectable
            # again (as the same non-superuser role) once the run (and
            # this database's own unlock) finished
            with pytest.raises(psycopg.OperationalError):
                untagged.execute("SELECT 1")
            with psycopg.connect(
                f"host={host} port={port} dbname={name} user=cg_main_test_role_connection_limit",
                prepare_threshold=None,
            ):
                pass
            assert not state_path.exists()
        finally:
            untagged.close()
    finally:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin_conn.execute("DROP ROLE IF EXISTS cg_main_test_role_connection_limit")



def test_run_on_failure_cleans_up_an_active_lockdown_file(
    pg_dsn: str, admin_conn: psycopg.Connection, lockdown_conf_path, tmp_path
) -> None:
    """Simulates a crash mid-lock (an active reject rule, loaded, with
    no running LockdownManager) -- the --on-failure entry point must
    clean it up unconditionally, independent of any configured
    onFailure hooks."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_lockdown_cleanup"
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(f'CREATE DATABASE "{name}"')
    lockdown_conf_path.write_text(f"local   {name}   all   reject\n")
    admin_conn.execute("SELECT pg_reload_conf()")
    try:
        # sanity check: the simulated crash really did leave it locked
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None)

        hooks_file = tmp_path / "hooks.json"
        hooks_file.write_text("{}")
        context_file = tmp_path / "context.json"
        context_file.write_text(json.dumps({"failures": [], "success": True}))

        main.run_on_failure(
            str(hooks_file),
            str(context_file),
            lockdown_path=str(lockdown_conf_path),
            host=host,
            port=port,
        )

        assert not lockdown_conf_path.exists()
        with psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None):
            pass
    finally:
        lockdown_conf_path.unlink(missing_ok=True)
        admin_conn.execute("SELECT pg_reload_conf()")
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_on_failure_lockdown_cleanup_is_a_no_op_when_no_file_exists(
    tmp_path, lockdown_conf_path
) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text("{}")
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps({"failures": [], "success": True}))

    exit_code = main.run_on_failure(
        str(hooks_file),
        str(context_file),
        lockdown_path=str(lockdown_conf_path),
        host="unused",
        port="unused",
    )

    assert exit_code == 0


def test_run_on_failure_lockdown_cleanup_crash_does_not_block_the_hooks(tmp_path) -> None:
    """Regression test: cleanup_lockdown_file can raise (Postgres
    itself unreachable -- exactly the scenario that triggers this
    companion unit via OnFailure= when postgresql.service itself fails
    to start, per nixosModule/config.nix's `requires =
    ["postgresql.service"]`). run_on_failure must still run the
    configured onFailure hooks instead of crashing before it ever
    reaches them."""
    lockdown_path = tmp_path / "lockdown.conf"
    lockdown_path.write_text("some stale rule\n")  # exists -> cleanup doesn't short-circuit

    marker = tmp_path / "onfailure-ran"
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "onFailure": [
                    {
                        "path": sys.executable,
                        "args": ["-c", f"open({str(marker)!r}, 'w').close()"],
                        "blockOnFailure": False,
                        "environment": {},
                        "environmentFile": None,
                    }
                ],
            }
        )
    )

    main.run_on_failure(
        str(hooks_file),
        str(tmp_path / "context.json"),  # missing -> _recover_last_context's own default path
        lockdown_path=str(lockdown_path),
        host="127.0.0.1",
        port="1",  # nothing listens on port 1 -- the connect itself must fail
    )

    assert marker.exists()


def test_run_on_failure_cleans_up_an_active_connection_limit_lockdown(
    pg_dsn: str, admin_conn: psycopg.Connection, tmp_path
) -> None:
    """Same crash-recovery scenario as
    test_run_on_failure_cleans_up_an_active_lockdown_file, but for the
    connection_limit fallback mechanism (docs/decisions/0009): a state
    file on disk with a locked database's original limit, no running
    manager at all. Proven via a non-superuser role -- see
    tests/test_connection_limit_lockdown.py for why."""
    host, port = _host_port(pg_dsn)
    name = "cg_main_test_connection_limit_cleanup"
    state_path = tmp_path / "connection-limit-lockdown.json"
    admin_conn.execute("DROP ROLE IF EXISTS cg_main_test_role_cl_cleanup")
    admin_conn.execute("CREATE ROLE cg_main_test_role_cl_cleanup LOGIN")
    admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    admin_conn.execute(f'CREATE DATABASE "{name}"')
    admin_conn.execute(f'GRANT CONNECT ON DATABASE "{name}" TO cg_main_test_role_cl_cleanup')
    admin_conn.execute(f'ALTER DATABASE "{name}" CONNECTION LIMIT 0')
    state_path.write_text(json.dumps({name: -1}))
    try:
        # sanity check: the simulated crash really did leave it locked
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(
                f"host={host} port={port} dbname={name} user=cg_main_test_role_cl_cleanup",
                prepare_threshold=None,
            )

        hooks_file = tmp_path / "hooks.json"
        hooks_file.write_text("{}")
        context_file = tmp_path / "context.json"
        context_file.write_text(json.dumps({"failures": [], "success": True}))

        main.run_on_failure(
            str(hooks_file),
            str(context_file),
            connection_limit_state_path=str(state_path),
            host=host,
            port=port,
        )

        assert not state_path.exists()
        with psycopg.connect(
            f"host={host} port={port} dbname={name} user=cg_main_test_role_cl_cleanup",
            prepare_threshold=None,
        ):
            pass
    finally:
        state_path.unlink(missing_ok=True)
        admin_conn.execute(f'ALTER DATABASE "{name}" CONNECTION LIMIT -1')
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin_conn.execute("DROP ROLE IF EXISTS cg_main_test_role_cl_cleanup")


def test_run_on_failure_connection_limit_cleanup_is_a_no_op_when_no_file_exists(
    tmp_path,
) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text("{}")
    context_file = tmp_path / "context.json"
    context_file.write_text(json.dumps({"failures": [], "success": True}))

    exit_code = main.run_on_failure(
        str(hooks_file),
        str(context_file),
        connection_limit_state_path=str(tmp_path / "connection-limit-lockdown.json"),
        host="unused",
        port="unused",
    )

    assert exit_code == 0


def test_run_on_failure_connection_limit_cleanup_crash_does_not_block_the_hooks(tmp_path) -> None:
    """Same defensive guarantee as
    test_run_on_failure_lockdown_cleanup_crash_does_not_block_the_hooks,
    for cleanup_connection_limit_lockdown()'s own connection failure
    path (the exact scenario that triggers this companion unit)."""
    state_path = tmp_path / "connection-limit-lockdown.json"
    state_path.write_text(json.dumps({"some_db": -1}))  # exists -> cleanup doesn't short-circuit

    marker = tmp_path / "onfailure-ran"
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "onFailure": [
                    {
                        "path": sys.executable,
                        "args": ["-c", f"open({str(marker)!r}, 'w').close()"],
                        "blockOnFailure": False,
                        "environment": {},
                        "environmentFile": None,
                    }
                ],
            }
        )
    )

    main.run_on_failure(
        str(hooks_file),
        str(tmp_path / "context.json"),  # missing -> _recover_last_context's own default path
        connection_limit_state_path=str(state_path),
        host="127.0.0.1",
        port="1",  # nothing listens on port 1 -- the connect itself must fail
    )

    assert marker.exists()
    # the connection failure must leave the state file in place -- see
    # tests/test_connection_limit_lockdown.py's own test of this
    assert state_path.exists()




def test_run_processes_many_databases_correctly_under_real_concurrency(
    pg_dsn: str, admin_conn: psycopg.Connection
) -> None:
    """More databases than worker threads, forcing real queuing, with
    a mix of clean and genuinely-failing databases -- proves one
    database's failure doesn't block or corrupt another's result, and
    the merged report is complete and deterministically sorted
    regardless of which thread actually finished first."""
    host, port = _host_port(pg_dsn)
    clean_names = [f"cg_parallel_clean_{i}" for i in range(4)]
    broken_name = "cg_parallel_broken"
    all_names = [*clean_names, broken_name]

    for name in all_names:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    try:
        for name in clean_names:
            admin_conn.execute(f'CREATE DATABASE "{name}"')

        admin_conn.execute(
            f'CREATE DATABASE "{broken_name}" LOCALE_PROVIDER libc LOCALE \'en_US.UTF-8\' '
            f"TEMPLATE template0"
        )
        with psycopg.connect(
            f"host={host} port={port} dbname={broken_name}", prepare_threshold=None
        ) as conn:
            conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, name text UNIQUE)")
            conn.execute("INSERT INTO widgets (name) VALUES ('alpha')")
            conn.commit()
            conn.execute(
                "UPDATE pg_index SET indisready = false "
                "WHERE indexrelid = 'widgets_name_key'::regclass"
            )
            conn.commit()
            conn.execute("INSERT INTO widgets (name) VALUES ('alpha')")
            conn.commit()
            conn.execute(
                "UPDATE pg_index SET indisready = true "
                "WHERE indexrelid = 'widgets_name_key'::regclass"
            )
            conn.commit()
            conn.execute(
                "UPDATE pg_database SET datcollversion = 'not-the-real-version' "
                "WHERE datname = current_database()"
            )
            conn.commit()

        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
            max_parallel_databases=2,  # fewer workers than databases below
        )

        for name in [*all_names, "postgres", "template1"]:
            assert name in report.databases_processed

        assert report.databases_processed == sorted(report.databases_processed)
        assert report.databases_repaired == sorted(report.databases_repaired)

        broken_failures = [f for f in report.failures if f.database == broken_name]
        assert len(broken_failures) == 1
        for name in clean_names:
            assert not any(f.database == name for f in report.failures)
    finally:
        for name in all_names:
            admin_conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_exception_during_per_database_processing_does_not_crash_the_whole_run(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: round 2 only hook-proofed _process_database --
    the real Postgres work beside the hooks (lock decision,
    collation.process_database, partition repair) had no exception
    guard, so a raise there still crashed run() via future.result(),
    losing every other database's already-completed work."""
    host, port = _host_port(pg_dsn)
    real_process_database = collation.process_database

    def boom(
        conn: psycopg.Connection, *, already_reindexed: bool = False
    ) -> collation.DatabaseResult:
        if conn.info.dbname == "template1":
            raise RuntimeError("boom")
        return real_process_database(conn, already_reindexed=already_reindexed)

    monkeypatch.setattr(collation, "process_database", boom)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
    )

    assert not report.success
    assert "template1" not in report.databases_processed
    assert "postgres" in report.databases_processed


def test_process_database_exception_text_never_reaches_report_failures(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security regression: an unexpected exception during per-database
    processing (e.g. a constraint violation from the partition-repair
    UPDATE) can carry Postgres's own DETAIL text -- real row/column
    values -- in str(exc). That text must never reach report.failures,
    since Failure.error is handed to every configured hook's
    environment, including third-party notification hooks. Only the
    logger (the journal) is the accepted channel for the full detail."""
    host, port = _host_port(pg_dsn)
    sensitive = "alice@example.com"

    def boom(conn: psycopg.Connection, *, already_reindexed: bool = False) -> None:
        raise RuntimeError(f"duplicate key value violates ... DETAIL: Key (email)=({sensitive})")

    monkeypatch.setattr(collation, "process_database", boom)

    report = main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
    )

    assert not report.success
    for failure in report.failures:
        assert sensitive not in failure.error
    assert any(
        f.error == "processing raised an unexpected exception (see journal for details)"
        for f in report.failures
    )


def test_apply_collation_result_marks_repaired_and_logs_on_reindexed() -> None:
    """Direct unit test for a pure, dependency-free function -- round
    1 extracted _apply_collation_result specifically to be the one
    shared mapper from DatabaseResult to RunReport entries, but
    nothing exercised it directly afterward; every case was only
    reachable transitively through a real-cluster run()-level test."""
    report = main.RunReport()
    result = collation.DatabaseResult(reindexed=["widgets"], failed=[])

    ok = main._apply_collation_result(result, "mydb", report)

    assert ok is True
    assert report.databases_repaired == ["mydb"]
    assert report.failures == []


def test_apply_collation_result_appends_failure_per_failed_table_with_suffix() -> None:
    report = main.RunReport()
    result = collation.DatabaseResult(reindexed=[], failed=["widgets", "gadgets"])

    ok = main._apply_collation_result(
        result, "mydb", report, error_suffix=" (C.UTF-8 stamp check)"
    )

    assert ok is False
    assert [f.error for f in report.failures] == [
        "REINDEX failed (C.UTF-8 stamp check)",
        "REINDEX failed (C.UTF-8 stamp check)",
    ]
    assert report.databases_repaired == []


def test_apply_collation_result_appends_refresh_error_failure() -> None:
    report = main.RunReport()
    result = collation.DatabaseResult(
        reindexed=["widgets"], failed=[], refresh_error="invalid collation version change"
    )

    ok = main._apply_collation_result(result, "mydb", report)

    assert ok is False
    assert report.databases_repaired == ["mydb"]  # the reindex itself succeeded
    assert any(f.error == "invalid collation version change" for f in report.failures)


def test_main_passes_max_parallel_databases_env_var_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> main.RunReport:
        captured.update(kwargs)
        return main.RunReport()

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["collation-guard"])
    monkeypatch.setenv("PGHOST", "x")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("GLIBC_LOCALES_PATH", "/nix/store/x")
    monkeypatch.setenv("COLLATION_GUARD_PARTITION_REPAIR_ENABLE", "true")
    monkeypatch.setenv("COLLATION_GUARD_MAX_REPAIR_ATTEMPTS", "100")
    monkeypatch.setenv("COLLATION_GUARD_MAX_PARALLEL_DATABASES", "7")

    assert main.main() == 0
    assert captured["max_parallel_databases"] == 7


def test_main_passes_hook_timeout_sec_env_var_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> main.RunReport:
        captured.update(kwargs)
        return main.RunReport()

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["collation-guard"])
    monkeypatch.setenv("PGHOST", "x")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("GLIBC_LOCALES_PATH", "/nix/store/x")
    monkeypatch.setenv("COLLATION_GUARD_PARTITION_REPAIR_ENABLE", "true")
    monkeypatch.setenv("COLLATION_GUARD_MAX_REPAIR_ATTEMPTS", "100")
    monkeypatch.setenv("COLLATION_GUARD_HOOK_TIMEOUT_SEC", "45")

    assert main.main() == 0
    assert captured["hook_timeout_sec"] == 45.0


def test_main_hook_timeout_sec_defaults_to_90_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> main.RunReport:
        captured.update(kwargs)
        return main.RunReport()

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["collation-guard"])
    monkeypatch.setenv("PGHOST", "x")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("GLIBC_LOCALES_PATH", "/nix/store/x")
    monkeypatch.setenv("COLLATION_GUARD_PARTITION_REPAIR_ENABLE", "true")
    monkeypatch.setenv("COLLATION_GUARD_MAX_REPAIR_ATTEMPTS", "100")
    monkeypatch.delenv("COLLATION_GUARD_HOOK_TIMEOUT_SEC", raising=False)

    assert main.main() == 0
    assert captured["hook_timeout_sec"] == 90.0


def test_run_dedupes_databases_repaired_across_glibc_stamp_and_worker_paths(
    c_utf8_pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A C.UTF-8 database can be marked repaired on two DIFFERENT
    RunReport instances in the same run: once on the top-level report
    from _process_glibc_stamp() (which mutates it directly), once on
    its own per-worker report from _process_database() (merged into
    the top-level report only afterward, via plain list concatenation
    in run()). _mark_repaired()'s dedup only sees duplicates within a
    single report instance -- it can't see across that merge boundary.
    The final report.databases_repaired must still have exactly one
    entry for such a database, not two."""
    host, port = _host_port(c_utf8_pg_dsn)
    name = "cg_main_test_glibc_and_partition_dup"
    with psycopg.connect(
        f"host={host} port={port} dbname=postgres", autocommit=True, prepare_threshold=None
    ) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.execute(f'CREATE DATABASE "{name}"')  # inherits the cluster's C.UTF-8 default

    with psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None) as conn:
        conn.execute("CREATE TABLE parent (id serial, k text) PARTITION BY RANGE (k)")
        conn.execute(
            "CREATE TABLE child_a PARTITION OF parent FOR VALUES FROM (MINVALUE) TO ('m')"
        )
        conn.execute("CREATE TABLE child_b PARTITION OF parent FOR VALUES FROM ('m') TO (MAXVALUE)")
        conn.execute("INSERT INTO parent (k) VALUES ('apple')")
        conn.commit()

    # Simulate one misplaced row being found and repaired -- see the
    # same-named test above for why a *genuinely* misplaced row can't
    # be constructed in this single-locale fast tier.
    call_state = {"done": False}
    real_misplaced_rows = partitions.misplaced_rows

    def fake_misplaced_rows(conn: psycopg.Connection, schema: str, child: str) -> list[object]:
        if not call_state["done"] and child == "child_a":
            call_state["done"] = True
            (ctid,) = conn.execute("SELECT ctid FROM child_a WHERE k = 'apple'").fetchone()
            return [ctid]
        return real_misplaced_rows(conn, schema, child)

    monkeypatch.setattr(partitions, "misplaced_rows", fake_misplaced_rows)

    try:
        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-and-partition-dup",
            partition_repair_enabled=True,
            max_repair_attempts=10,
        )

        assert report.success
        assert report.databases_repaired.count(name) == 1
    finally:
        with psycopg.connect(
            f"host={host} port={port} dbname=postgres", autocommit=True, prepare_threshold=None
        ) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_does_not_reindex_twice_for_a_database_both_glibc_and_named_collation_stale(
    c_utf8_pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A C.UTF-8-default database can ALSO have a separately-stale
    named (e.g. ICU) collation object -- a normal, supported Postgres
    configuration. Before this fix, _process_glibc_stamp's
    unconditional reindex (triggered by the C.UTF-8 default) and
    _process_database's own is_database_stale-triggered reindex
    (triggered by the named collation) both fired for the same
    database, reindexing every user table twice."""
    host, port = _host_port(c_utf8_pg_dsn)
    name = "cg_main_test_glibc_and_named_collation_dup"
    with psycopg.connect(
        f"host={host} port={port} dbname=postgres", autocommit=True, prepare_threshold=None
    ) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.execute(f'CREATE DATABASE "{name}"')  # inherits the cluster's C.UTF-8 default

    with psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None) as conn:
        conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, name text)")
        conn.execute("CREATE COLLATION cg_test_collation (locale = 'en_US.UTF-8')")
        conn.commit()
        conn.execute(
            "UPDATE pg_collation SET collversion = 'not-the-real-version' "
            "WHERE collname = 'cg_test_collation'"
        )
        conn.commit()

    call_counts: dict[str, int] = {}
    real_reindex = collation.reindex_all_user_tables

    def counting_reindex(conn: psycopg.Connection) -> collation.DatabaseResult:
        call_counts[conn.info.dbname] = call_counts.get(conn.info.dbname, 0) + 1
        return real_reindex(conn)

    monkeypatch.setattr(collation, "reindex_all_user_tables", counting_reindex)

    try:
        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-and-named-collation-dup",
            partition_repair_enabled=False,
            max_repair_attempts=10,
        )

        assert report.success
        assert call_counts.get(name) == 1
    finally:
        with psycopg.connect(
            f"host={host} port={port} dbname=postgres", autocommit=True, prepare_threshold=None
        ) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_run_glibc_stamp_reindex_failure_does_not_mark_database_already_reindexed(
    c_utf8_pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for the cleanly_reindexed branch (main.py's
    _process_glibc_stamp): a database whose C.UTF-8-triggered reindex
    FAILS must still be retried (not skipped as already_reindexed) by
    the later, named-collation-triggered pass. Round 3's own double-
    reindex test only proved the all-succeed path -- confirmed nothing
    would previously catch that branch's if/else being swapped."""
    host, port = _host_port(c_utf8_pg_dsn)
    name = "cg_main_test_glibc_partial_failure_retry"
    with psycopg.connect(
        f"host={host} port={port} dbname=postgres", autocommit=True, prepare_threshold=None
    ) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.execute(f'CREATE DATABASE "{name}"')

    with psycopg.connect(f"host={host} port={port} dbname={name}", prepare_threshold=None) as conn:
        conn.execute("CREATE TABLE widgets (id serial PRIMARY KEY, name text)")
        conn.execute("CREATE COLLATION cg_test_collation (locale = 'en_US.UTF-8')")
        conn.commit()
        conn.execute(
            "UPDATE pg_collation SET collversion = 'not-the-real-version' "
            "WHERE collname = 'cg_test_collation'"
        )
        conn.commit()

    call_counts: dict[str, int] = {}
    already_failed_once = {name: False}
    real_reindex = collation.reindex_all_user_tables

    def flaky_reindex(conn: psycopg.Connection) -> collation.DatabaseResult:
        dbname = conn.info.dbname
        call_counts[dbname] = call_counts.get(dbname, 0) + 1
        if dbname == name and not already_failed_once[name]:
            already_failed_once[name] = True
            return collation.DatabaseResult(reindexed=[], failed=["widgets"])
        return real_reindex(conn)

    monkeypatch.setattr(collation, "reindex_all_user_tables", flaky_reindex)

    try:
        main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-partial-failure-retry",
            partition_repair_enabled=False,
            max_repair_attempts=10,
        )

        # The glibc-stamp phase's own attempt failed -- a second,
        # genuine attempt via _process_database must have happened
        # (not been skipped as already_reindexed).
        assert call_counts.get(name) == 2
    finally:
        with psycopg.connect(
            f"host={host} port={port} dbname=postgres", autocommit=True, prepare_threshold=None
        ) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')


# -- --upgrade CLI dispatch (docs/decisions/0010, 0011) --


def _set_required_upgrade_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_BINDIR", "/old/bin")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_NEW_BINDIR", "/new/bin")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_DATADIR", "/old/data")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_NEW_DATADIR", "/new/data")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_SCHEMA", "15")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_NEW_SCHEMA", "16")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", "/var/lib/x/completed.json")


def test_main_upgrade_flag_dispatches_with_expected_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run_upgrade(**kwargs: object) -> bool:
        captured.update(kwargs)
        return True

    monkeypatch.setattr(main.upgrade, "run_upgrade", fake_run_upgrade)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)

    assert main.main() == 0
    assert captured["old_bindir"] == "/old/bin"
    assert captured["new_bindir"] == "/new/bin"
    assert captured["old_datadir"] == "/old/data"
    assert captured["new_datadir"] == "/new/data"
    assert captured["old_schema"] == "15"
    assert captured["new_schema"] == "16"
    assert captured["completion_state_file"] == "/var/lib/x/completed.json"
    # Defaults, neither env var set below.
    assert captured["superuser"] == "postgres"
    assert captured["transfer_mode"] == "auto"
    assert captured["jobs"] is None
    assert captured["initdb_args"] is None


def test_main_upgrade_flag_passes_through_optional_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run_upgrade(**kwargs: object) -> bool:
        captured.update(kwargs)
        return False

    monkeypatch.setattr(main.upgrade, "run_upgrade", fake_run_upgrade)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_SUPERUSER", "dbadmin")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_TRANSFER_MODE", "link")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_JOBS", "4")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_INITDB_ARGS", json.dumps(["--data-checksums"]))

    assert main.main() == 0
    assert captured["superuser"] == "dbadmin"
    assert captured["transfer_mode"] == "link"
    assert captured["jobs"] == 4
    assert captured["initdb_args"] == ["--data-checksums"]


def test_main_upgrade_flag_returns_0_even_when_no_upgrade_was_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main.upgrade, "run_upgrade", lambda **k: False)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)

    assert main.main() == 0


def test_main_upgrade_flag_lets_version_mismatch_propagate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A VersionMismatchError here is a real, actionable misconfiguration
    -- this project's usual "crash loud" behavior for a hard failure,
    not a quiet return 1 (see run_upgrade_entrypoint's own docstring)."""

    def fake_run_upgrade(**kwargs: object) -> bool:
        raise upgrade.VersionMismatchError("on-disk PG_VERSION disagrees with oldPackage")

    monkeypatch.setattr(main.upgrade, "run_upgrade", fake_run_upgrade)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)

    with pytest.raises(upgrade.VersionMismatchError):
        main.main()


def test_main_passes_upgrade_completion_state_file_and_retention_env_vars_to_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The NORMAL (non-upgrade-flag) run() dispatch, not --upgrade --
    cleanup_old_datadir_now_if_zero_retention() is called by run() itself,
    after a verified live connection (docs/decisions/0011's fix for the
    "deletes the old cluster before the new one ever starts" gap), not
    by the one-shot --upgrade entry point."""
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> main.RunReport:
        captured.update(kwargs)
        return main.RunReport()

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["collation-guard"])
    monkeypatch.setenv("PGHOST", "x")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("GLIBC_LOCALES_PATH", "/nix/store/x")
    monkeypatch.setenv("COLLATION_GUARD_PARTITION_REPAIR_ENABLE", "true")
    monkeypatch.setenv("COLLATION_GUARD_MAX_REPAIR_ATTEMPTS", "100")
    monkeypatch.setenv(
        "COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", "/var/lib/x/upgrade-attempt.json"
    )
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_DATADIR_RETENTION_DAYS", "0")

    assert main.main() == 0
    assert captured["upgrade_completion_state_file"] == "/var/lib/x/upgrade-attempt.json"
    assert captured["upgrade_old_datadir_retention_days"] == 0


def test_main_defaults_upgrade_completion_state_file_and_retention_to_none_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The common case -- upgrade.enable was never turned on, so the
    NixOS module never sets either env var at all."""
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> main.RunReport:
        captured.update(kwargs)
        return main.RunReport()

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["collation-guard"])
    monkeypatch.setenv("PGHOST", "x")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("GLIBC_LOCALES_PATH", "/nix/store/x")
    monkeypatch.setenv("COLLATION_GUARD_PARTITION_REPAIR_ENABLE", "true")
    monkeypatch.setenv("COLLATION_GUARD_MAX_REPAIR_ATTEMPTS", "100")
    monkeypatch.delenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", raising=False)
    monkeypatch.delenv("COLLATION_GUARD_UPGRADE_OLD_DATADIR_RETENTION_DAYS", raising=False)

    assert main.main() == 0
    assert captured["upgrade_completion_state_file"] is None
    assert captured["upgrade_old_datadir_retention_days"] is None


# -- --upgrade-cleanup CLI dispatch (docs/decisions/0011) --


def test_main_upgrade_cleanup_flag_dispatches_with_expected_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_cleanup(state_file: str, retention_days: int | None) -> bool:
        captured["state_file"] = state_file
        captured["retention_days"] = retention_days
        return True

    monkeypatch.setattr(main.upgrade, "cleanup_old_datadir_if_due", fake_cleanup)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade-cleanup"])
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", "/var/lib/x/completed.json")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_DATADIR_RETENTION_DAYS", "30")

    assert main.main() == 0
    assert captured == {"state_file": "/var/lib/x/completed.json", "retention_days": 30}


def test_main_upgrade_cleanup_flag_returns_0_whether_or_not_anything_was_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main.upgrade, "cleanup_old_datadir_if_due", lambda *a, **k: False)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade-cleanup"])
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", "/var/lib/x/completed.json")
    monkeypatch.delenv("COLLATION_GUARD_UPGRADE_OLD_DATADIR_RETENTION_DAYS", raising=False)

    assert main.main() == 0


# -- Clear error messages for malformed/missing CLI env vars (only
# reachable via a manual/debug invocation with a hand-edited
# environment -- the NixOS module itself always sets every required
# variable correctly; see nixosModule/config.nix) --


def test_main_upgrade_flag_missing_required_env_var_raises_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)
    monkeypatch.delenv("COLLATION_GUARD_UPGRADE_OLD_BINDIR", raising=False)

    with pytest.raises(SystemExit, match="COLLATION_GUARD_UPGRADE_OLD_BINDIR"):
        main.main()


def test_main_upgrade_flag_malformed_jobs_raises_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_JOBS", "not-a-number")

    with pytest.raises(SystemExit, match="COLLATION_GUARD_UPGRADE_JOBS"):
        main.main()


def test_main_upgrade_flag_malformed_initdb_args_json_raises_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])
    _set_required_upgrade_env(monkeypatch)
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_INITDB_ARGS", "{not valid json")

    with pytest.raises(SystemExit, match="COLLATION_GUARD_UPGRADE_INITDB_ARGS"):
        main.main()


def test_main_upgrade_cleanup_flag_missing_required_env_var_raises_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade-cleanup"])
    monkeypatch.delenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", raising=False)

    with pytest.raises(SystemExit, match="COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE"):
        main.main()


def test_main_upgrade_cleanup_flag_malformed_retention_days_raises_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade-cleanup"])
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", "/var/lib/x/completed.json")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_DATADIR_RETENTION_DAYS", "not-a-number")

    with pytest.raises(SystemExit, match="COLLATION_GUARD_UPGRADE_OLD_DATADIR_RETENTION_DAYS"):
        main.main()


# -- --upgrade with oldPackage unset: old cluster resolved from the record
# (docs/decisions/0012) --


def _set_new_side_upgrade_env(monkeypatch: pytest.MonkeyPatch, state_file: str) -> None:
    """Everything _set_required_upgrade_env sets EXCEPT the three OLD_*
    vars, plus the active-postgres state file the module wires in when
    upgrade.oldPackage is null."""
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_NEW_BINDIR", "/new/bin")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_NEW_DATADIR", "/new/data")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_NEW_SCHEMA", "16")
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_COMPLETION_STATE_FILE", "/var/lib/x/completed.json")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_STATE_FILE", state_file)
    for name in (
        "COLLATION_GUARD_UPGRADE_OLD_BINDIR",
        "COLLATION_GUARD_UPGRADE_OLD_DATADIR",
        "COLLATION_GUARD_UPGRADE_OLD_SCHEMA",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", ["collation-guard", "--upgrade"])


def test_main_upgrade_flag_resolves_the_old_cluster_from_the_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    package = tmp_path / "postgresql-15"
    (package / "bin").mkdir(parents=True)
    state = str(tmp_path / "active-postgres.json")
    active_postgres.record_active_postgres(
        state, package=str(package), schema="15", datadir="/var/lib/postgresql/15"
    )
    captured: dict[str, object] = {}

    def fake_run_upgrade(**kwargs: object) -> bool:
        captured.update(kwargs)
        return True

    monkeypatch.setattr(main.upgrade, "run_upgrade", fake_run_upgrade)
    _set_new_side_upgrade_env(monkeypatch, state)

    assert main.main() == 0
    assert captured["old_bindir"] == f"{package}/bin"
    assert captured["old_datadir"] == "/var/lib/postgresql/15"
    assert captured["old_schema"] == "15"


def test_main_upgrade_flag_skips_when_the_record_already_matches_the_new_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state = str(tmp_path / "active-postgres.json")
    active_postgres.record_active_postgres(
        state, package=str(tmp_path), schema="16", datadir="/var/lib/postgresql/16"
    )

    def must_not_run(**kwargs: object) -> bool:
        raise AssertionError("run_upgrade must not be called")

    monkeypatch.setattr(main.upgrade, "run_upgrade", must_not_run)
    _set_new_side_upgrade_env(monkeypatch, state)

    with caplog.at_level(logging.INFO):
        assert main.main() == 0
    assert "nothing to upgrade" in caplog.text


def test_main_upgrade_flag_without_option_or_record_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_new_side_upgrade_env(monkeypatch, str(tmp_path / "active-postgres.json"))

    with pytest.raises(active_postgres.NoOldPackageError, match=r"upgrade\.oldPackage"):
        main.main()


def test_main_upgrade_flag_with_only_some_old_env_vars_names_the_missing_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_new_side_upgrade_env(monkeypatch, str(tmp_path / "active-postgres.json"))
    monkeypatch.setenv("COLLATION_GUARD_UPGRADE_OLD_BINDIR", "/old/bin")

    with pytest.raises(SystemExit, match="COLLATION_GUARD_UPGRADE_OLD_DATADIR"):
        main.main()


# -- recording the active postgres (docs/decisions/0012) --


def _active_target(tmp_path: Path) -> active_postgres.ActiveTarget:
    return active_postgres.ActiveTarget(
        state_file=str(tmp_path / "active-postgres.json"),
        package="/nix/store/test-postgresql-16",
        schema="16",
        datadir="/var/lib/postgresql/16",
    )


def test_run_records_the_active_postgres_after_a_successful_connection(
    pg_dsn: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    host, port = _host_port(pg_dsn)
    target = _active_target(tmp_path)

    with caplog.at_level(logging.INFO):
        report = main.run(
            host,
            port,
            glibc_locales_path="/nix/store/test-glibc-locales",
            partition_repair_enabled=True,
            max_repair_attempts=10,
            active_postgres_target=target,
        )

    assert report.success
    recorded = active_postgres.read_active_postgres(target.state_file)
    assert recorded is not None
    assert (recorded.package, recorded.schema, recorded.datadir) == (
        target.package,
        target.schema,
        target.datadir,
    )
    assert "recorded active postgres 16" in caplog.text


def test_run_records_nothing_when_no_active_postgres_target_is_configured(
    pg_dsn: str, tmp_path: Path
) -> None:
    host, port = _host_port(pg_dsn)

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
    )

    assert list(tmp_path.iterdir()) == []


def _set_run_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> main.RunReport:
        captured.update(kwargs)
        return main.RunReport()

    monkeypatch.setattr(main, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["collation-guard"])
    monkeypatch.setenv("PGHOST", "x")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("GLIBC_LOCALES_PATH", "/nix/store/x")
    monkeypatch.setenv("COLLATION_GUARD_PARTITION_REPAIR_ENABLE", "true")
    monkeypatch.setenv("COLLATION_GUARD_MAX_REPAIR_ATTEMPTS", "100")
    return captured


def test_main_builds_the_active_postgres_target_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _set_run_env(monkeypatch)
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_STATE_FILE", "/var/lib/x/active.json")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_PACKAGE", "/nix/store/p")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_SCHEMA", "16")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_DATADIR", "/var/lib/postgresql/16")

    assert main.main() == 0
    assert captured["active_postgres_target"] == active_postgres.ActiveTarget(
        state_file="/var/lib/x/active.json",
        package="/nix/store/p",
        schema="16",
        datadir="/var/lib/postgresql/16",
    )


def test_main_passes_no_active_postgres_target_when_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _set_run_env(monkeypatch)
    for name in (
        "COLLATION_GUARD_ACTIVE_POSTGRES_STATE_FILE",
        "COLLATION_GUARD_ACTIVE_POSTGRES_PACKAGE",
        "COLLATION_GUARD_ACTIVE_POSTGRES_SCHEMA",
        "COLLATION_GUARD_ACTIVE_POSTGRES_DATADIR",
    ):
        monkeypatch.delenv(name, raising=False)

    assert main.main() == 0
    assert captured["active_postgres_target"] is None


def test_run_protects_the_recorded_package_after_recording_it(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, port = _host_port(pg_dsn)
    target = active_postgres.ActiveTarget(
        state_file=str(tmp_path / "active-postgres.json"),
        package="/nix/store/test-postgresql-16",
        schema="16",
        datadir="/var/lib/postgresql/16",
        gc_root=str(tmp_path / "active-gcroot"),
    )
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        active_postgres, "protect_package", lambda root, package: calls.append((root, package))
    )

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        active_postgres_target=target,
    )

    assert calls == [(target.gc_root, target.package)]
    assert active_postgres.read_active_postgres(target.state_file) is not None


def test_run_does_not_protect_when_no_gc_root_is_configured(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, port = _host_port(pg_dsn)
    calls: list[object] = []
    monkeypatch.setattr(active_postgres, "protect_package", lambda *a: calls.append(a))

    main.run(
        host,
        port,
        glibc_locales_path="/nix/store/test-glibc-locales",
        partition_repair_enabled=True,
        max_repair_attempts=10,
        active_postgres_target=_active_target(tmp_path),
    )

    assert calls == []


def test_main_reads_the_gc_root_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _set_run_env(monkeypatch)
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_STATE_FILE", "/var/lib/x/active.json")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_PACKAGE", "/nix/store/p")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_SCHEMA", "16")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_DATADIR", "/var/lib/postgresql/16")
    monkeypatch.setenv("COLLATION_GUARD_ACTIVE_POSTGRES_GCROOT", "/var/lib/x/active-gcroot")

    assert main.main() == 0
    target = captured["active_postgres_target"]
    assert isinstance(target, active_postgres.ActiveTarget)
    assert target.gc_root == "/var/lib/x/active-gcroot"
