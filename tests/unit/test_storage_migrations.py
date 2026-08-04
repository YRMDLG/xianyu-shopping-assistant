from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest

from xianyu_shopping_assistant import collector, storage
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.selection import SelectionProfile
from xianyu_shopping_assistant.snapshot_evidence import JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE
from xianyu_shopping_assistant.storage import (
    LATEST_SCHEMA_VERSION,
    Migration,
    StorageError,
    apply_migrations,
    get_schema_version,
    initialize_database,
    open_database,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_FROZEN_LEGACY_MIGRATION_CHECKSUMS = {
    1: "2db07c2c4040c442d1d2f7972b24e17c83f4882447e786d006eaa465a91c017d",
    2: "25dc17664d7e5da9410261acc5dfbadea0e98276de08f4cd5f08ed83d7ceb60e",
    3: "bbaaa2303d947be2ece5e856924b9897d156e7700fa9f956189c8b174638e0d3",
    4: "2f817cc579faa50eb27e2395b62a753f3ad3dd2e857e630b8240e41d343d37f7",
    5: "f3638c338340f3a90387751208b425825fbdd417d4d5015f058d82c59548111f",
    6: "201d2e6ec7741803a573f6e113891ea48660e06b05fb4a6fb7ee16f2cb0ae168",
    7: "886d8e77aa8ae4d21dc46b9a8230349dbaad618d78580ab6ccaf73ea2d0dbdc3",
    8: "c0f90345435e19a8a924ae0c8616e3322e37b3b035f5e8bf9c72b124e055c90b",
    9: "d47d993fba3b8031f996e597cf5bf2cbaefdccf1e4a814aad1e685228ac535ad",
    10: "1571ad44a5b0c8ee2d92db790e890b8e914a3ae6a8b12a63cfd4b7ff88182a31",
}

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
    "selection_profile",
    "shortlist_refresh_attempt",
    "shortlist_refresh_snapshot",
    "terminal_enrichment_repair",
    "terminal_enrichment_repair_target",
    "device_profile",
    "purchase_goal",
    "research_draft",
    "query_probe",
    "normalized_offer",
    "compatibility_evidence",
    "purchase_option",
    "purchase_option_item",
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


def test_open_database_closes_partial_connection_after_sqlite_initialization_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingConnection:
        row_factory: object = None

        def __init__(self) -> None:
            self.closed = False

        def execute(self, _statement: str) -> None:
            raise sqlite3.OperationalError("离线初始化失败")

        def close(self) -> None:
            self.closed = True

    connection = FailingConnection()

    def connect(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        return cast(sqlite3.Connection, connection)

    monkeypatch.setattr(storage.sqlite3, "connect", connect)

    with pytest.raises(StorageError, match="连接初始化失败"):
        open_database(tmp_path / "partial.sqlite3")

    assert connection.closed is True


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


@pytest.fixture
def v7_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v7 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v7.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:7])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 7)
            apply_migrations(database)
        assert get_schema_version(database) == 7
        yield database
    finally:
        database.close()


@pytest.fixture
def v8_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v8 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v8.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:8])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 8)
            apply_migrations(database)
        assert get_schema_version(database) == 8
        yield database
    finally:
        database.close()


@pytest.fixture
def v9_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v9 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v9.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:9])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 9)
            apply_migrations(database)
        assert get_schema_version(database) == 9
        yield database
    finally:
        database.close()


@pytest.fixture
def v10_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sqlite3.Connection]:
    """创建一个真实执行到 v10 后停止的旧数据库。"""
    database_path = tmp_path / "legacy-v10.sqlite3"
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = open_database(database_path)
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:10])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 10)
            apply_migrations(database)
        assert get_schema_version(database) == 10
        yield database
    finally:
        database.close()


_LEGACY_NOW = "2026-07-11T05:30:00+00:00"
_V9_MIGRATION_CHECKSUM = "d47d993fba3b8031f996e597cf5bf2cbaefdccf1e4a814aad1e685228ac535ad"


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


