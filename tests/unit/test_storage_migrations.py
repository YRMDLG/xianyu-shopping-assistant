from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from xianyu_shopping_assistant import storage
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.storage import (
    LATEST_SCHEMA_VERSION,
    Migration,
    StorageError,
    apply_migrations,
    get_schema_version,
    initialize_database,
    open_database,
)

EXPECTED_TABLES = {
    "schema_migration",
    "research_job",
    "query_variant",
    "search_page",
    "catalog_item",
    "item_snapshot",
    "query_item",
    "research_item",
    "candidate_enrichment",
    "candidate_scan",
    "candidate_scan_item",
    "seller",
    "seller_attempt",
    "seller_snapshot",
    "detail_attempt",
    "item_detail",
    "item_image",
    "budget_event",
    "risk_state",
    "risk_event",
    "platform_gate",
    "worker_lease",
    "export_record",
}


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    database = initialize_database(config.paths.database_path)
    try:
        yield database
    finally:
        database.close()


@pytest.fixture
def v3_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v3 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v3.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:3])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 3)
            apply_migrations(database)
        assert get_schema_version(database) == 3
        assert [int(row[0]) for row in database.execute("SELECT version FROM schema_migration ORDER BY version")] == [
            1,
            2,
            3,
        ]
        yield database
    finally:
        database.close()


@pytest.fixture
def v4_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v4 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v4.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:4])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 4)
            apply_migrations(database)
        assert get_schema_version(database) == 4
        assert [int(row[0]) for row in database.execute("SELECT version FROM schema_migration ORDER BY version")] == [
            1,
            2,
            3,
            4,
        ]
        yield database
    finally:
        database.close()


@pytest.fixture
def v6_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v6 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v6.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:6])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 6)
            apply_migrations(database)
        assert get_schema_version(database) == 6
        yield database
    finally:
        database.close()


_LEGACY_NOW = "2026-07-11T05:30:00+00:00"


def _insert_v3_job(
    database: sqlite3.Connection,
    *,
    job_id: str,
    state: str,
    coverage_state: str = "collecting",
    blocked_from_state: str | None = None,
    resume_at: str | None = None,
) -> int:
    database.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, coverage_state,
            created_at, updated_at, blocked_from_state, resume_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            job_id * 2,
            f"旧任务-{job_id}",
            state,
            coverage_state,
            _LEGACY_NOW,
            _LEGACY_NOW,
            blocked_from_state,
            resume_at,
        ),
    )
    query_state = "collecting" if state == "collecting_search" else "completed"
    query_coverage = "collecting" if query_state == "collecting" else "complete"
    query_id = database.execute(
        """
        INSERT INTO query_variant(
            job_id, position, keyword, state, coverage_state, started_at, finished_at
        ) VALUES (?, 1, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            f"旧关键词-{job_id}",
            query_state,
            query_coverage,
            _LEGACY_NOW,
            None if query_state == "collecting" else _LEGACY_NOW,
        ),
    ).lastrowid
    assert query_id is not None
    return query_id


def _seed_v3_research_operation(
    database: sqlite3.Connection,
    *,
    kind: str,
    phase: str,
) -> tuple[str, int]:
    state_by_kind = {
        "search": "collecting_search",
        "detail": "collecting_details",
        "seller": "enriching",
    }
    job_id = {"search": "4", "detail": "5", "seller": "6"}[kind] * 32
    query_id = _insert_v3_job(
        database,
        job_id=job_id,
        state=state_by_kind[kind],
    )
    platform_called_at = _LEGACY_NOW if phase == "platform_called" else None
    budget_event_id = database.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, ?, ?, ?, ?, 0)
        """,
        (
            f"legacy-{kind}-{phase}",
            job_id,
            kind,
            _LEGACY_NOW,
            platform_called_at,
            phase,
        ),
    ).lastrowid
    assert budget_event_id is not None

    if kind == "detail":
        database.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            ("legacy-item", _LEGACY_NOW, _LEGACY_NOW),
        )
        database.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
            ) VALUES (?, 'legacy-item', ?, 'relevant', ?, ?)
            """,
            (job_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
        )
        database.execute(
            """
            INSERT INTO detail_attempt(
                job_id, item_id, budget_event_id, attempt_number, status,
                reserved_at, started_at
            ) VALUES (?, 'legacy-item', ?, 1, ?, ?, ?)
            """,
            (
                job_id,
                budget_event_id,
                "started" if phase == "platform_called" else "reserved",
                _LEGACY_NOW,
                platform_called_at,
            ),
        )
    elif kind == "seller":
        database.execute(
            "INSERT INTO seller(seller_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            ("legacy-seller", _LEGACY_NOW, _LEGACY_NOW),
        )
        database.execute(
            """
            INSERT INTO seller_attempt(
                job_id, seller_id, budget_event_id, attempt_number, status,
                reserved_at, started_at
            ) VALUES (?, 'legacy-seller', ?, 1, ?, ?, ?)
            """,
            (
                job_id,
                budget_event_id,
                "started" if phase == "platform_called" else "reserved",
                _LEGACY_NOW,
                platform_called_at,
            ),
        )

    database.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = ?, active_operation_kind = ?,
            active_operation_phase = ?, active_job_id = ?, active_acquired_at = ?,
            active_called_at = ?
        WHERE singleton_id = 1
        """,
        (
            f"legacy-{kind}-{phase}",
            kind,
            phase,
            job_id,
            _LEGACY_NOW,
            platform_called_at,
        ),
    )
    return job_id, budget_event_id


