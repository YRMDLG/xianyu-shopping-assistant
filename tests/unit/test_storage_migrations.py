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


def test_initial_migration_enables_wal_foreign_keys_and_strict_tables(connection: sqlite3.Connection) -> None:
    tables = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    }
    table_list = {
        str(row[1]): int(row[5])
        for row in connection.execute("PRAGMA table_list")
        if str(row[1]) in EXPECTED_TABLES
    }

    assert tables == EXPECTED_TABLES
    assert table_list == dict.fromkeys(EXPECTED_TABLES, 1)
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert tuple(connection.execute("PRAGMA foreign_key_check")) == ()
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 3
    migration_rows = [
        (int(row["version"]), str(row["name"]), int(row["checksum_length"]))
        for row in connection.execute(
            "SELECT version, name, length(checksum) AS checksum_length FROM schema_migration"
        )
    ]
    assert migration_rows == [
        (1, "initial_research_schema", 64),
        (2, "add_job_revision", 64),
        (3, "add_persistent_safety_gates", 64),
    ]
    job_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(research_job)")}
    query_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(query_variant)")}
    assert "revision" in job_columns
    assert "blocked_from_state" in job_columns
    assert "revision" in query_columns
    risk_row = connection.execute("SELECT singleton_id, paused FROM risk_state").fetchone()
    assert risk_row is not None
    assert (int(risk_row["singleton_id"]), int(risk_row["paused"])) == (1, 0)
    login_row = connection.execute(
        """
        SELECT singleton_id, login_paused, active_operation_id, active_operation_kind,
               active_operation_phase, active_job_id, active_acquired_at, active_called_at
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
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 3
    assert connection.execute("SELECT count(*) FROM risk_state").fetchone()[0] == 1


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
        risk_gate = database.execute(
            "SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1"
        ).fetchone()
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
        assert get_schema_version(database) == LATEST_SCHEMA_VERSION == 3
        assert tuple(database.execute("PRAGMA foreign_key_check")) == ()
    finally:
        database.close()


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
        connection.execute(
            "UPDATE platform_gate SET active_operation_id = 'incomplete' WHERE singleton_id = 1"
        )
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
    row = connection.execute(
        "SELECT active_operation_kind, active_operation_phase FROM platform_gate"
    ).fetchone()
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
        assert connection.execute(
            "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'research_job'"
        ).fetchone()[0] == 0
    finally:
        connection.close()


def test_future_user_version_without_record_is_rejected(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "future-user-version.sqlite3", isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA user_version = 99")
    try:
        with pytest.raises(StorageError, match="高于"):
            apply_migrations(connection)
        assert connection.execute(
            "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'research_job'"
        ).fetchone()[0] == 0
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
        (
            cast(Any, storage)._migration_checksum(cast(Any, storage)._MIGRATIONS[0]),
        ),
    )

    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    broken = Migration(
        version=4,
        name="broken_migration",
        statements=(
            "CREATE TABLE must_rollback(value TEXT) STRICT",
            "CREATE TABLE invalid_sql(",
        ),
    )
    monkeypatch.setattr(storage, "_MIGRATIONS", (*migrations, broken))
    monkeypatch.setattr(storage, "LATEST_SCHEMA_VERSION", 4)

    with pytest.raises(StorageError, match="已回滚"):
        apply_migrations(connection)
    assert connection.in_transaction is False
    assert connection.execute(
        "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'must_rollback'"
    ).fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 3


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

    assert versions == [3, 3]
    reopened = open_database(config.paths.database_path)
    try:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reopened.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert reopened.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 3
        assert tuple(reopened.execute("PRAGMA foreign_key_check")) == ()
    finally:
        reopened.close()