def test_v12_v13_v14_v15_schema_supports_v02_records(connection: sqlite3.Connection) -> None:
    job_id = "a" * 32
    item_id = "memory-item-1"
    query_id = _insert_v3_job(connection, job_id=job_id, state="completed", coverage_state="complete")
    profile_json = (
        '{"attributes":[{"key":"memory.form_factor","unit":null,"value":"SO-DIMM"}],'
        '"component_type":"memory","device_model":"ASUS FA506IV",'
        '"display_name":"FA506IV 内存","profile_id":"fa506iv-memory","version":1}'
    )
    goal_json = (
        '{"allowed_option_kinds":["explicit_bundle"],"component_type":"memory",'
        '"hard_constraints":[{"key":"memory.capacity_gb","operator":"equals",'
        '"unit":"GB","value":16}],"preferences":[],"target_quantity":2,'
        '"total_budget_max_cents":60000,"total_budget_min_cents":null,"version":1}'
    )
    connection.execute(
        """
        INSERT INTO device_profile(
            profile_id, profile_hash, display_name, device_model,
            component_type, profile_json, created_at, updated_at
        ) VALUES ('fa506iv-memory', ?, 'FA506IV 内存', 'ASUS FA506IV', 'memory', ?, ?, ?)
        """,
        ("1" * 64, profile_json, _LEGACY_NOW, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO purchase_goal(
            job_id, goal_hash, goal_json, source, device_profile_id, created_at, updated_at
        ) VALUES (?, ?, ?, 'explicit', 'fa506iv-memory', ?, ?)
        """,
        (job_id, "2" * 64, goal_json, _LEGACY_NOW, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO research_draft(
            draft_id, request_text, component_type, purchase_goal_json,
            device_profile_id, state, attempt_count, accepted_count,
            created_at, updated_at, expires_at
        ) VALUES (?, '购买 16GB×2 笔记本内存', 'memory', ?, 'fa506iv-memory',
                  'needs_user_input', 1, 0, ?, ?, ?)
        """,
        ("d" * 32, goal_json, _LEGACY_NOW, _LEGACY_NOW, "2026-07-12T05:30:00+00:00"),
    )
    connection.execute(
        """
        INSERT INTO query_probe(
            draft_id, attempt_number, keyword, status, content_fingerprint,
            raw_item_count, strong_match_count, uncertain_count, conflict_count,
            decision_reason, source, parsed_snapshot_json, started_at, fetched_at, finished_at
        ) VALUES (?, 1, '16X2', 'rejected', ?, 30, 2, 3, 25,
                  'conflict_ratio_exceeded', 'network_response', '{}', ?, ?, ?)
        """,
        ("d" * 32, "3" * 64, _LEGACY_NOW, _LEGACY_NOW, _LEGACY_NOW),
    )
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job_id, item_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO normalized_offer(
            job_id, item_id, analysis_version, offer_kind,
            included_quantity_min, included_quantity_max, unit_price_cents,
            total_price_min_cents, total_price_max_cents, price_confidence,
            seller_id, part_number, evidence_json, updated_at
        ) VALUES (?, ?, 1, 'explicit_bundle', 2, 2, 16000, 32000, 32000,
                  'explicit', 'seller-1', 'M471A2G43AB2-CWE', '{}', ?)
        """,
        (job_id, item_id, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO compatibility_evidence(
            job_id, item_id, attribute_key, value_json, source,
            confidence, evidence_text, collected_at
        ) VALUES (?, ?, 'memory.device_width', '"x8"', 'detail',
                  'explicit', '详情明确标注 1Rx8', ?)
        """,
        (job_id, item_id, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO purchase_option(
            option_id, job_id, rank_position, option_kind, status, target_quantity,
            total_price_min_cents, total_price_max_cents, compatibility_status,
            pairing_confidence, score, analysis_revision, evidence_json, created_at, updated_at
        ) VALUES (?, ?, 1, 'explicit_bundle', 'complete', 2, 32000, 32000,
                  'pass', 'exact', 88.0, 1, '{}', ?, ?)
        """,
        ("o" * 32, job_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    connection.execute(
        """
        INSERT INTO purchase_option_item(option_id, job_id, item_id, position, quantity)
        VALUES (?, ?, ?, 1, 2)
        """,
        ("o" * 32, job_id, item_id),
    )

    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 15
    assert (
        connection.execute("SELECT workflow_version FROM research_job WHERE job_id = ?", (job_id,)).fetchone()[0] == 1
    )
    assert connection.execute("SELECT count(*) FROM purchase_option_item").fetchone()[0] == 1
    assert tuple(connection.execute("PRAGMA foreign_key_check")) == ()


def test_v13_rejects_a_fourth_query_probe(connection: sqlite3.Connection) -> None:
    goal_json = '{"component_type":"memory","target_quantity":2}'
    connection.execute(
        """
        INSERT INTO research_draft(
            draft_id, request_text, component_type, purchase_goal_json,
            state, attempt_count, accepted_count, created_at, updated_at, expires_at
        ) VALUES (?, 'test', 'memory', ?, 'needs_user_input', 3, 0, ?, ?, ?)
        """,
        ("e" * 32, goal_json, _LEGACY_NOW, _LEGACY_NOW, "2026-07-12T05:30:00+00:00"),
    )

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO query_probe(
                draft_id, attempt_number, keyword, status, decision_reason, finished_at
            ) VALUES (?, 4, '第四次', 'rejected', 'attempt_limit', ?)
            """,
            ("e" * 32, _LEGACY_NOW),
        )


def test_v15_migrations_are_idempotent(connection: sqlite3.Connection) -> None:
    before = tuple(connection.execute("SELECT version, name, checksum FROM schema_migration ORDER BY version"))

    apply_migrations(connection)

    after = tuple(connection.execute("SELECT version, name, checksum FROM schema_migration ORDER BY version"))
    assert after == before
    assert [int(row[0]) for row in after] == list(range(1, 16))


def test_v14_upgrade_allows_fenced_query_preview_search_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = open_database(tmp_path / "legacy-v14.sqlite3")
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:14])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 14)
            apply_migrations(database)
        assert get_schema_version(database) == 14

        apply_migrations(database)

        database.execute(
            """
            INSERT INTO worker_lease(
                lease_name, owner_id, acquired_at, heartbeat_at, expires_at, fencing_token
            ) VALUES ('platform', 'preview-worker', ?, ?, ?, 1)
            """,
            (_LEGACY_NOW, _LEGACY_NOW, "2026-07-12T05:30:00+00:00"),
        )
        database.execute(
            """
            INSERT INTO research_draft(
                draft_id, request_text, component_type, purchase_goal_json,
                state, attempt_count, accepted_count, created_at, updated_at, expires_at
            ) VALUES (?, '预览内存', 'memory', ?, 'calibrating', 1, 0, ?, ?, ?)
            """,
            (
                "f" * 32,
                '{"component_type":"memory","target_quantity":2}',
                _LEGACY_NOW,
                _LEGACY_NOW,
                "2026-07-12T05:30:00+00:00",
            ),
        )
        probe_id = database.execute(
            """
            INSERT INTO query_probe(draft_id, attempt_number, keyword, status, started_at)
            VALUES (?, 1, 'DDR4 笔记本内存', 'collecting', ?)
            """,
            ("f" * 32, _LEGACY_NOW),
        ).lastrowid
        event_id = database.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, units, reserved_at, outcome,
                job_revision, worker_owner_id, worker_fencing_token
            ) VALUES ('query-preview-v15', NULL, 'search', 1, ?, 'reserved', 0,
                      'preview-worker', 1)
            """,
            (_LEGACY_NOW,),
        ).lastrowid
        database.execute(
            "UPDATE query_probe SET budget_event_id = ? WHERE probe_id = ?",
            (event_id, probe_id),
        )
        database.execute(
            """
            UPDATE platform_gate
            SET active_operation_id = 'query-preview-v15', active_operation_kind = 'search',
                active_operation_phase = 'reserved', active_job_id = NULL,
                active_acquired_at = ?, active_called_at = NULL,
                active_worker_owner_id = 'preview-worker', active_fencing_token = 1,
                updated_at = ?
            WHERE singleton_id = 1
            """,
            (_LEGACY_NOW, _LEGACY_NOW),
        )
        database.execute(
            """
            UPDATE budget_event SET outcome = 'platform_called', platform_called_at = ?
            WHERE budget_event_id = ?
            """,
            (_LEGACY_NOW, event_id),
        )

        assert get_schema_version(database) == LATEST_SCHEMA_VERSION == 15
        assert tuple(database.execute("PRAGMA foreign_key_check")) == ()
    finally:
        database.close()


def _insert_v7_detail_failure(
    database: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    item_id: str,
    attempt_number: int,
    error_code: str = "detail_parse_error",
    budget_outcome: str = "completed",
    relevance: str = "relevant",
    detail_status: str = "failed",
) -> tuple[int, int]:
    database.execute(
        "INSERT OR IGNORE INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    database.execute(
        """
        INSERT OR IGNORE INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (job_id, item_id, query_id, relevance, detail_status, _LEGACY_NOW, _LEGACY_NOW),
    )
    job_revision = int(database.execute("SELECT revision FROM research_job WHERE job_id = ?", (job_id,)).fetchone()[0])
    budget_event_id = database.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'detail', ?, ?, ?, ?)
        """,
        (
            f"legacy-v7-{job_id[:4]}-{item_id}-{attempt_number}",
            job_id,
            _LEGACY_NOW,
            _LEGACY_NOW,
            budget_outcome,
            job_revision,
        ),
    ).lastrowid
    assert budget_event_id is not None
    attempt_id = database.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code, safe_details_json
        ) VALUES (?, ?, ?, ?, 'permanent_failure', ?, ?, ?, ?, json_object('error_code', ?))
        """,
        (
            job_id,
            item_id,
            budget_event_id,
            attempt_number,
            _LEGACY_NOW,
            _LEGACY_NOW,
            _LEGACY_NOW,
            error_code,
            error_code,
        ),
    ).lastrowid
    assert attempt_id is not None
    return int(budget_event_id), int(attempt_id)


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
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 15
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
        (8, "requeue_legacy_detail_parse_errors", 64),
        (9, "add_two_stage_selection_and_shortlist_refresh", 64),
        (10, "backfill_selection_profiles_and_restore_candidate_scan", 64),
        (11, "add_terminal_enrichment_repair_ledger", 64),
        (12, "add_device_profiles_and_purchase_goals", 64),
        (13, "add_research_drafts_and_query_probes", 64),
        (14, "add_normalized_offers_and_purchase_options", 64),
        (15, "allow_query_probe_search_gate_binding", 64),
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
        "shortlist_refresh_snapshot_latest",
        "item_image_identity",
        "terminal_enrichment_repair_once",
        "terminal_enrichment_repair_availability_target",
        "terminal_enrichment_repair_target_queue",
    } <= indexes


