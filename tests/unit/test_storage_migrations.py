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
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 2
    migration_rows = [
        (int(row["version"]), str(row["name"]), int(row["checksum_length"]))
        for row in connection.execute(
            "SELECT version, name, length(checksum) AS checksum_length FROM schema_migration"
        )
    ]
    assert migration_rows == [
        (1, "initial_research_schema", 64),
        (2, "add_job_revision", 64),
    ]
    job_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(research_job)")}
    query_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(query_variant)")}
    assert "revision" in job_columns
    assert "revision" in query_columns
    risk_row = connection.execute("SELECT singleton_id, paused FROM risk_state").fetchone()
    assert risk_row is not None
    assert (int(risk_row["singleton_id"]), int(risk_row["paused"])) == (1, 0)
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
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 2
    assert connection.execute("SELECT count(*) FROM risk_state").fetchone()[0] == 1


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
        version=3,
        name="broken_migration",
        statements=(
            "CREATE TABLE must_rollback(value TEXT) STRICT",
            "CREATE TABLE invalid_sql(",
        ),
    )
    monkeypatch.setattr(storage, "_MIGRATIONS", (*migrations, broken))
    monkeypatch.setattr(storage, "LATEST_SCHEMA_VERSION", 3)

    with pytest.raises(StorageError, match="已回滚"):
        apply_migrations(connection)
    assert connection.in_transaction is False
    assert connection.execute(
        "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name = 'must_rollback'"
    ).fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 2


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

    assert versions == [2, 2]
    reopened = open_database(config.paths.database_path)
    try:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reopened.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert reopened.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 2
        assert tuple(reopened.execute("PRAGMA foreign_key_check")) == ()
    finally:
        reopened.close()