def test_initial_migration_enables_wal_foreign_keys_and_strict_tables(connection: sqlite3.Connection) -> None:
    tables = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    table_list = {
        str(row[1]): int(row[5]) for row in connection.execute("PRAGMA table_list") if str(row[1]) in EXPECTED_TABLES
    }

    assert tables == EXPECTED_TABLES
    assert table_list == dict.fromkeys(EXPECTED_TABLES, 1)
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert tuple(connection.execute("PRAGMA foreign_key_check")) == ()
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 7
    migration_rows = [
        (int(row["version"]), str(row["name"]), int(row["checksum_length"]))
        for row in connection.execute("SELECT version, name, length(checksum) AS checksum_length FROM schema_migration")
    ]
    assert migration_rows == [
        (1, "initial_research_schema", 64),
        (2, "add_job_revision", 64),
        (3, "add_persistent_safety_gates", 64),
        (4, "add_worker_fencing_and_recovery_quarantine", 64),
        (5, "add_analysis_revision_marker", 64),
        (6, "add_retention_cleanup_indexes", 64),
        (7, "add_candidate_scan_proof", 64),
    ]
    job_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(research_job)")}
    query_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(query_variant)")}
    assert "revision" in job_columns
    assert "blocked_from_state" in job_columns
    assert {"analysis_version", "analysis_revision"} <= job_columns
    assert "revision" in query_columns
    risk_row = connection.execute("SELECT singleton_id, paused FROM risk_state").fetchone()
    assert risk_row is not None
    assert (int(risk_row["singleton_id"]), int(risk_row["paused"])) == (1, 0)
    login_row = connection.execute(
        """
        SELECT singleton_id, login_paused, active_operation_id, active_operation_kind,
               active_operation_phase, active_job_id, active_acquired_at, active_called_at,
               active_worker_owner_id, active_fencing_token,
               quarantine_until, quarantine_reason
        FROM platform_gate
        """
    ).fetchone()
    assert login_row is not None
    assert (int(login_row["singleton_id"]), int(login_row["login_paused"])) == (1, 0)
    assert all(
        login_row[column] is None
        for column in (
            "active_operation_id",
            "active_operation_kind",
            "active_operation_phase",
            "active_job_id",
            "active_acquired_at",
            "active_called_at",
            "active_worker_owner_id",
            "active_fencing_token",
            "quarantine_until",
            "quarantine_reason",
        )
    )
    indexes = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'index' AND sql IS NOT NULL")
    }
    assert {
        "research_job_cache_lookup",
        "research_job_stable_page",
        "query_variant_job_state",
        "search_page_fingerprint",
        "item_snapshot_page_position",
        "research_item_review_queue",
        "research_item_stable_score",
        "candidate_enrichment_pending",
        "detail_attempt_resume",
        "seller_attempt_resume",
        "budget_event_window",
        "budget_event_called_window",
        "budget_event_single_inflight",
        "risk_event_time",
        "worker_lease_expiry",
        "research_job_retention",
        "catalog_item_retention",
        "seller_retention",
        "export_record_relative_name",
        "item_image_cached_name",
        "query_item_item_lookup",
        "research_item_item_lookup",
        "item_detail_seller_lookup",
        "seller_attempt_seller_lookup",
        "candidate_scan_completion",
        "candidate_scan_item_order",
    } <= indexes


def test_migration_is_idempotent(connection: sqlite3.Connection) -> None:
    before_schema = tuple(
        connection.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    )

    apply_migrations(connection)
    apply_migrations(connection)

    after_schema = tuple(
        connection.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    )
    assert after_schema == before_schema
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 7
    assert connection.execute("SELECT count(*) FROM risk_state").fetchone()[0] == 1