def test_schema_v11_adds_two_stage_selection_and_terminal_repair_storage(
    connection: sqlite3.Connection,
) -> None:
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 15

    tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    assert {
        "selection_profile",
        "shortlist_refresh_attempt",
        "shortlist_refresh_snapshot",
        "terminal_enrichment_repair",
        "terminal_enrichment_repair_target",
    } <= tables

    research_item_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(research_item)")}
    assert {
        "detail_selected",
        "detail_selection_reason",
        "detail_priority",
        "selection_evidence_json",
        "detail_signals_json",
    } <= research_item_columns
    item_detail_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(item_detail)")}
    assert {"availability_status", "public_comments_json"} <= item_detail_columns
    enrichment_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(candidate_enrichment)")}
    assert {"availability_requested", "availability_status"} <= enrichment_columns
    views = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'view'")}
    assert {"latest_item_snapshot_evidence", "latest_shortlist_refresh_snapshot"} <= views


def test_v11_migration_preserves_v10_refresh_rows_and_allows_later_snapshot(
    v10_connection: sqlite3.Connection,
) -> None:
    job_id = "f" * 32
    item_id = "legacy-v10-refresh-item"
    query_id = _insert_v3_job(v10_connection, job_id=job_id, state="enriching")
    v10_connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v10_connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job_id, item_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v10_connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, seller_status,
            availability_requested, availability_status, requested_at, updated_at
        ) VALUES (?, ?, 1, 1, 'succeeded', 1, 'succeeded', ?, ?)
        """,
        (job_id, item_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v10_connection.execute(
        """
        INSERT INTO budget_event(
            budget_event_id, reservation_id, job_id, navigation_kind,
            reserved_at, platform_called_at, outcome
        ) VALUES (5101, 'legacy-v10-refresh-1', ?, 'detail', ?, ?, 'completed')
        """,
        (job_id, _LEGACY_NOW, "2026-07-11T05:30:01+00:00"),
    )
    safe_details_json = '{"issues":["availability_status_invalid"],"source":"network_response"}'
    refresh_snapshot_json = '{"issues":["availability_status_invalid"],"marker":"v10","nested":{"kept":true}}'
    v10_connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            refresh_attempt_id, job_id, item_id, budget_event_id, attempt_number,
            status, reserved_at, started_at, finished_at, error_code,
            safe_details_json
        ) VALUES (
            4101, ?, ?, 5101, 1, 'succeeded', ?, ?, ?,
            'legacy_status_marker', ?
        )
        """,
        (
            job_id,
            item_id,
            _LEGACY_NOW,
            "2026-07-11T05:30:01+00:00",
            "2026-07-11T05:30:02+00:00",
            safe_details_json,
        ),
    )
    v10_connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_snapshot_id, refresh_attempt_id, job_id, item_id,
            availability_status, checked_at, title, price_cents, source,
            refresh_snapshot_json
        ) VALUES (
            6101, 4101, ?, ?, 'unknown', ?, 'legacy v10 title', 238800,
            'network_response', ?
        )
        """,
        (job_id, item_id, "2026-07-11T05:30:02+00:00", refresh_snapshot_json),
    )
    before_attempt = dict(
        v10_connection.execute("SELECT * FROM shortlist_refresh_attempt WHERE refresh_attempt_id = 4101").fetchone()
    )
    before_snapshot = dict(
        v10_connection.execute("SELECT * FROM shortlist_refresh_snapshot WHERE refresh_snapshot_id = 6101").fetchone()
    )

    apply_migrations(v10_connection)

    assert get_schema_version(v10_connection) == LATEST_SCHEMA_VERSION == 15
    after_attempt = dict(
        v10_connection.execute("SELECT * FROM shortlist_refresh_attempt WHERE refresh_attempt_id = 4101").fetchone()
    )
    after_snapshot = dict(
        v10_connection.execute("SELECT * FROM shortlist_refresh_snapshot WHERE refresh_snapshot_id = 6101").fetchone()
    )
    assert after_attempt == before_attempt
    assert after_snapshot == before_snapshot
    assert tuple(v10_connection.execute("PRAGMA foreign_key_check")) == ()

    v10_connection.execute(
        """
        INSERT INTO budget_event(
            budget_event_id, reservation_id, job_id, navigation_kind,
            reserved_at, platform_called_at, outcome
        ) VALUES (5102, 'legacy-v10-refresh-2', ?, 'detail', ?, ?, 'completed')
        """,
        (
            job_id,
            "2026-07-11T05:31:00+00:00",
            "2026-07-11T05:31:01+00:00",
        ),
    )
    v10_connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            refresh_attempt_id, job_id, item_id, budget_event_id, attempt_number,
            status, reserved_at, started_at, finished_at, safe_details_json
        ) VALUES (4102, ?, ?, 5102, 2, 'succeeded', ?, ?, ?, '{}')
        """,
        (
            job_id,
            item_id,
            "2026-07-11T05:31:00+00:00",
            "2026-07-11T05:31:01+00:00",
            "2026-07-11T05:31:02+00:00",
        ),
    )
    v10_connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_snapshot_id, refresh_attempt_id, job_id, item_id,
            availability_status, checked_at, title, price_cents, source,
            refresh_snapshot_json
        ) VALUES (
            6102, 4102, ?, ?, 'available', ?, 'fresh v11 title', 239900,
            'dom_fallback', '{"marker":"v11-attempt-2"}'
        )
        """,
        (job_id, item_id, "2026-07-11T05:31:02+00:00"),
    )

    latest = v10_connection.execute(
        """
        SELECT refresh_snapshot_id, refresh_attempt_id, availability_status,
               title, price_cents, source, refresh_snapshot_json
        FROM latest_shortlist_refresh_snapshot
        WHERE job_id = ? AND item_id = ?
        """,
        (job_id, item_id),
    ).fetchone()
    assert latest is not None
    assert tuple(latest) == (
        6102,
        4102,
        "available",
        "fresh v11 title",
        239900,
        "dom_fallback",
        '{"marker":"v11-attempt-2"}',
    )
    assert tuple(v10_connection.execute("PRAGMA foreign_key_check")) == ()


def test_latest_item_snapshot_evidence_merges_fields_across_pages_and_keywords(
    connection: sqlite3.Connection,
) -> None:
    job_id = "e" * 32
    first_query_id = _insert_v3_job(connection, job_id=job_id, state="collecting_details")
    second_query_id = connection.execute(
        """
        INSERT INTO query_variant(
            job_id, position, keyword, state, coverage_state, started_at, finished_at
        ) VALUES (?, 2, '第二关键词', 'completed', 'complete', ?, ?)
        """,
        (job_id, _LEGACY_NOW, _LEGACY_NOW),
    ).lastrowid
    assert second_query_id is not None
    page_specs = (
        (first_query_id, 1, "1" * 64, "2026-07-11T05:31:00+00:00"),
        (first_query_id, 2, "2" * 64, "2026-07-11T05:32:00+00:00"),
        (int(second_query_id), 1, "3" * 64, "2026-07-11T05:33:00+00:00"),
    )
    page_ids: list[int] = []
    for query_id, page_number, fingerprint, fetched_at in page_specs:
        page_id = connection.execute(
            """
            INSERT INTO search_page(
                query_id, page_number, content_fingerprint, raw_item_count,
                new_item_count, source, parsed_snapshot_json, fetched_at
            ) VALUES (?, ?, ?, 1, 1, 'network_response', '{}', ?)
            """,
            (query_id, page_number, fingerprint, fetched_at),
        ).lastrowid
        assert page_id is not None
        page_ids.append(int(page_id))
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('merged-item', ?, ?)",
        (_LEGACY_NOW, "2026-07-11T05:33:00+00:00"),
    )
    snapshots = (
        (
            first_query_id,
            page_ids[0],
            "2026-07-11T05:31:00+00:00",
            "第一页完整标题",
            220_000,
            260_000,
            "杭州",
            "https://gw.alicdn.com/complete.webp",
            "a" * 64,
            '{"data":{"item":{"main":{"exContent":{"desc":"近乎全新无磕碰","richTitle":[{"text":"小米 Pad 7S Pro"},{"text":"12+256"}]}}}}}',
        ),
        (
            first_query_id,
            page_ids[1],
            "2026-07-11T05:32:00+00:00",
            None,
            230_000,
            None,
            None,
            None,
            "b" * 64,
            '{"marker":"较新但信息较少"}',
        ),
        (
            int(second_query_id),
            page_ids[2],
            "2026-07-11T05:33:00+00:00",
            "第二关键词更新标题",
            None,
            None,
            None,
            None,
            "c" * 64,
            "{}",
        ),
        (
            int(second_query_id),
            page_ids[2],
            "2026-07-11T05:34:00+00:00",
            None,
            None,
            None,
            None,
            None,
            "d" * 64,
            '{"tracking":{"a":1,"b":2,"c":3,"d":4,"e":5,"f":6,"g":7,"h":8}}',
        ),
    )
    for position, snapshot in enumerate(snapshots, start=1):
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, original_price_cents, region, thumbnail_url,
                content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, 'merged-item', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, snapshot[0], snapshot[1], snapshot[2], position, *snapshot[3:]),
        )

    row = connection.execute(
        "SELECT * FROM latest_item_snapshot_evidence WHERE job_id = ? AND item_id = 'merged-item'",
        (job_id,),
    ).fetchone()

    assert row is not None
    assert str(row["title"]) == "第二关键词更新标题"
    assert int(row["price_cents"]) == 230_000
    assert int(row["original_price_cents"]) == 260_000
    assert str(row["region"]) == "杭州"
    assert str(row["thumbnail_url"]) == "https://gw.alicdn.com/complete.webp"
    assert (
        int(row["latest_snapshot_id"]),
        int(row["title_snapshot_id"]),
        int(row["price_snapshot_id"]),
        int(row["original_price_snapshot_id"]),
        int(row["region_snapshot_id"]),
        int(row["thumbnail_snapshot_id"]),
        int(row["list_snapshot_id"]),
    ) == (4, 3, 2, 1, 1, 1, 1)
    assert str(row["title_captured_at"]) == "2026-07-11T05:33:00+00:00"
    assert str(row["price_captured_at"]) == "2026-07-11T05:32:00+00:00"
    assert str(row["list_snapshot_captured_at"]) == "2026-07-11T05:31:00+00:00"
    assert "近乎全新无磕碰" in str(row["list_snapshot_json"])


def test_job_scoped_snapshot_evidence_query_plan_never_scans_other_jobs(
    connection: sqlite3.Connection,
) -> None:
    statement = f"""
        WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE}
        SELECT item.item_id, snapshot.title, snapshot.price_cents
        FROM research_item item
        LEFT JOIN latest_item_snapshot_evidence snapshot
          ON snapshot.job_id = item.job_id AND snapshot.item_id = item.item_id
        WHERE item.job_id = ?1
        ORDER BY item.first_seen_at, item.item_id
        LIMIT 51
    """

    details = tuple(str(row["detail"]) for row in connection.execute("EXPLAIN QUERY PLAN " + statement, ("e" * 32,)))

    assert (
        sum("SEARCH snapshot USING INDEX item_snapshot_job_item_latest (job_id=?)" in detail for detail in details) >= 2
    )
    assert not any("SCAN snapshot USING INDEX item_snapshot_job_item_latest" in detail for detail in details)
    assert not any("json_tree" in detail or "SCAN node VIRTUAL TABLE" in detail for detail in details)


def test_v8_to_v9_rebuilds_item_snapshot_with_nullable_core_fields_without_data_loss(
    v8_connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = "8" * 32
    query_id = _insert_v3_job(v8_connection, job_id=job_id, state="collecting_details")
    page_id = v8_connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 1, 1, 'network_response', '{}', ?)
        """,
        (query_id, "9" * 64, _LEGACY_NOW),
    ).lastrowid
    assert page_id is not None
    v8_connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('legacy-item', ?, ?)",
        (_LEGACY_NOW, _LEGACY_NOW),
    )
    v8_connection.execute(
        """
        INSERT INTO item_snapshot(
            snapshot_id, job_id, query_id, page_id, item_id, captured_at,
            list_position, title, price_cents, original_price_cents, region,
            thumbnail_url, content_hash, list_snapshot_json
        ) VALUES (41, ?, ?, ?, 'legacy-item', ?, 1, 'legacy title', 219900,
                  269900, 'Hangzhou', 'https://gw.alicdn.com/legacy.jpg', ?, ?)
        """,
        (
            job_id,
            query_id,
            int(page_id),
            _LEGACY_NOW,
            "a" * 64,
            '{"item_id":"legacy-item","marker":"preserved"}',
        ),
    )
    v8_connection.commit()
    selected_columns = (
        "snapshot_id, job_id, query_id, page_id, item_id, captured_at, "
        "list_position, title, price_cents, original_price_cents, region, "
        "thumbnail_url, content_hash, list_snapshot_json"
    )
    before = tuple(v8_connection.execute(f"SELECT {selected_columns} FROM item_snapshot").fetchone())
    foreign_keys_before = {
        (
            str(row["table"]),
            str(row["from"]),
            str(row["to"]),
            str(row["on_update"]),
            str(row["on_delete"]),
            str(row["match"]),
        )
        for row in v8_connection.execute("PRAGMA foreign_key_list(item_snapshot)")
    }

    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    with monkeypatch.context() as migration_context:
        migration_context.setattr(storage, "_MIGRATIONS", migrations[:9])
        migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 9)
        apply_migrations(v8_connection)

    assert get_schema_version(v8_connection) == 9
    assert (
        v8_connection.execute("SELECT checksum FROM schema_migration WHERE version = 9").fetchone()[0]
        == _V9_MIGRATION_CHECKSUM
    )
    columns = {str(row["name"]): row for row in v8_connection.execute("PRAGMA table_info(item_snapshot)")}
    assert int(columns["title"]["notnull"]) == 0
    assert int(columns["price_cents"]["notnull"]) == 0
    after = tuple(v8_connection.execute(f"SELECT {selected_columns} FROM item_snapshot").fetchone())
    assert after == before
    foreign_keys_after = {
        (
            str(row["table"]),
            str(row["from"]),
            str(row["to"]),
            str(row["on_update"]),
            str(row["on_delete"]),
            str(row["match"]),
        )
        for row in v8_connection.execute("PRAGMA foreign_key_list(item_snapshot)")
    }
    assert foreign_keys_after == foreign_keys_before
    index_names = {str(row["name"]) for row in v8_connection.execute("PRAGMA index_list(item_snapshot)")}
    assert {"item_snapshot_item_time", "item_snapshot_page_position"} <= index_names
    assert tuple(v8_connection.execute("PRAGMA foreign_key_check")) == ()
    assert v8_connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    for item_id in ("missing-title", "missing-price"):
        v8_connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, _LEGACY_NOW, _LEGACY_NOW),
        )
    v8_connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, region, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, 'missing-title', ?, 2, NULL, 220000, 'Shanghai', ?, '{}')
        """,
        (job_id, query_id, int(page_id), _LEGACY_NOW, "b" * 64),
    )
    v8_connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, region, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, 'missing-price', ?, 3, 'price pending', NULL, 'Beijing', ?, '{}')
        """,
        (job_id, query_id, int(page_id), _LEGACY_NOW, "c" * 64),
    )
    with pytest.raises(sqlite3.IntegrityError):
        v8_connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, 'missing-price', ?, 3, NULL, NULL, ?, '{}')
            """,
            (job_id, query_id, int(page_id), _LEGACY_NOW, "d" * 64),
        )
    with pytest.raises(sqlite3.IntegrityError):
        v8_connection.execute("UPDATE item_snapshot SET price_cents = -1 WHERE snapshot_id = 41")


def test_v8_upgrade_conservatively_selects_inflight_eligible_items_without_mutating_job_identity(
    v8_connection: sqlite3.Connection,
) -> None:
    job_id = "c" * 32
    query_id = _insert_v3_job(v8_connection, job_id=job_id, state="collecting_details")
    for item_id, relevance, detail_status in (
        ("eligible-relevant", "relevant", "pending"),
        ("eligible-uncertain", "uncertain", "pending"),
        ("excluded-accessory", "excluded", "not_applicable"),
    ):
        v8_connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, _LEGACY_NOW, _LEGACY_NOW),
        )
        v8_connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, item_id, query_id, relevance, detail_status, _LEGACY_NOW, _LEGACY_NOW),
        )
    v8_connection.commit()
    job_before = tuple(
        v8_connection.execute(
            """
            SELECT normalized_request_hash, state, coverage_state, revision
            FROM research_job WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
    )

    apply_migrations(v8_connection)

    assert get_schema_version(v8_connection) == LATEST_SCHEMA_VERSION == 15
    selected = {
        str(row["item_id"]): (int(row["detail_selected"]), int(row["detail_priority"]))
        for row in v8_connection.execute(
            "SELECT item_id, detail_selected, detail_priority FROM research_item WHERE job_id = ?",
            (job_id,),
        )
    }
    assert selected == {
        "eligible-relevant": (1, 0),
        "eligible-uncertain": (1, 1),
        "excluded-accessory": (0, 100),
    }
    assert selected["eligible-relevant"][1] < selected["eligible-uncertain"][1]
    job_after = tuple(
        v8_connection.execute(
            """
            SELECT normalized_request_hash, state, coverage_state, revision
            FROM research_job WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
    )
    assert job_after == job_before


def test_v9_upgrade_backfills_selection_profiles_for_active_paused_and_terminal_jobs(
    v9_connection: sqlite3.Connection,
) -> None:
    repository = ResearchRepository(v9_connection)
    now = datetime.fromisoformat(_LEGACY_NOW)
    cases = (
        ("active", "collecting_details", None, None),
        ("paused-login", "paused_login", "collecting_details", None),
        ("paused-risk", "paused_risk", "collecting_details", None),
        ("terminal", "completed", None, _LEGACY_NOW),
    )
    expected_profiles: dict[str, SelectionProfile] = {}
    revisions: dict[str, int] = {}
    for index, (label, state, blocked_from, finished_at) in enumerate(cases, start=1):
        request = ResearchRequest(
            original_keyword=f"旧任务-{label}",
            requirement="保守迁移筛选档案",
            min_price_cents=200_000 + index,
            max_price_cents=250_000 + index,
            condition_terms=("近乎全新", "无磕碰"),
        )
        created = repository.create_or_reuse_job(request, now=now).job
        expected_profiles[created.job_id] = SelectionProfile.from_explicit(
            min_price_cents=request.min_price_cents,
            max_price_cents=request.max_price_cents,
            condition_terms=request.condition_terms,
        )
        revision = index + 3
        revisions[created.job_id] = revision
        coverage_state = "complete" if state == "completed" else "collecting"
        v9_connection.execute(
            """
            UPDATE research_job
            SET state = ?, coverage_state = ?, blocked_from_state = ?,
                started_at = created_at, finished_at = ?, revision = ?
            WHERE job_id = ?
            """,
            (state, coverage_state, blocked_from, finished_at, revision, created.job_id),
        )
        v9_connection.execute("DELETE FROM selection_profile WHERE job_id = ?", (created.job_id,))
    v9_connection.commit()

    apply_migrations(v9_connection)

    assert get_schema_version(v9_connection) == LATEST_SCHEMA_VERSION == 15
    migrated_repository = ResearchRepository(v9_connection)
    for job_id, expected in expected_profiles.items():
        profile = migrated_repository.get_selection_profile(job_id)
        assert profile is not None
        assert profile.profile == expected
        assert profile.profile_hash == expected.canonical_hash
        assert profile.source == "migrated"
        job = migrated_repository.get_job(job_id)
        assert job is not None
        assert job.revision == revisions[job_id]
    assert tuple(v9_connection.execute("PRAGMA foreign_key_check")) == ()


def test_v10_profile_backfill_is_independent_from_runtime_selection_implementation(
    v9_connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = "1" * 32
    _insert_v3_job(v9_connection, job_id=job_id, state="enriching", coverage_state="complete")
    v9_connection.execute(
        "UPDATE research_job SET requirement_json = ? WHERE job_id = ?",
        (
            json.dumps(
                {
                    "min_price_cents": 200_000,
                    "max_price_cents": 250_000,
                    "condition_terms": ["  九五Ｓ新  ", "九五s新", "近乎全新"],
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            job_id,
        ),
    )
    v9_connection.commit()

    def fail_runtime_profile(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("v10 回填不得调用运行时筛选实现")

    monkeypatch.setattr(
        SelectionProfile,
        "from_explicit",
        cast(Any, classmethod(fail_runtime_profile)),
    )
    apply_migrations(v9_connection)

    row = v9_connection.execute(
        "SELECT profile_hash, profile_json FROM selection_profile WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    assert row is not None
    expected_json = (
        '{"accepted_credit_levels":[],"condition_terms":["九五s新","近乎全新"],'
        '"defect_terms":[],"gift_terms":[],"max_price_cents":250000,'
        '"min_price_cents":200000,"version":1}'
    )
    assert str(row["profile_json"]) == expected_json
    assert str(row["profile_hash"]) == sha256(expected_json.encode("utf-8")).hexdigest()


def test_v9_upgrade_restores_unbound_nonempty_enrichment_jobs_to_candidate_scan(
    v9_connection: sqlite3.Connection,
) -> None:
    cases = {
        "active": ("enriching", None, None, True, False, False),
        "waiting": ("waiting_budget", "enriching", "2026-07-11T06:30:00+00:00", True, False, False),
        "paused-login": ("paused_login", "enriching", None, True, False, False),
        "paused-risk": ("paused_risk", "enriching", None, True, False, False),
        "empty-market": ("enriching", None, None, False, False, False),
        "bound-empty-shortlist": ("enriching", None, None, True, True, False),
        "existing-enrichment": ("enriching", None, None, True, False, True),
    }
    job_ids: dict[str, str] = {}
    revisions: dict[str, int] = {}
    for index, (label, case) in enumerate(cases.items(), start=1):
        state, blocked_from, resume_at, has_item, bound_scan, has_enrichment = case
        job_id = f"{index:032x}"
        job_ids[label] = job_id
        query_id = _insert_v3_job(
            v9_connection,
            job_id=job_id,
            state=state,
            coverage_state="complete",
            blocked_from_state=blocked_from,
            resume_at=resume_at,
        )
        revision = index + 10
        revisions[label] = revision
        v9_connection.execute("UPDATE research_job SET revision = ? WHERE job_id = ?", (revision, job_id))
        if not has_item:
            continue
        item_id = f"migration-item-{label}"
        v9_connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, _LEGACY_NOW, _LEGACY_NOW),
        )
        v9_connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
            """,
            (job_id, item_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
        )
        if bound_scan:
            v9_connection.execute(
                """
                INSERT INTO candidate_scan(
                    job_id, snapshot_revision, expected_total, processed_unique,
                    page_count, complete, started_at, updated_at, completed_at,
                    shortlist_bound_at
                ) VALUES (?, ?, 1, 1, 1, 1, ?, ?, ?, ?)
                """,
                (job_id, revision, _LEGACY_NOW, _LEGACY_NOW, _LEGACY_NOW, _LEGACY_NOW),
            )
            v9_connection.execute(
                """
                INSERT INTO candidate_scan_item(job_id, item_id, ordinal, returned_at)
                VALUES (?, ?, 1, ?)
                """,
                (job_id, item_id, _LEGACY_NOW),
            )
        if has_enrichment:
            v9_connection.execute(
                """
                INSERT INTO candidate_enrichment(
                    job_id, item_id, shortlist_rank, seller_requested,
                    seller_status, requested_at, updated_at
                ) VALUES (?, ?, 1, 1, 'skipped', ?, ?)
                """,
                (job_id, item_id, _LEGACY_NOW, _LEGACY_NOW),
            )
    v9_connection.commit()

    apply_migrations(v9_connection)

    rows = {
        label: v9_connection.execute(
            """
            SELECT state, blocked_from_state, resume_at, pause_reason, revision
            FROM research_job WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        for label, job_id in job_ids.items()
    }
    assert tuple(rows["active"])[0:2] == ("awaiting_shortlist", None)
    assert tuple(rows["waiting"])[0:4] == ("awaiting_shortlist", None, None, None)
    assert tuple(rows["paused-login"])[0:2] == ("paused_login", "awaiting_shortlist")
    assert tuple(rows["paused-risk"])[0:2] == ("paused_risk", "awaiting_shortlist")
    for label in ("active", "waiting", "paused-login", "paused-risk"):
        assert int(rows[label]["revision"]) == revisions[label] + 1
    for label in ("empty-market", "bound-empty-shortlist", "existing-enrichment"):
        assert str(rows[label]["state"]) == "enriching"
        assert int(rows[label]["revision"]) == revisions[label]
    assert tuple(v9_connection.execute("PRAGMA foreign_key_check")) == ()


def test_data_migration_algorithm_version_is_required_and_changes_checksum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)
    current = migrations[9]
    assert current.data_step == "backfill_selection_profiles_v1"
    assert current.data_step_version == 1
    revised = Migration(
        version=current.version,
        name=current.name,
        statements=current.statements,
        data_step=current.data_step,
        data_step_version=2,
        data_step_material=current.data_step_material,
    )
    assert cast(Any, storage)._migration_checksum(revised) != cast(Any, storage)._migration_checksum(current)

    missing_version = Migration(
        version=current.version,
        name=current.name,
        statements=current.statements,
        data_step=current.data_step,
        data_step_material=current.data_step_material,
    )
    with pytest.raises(StorageError, match="缺少算法版本"):
        cast(Any, storage)._migration_checksum(missing_version)

    original_checksum = cast(Any, storage)._migration_checksum(current)
    with monkeypatch.context() as semantic_context:

        def drifted_transform(_requirement_json: str, _material: str) -> tuple[str, str]:
            return "0" * 64, "{}"

        semantic_context.setattr(storage, "_selection_profile_v1_from_requirement_json", drifted_transform)
        assert cast(Any, storage)._migration_checksum(current) != original_checksum

    monkeypatch.setattr(storage, "_MIGRATIONS", (*migrations[:9], revised, *migrations[10:]))
    with pytest.raises(StorageError, match="算法版本与注册表不一致"):
        cast(Any, storage)._validate_migration_plan()


def test_data_migration_checksum_binds_implementation_outside_conformance_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)[9]
    material = cast(str, current.data_step_material)
    original_transform = cast(Any, storage)._selection_profile_v1_from_requirement_json
    specification = cast(Any, storage)._selection_profile_backfill_specification(material)
    original_checksum = cast(Any, storage)._migration_checksum(current)

    def drifted_transform(requirement_json: str, data_step_material: str) -> tuple[str, str]:
        if requirement_json == '{"uncovered_branch":true}':
            return "0" * 64, "{}"
        return original_transform(requirement_json, data_step_material)

    drifted_transform.__name__ = original_transform.__name__
    drifted_transform.__qualname__ = original_transform.__qualname__
    drifted_transform.__module__ = original_transform.__module__

    for case in specification["conformance_cases"]:
        requirement_json = json.dumps(case, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        try:
            expected = original_transform(requirement_json, material)
        except StorageError:
            with pytest.raises(StorageError):
                drifted_transform(requirement_json, material)
        else:
            assert drifted_transform(requirement_json, material) == expected

    monkeypatch.setattr(storage, "_selection_profile_v1_from_requirement_json", drifted_transform)

    assert cast(Any, storage)._migration_checksum(current) != original_checksum


def test_data_migration_checksum_keeps_v1_to_v10_legacy_compatible() -> None:
    migrations = cast(tuple[Migration, ...], cast(Any, storage)._MIGRATIONS)

    actual_legacy_checksums = {
        migration.version: cast(Any, storage)._migration_checksum(migration) for migration in migrations[:10]
    }
    assert actual_legacy_checksums == _FROZEN_LEGACY_MIGRATION_CHECKSUMS
    for migration in migrations[:9]:
        legacy_payload = f"{migration.version}\n{migration.name}\n" + "\n-- statement --\n".join(migration.statements)
        assert cast(Any, storage)._migration_checksum(migration) == sha256(legacy_payload.encode("utf-8")).hexdigest()

    current = migrations[9]
    assert current.data_step is not None
    assert current.data_step_version is not None
    version_only_payload = (
        f"{current.version}\n{current.name}\n"
        + "\n-- statement --\n".join(current.statements)
        + f"\n-- data step --\n{current.data_step}\nversion={current.data_step_version}"
    )
    assert cast(Any, storage)._migration_checksum(current) != sha256(version_only_payload.encode("utf-8")).hexdigest()


def test_data_migration_checksum_is_stable_when_python_strips_docstrings() -> None:
    script = (
        "import sys;"
        "sys.path.insert(0, 'src');"
        "import xianyu_shopping_assistant.storage as storage;"
        "print(storage._migration_checksum(storage._MIGRATIONS[-1]))"
    )
    results = [
        subprocess.run(
            [sys.executable, *flags, "-c", script],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        for flags in ((), ("-OO",))
    ]

    assert [result.returncode for result in results] == [0, 0], [result.stderr for result in results]
    assert results[0].stdout.strip() == results[1].stdout.strip()


def test_frozen_data_migration_code_rejects_docstrings() -> None:
    def documented_migration_helper() -> None:
        """该文档字符串会被 -OO 剥离，因此不能进入冻结迁移指纹。"""

    with pytest.raises(StorageError, match="不能包含文档字符串"):
        cast(Any, storage)._normalized_code_object(documented_migration_helper.__code__)


def test_python_data_migration_failure_rolls_back_and_can_retry(
    v9_connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = "f" * 32
    query_id = _insert_v3_job(
        v9_connection,
        job_id=job_id,
        state="enriching",
        coverage_state="complete",
    )
    v9_connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('rollback-item', ?, ?)",
        (_LEGACY_NOW, _LEGACY_NOW),
    )
    v9_connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, 'rollback-item', ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job_id, query_id, _LEGACY_NOW, _LEGACY_NOW),
    )
    v9_connection.commit()
    original_handler = cast(Any, storage)._backfill_selection_profiles_v1

    def fail_data_step(_connection: sqlite3.Connection, _material: str) -> None:
        raise RuntimeError("离线数据回填故障")

    monkeypatch.setattr(storage, "_backfill_selection_profiles_v1", fail_data_step)
    with pytest.raises(StorageError, match="执行异常.*已回滚"):
        apply_migrations(v9_connection)

    assert v9_connection.in_transaction is False
    assert get_schema_version(v9_connection) == 9
    assert v9_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 9
    assert (
        v9_connection.execute("SELECT state FROM research_job WHERE job_id = ?", (job_id,)).fetchone()[0] == "enriching"
    )
    assert (
        v9_connection.execute("SELECT count(*) FROM selection_profile WHERE job_id = ?", (job_id,)).fetchone()[0] == 0
    )
    assert (
        v9_connection.execute(
            "SELECT count(*) FROM sqlite_schema WHERE type = 'view' AND name = 'latest_item_snapshot_evidence'"
        ).fetchone()[0]
        == 0
    )

    monkeypatch.setattr(storage, "_backfill_selection_profiles_v1", original_handler)
    apply_migrations(v9_connection)

    assert get_schema_version(v9_connection) == LATEST_SCHEMA_VERSION == 15
    assert v9_connection.in_transaction is False
    assert (
        v9_connection.execute("SELECT state FROM research_job WHERE job_id = ?", (job_id,)).fetchone()[0]
        == "awaiting_shortlist"
    )
    assert (
        v9_connection.execute("SELECT count(*) FROM selection_profile WHERE job_id = ?", (job_id,)).fetchone()[0] == 1
    )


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
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION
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
    assert get_schema_version(v4_connection) == LATEST_SCHEMA_VERSION == 15
    assert [
        (int(row["version"]), str(row["name"]))
        for row in v4_connection.execute("SELECT version, name FROM schema_migration ORDER BY version")
    ][-1] == (15, "allow_query_probe_search_gate_binding")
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
    assert v4_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION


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

    assert get_schema_version(v6_connection) == LATEST_SCHEMA_VERSION == 15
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
    assert v6_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION


def test_v7_upgrade_requeues_only_latest_settled_detail_parse_errors_once(
    v7_connection: sqlite3.Connection,
) -> None:
    active_job_id = "8" * 32
    active_query_id = _insert_v3_job(
        v7_connection,
        job_id=active_job_id,
        state="collecting_details",
    )
    v7_connection.execute("UPDATE research_job SET revision = 7 WHERE job_id = ?", (active_job_id,))
    old_budget_id, old_attempt_id = _insert_v7_detail_failure(
        v7_connection,
        job_id=active_job_id,
        query_id=active_query_id,
        item_id="eligible-parse-error",
        attempt_number=1,
    )
    _insert_v7_detail_failure(
        v7_connection,
        job_id=active_job_id,
        query_id=active_query_id,
        item_id="superseded-parse-error",
        attempt_number=1,
    )
    _insert_v7_detail_failure(
        v7_connection,
        job_id=active_job_id,
        query_id=active_query_id,
        item_id="superseded-parse-error",
        attempt_number=2,
        error_code="detail_required_fields_missing",
    )
    _insert_v7_detail_failure(
        v7_connection,
        job_id=active_job_id,
        query_id=active_query_id,
        item_id="failed-budget-ledger",
        attempt_number=1,
        budget_outcome="failed",
    )
    _insert_v7_detail_failure(
        v7_connection,
        job_id=active_job_id,
        query_id=active_query_id,
        item_id="excluded-candidate",
        attempt_number=1,
        relevance="excluded",
    )

    waiting_job_id = "9" * 32
    waiting_query_id = _insert_v3_job(
        v7_connection,
        job_id=waiting_job_id,
        state="waiting_budget",
        blocked_from_state="collecting_details",
        resume_at="2026-07-13T18:00:00+00:00",
    )
    v7_connection.execute("UPDATE research_job SET revision = 3 WHERE job_id = ?", (waiting_job_id,))
    _insert_v7_detail_failure(
        v7_connection,
        job_id=waiting_job_id,
        query_id=waiting_query_id,
        item_id="waiting-parse-error",
        attempt_number=1,
        relevance="uncertain",
    )

    terminal_job_id = "a" * 32
    terminal_query_id = _insert_v3_job(
        v7_connection,
        job_id=terminal_job_id,
        state="partial",
        coverage_state="partial",
    )
    v7_connection.execute("UPDATE research_job SET revision = 4 WHERE job_id = ?", (terminal_job_id,))
    _insert_v7_detail_failure(
        v7_connection,
        job_id=terminal_job_id,
        query_id=terminal_query_id,
        item_id="terminal-parse-error",
        attempt_number=1,
    )

    cancelled_job_id = "b" * 32
    cancelled_query_id = _insert_v3_job(
        v7_connection,
        job_id=cancelled_job_id,
        state="collecting_details",
    )
    v7_connection.execute(
        "UPDATE research_job SET revision = 5, cancel_requested = 1 WHERE job_id = ?",
        (cancelled_job_id,),
    )
    _insert_v7_detail_failure(
        v7_connection,
        job_id=cancelled_job_id,
        query_id=cancelled_query_id,
        item_id="cancelled-parse-error",
        attempt_number=1,
    )

    old_attempt_before = tuple(
        v7_connection.execute(
            """
            SELECT attempt_number, status, error_code, budget_event_id,
                   reserved_at, started_at, finished_at, safe_details_json
            FROM detail_attempt WHERE attempt_id = ?
            """,
            (old_attempt_id,),
        ).fetchone()
    )
    old_budget_before = tuple(
        v7_connection.execute(
            """
            SELECT navigation_kind, units, reserved_at, platform_called_at,
                   outcome, job_revision
            FROM budget_event WHERE budget_event_id = ?
            """,
            (old_budget_id,),
        ).fetchone()
    )

    apply_migrations(v7_connection)

    assert get_schema_version(v7_connection) == LATEST_SCHEMA_VERSION == 15
    assert tuple(v7_connection.execute("SELECT version, name FROM schema_migration WHERE version = 8").fetchone()) == (
        8,
        "requeue_legacy_detail_parse_errors",
    )
    detail_statuses = {
        str(row["item_id"]): str(row["detail_status"])
        for row in v7_connection.execute("SELECT item_id, detail_status FROM research_item")
    }
    assert detail_statuses == {
        "cancelled-parse-error": "failed",
        "eligible-parse-error": "pending",
        "excluded-candidate": "failed",
        "failed-budget-ledger": "failed",
        "superseded-parse-error": "failed",
        "terminal-parse-error": "failed",
        "waiting-parse-error": "pending",
    }
    revisions = {
        str(row["job_id"]): int(row["revision"])
        for row in v7_connection.execute(
            "SELECT job_id, revision FROM research_job WHERE job_id IN (?, ?, ?, ?)",
            (active_job_id, waiting_job_id, terminal_job_id, cancelled_job_id),
        )
    }
    assert revisions == {
        active_job_id: 8,
        waiting_job_id: 4,
        terminal_job_id: 4,
        cancelled_job_id: 5,
    }
    assert (
        tuple(
            v7_connection.execute(
                """
                SELECT attempt_number, status, error_code, budget_event_id,
                       reserved_at, started_at, finished_at, safe_details_json
                FROM detail_attempt WHERE attempt_id = ?
                """,
                (old_attempt_id,),
            ).fetchone()
        )
        == old_attempt_before
    )
    assert (
        tuple(
            v7_connection.execute(
                """
                SELECT navigation_kind, units, reserved_at, platform_called_at,
                       outcome, job_revision
                FROM budget_event WHERE budget_event_id = ?
                """,
                (old_budget_id,),
            ).fetchone()
        )
        == old_budget_before
    )

    apply_migrations(v7_connection)
    assert {
        str(row["job_id"]): int(row["revision"])
        for row in v7_connection.execute(
            "SELECT job_id, revision FROM research_job WHERE job_id IN (?, ?)",
            (active_job_id, waiting_job_id),
        )
    } == {active_job_id: 8, waiting_job_id: 4}
    assert v7_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION

    retry_budget_id = v7_connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, outcome, job_revision
        ) VALUES ('retry-after-v8', ?, 'detail', ?, 'reserved', 8)
        """,
        (active_job_id, _LEGACY_NOW),
    ).lastrowid
    assert retry_budget_id is not None
    cast(Any, collector)._prepare_detail_attempt(
        v7_connection,
        budget_event_id=int(retry_budget_id),
        job_id=active_job_id,
        item_id="eligible-parse-error",
    )
    attempts = [
        (int(row["attempt_number"]), str(row["status"]), row["error_code"], int(row["budget_event_id"]))
        for row in v7_connection.execute(
            """
            SELECT attempt_number, status, error_code, budget_event_id
            FROM detail_attempt
            WHERE job_id = ? AND item_id = 'eligible-parse-error'
            ORDER BY attempt_number
            """,
            (active_job_id,),
        )
    ]
    assert attempts == [
        (1, "permanent_failure", "detail_parse_error", old_budget_id),
        (2, "reserved", None, int(retry_budget_id)),
    ]
    budgets = [
        (int(row["budget_event_id"]), int(row["units"]), str(row["outcome"]))
        for row in v7_connection.execute(
            """
            SELECT budget_event_id, units, outcome FROM budget_event
            WHERE budget_event_id IN (?, ?) ORDER BY budget_event_id
            """,
            (old_budget_id, retry_budget_id),
        )
    ]
    assert budgets == [
        (old_budget_id, 1, "completed"),
        (int(retry_budget_id), 1, "reserved"),
    ]
    assert sum(units for _, units, _ in budgets) == 2
    assert tuple(v7_connection.execute("PRAGMA foreign_key_check")) == ()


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
        assert get_schema_version(database) == LATEST_SCHEMA_VERSION == 15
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
    assert get_schema_version(v3_connection) == LATEST_SCHEMA_VERSION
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
        (8, "requeue_legacy_detail_parse_errors"),
        (9, "add_two_stage_selection_and_shortlist_refresh"),
        (10, "backfill_selection_profiles_and_restore_candidate_scan"),
        (11, "add_terminal_enrichment_repair_ledger"),
        (12, "add_device_profiles_and_purchase_goals"),
        (13, "add_research_drafts_and_query_probes"),
        (14, "add_normalized_offers_and_purchase_options"),
        (15, "allow_query_probe_search_gate_binding"),
    ]
    apply_migrations(v3_connection)
    assert v3_connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION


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
    assert connection.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION
    assert get_schema_version(connection) == LATEST_SCHEMA_VERSION == 15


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

    assert versions == [LATEST_SCHEMA_VERSION, LATEST_SCHEMA_VERSION]
    reopened = open_database(config.paths.database_path)
    try:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reopened.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert reopened.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == LATEST_SCHEMA_VERSION
        assert tuple(reopened.execute("PRAGMA foreign_key_check")) == ()
    finally:
        reopened.close()