def test_v4_analysis_marker_upgrade_preserves_data_constraints_and_is_idempotent(
    v4_connection: sqlite3.Connection,
) -> None:
    job_id = "a" * 32
    v4_connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, coverage_state,
            created_at, updated_at, started_at, finished_at, coverage_conclusion, revision
        ) VALUES (?, ?, ?, 'completed', 'complete', ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            "b" * 64,
            "小米7sPRO12+256",
            _LEGACY_NOW,
            _LEGACY_NOW,
            _LEGACY_NOW,
            _LEGACY_NOW,
            "旧任务已完整结束。",
            7,
        ),
    )
    columns_before = {str(row["name"]) for row in v4_connection.execute("PRAGMA table_info(research_job)")}
    assert {"analysis_version", "analysis_revision"}.isdisjoint(columns_before)

    apply_migrations(v4_connection)

    columns_after = {str(row["name"]): row for row in v4_connection.execute("PRAGMA table_info(research_job)")}
    for column_name in ("analysis_version", "analysis_revision"):
        column = columns_after[column_name]
        assert str(column["type"]) == "INTEGER"
        assert int(column["notnull"]) == 1
        assert str(column["dflt_value"]) == "0"
    job = v4_connection.execute(
        """
        SELECT state, coverage_state, created_at, updated_at, started_at, finished_at,
               coverage_conclusion, revision, analysis_version, analysis_revision
        FROM research_job WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    assert job is not None
    assert tuple(job) == (
        "completed",
        "complete",
        _LEGACY_NOW,
        _LEGACY_NOW,
        _LEGACY_NOW,
        _LEGACY_NOW,
        "旧任务已完整结束。",
        7,
        0,
        0,
    )
    assert get_schema_version(v4_connection) == LATEST_SCHEMA_VERSION == 7
    assert [
        (int(row["version"]), str(row["name"]))
        for row in v4_connection.execute("SELECT version, name FROM schema_migration ORDER BY version")
    ][-1] == (7, "add_candidate_scan_proof")
    assert tuple(v4_connection.execute("PRAGMA foreign_key_check")) == ()
    assert v4_connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    for column_name in ("analysis_version", "analysis_revision"):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            v4_connection.execute(
                f"UPDATE research_job SET {column_name} = -1 WHERE job_id = ?",
                (job_id,),
            )

    schema_before_repeat = tuple(
        v4_connection.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    )
    job_before_repeat = tuple(
        v4_connection.execute(
            "SELECT * FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    )
    apply_migrations(v4_connection)
    assert (
        tuple(
            v4_connection.execute(
                "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            )
        )
        == schema_before_repeat
    )
    assert (
        tuple(
            v4_connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        )
        == job_before_repeat
    )
    assert v4_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 7


def test_v6_upgrade_adds_empty_strict_candidate_scan_tables_without_changing_jobs(
    v6_connection: sqlite3.Connection,
) -> None:
    job_id = "7" * 32
    query_id = _insert_v3_job(
        v6_connection,
        job_id=job_id,
        state="awaiting_shortlist",
        coverage_state="complete",
    )
    v6_connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('legacy-scan-item', ?, ?)",
        (_LEGACY_NOW, _LEGACY_NOW),
    )
    v6_connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, 'legacy-scan-item', ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v6_connection.commit()
    assert {
        str(row[0])
        for row in v6_connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name LIKE 'candidate_scan%'"
        )
    } == set()

    apply_migrations(v6_connection)

    assert get_schema_version(v6_connection) == LATEST_SCHEMA_VERSION == 7
    table_list = {
        str(row[1]): int(row[5])
        for row in v6_connection.execute("PRAGMA table_list")
        if str(row[1]) in {"candidate_scan", "candidate_scan_item"}
    }
    assert table_list == {"candidate_scan": 1, "candidate_scan_item": 1}
    assert v6_connection.execute("SELECT count(*) FROM research_job WHERE job_id = ?", (job_id,)).fetchone()[0] == 1
    assert v6_connection.execute("SELECT count(*) FROM research_item WHERE job_id = ?", (job_id,)).fetchone()[0] == 1
    assert v6_connection.execute("SELECT count(*) FROM candidate_scan").fetchone()[0] == 0
    assert v6_connection.execute("SELECT count(*) FROM candidate_scan_item").fetchone()[0] == 0
    assert tuple(v6_connection.execute("PRAGMA foreign_key_check")) == ()
    apply_migrations(v6_connection)
    assert v6_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 7


def test_v2_safety_states_upgrade_fail_closed_without_orphaned_jobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = tmp_path / "legacy-v2.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:2])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 2)
            apply_migrations(database)

        now = "2026-07-11T05:30:00+00:00"
        legacy_states = (
            ("waiting_budget", "collecting"),
            ("paused_login", "collecting"),
            ("paused_risk", "not_started"),
        )
        for index, (state, coverage_state) in enumerate(legacy_states, start=1):
            database.execute(
                """
                INSERT INTO research_job(
                    job_id, normalized_request_hash, original_keyword, state,
                    coverage_state, created_at, updated_at, resume_at, pause_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '旧版安全暂停')
                """,
                (
                    f"{index:032d}",
                    f"{index:064d}",
                    f"旧任务-{state}",
                    state,
                    coverage_state,
                    now,
                    now,
                    now if state == "waiting_budget" else None,
                ),
            )
        database.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, reserved_at, outcome
            ) VALUES ('legacy-reserved', ?, 'search', ?, 'reserved')
            """,
            (f"{1:032d}", now),
        )
        database.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, reserved_at,
                platform_called_at, outcome
            ) VALUES ('legacy-called', ?, 'detail', ?, ?, 'platform_called')
            """,
            (f"{2:032d}", now, now),
        )

        apply_migrations(database)

        jobs = list(
            database.execute(
                """
                SELECT state, coverage_state, blocked_from_state, resume_at,
                       pause_reason, coverage_conclusion, finished_at
                FROM research_job ORDER BY job_id
                """
            )
        )
        assert len(jobs) == 3
        assert [str(row["state"]) for row in jobs] == ["partial", "partial", "failed"]
        assert [str(row["coverage_state"]) for row in jobs] == [
            "partial",
            "partial",
            "not_started",
        ]
        assert all(row["blocked_from_state"] is None and row["resume_at"] is None for row in jobs)
        assert all(row["pause_reason"] is None and row["finished_at"] is not None for row in jobs)
        assert all("缺少可验证恢复检查点" in str(row["coverage_conclusion"]) for row in jobs)

        login_gate = database.execute(
            "SELECT login_paused, reason_code FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        risk_gate = database.execute("SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1").fetchone()
        assert login_gate is not None
        assert (int(login_gate["login_paused"]), str(login_gate["reason_code"])) == (
            1,
            "legacy_paused_login",
        )
        assert risk_gate is not None
        assert (int(risk_gate["paused"]), str(risk_gate["reason_code"])) == (
            1,
            "legacy_paused_risk",
        )
        outcomes = {
            str(row["reservation_id"]): str(row["outcome"])
            for row in database.execute("SELECT reservation_id, outcome FROM budget_event")
        }
        assert outcomes == {
            "legacy-reserved": "cancelled_without_call",
            "legacy-called": "failed",
        }
        assert get_schema_version(database) == LATEST_SCHEMA_VERSION == 7
        assert tuple(database.execute("PRAGMA foreign_key_check")) == ()
    finally:
        database.close()


def test_v3_fixture_upgrades_once_and_adds_worker_recovery_and_analysis_columns(
    v3_connection: sqlite3.Connection,
) -> None:
    budget_columns_before = {str(row[1]) for row in v3_connection.execute("PRAGMA table_info(budget_event)")}
    gate_columns_before = {str(row[1]) for row in v3_connection.execute("PRAGMA table_info(platform_gate)")}
    job_columns_before = {str(row[1]) for row in v3_connection.execute("PRAGMA table_info(research_job)")}
    assert {"worker_owner_id", "worker_fencing_token"}.isdisjoint(budget_columns_before)
    assert {
        "active_worker_owner_id",
        "active_fencing_token",
        "quarantine_until",
        "quarantine_reason",
    }.isdisjoint(gate_columns_before)
    assert {"analysis_version", "analysis_revision"}.isdisjoint(job_columns_before)

    apply_migrations(v3_connection)

    budget_columns_after = {str(row[1]) for row in v3_connection.execute("PRAGMA table_info(budget_event)")}
    gate_columns_after = {str(row[1]) for row in v3_connection.execute("PRAGMA table_info(platform_gate)")}
    job_columns_after = {str(row[1]) for row in v3_connection.execute("PRAGMA table_info(research_job)")}
    assert {"worker_owner_id", "worker_fencing_token"} <= budget_columns_after
    assert {
        "active_worker_owner_id",
        "active_fencing_token",
        "quarantine_until",
        "quarantine_reason",
    } <= gate_columns_after
    assert {"analysis_version", "analysis_revision"} <= job_columns_after
    assert get_schema_version(v3_connection) == 7
    assert [
        (int(row["version"]), str(row["name"]))
        for row in v3_connection.execute("SELECT version, name FROM schema_migration ORDER BY version")
    ] == [
        (1, "initial_research_schema"),
        (2, "add_job_revision"),
        (3, "add_persistent_safety_gates"),
        (4, "add_worker_fencing_and_recovery_quarantine"),
        (5, "add_analysis_revision_marker"),
        (6, "add_retention_cleanup_indexes"),
        (7, "add_candidate_scan_proof"),
    ]
    apply_migrations(v3_connection)
    assert v3_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 7


@pytest.mark.parametrize("kind", ["search", "detail", "seller"])
@pytest.mark.parametrize("phase", ["reserved", "platform_called"])
def test_v3_research_inflight_is_conservatively_settled(
    v3_connection: sqlite3.Connection,
    kind: str,
    phase: str,
) -> None:
    job_id, budget_event_id = _seed_v3_research_operation(
        v3_connection,
        kind=kind,
        phase=phase,
    )

    apply_migrations(v3_connection)

    budget_row = v3_connection.execute(
        """
        SELECT outcome, worker_owner_id, worker_fencing_token
        FROM budget_event WHERE budget_event_id = ?
        """,
        (budget_event_id,),
    ).fetchone()
    gate_row = v3_connection.execute(
        """
        SELECT active_operation_id, active_operation_kind, active_operation_phase,
               active_job_id, active_acquired_at, active_called_at,
               active_worker_owner_id, active_fencing_token,
               quarantine_until, quarantine_reason
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    job_row = v3_connection.execute(
        """
        SELECT state, coverage_state, coverage_conclusion, finished_at
        FROM research_job WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    assert budget_row is not None
    assert gate_row is not None
    assert job_row is not None
    expected_outcome = "failed" if phase == "platform_called" else "cancelled_without_call"
    assert str(budget_row["outcome"]) == expected_outcome
    assert budget_row["worker_owner_id"] is None
    assert budget_row["worker_fencing_token"] is None
    assert all(
        gate_row[column] is None
        for column in (
            "active_operation_id",
            "active_operation_kind",
            "active_operation_phase",
            "active_job_id",
            "active_acquired_at",
            "active_called_at",
            "active_worker_owner_id",
            "active_fencing_token",
        )
    )

    if phase == "platform_called":
        assert (str(job_row["state"]), str(job_row["coverage_state"])) == (
            "partial",
            "partial",
        )
        assert "结果未知且禁止自动重放" in str(job_row["coverage_conclusion"])
        assert job_row["finished_at"] is not None
        assert gate_row["quarantine_until"] is not None
        assert str(gate_row["quarantine_reason"]) == "legacy_inflight_recovery"
        quarantine_seconds = float(
            v3_connection.execute(
                """
                SELECT (julianday(quarantine_until) - julianday(updated_at)) * 86400
                FROM platform_gate WHERE singleton_id = 1
                """
            ).fetchone()[0]
        )
        assert 239 <= quarantine_seconds <= 241
    else:
        expected_state = {
            "search": "collecting_search",
            "detail": "collecting_details",
            "seller": "enriching",
        }[kind]
        assert str(job_row["state"]) == expected_state
        assert job_row["finished_at"] is None
        assert gate_row["quarantine_until"] is None
        assert gate_row["quarantine_reason"] is None

    if kind == "search":
        query_row = v3_connection.execute(
            "SELECT state, coverage_state, stop_reason FROM query_variant WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        assert query_row is not None
        if phase == "platform_called":
            assert (
                str(query_row["state"]),
                str(query_row["coverage_state"]),
                str(query_row["stop_reason"]),
            ) == ("partial", "partial", "fetch_error")
        else:
            assert (str(query_row["state"]), str(query_row["coverage_state"])) == (
                "collecting",
                "collecting",
            )
            assert query_row["stop_reason"] is None
    elif kind == "detail":
        attempt_row = v3_connection.execute(
            """
            SELECT status, started_at, finished_at, error_code
            FROM detail_attempt WHERE budget_event_id = ?
            """,
            (budget_event_id,),
        ).fetchone()
        assert attempt_row is not None
        assert str(attempt_row["status"]) == ("permanent_failure" if phase == "platform_called" else "cancelled")
        assert attempt_row["started_at"] is not None
        assert attempt_row["finished_at"] is not None
        assert str(attempt_row["error_code"]) == (
            "worker_crash_after_platform_call" if phase == "platform_called" else "worker_crash_before_platform_call"
        )
    else:
        attempt_row = v3_connection.execute(
            """
            SELECT status, started_at, finished_at, error_code
            FROM seller_attempt WHERE budget_event_id = ?
            """,
            (budget_event_id,),
        ).fetchone()
        assert attempt_row is not None
        assert str(attempt_row["status"]) == ("permanent_failure" if phase == "platform_called" else "cancelled")
        assert attempt_row["started_at"] is not None
        assert attempt_row["finished_at"] is not None
        assert str(attempt_row["error_code"]) == (
            "worker_crash_after_platform_call" if phase == "platform_called" else "worker_crash_before_platform_call"
        )
    assert tuple(v3_connection.execute("PRAGMA foreign_key_check")) == ()


@pytest.mark.parametrize("phase", ["reserved", "platform_called"])
def test_v3_orphan_inflight_is_settled_without_replay(
    v3_connection: sqlite3.Connection,
    phase: str,
) -> None:
    job_id = "a" * 32
    _insert_v3_job(
        v3_connection,
        job_id=job_id,
        state="collecting_details",
    )
    v3_connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES ('orphan-inflight', ?, 'detail', ?, ?, ?, 0)
        """,
        (
            job_id,
            _LEGACY_NOW,
            _LEGACY_NOW if phase == "platform_called" else None,
            phase,
        ),
    )

    apply_migrations(v3_connection)

    budget_row = v3_connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = 'orphan-inflight'"
    ).fetchone()
    job_row = v3_connection.execute(
        "SELECT state, coverage_state, coverage_conclusion FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    gate_row = v3_connection.execute(
        "SELECT quarantine_until, quarantine_reason FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    assert budget_row is not None
    assert job_row is not None
    assert gate_row is not None
    if phase == "platform_called":
        assert str(budget_row["outcome"]) == "failed"
        assert (str(job_row["state"]), str(job_row["coverage_state"])) == (
            "partial",
            "partial",
        )
        assert "无法归属的已调用账本" in str(job_row["coverage_conclusion"])
        assert gate_row["quarantine_until"] is not None
        assert str(gate_row["quarantine_reason"]) == "legacy_inflight_recovery"
    else:
        assert str(budget_row["outcome"]) == "cancelled_without_call"
        assert str(job_row["state"]) == "collecting_details"
        assert job_row["coverage_conclusion"] is None
        assert gate_row["quarantine_until"] is None
        assert gate_row["quarantine_reason"] is None


@pytest.mark.parametrize("kind", ["detail", "seller"])
def test_v3_committed_success_checkpoint_wins_over_stale_platform_called_ledger(
    v3_connection: sqlite3.Connection,
    kind: str,
) -> None:
    job_id = ("1" if kind == "detail" else "2") * 32
    query_id = _insert_v3_job(
        v3_connection,
        job_id=job_id,
        state="collecting_details" if kind == "detail" else "enriching",
    )
    item_id = f"successful-{kind}-item"
    v3_connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v3_connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job_id, item_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
    )

    seller_id: str | None = None
    if kind == "seller":
        seller_id = "successful-seller"
        v3_connection.execute(
            "INSERT INTO seller(seller_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (seller_id, _LEGACY_NOW, _LEGACY_NOW),
        )
        detail_budget_id = v3_connection.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, reserved_at,
                platform_called_at, outcome, job_revision
            ) VALUES ('completed-detail-before-seller', ?, 'detail', ?, ?, 'completed', 0)
            """,
            (job_id, _LEGACY_NOW, _LEGACY_NOW),
        ).lastrowid
        assert detail_budget_id is not None
        detail_attempt_id = v3_connection.execute(
            """
            INSERT INTO detail_attempt(
                job_id, item_id, budget_event_id, attempt_number, status,
                reserved_at, started_at, finished_at
            ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
            """,
            (
                job_id,
                item_id,
                detail_budget_id,
                _LEGACY_NOW,
                _LEGACY_NOW,
                _LEGACY_NOW,
            ),
        ).lastrowid
        assert detail_attempt_id is not None
        v3_connection.execute(
            """
            INSERT INTO item_detail(
                job_id, item_id, attempt_id, seller_id, collected_at,
                title, price_cents, description, detail_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, '已提交详情', 10000, '已提交描述', '{}')
            """,
            (job_id, item_id, detail_attempt_id, seller_id, _LEGACY_NOW),
        )
        v3_connection.execute(
            """
            INSERT INTO candidate_enrichment(
                job_id, item_id, shortlist_rank, seller_requested, seller_status,
                requested_at, updated_at
            ) VALUES (?, ?, 1, 1, 'succeeded', ?, ?)
            """,
            (job_id, item_id, _LEGACY_NOW, _LEGACY_NOW),
        )

    active_budget_id = v3_connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, ?, ?, ?, 'platform_called', 0)
        """,
        (
            f"successful-{kind}-operation",
            job_id,
            kind,
            _LEGACY_NOW,
            _LEGACY_NOW,
        ),
    ).lastrowid
    assert active_budget_id is not None

    if kind == "detail":
        active_attempt_id = v3_connection.execute(
            """
            INSERT INTO detail_attempt(
                job_id, item_id, budget_event_id, attempt_number, status,
                reserved_at, started_at, finished_at
            ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
            """,
            (
                job_id,
                item_id,
                active_budget_id,
                _LEGACY_NOW,
                _LEGACY_NOW,
                _LEGACY_NOW,
            ),
        ).lastrowid
        assert active_attempt_id is not None
        v3_connection.execute(
            """
            INSERT INTO item_detail(
                job_id, item_id, attempt_id, collected_at, title,
                price_cents, description, detail_snapshot_json
            ) VALUES (?, ?, ?, ?, '已提交详情', 10000, '已提交描述', '{}')
            """,
            (job_id, item_id, active_attempt_id, _LEGACY_NOW),
        )
    else:
        assert seller_id is not None
        active_attempt_id = v3_connection.execute(
            """
            INSERT INTO seller_attempt(
                job_id, seller_id, budget_event_id, attempt_number, status,
                reserved_at, started_at, finished_at
            ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
            """,
            (
                job_id,
                seller_id,
                active_budget_id,
                _LEGACY_NOW,
                _LEGACY_NOW,
                _LEGACY_NOW,
            ),
        ).lastrowid
        assert active_attempt_id is not None
        v3_connection.execute(
            """
            INSERT INTO seller_snapshot(
                seller_attempt_id, job_id, seller_id, display_name,
                public_metrics_json, collected_at
            ) VALUES (?, ?, ?, '已提交卖家', '{}', ?)
            """,
            (active_attempt_id, job_id, seller_id, _LEGACY_NOW),
        )

    v3_connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = ?, active_operation_kind = ?,
            active_operation_phase = 'platform_called', active_job_id = ?,
            active_acquired_at = ?, active_called_at = ?
        WHERE singleton_id = 1
        """,
        (
            f"successful-{kind}-operation",
            kind,
            job_id,
            _LEGACY_NOW,
            _LEGACY_NOW,
        ),
    )

    apply_migrations(v3_connection)

    budget_row = v3_connection.execute(
        "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
        (active_budget_id,),
    ).fetchone()
    job_row = v3_connection.execute(
        "SELECT state, coverage_state, coverage_conclusion FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    assert budget_row is not None
    assert job_row is not None
    assert str(budget_row["outcome"]) == "completed"
    assert (str(job_row["state"]), str(job_row["coverage_state"])) == (
        "collecting_details" if kind == "detail" else "enriching",
        "collecting",
    )
    assert job_row["coverage_conclusion"] is None

    if kind == "detail":
        attempt_row = v3_connection.execute(
            """
            SELECT status, error_code FROM detail_attempt WHERE attempt_id = ?
            """,
            (active_attempt_id,),
        ).fetchone()
        parent_row = v3_connection.execute(
            "SELECT detail_status FROM research_item WHERE job_id = ? AND item_id = ?",
            (job_id, item_id),
        ).fetchone()
        assert attempt_row is not None
        assert parent_row is not None
        assert (str(attempt_row["status"]), attempt_row["error_code"]) == (
            "succeeded",
            None,
        )
        assert str(parent_row["detail_status"]) == "succeeded"
        assert (
            v3_connection.execute(
                "SELECT count(*) FROM item_detail WHERE attempt_id = ?",
                (active_attempt_id,),
            ).fetchone()[0]
            == 1
        )
    else:
        attempt_row = v3_connection.execute(
            "SELECT status, error_code FROM seller_attempt WHERE seller_attempt_id = ?",
            (active_attempt_id,),
        ).fetchone()
        parent_row = v3_connection.execute(
            "SELECT seller_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
            (job_id, item_id),
        ).fetchone()
        assert attempt_row is not None
        assert parent_row is not None
        assert (str(attempt_row["status"]), attempt_row["error_code"]) == (
            "succeeded",
            None,
        )
        assert str(parent_row["seller_status"]) == "succeeded"
        assert (
            v3_connection.execute(
                "SELECT count(*) FROM seller_snapshot WHERE seller_attempt_id = ?",
                (active_attempt_id,),
            ).fetchone()[0]
            == 1
        )


def test_v3_search_page_is_preserved_but_unknown_platform_call_stays_partial(
    v3_connection: sqlite3.Connection,
) -> None:
    job_id = "3" * 32
    query_id = _insert_v3_job(
        v3_connection,
        job_id=job_id,
        state="collecting_search",
    )
    v3_connection.execute(
        """
        UPDATE query_variant
        SET page_count = 1, raw_item_count = 2, unique_item_count = 2,
            relevant_item_count = 1
        WHERE query_id = ?
        """,
        (query_id,),
    )
    v3_connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, platform_item_count, source,
            parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 2, 2, 100, 'network_response',
                  '{"items":["已提交页面"]}', ?)
        """,
        (query_id, "9" * 64, _LEGACY_NOW),
    )
    v3_connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES ('search-after-page-checkpoint', ?, 'search', ?, ?, 'platform_called', 0)
        """,
        (job_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v3_connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = 'search-after-page-checkpoint',
            active_operation_kind = 'search',
            active_operation_phase = 'platform_called', active_job_id = ?,
            active_acquired_at = ?, active_called_at = ?
        WHERE singleton_id = 1
        """,
        (job_id, _LEGACY_NOW, _LEGACY_NOW),
    )

    apply_migrations(v3_connection)

    page_row = v3_connection.execute(
        """
        SELECT page_number, raw_item_count, new_item_count,
               platform_item_count, parsed_snapshot_json
        FROM search_page WHERE query_id = ?
        """,
        (query_id,),
    ).fetchone()
    query_row = v3_connection.execute(
        """
        SELECT state, coverage_state, page_count, raw_item_count,
               unique_item_count, relevant_item_count, stop_reason
        FROM query_variant WHERE query_id = ?
        """,
        (query_id,),
    ).fetchone()
    job_row = v3_connection.execute(
        "SELECT state, coverage_state, coverage_conclusion FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    budget_row = v3_connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = 'search-after-page-checkpoint'"
    ).fetchone()
    assert page_row is not None
    assert query_row is not None
    assert job_row is not None
    assert budget_row is not None
    assert (
        int(page_row["page_number"]),
        int(page_row["raw_item_count"]),
        int(page_row["new_item_count"]),
        int(page_row["platform_item_count"]),
        str(page_row["parsed_snapshot_json"]),
    ) == (1, 2, 2, 100, '{"items":["已提交页面"]}')
    assert (
        str(query_row["state"]),
        str(query_row["coverage_state"]),
        int(query_row["page_count"]),
        int(query_row["raw_item_count"]),
        int(query_row["unique_item_count"]),
        int(query_row["relevant_item_count"]),
        str(query_row["stop_reason"]),
    ) == ("partial", "partial", 1, 2, 2, 1, "fetch_error")
    assert (str(job_row["state"]), str(job_row["coverage_state"])) == (
        "partial",
        "partial",
    )
    assert "结果未知且禁止自动重放" in str(job_row["coverage_conclusion"])
    assert str(budget_row["outcome"]) == "failed"


def test_v3_interrupted_login_pauses_only_active_jobs_and_preserves_nested_wait(
    v3_connection: sqlite3.Connection,
) -> None:
    queued_job_id = "b" * 32
    waiting_job_id = "c" * 32
    completed_job_id = "d" * 32
    _insert_v3_job(
        v3_connection,
        job_id=queued_job_id,
        state="queued",
        coverage_state="not_started",
    )
    _insert_v3_job(
        v3_connection,
        job_id=waiting_job_id,
        state="waiting_budget",
        blocked_from_state="collecting_details",
        resume_at="2026-07-12T05:30:00+00:00",
    )
    _insert_v3_job(
        v3_connection,
        job_id=completed_job_id,
        state="completed",
        coverage_state="complete",
    )
    v3_connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = 'legacy-login', active_operation_kind = 'login',
            active_operation_phase = 'platform_called', active_job_id = NULL,
            active_acquired_at = ?, active_called_at = ?
        WHERE singleton_id = 1
        """,
        (_LEGACY_NOW, _LEGACY_NOW),
    )

    apply_migrations(v3_connection)

    gate_row = v3_connection.execute(
        """
        SELECT login_paused, reason_code, detected_at, cleared_at, clear_confirmation,
               active_operation_id, active_operation_kind, active_operation_phase,
               active_worker_owner_id, active_fencing_token,
               quarantine_until, quarantine_reason
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert gate_row is not None
    assert (int(gate_row["login_paused"]), str(gate_row["reason_code"])) == (
        1,
        "login_operation_interrupted",
    )
    assert gate_row["detected_at"] is not None
    assert gate_row["cleared_at"] is None
    assert gate_row["clear_confirmation"] is None
    assert all(
        gate_row[column] is None
        for column in (
            "active_operation_id",
            "active_operation_kind",
            "active_operation_phase",
            "active_worker_owner_id",
            "active_fencing_token",
        )
    )
    assert gate_row["quarantine_until"] is not None
    assert str(gate_row["quarantine_reason"]) == "legacy_inflight_recovery"

    queued_row = v3_connection.execute(
        """
        SELECT state, coverage_state, blocked_from_state, resume_at, coverage_conclusion
        FROM research_job WHERE job_id = ?
        """,
        (queued_job_id,),
    ).fetchone()
    waiting_row = v3_connection.execute(
        """
        SELECT state, coverage_state, blocked_from_state, resume_at, coverage_conclusion
        FROM research_job WHERE job_id = ?
        """,
        (waiting_job_id,),
    ).fetchone()
    completed_row = v3_connection.execute(
        "SELECT state, coverage_state FROM research_job WHERE job_id = ?",
        (completed_job_id,),
    ).fetchone()
    assert queued_row is not None
    assert waiting_row is not None
    assert completed_row is not None
    assert (
        str(queued_row["state"]),
        str(queued_row["coverage_state"]),
        str(queued_row["blocked_from_state"]),
        queued_row["resume_at"],
    ) == ("paused_login", "not_started", "queued", None)
    assert "登录流程中断" in str(queued_row["coverage_conclusion"])
    assert (
        str(waiting_row["state"]),
        str(waiting_row["coverage_state"]),
        str(waiting_row["blocked_from_state"]),
        str(waiting_row["resume_at"]),
    ) == (
        "paused_login",
        "partial",
        "collecting_details",
        "2026-07-12T05:30:00+00:00",
    )
    assert "登录流程中断" in str(waiting_row["coverage_conclusion"])
    assert (str(completed_row["state"]), str(completed_row["coverage_state"])) == (
        "completed",
        "complete",
    )
    assert v3_connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 0


def test_worker_owner_and_fencing_token_are_coupled(connection: sqlite3.Connection) -> None:
    job_id = "e" * 32
    connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
        ) VALUES (?, ?, 'worker 归属约束', 'collecting_search', ?, ?)
        """,
        (job_id, "f" * 64, _LEGACY_NOW, _LEGACY_NOW),
    )

    invalid_budget_pairs = (
        ("owner-only", "worker-a", None),
        ("token-only", None, 1),
        ("zero-token", "worker-a", 0),
        ("long-owner", "w" * 129, 1),
    )
    for reservation_id, owner_id, fencing_token in invalid_budget_pairs:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """
                INSERT INTO budget_event(
                    reservation_id, job_id, navigation_kind, reserved_at, outcome,
                    worker_owner_id, worker_fencing_token
                ) VALUES (?, ?, 'search', ?, 'completed', ?, ?)
                """,
                (
                    reservation_id,
                    job_id,
                    _LEGACY_NOW,
                    owner_id,
                    fencing_token,
                ),
            )
    connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, outcome,
            worker_owner_id, worker_fencing_token
        ) VALUES ('valid-worker-pair', ?, 'search', ?, 'completed', 'worker-a', 7)
        """,
        (job_id, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, outcome,
            worker_owner_id, worker_fencing_token
        ) VALUES ('owned-operation', ?, 'search', ?, 'reserved', 'worker-a', 7)
        """,
        (job_id, _LEGACY_NOW),
    )

    active_fields = """
        active_operation_id = 'owned-operation', active_operation_kind = 'search',
        active_operation_phase = 'reserved', active_job_id = ?,
        active_acquired_at = ?, active_called_at = NULL
    """
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            f"""
            UPDATE platform_gate SET {active_fields},
                active_worker_owner_id = 'worker-a', active_fencing_token = NULL
            WHERE singleton_id = 1
            """,
            (job_id, _LEGACY_NOW),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            f"""
            UPDATE platform_gate SET {active_fields},
                active_worker_owner_id = NULL, active_fencing_token = 7
            WHERE singleton_id = 1
            """,
            (job_id, _LEGACY_NOW),
        )
    connection.execute(
        f"""
        UPDATE platform_gate SET {active_fields},
            active_worker_owner_id = 'worker-a', active_fencing_token = 7
        WHERE singleton_id = 1
        """,
        (job_id, _LEGACY_NOW),
    )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE platform_gate SET active_worker_owner_id = NULL WHERE singleton_id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE platform_gate SET active_fencing_token = NULL WHERE singleton_id = 1")
    row = connection.execute(
        """
        SELECT active_worker_owner_id, active_fencing_token
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert row is not None
    assert (str(row["active_worker_owner_id"]), int(row["active_fencing_token"])) == (
        "worker-a",
        7,
    )


def test_quarantine_time_and_reason_are_coupled(connection: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "UPDATE platform_gate SET quarantine_until = ? WHERE singleton_id = 1",
            (_LEGACY_NOW,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            UPDATE platform_gate SET quarantine_reason = 'worker_crash_after_platform_call'
            WHERE singleton_id = 1
            """
        )

    connection.execute(
        """
        UPDATE platform_gate
        SET quarantine_until = ?, quarantine_reason = 'worker_crash_after_platform_call'
        WHERE singleton_id = 1
        """,
        (_LEGACY_NOW,),
    )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE platform_gate SET quarantine_until = NULL WHERE singleton_id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE platform_gate SET quarantine_reason = NULL WHERE singleton_id = 1")
    connection.execute(
        """
        UPDATE platform_gate SET quarantine_until = NULL, quarantine_reason = NULL
        WHERE singleton_id = 1
        """
    )
    row = connection.execute(
        "SELECT quarantine_until, quarantine_reason FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    assert row is not None
    assert row["quarantine_until"] is None
    assert row["quarantine_reason"] is None


def test_safety_checkpoint_columns_are_coupled_to_job_state(connection: sqlite3.Connection) -> None:
    now = "2026-07-11T05:30:00+00:00"
    job_id = "9" * 32
    connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
        ) VALUES (?, ?, '安全检查点约束', 'queued', ?, ?)
        """,
        (job_id, "8" * 64, now, now),
    )

    invalid_updates = (
        (
            "UPDATE research_job SET state = 'waiting_budget', resume_at = ? WHERE job_id = ?",
            (now, job_id),
        ),
        (
            """
            UPDATE research_job
            SET state = 'waiting_budget', blocked_from_state = 'queued', resume_at = ?
            WHERE job_id = ?
            """,
            (now, job_id),
        ),
        (
            """
            UPDATE research_job
            SET state = 'paused_login', blocked_from_state = 'waiting_budget'
            WHERE job_id = ?
            """,
            (job_id,),
        ),
        (
            """
            UPDATE research_job
            SET state = 'collecting_search', blocked_from_state = 'queued'
            WHERE job_id = ?
            """,
            (job_id,),
        ),
        (
            "UPDATE research_job SET state = 'partial', blocked_from_state = 'queued' WHERE job_id = ?",
            (job_id,),
        ),
    )
    for statement, parameters in invalid_updates:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(statement, parameters)

    connection.execute(
        """
        UPDATE research_job
        SET state = 'waiting_budget', blocked_from_state = 'collecting_search', resume_at = ?
        WHERE job_id = ?
        """,
        (now, job_id),
    )
    connection.execute(
        "UPDATE research_job SET state = 'paused_risk' WHERE job_id = ?",
        (job_id,),
    )
    row = connection.execute(
        "SELECT state, blocked_from_state, resume_at FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    assert row is not None
    assert (str(row["state"]), str(row["blocked_from_state"]), str(row["resume_at"])) == (
        "paused_risk",
        "collecting_search",
        now,
    )


def test_platform_gate_requires_one_complete_cross_process_operation(
    connection: sqlite3.Connection,
) -> None:
    now = "2026-07-11T05:30:00+00:00"
    job_id = "7" * 32
    connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
        ) VALUES (?, ?, '平台单飞约束', 'collecting_search', ?, ?)
        """,
        (job_id, "6" * 64, now, now),
    )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE platform_gate SET active_operation_id = 'incomplete' WHERE singleton_id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_id = 'bad-login', active_operation_kind = 'login',
                active_operation_phase = 'platform_called', active_job_id = ?,
                active_acquired_at = ?, active_called_at = ?
            WHERE singleton_id = 1
            """,
            (job_id, now, now),
        )

    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = 'research', active_operation_kind = 'search',
            active_operation_phase = 'reserved', active_job_id = ?,
            active_acquired_at = ?, active_called_at = NULL
        WHERE singleton_id = 1
        """,
        (job_id, now),
    )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM research_job WHERE job_id = ?", (job_id,))
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = NULL, active_operation_kind = NULL,
            active_operation_phase = NULL, active_job_id = NULL,
            active_acquired_at = NULL, active_called_at = NULL
        WHERE singleton_id = 1
        """
    )
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = 'login', active_operation_kind = 'login',
            active_operation_phase = 'platform_called', active_job_id = NULL,
            active_acquired_at = ?, active_called_at = ?
        WHERE singleton_id = 1
        """,
        (now, now),
    )
    row = connection.execute("SELECT active_operation_kind, active_operation_phase FROM platform_gate").fetchone()
    assert row is not None
    assert (str(row["active_operation_kind"]), str(row["active_operation_phase"])) == (
        "login",
        "platform_called",
    )


def test_schema_enforces_states_relationships_and_fixed_limits(connection: sqlite3.Connection) -> None:
    now = "2026-07-11T05:30:00+00:00"
    job_id = "a" * 32
    request_hash = "b" * 64
    connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
        ) VALUES (?, ?, ?, 'queued', ?, ?)
        """,
        (job_id, request_hash, "小米7sPRO12+256", now, now),
    )
    query_id = connection.execute(
        "INSERT INTO query_variant(job_id, position, keyword) VALUES (?, 1, ?)",
        (job_id, "小米7sPRO12+256"),
    ).lastrowid
    assert query_id is not None
    page_id = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count, new_item_count,
            source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 1, 1, 'network_response', '{}', ?)
        """,
        (query_id, "c" * 64, now),
    ).lastrowid
    assert page_id is not None
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('item-1', ?, ?)",
        (now, now),
    )
    connection.execute(
        """
        INSERT INTO query_item(
            query_id, job_id, item_id, first_page_id, first_position, discovered_at, last_seen_at
        ) VALUES (?, ?, 'item-1', ?, 1, ?, ?)
        """,
        (query_id, job_id, page_id, now, now),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, 'item-1', ?, 'relevant', ?, ?)
        """,
        (job_id, query_id, now, now),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position, title,
            price_cents, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, 'item-1', ?, 1, '商品', 10000, ?, '{}')
        """,
        (job_id, query_id, page_id, now, "d" * 64),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position, title,
            price_cents, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, 'item-1', ?, 2, '商品重复观察', 10000, ?, '{}')
        """,
        (job_id, query_id, page_id, now, "e" * 64),
    )
    assert connection.execute("SELECT count(*) FROM item_snapshot").fetchone()[0] == 2
    connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, requested_at, updated_at
        ) VALUES (?, 'item-1', 1, 1, 1, 'pending', 'pending', ?, ?)
        """,
        (job_id, now, now),
    )
    detail_budget_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at, outcome
        ) VALUES ('detail-reservation', ?, 'detail', ?, ?, 'completed')
        """,
        (job_id, now, now),
    ).lastrowid
    assert detail_budget_id is not None
    attempt_id = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, 'item-1', ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job_id, detail_budget_id, now, now, now),
    ).lastrowid
    assert attempt_id is not None
    detail_id = connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, collected_at, title, price_cents,
            description, detail_snapshot_json
        ) VALUES (?, 'item-1', ?, ?, '商品', 10000, '完整描述', '{}')
        """,
        (job_id, attempt_id, now),
    ).lastrowid
    assert detail_id is not None

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO research_job(
                job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
            ) VALUES (?, ?, '测试', 'running', ?, ?)
            """,
            ("d" * 32, "e" * 64, now, now),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("INSERT INTO query_variant(job_id, position, keyword) VALUES (?, 3, '越界')", (job_id,))
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO search_page(
                query_id, page_number, content_fingerprint, raw_item_count, new_item_count,
                source, parsed_snapshot_json, fetched_at
            ) VALUES (?, 201, ?, 0, 0, 'dom_fallback', '{}', ?)
            """,
            (query_id, "f" * 64, now),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO budget_event(reservation_id, job_id, navigation_kind, reserved_at)
            VALUES ('missing-job', 'missing', 'search', ?)
            """,
            (now,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO candidate_enrichment(
                job_id, item_id, shortlist_rank, requested_at, updated_at
            ) VALUES (?, 'item-1', 2, ?, ?)
            """,
            (job_id, now, now),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host, status
            ) VALUES (?, ?, 'item-1', 1, 'https://evil.example/image.jpg', 'evil.example', 'metadata_only')
            """,
            (detail_id, job_id),
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO worker_lease(
                lease_name, owner_id, acquired_at, heartbeat_at, expires_at, fencing_token
            ) VALUES ('other', 'worker-1', ?, ?, ?, 1)
            """,
            (now, now, now),
        )


def test_cascades_job_data_but_keeps_shared_catalog(connection: sqlite3.Connection) -> None:
    now = "2026-07-11T05:30:00+00:00"
    job_id = "1" * 32
    connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
        ) VALUES (?, ?, '测试商品', 'queued', ?, ?)
        """,
        (job_id, "2" * 64, now, now),
    )
    query_id = connection.execute(
        "INSERT INTO query_variant(job_id, position, keyword) VALUES (?, 1, '测试商品')",
        (job_id,),
    ).lastrowid
    assert query_id is not None
    page_id = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count, new_item_count,
            source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 1, 1, 'network_response', '{}', ?)
        """,
        (query_id, "3" * 64, now),
    ).lastrowid
    assert page_id is not None
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('shared-item', ?, ?)",
        (now, now),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, 'shared-item', ?, 'uncertain', ?, ?)
        """,
        (job_id, query_id, now, now),
    )
    connection.execute(
        """
        INSERT INTO budget_event(reservation_id, job_id, navigation_kind, reserved_at)
        VALUES ('reservation-1', ?, 'search', ?)
        """,
        (job_id, now),
    )
    connection.execute(
        "INSERT INTO risk_event(job_id, event_kind, detected_at) VALUES (?, 'challenge', ?)",
        (job_id, now),
    )

    connection.execute("DELETE FROM research_job WHERE job_id = ?", (job_id,))

    for table in ("query_variant", "search_page", "research_item"):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    budget_row = connection.execute("SELECT job_id, outcome FROM budget_event").fetchone()
    risk_row = connection.execute("SELECT job_id, event_kind FROM risk_event").fetchone()
    assert budget_row is not None
    assert risk_row is not None
    assert (budget_row["job_id"], str(budget_row["outcome"])) == (None, "reserved")
    assert (risk_row["job_id"], str(risk_row["event_kind"])) == (None, "challenge")
    assert connection.execute("SELECT count(*) FROM catalog_item").fetchone()[0] == 1


def test_newer_or_conflicting_migration_is_rejected(tmp_path: Path) -> None:
    database_path = tmp_path / "future.sqlite3"
    connection = sqlite3.connect(database_path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE schema_migration (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        ) STRICT
        """
    )
    connection.execute(
        """
        INSERT INTO schema_migration(version, name, checksum, applied_at)
        VALUES (99, 'future', ?, '2026-07-11')
        """,
        ("f" * 64,),
    )
    try:
        with pytest.raises(StorageError, match="高于"):
            apply_migrations(connection)
        assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'research_job'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_future_user_version_without_record_is_rejected(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "future-user-version.sqlite3", isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA user_version = 99")
    try:
        with pytest.raises(StorageError, match="高于"):
            apply_migrations(connection)
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'research_job'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_checksum_drift_and_mid_migration_failure_are_atomic(
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection.execute("UPDATE schema_migration SET checksum = ? WHERE version = 1", ("0" * 64,))
    with pytest.raises(StorageError, match="校验值"):
        apply_migrations(connection)
    connection.execute(
        "UPDATE schema_migration SET checksum = ? WHERE version = 1",
        (cast(Any, storage)._migration_checksum(cast(Any, storage)._MIGRATIONS[0]),),
    )

    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    next_version = len(migrations) + 1
    broken = Migration(
        version=next_version,
        name="broken_migration",
        statements=(
            "CREATE TABLE must_rollback(value TEXT) STRICT",
            "CREATE TABLE invalid_sql(",
        ),
    )
    monkeypatch.setattr(storage, "_MIGRATIONS", (*migrations, broken))
    monkeypatch.setattr(storage, "LATEST_SCHEMA_VERSION", next_version)

    with pytest.raises(StorageError, match="已回滚"):
        apply_migrations(connection)
    assert connection.in_transaction is False
    assert (
        connection.execute(
            "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'must_rollback'"
        ).fetchone()[0]
        == 0
    )
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 7
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 7


def test_two_connections_can_initialize_the_same_database(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()

    def initialize_once() -> int:
        database = initialize_database(config.paths.database_path)
        try:
            return get_schema_version(database)
        finally:
            database.close()

    def initialize_index(_: int) -> int:
        return initialize_once()

    with ThreadPoolExecutor(max_workers=2) as executor:
        versions = list(executor.map(initialize_index, range(2)))

    assert versions == [7, 7]
    reopened = open_database(config.paths.database_path)
    try:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reopened.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert reopened.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 7
        assert tuple(reopened.execute("PRAGMA foreign_key_check")) == ()
    finally:
        reopened.close()
