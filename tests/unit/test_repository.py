from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any, cast

import pytest

import xianyu_shopping_assistant.repository as repository_module
from xianyu_shopping_assistant.calibration import CalibrationSample, evaluate_keyword_sample
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, StopReason, TaskState
from xianyu_shopping_assistant.purchase import (
    ComponentType,
    ConstraintOperator,
    DeviceProfile,
    HardwareAttribute,
    HardwareConstraint,
    HardwarePreference,
    PreferenceStrength,
    PurchaseGoal,
)
from xianyu_shopping_assistant.repository import (
    ITEM_NOT_REDISCOVERED_LABEL,
    CandidateSnapshotChangedError,
    LegacySingleItemGoal,
    RepositoryError,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.selection import ProductContext, SelectionProfile
from xianyu_shopping_assistant.storage import initialize_database


@pytest.fixture
def repository(tmp_path: Path) -> Iterator[tuple[ResearchRepository, sqlite3.Connection, Path]]:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    try:
        yield ResearchRepository(connection), connection, config.paths.encrypted_session_path
    finally:
        connection.close()


def _fa506iv_device_profile(*, display_name: str = "FA506IV 内存") -> DeviceProfile:
    return DeviceProfile(
        profile_id="fa506iv-memory",
        display_name=display_name,
        device_model="ASUS FA506IV",
        component_type=ComponentType.MEMORY,
        attributes=(
            HardwareAttribute("memory.generation", "DDR4"),
            HardwareAttribute("memory.form_factor", "SO-DIMM"),
            HardwareAttribute("memory.jedec_speed_mt_s", 3200, "MT/s"),
            HardwareAttribute("memory.voltage_v", 1.2, "V"),
            HardwareAttribute("memory.ecc", False),
        ),
    )


def _fa506iv_purchase_goal() -> PurchaseGoal:
    return PurchaseGoal(
        component_type=ComponentType.MEMORY,
        target_quantity=2,
        total_budget_max_cents=60_000,
        hard_constraints=(
            HardwareConstraint("memory.generation", ConstraintOperator.EQUALS, "DDR4"),
            HardwareConstraint("memory.form_factor", ConstraintOperator.EQUALS, "SO-DIMM"),
            HardwareConstraint("memory.capacity_gb", ConstraintOperator.EQUALS, 16, "GB"),
            HardwareConstraint("memory.jedec_speed_mt_s", ConstraintOperator.EQUALS, 3200, "MT/s"),
            HardwareConstraint("memory.voltage_v", ConstraintOperator.EQUALS, 1.2, "V"),
            HardwareConstraint("memory.ecc", ConstraintOperator.EQUALS, False),
        ),
        preferences=(
            HardwarePreference(
                "memory.device_width",
                "x8",
                PreferenceStrength.NORMAL,
                max_premium_cents=2_000,
            ),
        ),
    )


def test_device_profile_upsert_is_versioned_idempotent_and_filterable(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    first_time = datetime(2026, 8, 5, 1, 0, tzinfo=UTC)
    second_time = first_time + timedelta(minutes=5)

    first = repo.upsert_device_profile(_fa506iv_device_profile(), now=first_time)
    replayed = repo.upsert_device_profile(_fa506iv_device_profile(), now=second_time)
    updated = repo.upsert_device_profile(
        _fa506iv_device_profile(display_name="天选 FA506IV 内存"),
        now=second_time,
    )

    assert (first.revision, first.created_at, first.updated_at) == (1, first_time, first_time)
    assert replayed == first
    assert updated.revision == 2
    assert updated.created_at == first_time
    assert updated.updated_at == second_time
    assert updated.profile.display_name == "天选 FA506IV 内存"
    assert repo.list_device_profiles(component_type=ComponentType.MEMORY) == (updated,)
    assert repo.list_device_profiles(component_type=ComponentType.STORAGE) == ()


def test_device_profile_read_rejects_tampered_canonical_payload(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    repo.upsert_device_profile(_fa506iv_device_profile(), now=datetime(2026, 8, 5, 1, 0, tzinfo=UTC))
    connection.execute("UPDATE device_profile SET profile_json = json_set(profile_json, '$.display_name', '篡改')")

    with pytest.raises(RepositoryError, match="完整性校验失败"):
        repo.list_device_profiles()


def test_purchase_goal_persistence_checks_hash_profile_and_replay(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 8, 5, 1, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(ResearchRequest(original_keyword="DDR4 3200 16G 笔记本内存"), now=now).job
    profile = repo.upsert_device_profile(_fa506iv_device_profile(), now=now)
    goal = _fa506iv_purchase_goal()

    saved = repo.save_purchase_goal(
        job.job_id,
        goal,
        source="explicit",
        device_profile_id=profile.profile.profile_id,
        now=now + timedelta(minutes=1),
    )
    replayed = repo.save_purchase_goal(
        job.job_id,
        goal,
        source="explicit",
        device_profile_id=profile.profile.profile_id,
        now=now + timedelta(minutes=2),
    )

    assert replayed == saved
    assert saved.goal == goal
    assert saved.goal_hash == goal.canonical_hash
    assert saved.source == "explicit"
    assert repo.get_purchase_goal(job.job_id) == saved
    assert repo.get_research_request(job.job_id) == ResearchRequest(original_keyword="DDR4 3200 16G 笔记本内存")
    assert (
        connection.execute("SELECT workflow_version FROM research_job WHERE job_id = ?", (job.job_id,)).fetchone()[0]
        == 2
    )


def test_purchase_goal_rejects_incompatible_device_profile(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 8, 5, 1, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(ResearchRequest(original_keyword="DDR4 笔记本内存"), now=now).job
    storage_profile = DeviceProfile(
        profile_id="fa506iv-storage",
        display_name="FA506IV 存储",
        device_model="ASUS FA506IV",
        component_type=ComponentType.STORAGE,
        attributes=(HardwareAttribute("storage.interface", "PCIe"),),
    )
    repo.upsert_device_profile(storage_profile, now=now)

    with pytest.raises(RepositoryError, match="部件类型不一致"):
        repo.save_purchase_goal(
            job.job_id,
            _fa506iv_purchase_goal(),
            source="explicit",
            device_profile_id=storage_profile.profile_id,
            now=now,
        )


def test_legacy_purchase_goal_is_read_only_single_item_projection(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 8, 5, 1, 0, tzinfo=UTC)
    profile = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=("近乎全新",),
        accepted_credit_levels=("极好", "优秀"),
    )
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米 Pad 7S Pro 12+256"),
        selection_profile=profile,
        now=now,
    ).job
    connection.execute(
        """
        UPDATE research_job
        SET state = 'completed', coverage_state = 'complete', finished_at = ?, updated_at = ?
        WHERE job_id = ?
        """,
        (now.isoformat(timespec="milliseconds"), now.isoformat(timespec="milliseconds"), job.job_id),
    )

    result = repo.get_purchase_goal(job.job_id)

    assert result.source == "legacy"
    assert isinstance(result.goal, LegacySingleItemGoal)
    assert result.goal.target_quantity == 1
    assert result.goal.selection_profile == profile
    assert result.goal_hash == result.goal.canonical_hash
    assert connection.execute("SELECT count(*) FROM purchase_goal").fetchone()[0] == 0
    assert repo.get_job(job.job_id).workflow_version == 1  # type: ignore[union-attr]


def _accepted_memory_probe(keyword: str, goal: PurchaseGoal):
    samples = tuple(
        CalibrationSample(
            item_id=f"{keyword}-{index}",
            title="三星 DDR4 3200 16G 笔记本内存 SO-DIMM",
        )
        for index in range(3)
    )
    return evaluate_keyword_sample(keyword, goal, samples)


def test_research_draft_preserves_natural_request_explicit_keyword_and_goal(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 8, 5, 2, 0, tzinfo=UTC)
    profile = repo.upsert_device_profile(_fa506iv_device_profile(), now=now)
    goal = _fa506iv_purchase_goal()

    draft = repo.create_research_draft(
        "给 FA506IV 买两条 16GB 内存，总预算 600 元",
        goal,
        explicit_keyword="16X2",
        device_profile_id=profile.profile.profile_id,
        now=now,
    )

    assert draft.request_text == "给 FA506IV 买两条 16GB 内存，总预算 600 元"
    assert draft.explicit_keyword == "16X2"
    assert draft.purchase_goal == goal
    assert draft.component_type is ComponentType.MEMORY
    assert draft.state == "draft"
    assert (draft.attempt_count, draft.accepted_count, draft.job_id) == (0, 0, None)
    assert repo.get_research_draft(draft.draft_id) == draft


def test_query_probe_three_failures_end_draft_without_formal_job(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 8, 5, 2, 0, tzinfo=UTC)
    goal = _fa506iv_purchase_goal()
    draft = repo.create_research_draft("购买笔记本内存", goal, now=now)

    for attempt in range(1, 4):
        keyword = f"错误词-{attempt}"
        probe = repo.begin_query_probe(draft.draft_id, keyword, now=now + timedelta(minutes=attempt))
        decision = evaluate_keyword_sample(keyword, goal, ())
        settled = repo.complete_query_probe(
            probe.probe_id,
            decision,
            source="network_response",
            parsed_snapshot={"items": []},
            fetched_at=now + timedelta(minutes=attempt),
            now=now + timedelta(minutes=attempt, seconds=1),
        )
        assert settled.status == "rejected"

    finished = repo.get_research_draft(draft.draft_id)
    assert finished is not None
    assert (finished.state, finished.attempt_count, finished.accepted_count) == ("needs_user_input", 3, 0)
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 0
    with pytest.raises(RepositoryError, match="当前不能开始"):
        repo.begin_query_probe(draft.draft_id, "第四次", now=now + timedelta(minutes=5))


def test_purchase_job_uses_only_keywords_that_passed_calibration(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 8, 8, 1, 10, tzinfo=UTC)
    goal = _fa506iv_purchase_goal()
    draft = repo.create_research_draft(
        "给 FA506IV 买两条 16GB 内存",
        goal,
        explicit_keyword="16X2",
        now=now,
    )
    rejected_keyword = "16X2"
    rejected_samples = tuple(
        CalibrationSample(
            item_id=f"desktop-{index}",
            title="三星 DDR4 3200 16GB 台式机内存 DIMM",
        )
        for index in range(6)
    )
    rejected_probe = repo.begin_query_probe(draft.draft_id, rejected_keyword, now=now)
    repo.complete_query_probe(
        rejected_probe.probe_id,
        evaluate_keyword_sample(rejected_keyword, goal, rejected_samples),
        source="network_response",
        parsed_snapshot={"items": []},
        fetched_at=now,
        now=now,
    )

    accepted_keyword = "DDR4 3200 16G 笔记本内存"
    accepted_at = now + timedelta(minutes=1)
    accepted_probe = repo.begin_query_probe(draft.draft_id, accepted_keyword, now=accepted_at)
    repo.complete_query_probe(
        accepted_probe.probe_id,
        _accepted_memory_probe(accepted_keyword, goal),
        source="network_response",
        parsed_snapshot={"items": [{"item_id": "accepted"}]},
        fetched_at=accepted_at,
        now=accepted_at,
    )

    created = repo.create_or_reuse_purchase_job(
        ResearchRequest(original_keyword=accepted_keyword),
        goal,
        draft_id=draft.draft_id,
        now=accepted_at,
    )
    stored_keywords = tuple(
        str(row["keyword"])
        for row in connection.execute(
            "SELECT keyword FROM query_variant WHERE job_id = ? ORDER BY position",
            (created.job.job_id,),
        )
    )

    assert created.reused is False
    assert stored_keywords == (accepted_keyword,)
    assert rejected_keyword not in stored_keywords


def test_query_probe_rejects_third_accepted_keyword_before_navigation(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 8, 5, 2, 0, tzinfo=UTC)
    goal = _fa506iv_purchase_goal()
    draft = repo.create_research_draft("购买笔记本内存", goal, now=now)

    for attempt, keyword in enumerate(("DDR4 3200 16G 笔记本内存", "三星 DDR4 3200 16G SODIMM"), start=1):
        probe = repo.begin_query_probe(draft.draft_id, keyword, now=now + timedelta(minutes=attempt))
        repo.complete_query_probe(
            probe.probe_id,
            _accepted_memory_probe(keyword, goal),
            source="network_response",
            parsed_snapshot={"items": [{"item_id": f"accepted-{attempt}"}]},
            fetched_at=now + timedelta(minutes=attempt),
            now=now + timedelta(minutes=attempt, seconds=1),
        )

    ready = repo.get_research_draft(draft.draft_id)
    assert ready is not None
    assert (ready.state, ready.attempt_count, ready.accepted_count) == ("ready", 2, 2)
    with pytest.raises(RepositoryError, match="最多保留两个"):
        repo.begin_query_probe(draft.draft_id, "第三个正确词", now=now + timedelta(minutes=3))


def test_query_probe_completion_is_idempotent_for_same_snapshot_and_decision(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 8, 5, 2, 0, tzinfo=UTC)
    goal = _fa506iv_purchase_goal()
    draft = repo.create_research_draft("购买笔记本内存", goal, now=now)
    keyword = "DDR4 3200 16G 笔记本内存"
    probe = repo.begin_query_probe(draft.draft_id, keyword, now=now)
    decision = _accepted_memory_probe(keyword, goal)
    snapshot = {"items": [{"item_id": "one"}]}

    first = repo.complete_query_probe(
        probe.probe_id,
        decision,
        source="dom_fallback",
        parsed_snapshot=snapshot,
        fetched_at=now,
        now=now,
    )
    replayed = repo.complete_query_probe(
        probe.probe_id,
        decision,
        source="dom_fallback",
        parsed_snapshot=snapshot,
        fetched_at=now + timedelta(minutes=1),
        now=now + timedelta(minutes=1),
    )

    assert replayed == first
    assert repo.get_research_draft(draft.draft_id).accepted_count == 1  # type: ignore[union-attr]
    assert repo.list_query_probes(draft.draft_id) == (first,)


def test_research_draft_expiry_blocks_query_probe_without_navigation_slot(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 8, 5, 2, 0, tzinfo=UTC)
    draft = repo.create_research_draft(
        "购买笔记本内存",
        _fa506iv_purchase_goal(),
        now=now,
        ttl=timedelta(minutes=1),
    )

    with pytest.raises(RepositoryError, match="已过期"):
        repo.begin_query_probe(draft.draft_id, "DDR4 笔记本内存", now=now + timedelta(minutes=1))
    expired = repo.get_research_draft(draft.draft_id)
    assert expired is not None
    assert (expired.state, expired.attempt_count) == ("expired", 0)


def _insert_repository_search_page(
    connection: sqlite3.Connection,
    *,
    query_id: int,
    page_number: int,
    fetched_at: datetime,
    raw_item_count: int,
    platform_item_count: int | None,
    source: str = "network_response",
) -> int:
    page_id = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, platform_item_count, source, parsed_snapshot_json,
            fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?)
        """,
        (
            query_id,
            page_number,
            f"{query_id * 1_000 + page_number:064x}",
            raw_item_count,
            raw_item_count,
            platform_item_count,
            source,
            fetched_at.isoformat(timespec="milliseconds"),
        ),
    ).lastrowid
    assert page_id is not None
    return int(page_id)


def _insert_repository_item_snapshot(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    item_id: str,
    captured_at: datetime,
    list_position: int,
    title: str | None,
    price_cents: int | None,
    original_price_cents: int | None = None,
    region: str | None = None,
    thumbnail_url: str | None = None,
    list_snapshot: object | None = None,
) -> None:
    timestamp = captured_at.isoformat(timespec="milliseconds")
    connection.execute(
        """
        INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at)
        VALUES (?, ?, ?)
        """,
        (item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, original_price_cents, region, thumbnail_url,
            content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            query_id,
            page_id,
            item_id,
            timestamp,
            list_position,
            title,
            price_cents,
            original_price_cents,
            region,
            thumbnail_url,
            "f" * 64,
            json.dumps({} if list_snapshot is None else list_snapshot, ensure_ascii=False),
        ),
    )


def _assert_job_scoped_snapshot_query_plan(connection: sqlite3.Connection, statement: str) -> None:
    details = tuple(str(row["detail"]) for row in connection.execute("EXPLAIN QUERY PLAN " + statement))

    assert (
        sum("SEARCH snapshot USING INDEX item_snapshot_job_item_latest (job_id=?)" in detail for detail in details) >= 2
    )
    assert not any("SCAN snapshot USING INDEX item_snapshot_job_item_latest" in detail for detail in details)
    assert not any("json_tree" in detail or "SCAN node VIRTUAL TABLE" in detail for detail in details)


def test_first_page_snapshot_returns_none_before_first_page(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米 Pad 7S Pro 12+256"),
        now=datetime(2026, 7, 15, 1, 0, tzinfo=UTC),
    ).job

    assert repo.get_first_page_snapshot(job.job_id) is None


def test_first_page_snapshot_returns_empty_record_for_committed_empty_page(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    fetched_at = datetime(2026, 7, 15, 1, 5, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米 Pad 7S Pro 12+256"),
        now=fetched_at,
    ).job
    query = repo.get_query_checkpoints(job.job_id)[0]
    page_id = _insert_repository_search_page(
        connection,
        query_id=query.query_id,
        page_number=1,
        fetched_at=fetched_at,
        raw_item_count=0,
        platform_item_count=0,
        source="dom_fallback",
    )

    snapshot = repo.get_first_page_snapshot(job.job_id)

    assert snapshot is not None
    assert snapshot.job_id == job.job_id
    assert snapshot.query_id == query.query_id
    assert snapshot.keyword == "小米 Pad 7S Pro 12+256"
    assert snapshot.page_id == page_id
    assert snapshot.fetched_at == fetched_at
    assert snapshot.source == "dom_fallback"
    assert snapshot.raw_item_count == 0
    assert snapshot.platform_item_count == 0
    assert snapshot.items == ()


def test_first_page_snapshot_strictly_restores_original_query_items(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    fetched_at = datetime(2026, 7, 15, 1, 10, 12, 345000, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米 Pad 7S Pro 12+256"),
        now=fetched_at,
    ).job
    query = repo.get_query_checkpoints(job.job_id)[0]
    page_id = _insert_repository_search_page(
        connection,
        query_id=query.query_id,
        page_number=1,
        fetched_at=fetched_at,
        raw_item_count=2,
        platform_item_count=137,
    )
    _insert_repository_item_snapshot(
        connection,
        job_id=job.job_id,
        query_id=query.query_id,
        page_id=page_id,
        item_id="item-position-9",
        captured_at=fetched_at,
        list_position=9,
        title=None,
        price_cents=None,
        list_snapshot={"来源": "首屏", "nested": {"verified": True}},
    )
    _insert_repository_item_snapshot(
        connection,
        job_id=job.job_id,
        query_id=query.query_id,
        page_id=page_id,
        item_id="item-position-2",
        captured_at=fetched_at,
        list_position=2,
        title="小米 Pad 7S Pro 12+256 银色",
        price_cents=239_900,
        original_price_cents=329_900,
        region="杭州",
        thumbnail_url="https://gw.alicdn.com/example.jpg",
        list_snapshot={"来源": "首屏", "gift": "键盘"},
    )

    snapshot = repo.get_first_page_snapshot(job.job_id)

    assert snapshot is not None
    assert snapshot.fetched_at == fetched_at
    assert snapshot.source == "network_response"
    assert snapshot.raw_item_count == 2
    assert snapshot.platform_item_count == 137
    assert [item.item_id for item in snapshot.items] == ["item-position-2", "item-position-9"]
    complete, nullable = snapshot.items
    assert (
        complete.title,
        complete.price_cents,
        complete.original_price_cents,
        complete.region,
        complete.thumbnail_url,
        complete.raw_position,
        complete.first_position,
    ) == (
        "小米 Pad 7S Pro 12+256 银色",
        239_900,
        329_900,
        "杭州",
        "https://gw.alicdn.com/example.jpg",
        2,
        2,
    )
    assert complete.list_snapshot == {"来源": "首屏", "gift": "键盘"}
    assert nullable.title is None
    assert nullable.price_cents is None
    assert nullable.original_price_cents is None
    assert nullable.region is None
    assert nullable.thumbnail_url is None
    assert nullable.raw_position == nullable.first_position == 9
    assert nullable.list_snapshot == {"来源": "首屏", "nested": {"verified": True}}


def test_first_page_snapshot_ignores_alias_and_later_pages(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    fetched_at = datetime(2026, 7, 15, 1, 20, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米pad7S Pro 12+256",
            alias_keyword="小米平板 7S Pro 12GB 256GB",
        ),
        now=fetched_at,
    ).job
    original_query, alias_query = repo.get_query_checkpoints(job.job_id)
    original_first_page_id = _insert_repository_search_page(
        connection,
        query_id=original_query.query_id,
        page_number=1,
        fetched_at=fetched_at,
        raw_item_count=1,
        platform_item_count=80,
    )
    original_second_page_id = _insert_repository_search_page(
        connection,
        query_id=original_query.query_id,
        page_number=2,
        fetched_at=fetched_at + timedelta(minutes=1),
        raw_item_count=1,
        platform_item_count=80,
    )
    alias_first_page_id = _insert_repository_search_page(
        connection,
        query_id=alias_query.query_id,
        page_number=1,
        fetched_at=fetched_at + timedelta(minutes=2),
        raw_item_count=1,
        platform_item_count=120,
    )
    for query_id, page_id, item_id in (
        (original_query.query_id, original_first_page_id, "original-first"),
        (original_query.query_id, original_second_page_id, "original-second"),
        (alias_query.query_id, alias_first_page_id, "alias-first"),
    ):
        _insert_repository_item_snapshot(
            connection,
            job_id=job.job_id,
            query_id=query_id,
            page_id=page_id,
            item_id=item_id,
            captured_at=fetched_at,
            list_position=1,
            title=item_id,
            price_cents=230_000,
            list_snapshot={"item": item_id},
        )

    snapshot = repo.get_first_page_snapshot(job.job_id)

    assert snapshot is not None
    assert snapshot.query_id == original_query.query_id
    assert snapshot.keyword == "小米pad7S Pro 12+256"
    assert snapshot.page_id == original_first_page_id
    assert [item.item_id for item in snapshot.items] == ["original-first"]


def test_first_page_snapshot_rejects_non_object_item_evidence(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    fetched_at = datetime(2026, 7, 15, 1, 30, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="首屏异常证据"),
        now=fetched_at,
    ).job
    query = repo.get_query_checkpoints(job.job_id)[0]
    page_id = _insert_repository_search_page(
        connection,
        query_id=query.query_id,
        page_number=1,
        fetched_at=fetched_at,
        raw_item_count=1,
        platform_item_count=None,
    )
    _insert_repository_item_snapshot(
        connection,
        job_id=job.job_id,
        query_id=query.query_id,
        page_id=page_id,
        item_id="invalid-list-snapshot",
        captured_at=fetched_at,
        list_position=1,
        title="异常证据商品",
        price_cents=200_000,
        list_snapshot=["不是对象"],
    )

    with pytest.raises(RepositoryError, match="列表快照必须是 JSON 对象"):
        repo.get_first_page_snapshot(job.job_id)


def test_repository_stable_and_selection_scan_queries_are_job_scoped(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 6, 30, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米 Pad 7S Pro 12+256"),
        now=now,
    ).job
    job = repo.compare_and_set_job_state(
        job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=job.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        now=now,
    )
    job = repo.compare_and_set_job_state(
        job.job_id,
        expected_state=TaskState.COLLECTING_SEARCH,
        expected_revision=job.revision,
        target_state=TaskState.COLLECTING_DETAILS,
        now=now,
    )
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        repo.update_selection_profile(
            job.job_id,
            SelectionProfile.from_explicit(max_price_cents=250_000),
            now=now + timedelta(minutes=1),
        )
        job = repo.get_job(job.job_id)
        assert job is not None
        job = repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.COLLECTING_DETAILS,
            expected_revision=job.revision,
            target_state=TaskState.AWAITING_SHORTLIST,
            now=now + timedelta(minutes=2),
        )
        assert repo.list_candidates(job.job_id, order_by="stable").total == 0
    finally:
        connection.set_trace_callback(None)

    snapshot_queries = tuple(
        statement for statement in statements if "WITH latest_item_snapshot_evidence AS" in statement
    )
    assert len(snapshot_queries) == 2
    stable_query = next(
        statement
        for statement in snapshot_queries
        if "COALESCE(effective.effective_title, snapshot.title)" in statement
    )
    selection_scan_query = next(
        statement for statement in snapshot_queries if "snapshot.original_price_cents" in statement
    )
    _assert_job_scoped_snapshot_query_plan(connection, stable_query)
    _assert_job_scoped_snapshot_query_plan(connection, selection_scan_query)


def test_create_preserves_original_keyword_and_reuses_normalized_request(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    request = ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        requirement="  成色好   无维修  ",
        exclude_terms=("配件", "求购", "维修", "租赁"),
    )

    created = repo.create_or_reuse_job(request, now=now)
    repeated = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7sPRO12+256",
            alias_keyword="小米 7S Pro 12+256",
            requirement="成色好 无维修",
            exclude_terms=("租赁", "维修", "求购", "配件"),
        ),
        now=now + timedelta(minutes=9),
    )

    assert created.reused is False
    assert repeated.reused is True
    assert repeated.job.job_id == created.job.job_id
    assert repeated.job.cache_reused is True
    assert (created.job.revision, repeated.job.revision) == (0, 0)
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1
    queries = repo.get_query_checkpoints(created.job.job_id)
    assert [(query.position, query.keyword) for query in queries] == [
        (1, "小米7sPRO12+256"),
        (2, "小米 7S Pro 12+256"),
    ]
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0

    different_platform_keyword = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7spro12+256",
            alias_keyword="小米 7s pro 12+256",
            requirement="成色好 无维修",
            exclude_terms=("租赁", "维修", "求购", "配件"),
        ),
        now=now + timedelta(minutes=1),
    )
    assert different_platform_keyword.reused is False
    assert different_platform_keyword.job.job_id != created.job.job_id
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2

    cancelled_request = ResearchRequest(original_keyword="取消后缓存")
    cancelled_created = repo.create_or_reuse_job(cancelled_request, now=now).job
    repo.cancel_job(cancelled_created.job_id, now=now)
    cancelled_reused = repo.create_or_reuse_job(cancelled_request, now=now + timedelta(minutes=1))
    assert cancelled_reused.reused is True
    assert cancelled_reused.job.job_id == cancelled_created.job_id
    assert cancelled_reused.job.state is TaskState.CANCELLED

    failed_request = ResearchRequest(original_keyword="失败后缓存")
    failed_created = repo.create_or_reuse_job(failed_request, now=now).job
    repo.compare_and_set_job_state(
        failed_created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=failed_created.revision,
        target_state=TaskState.FAILED,
        now=now,
    )
    failed_reused = repo.create_or_reuse_job(failed_request, now=now + timedelta(minutes=1))
    assert failed_reused.reused is True
    assert failed_reused.job.job_id == failed_created.job_id
    assert failed_reused.job.state is TaskState.FAILED


def test_initial_selection_profile_keeps_request_include_terms_separate_from_gifts(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 7, 13, 7, 0, tzinfo=UTC)
    created = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米 Pad 7S Pro 12+256",
            include_terms=("平板本体", "国行"),
        ),
        now=now,
    ).job

    initial = repo.ensure_selection_profile(created.job_id, now=now)

    assert set(repo.get_research_request(created.job_id).include_terms) == {"平板本体", "国行"}
    assert initial.source == "initial"
    assert initial.profile.gift_terms == ()

    explicit = SelectionProfile.from_explicit(gift_terms=("原装键盘", "触控笔"))
    refined = repo.update_selection_profile(created.job_id, explicit, now=now + timedelta(minutes=1))

    assert refined.source == "refined"
    assert refined.profile.gift_terms == ("原装键盘", "触控笔")


def test_create_with_explicit_selection_profile_is_atomic_and_auditable(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 7, 30, tzinfo=UTC)
    request = ResearchRequest(
        original_keyword="小米 Pad 7S Pro 12+256",
        include_terms=("平板本体",),
    )
    profile = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        gift_terms=("原装键盘", "触控笔"),
    )

    created = repo.create_or_reuse_job(request, selection_profile=profile, now=now)
    stored = repo.get_selection_profile(created.job.job_id)

    assert created.reused is False
    assert created.job.revision == 0
    assert stored is not None
    assert (stored.revision, stored.source, stored.profile_hash) == (1, "refined", profile.canonical_hash)
    assert stored.profile == profile
    assert repo.get_research_request(created.job.job_id).include_terms == ("平板本体",)
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0


def test_explicit_replay_promotes_ambiguous_legacy_profile_without_changing_request_or_navigation(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 7, 45, tzinfo=UTC)
    request = ResearchRequest(
        original_keyword="小米 Pad 7S Pro 12+256",
        include_terms=("原装键盘",),
    )
    created = repo.create_or_reuse_job(request, now=now).job
    legacy_profile = SelectionProfile.from_explicit(gift_terms=request.include_terms)
    connection.execute(
        """
        UPDATE selection_profile
        SET profile_hash = ?, profile_json = ?, source = 'initial'
        WHERE job_id = ?
        """,
        (legacy_profile.canonical_hash, legacy_profile.canonical_json, created.job_id),
    )
    identity_before = tuple(
        connection.execute(
            """
            SELECT normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
            (created.job_id,),
        ).fetchone()
    )

    replayed = repo.create_or_reuse_job(
        request,
        selection_profile=legacy_profile,
        now=now + timedelta(minutes=1),
    )
    stored = repo.get_selection_profile(created.job_id)

    assert replayed.reused is True
    assert stored is not None
    assert (stored.revision, stored.source, stored.profile_hash) == (2, "refined", legacy_profile.canonical_hash)
    assert (
        tuple(
            connection.execute(
                "SELECT normalized_request_hash, requirement_json FROM research_job WHERE job_id = ?",
                (created.job_id,),
            ).fetchone()
        )
        == identity_before
    )
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0


def test_cached_explicit_profile_update_rolls_back_when_target_holds_platform_gate(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 7, 50, tzinfo=UTC)
    timestamp = now.isoformat(timespec="milliseconds")
    request = ResearchRequest(original_keyword="平台门控原子档案")
    created = repo.create_or_reuse_job(request, now=now).job
    before = repo.get_selection_profile(created.job_id)
    assert before is not None
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = 'selection-profile-gate',
            active_operation_kind = 'search', active_operation_phase = 'reserved',
            active_job_id = ?, active_acquired_at = ?, active_called_at = NULL,
            updated_at = ?
        WHERE singleton_id = 1
        """,
        (created.job_id, timestamp, timestamp),
    )

    with pytest.raises(RepositoryError, match="平台操作进行中"):
        repo.create_or_reuse_job(
            request,
            selection_profile=SelectionProfile.from_explicit(gift_terms=("触控笔",)),
            now=now + timedelta(seconds=1),
        )

    after_job = repo.get_job(created.job_id)
    after_profile = repo.get_selection_profile(created.job_id)
    assert after_job is not None
    assert after_job.cache_reused is False
    assert after_job.revision == created.revision
    assert after_profile == before
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0


def test_refined_selection_profile_preserves_request_identity_and_reorders_only_local_detail_queue(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 8, 0, tzinfo=UTC)
    created = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米pad7S Pro 12+256"),
        now=now,
    ).job
    query_id = repo.get_query_checkpoints(created.job_id)[0].query_id
    before = connection.execute(
        """
        SELECT normalized_request_hash, requirement_json, revision
        FROM research_job WHERE job_id = ?
        """,
        (created.job_id,),
    ).fetchone()
    assert before is not None

    items = (
        ("relevant-budget", "relevant", "小米 Pad 7S Pro 12+256 近乎全新", 230_000),
        (
            "relevant-accessory-defect",
            "relevant",
            "小米 Pad 7S Pro 12+256 本体无磕碰，保护壳有明显划痕",
            225_000,
        ),
        ("uncertain-budget", "uncertain", "小米平板 12+256 成色很好", 240_000),
        ("relevant-expensive", "relevant", "小米 Pad 7S Pro 12+256", 260_000),
        ("relevant-defect", "relevant", "小米 Pad 7S Pro 12+256 边框磕碰", 220_000),
        ("relevant-unknown", "relevant", "小米 Pad 7S Pro 12+256", None),
    )
    for position, (item_id, relevance, title, price_cents) in enumerate(items, start=1):
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, now.isoformat(timespec="milliseconds"), now.isoformat(timespec="milliseconds")),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                created.job_id,
                item_id,
                query_id,
                relevance,
                now.isoformat(timespec="milliseconds"),
                now.isoformat(timespec="milliseconds"),
            ),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, content_hash, list_snapshot_json
            )
            SELECT ?, ?, page.page_id, ?, ?, ?, ?, ?, ?, ?
            FROM (
                SELECT page_id FROM search_page WHERE query_id = ? LIMIT 1
            ) page
            """,
            (
                created.job_id,
                query_id,
                item_id,
                now.isoformat(timespec="milliseconds"),
                position,
                title,
                0 if price_cents is None else price_cents,
                f"{position:064x}",
                json.dumps(
                    {"item_id": item_id, "title": title, "price_cents": price_cents},
                    ensure_ascii=False,
                ),
                query_id,
            ),
        )

    # 本测试不需要真实搜索页外键，直接补一个最小冻结页面后重建列表快照。
    if connection.execute("SELECT count(*) FROM item_snapshot WHERE job_id = ?", (created.job_id,)).fetchone()[0] == 0:
        page_id = connection.execute(
            """
            INSERT INTO search_page(
                query_id, page_number, content_fingerprint, raw_item_count,
                new_item_count, source, parsed_snapshot_json, fetched_at
            ) VALUES (?, 1, ?, 6, 6, 'network_response', '{}', ?)
            """,
            (query_id, "f" * 64, now.isoformat(timespec="milliseconds")),
        ).lastrowid
        assert page_id is not None
        for position, (item_id, _relevance, title, price_cents) in enumerate(items, start=1):
            connection.execute(
                """
                INSERT INTO item_snapshot(
                    job_id, query_id, page_id, item_id, captured_at, list_position,
                    title, price_cents, content_hash, list_snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created.job_id,
                    query_id,
                    int(page_id),
                    item_id,
                    now.isoformat(timespec="milliseconds"),
                    position,
                    title,
                    price_cents,
                    f"{position:064x}",
                    json.dumps({"item_id": item_id, "title": title}, ensure_ascii=False),
                ),
            )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'collecting_details', coverage_state = 'collecting', revision = revision + 1
        WHERE job_id = ?
        """,
        (created.job_id,),
    )

    profile = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=("95 新", "近乎全新"),
        defect_terms=("磕碰", "掉漆", "明显划痕"),
        accepted_credit_levels=("良好", "优秀", "极好"),
        gift_terms=("原装键盘", "触控笔", "保护壳"),
    )
    updated = repo.update_selection_profile(created.job_id, profile, now=now + timedelta(minutes=1))
    after = connection.execute(
        """
        SELECT normalized_request_hash, requirement_json, revision
        FROM research_job WHERE job_id = ?
        """,
        (created.job_id,),
    ).fetchone()
    assert after is not None

    assert updated.profile_hash == profile.canonical_hash
    assert updated.source == "refined"
    assert tuple(after)[:2] == tuple(before)[:2]
    assert int(after["revision"]) == int(before["revision"]) + 2
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    rows = [
        tuple(row)
        for row in connection.execute(
            """
            SELECT item_id, detail_selected, detail_selection_reason, detail_priority,
                   detail_status
            FROM research_item WHERE job_id = ?
            ORDER BY detail_priority, item_id
            """,
            (created.job_id,),
        )
    ]
    assert rows == [
        ("relevant-accessory-defect", 1, "relevant_in_budget", 0, "pending"),
        ("relevant-budget", 1, "relevant_in_budget", 0, "pending"),
        ("uncertain-budget", 1, "uncertain_in_budget", 1, "pending"),
        ("relevant-unknown", 1, "relevant_insufficient_evidence", 2, "pending"),
        ("relevant-defect", 0, "explicit_defect", 100, "not_applicable"),
        ("relevant-expensive", 0, "price_above_maximum", 100, "not_applicable"),
    ]
    accessory_evidence = json.loads(
        str(
            connection.execute(
                """
                SELECT selection_evidence_json FROM research_item
                WHERE job_id = ? AND item_id = 'relevant-accessory-defect'
                """,
                (created.job_id,),
            ).fetchone()[0]
        )
    )
    assert accessory_evidence["selected"] is True
    assert any(value.startswith("accessory_defect=") for value in accessory_evidence["evidence"])

    revision_before_repeat = int(after["revision"])
    repeated = repo.update_selection_profile(created.job_id, profile, now=now + timedelta(minutes=2))
    assert repeated == updated
    assert repo.get_job(created.job_id).revision == revision_before_repeat  # type: ignore[union-attr]


def test_refined_selection_profile_recomputes_existing_detail_signals_without_navigation(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 9, 0, tzinfo=UTC)
    timestamp = now.isoformat(timespec="milliseconds")
    created = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米pad7S Pro 12+256"),
        now=now,
    ).job
    query_id = repo.get_query_checkpoints(created.job_id)[0].query_id
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('collected-item', ?, ?)",
        (timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            detail_signals_json, first_seen_at, last_seen_at
        ) VALUES (?, 'collected-item', ?, 'relevant', 'succeeded', '{}', ?, ?)
        """,
        (created.job_id, query_id, timestamp, timestamp),
    )
    budget_event_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES ('existing-detail-budget', ?, 'detail', ?, ?, 'completed', 0)
        """,
        (created.job_id, timestamp, timestamp),
    ).lastrowid
    assert budget_event_id is not None
    attempt_id = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, 'collected-item', ?, 1, 'succeeded', ?, ?, ?)
        """,
        (created.job_id, int(budget_event_id), timestamp, timestamp, timestamp),
    ).lastrowid
    assert attempt_id is not None
    detail_snapshot = {
        "seller": {
            "public_metrics": {
                "zhima_level": "芝麻信用一般",
            }
        }
    }
    connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, collected_at, title, price_cents,
            description, condition_text, detail_snapshot_json
        ) VALUES (?, 'collected-item', ?, ?, ?, 230000, ?, ?, ?)
        """,
        (
            created.job_id,
            int(attempt_id),
            timestamp,
            "小米 Pad 7S Pro 12+256 近乎全新",
            "边框有磕碰，原装键盘随机器赠送；键盘有掉漆。",
            "95 新",
            json.dumps(detail_snapshot, ensure_ascii=False, sort_keys=True),
        ),
    )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'collecting_details', coverage_state = 'collecting', revision = revision + 1
        WHERE job_id = ?
        """,
        (created.job_id,),
    )
    identity_before = tuple(
        connection.execute(
            """
            SELECT normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
            (created.job_id,),
        ).fetchone()
    )
    budget_before = tuple(
        tuple(row)
        for row in connection.execute(
            """
            SELECT budget_event_id, reservation_id, navigation_kind, reserved_at,
                   platform_called_at, outcome, job_revision
            FROM budget_event ORDER BY budget_event_id
            """
        )
    )
    profile = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=("95 新", "近乎全新"),
        defect_terms=("磕碰", "掉漆"),
        accepted_credit_levels=("良好", "优秀", "极好"),
        gift_terms=("原装键盘", "触控笔"),
    )
    updated_at = now + timedelta(minutes=1)

    updated = repo.update_selection_profile(created.job_id, profile, now=updated_at)

    signals = json.loads(
        str(
            connection.execute(
                "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'collected-item'",
                (created.job_id,),
            ).fetchone()[0]
        )
    )
    assert updated.revision == 2
    assert signals["profile_hash"] == profile.canonical_hash
    assert signals["profile_revision"] == updated.revision
    assert signals["profile_source"] == "refined"
    assert signals["calculation_source"] == "local_profile_recompute"
    assert signals["computed_at"] == updated_at.isoformat(timespec="milliseconds")
    assert {flag["term"] for flag in signals["condition_flags"]} == {"95 新", "近乎全新"}
    assert {flag["term"] for flag in signals["defect_flags"]} == {"磕碰"}
    assert {flag["term"] for flag in signals["accessory_defect_flags"]} == {"掉漆"}
    assert signals["uncertain_defect_flags"] == []
    assert signals["credit_level"] == "一般"
    assert signals["credit_accepted"] is False
    assert {(claim["term"], claim["disposition"]) for claim in signals["gift_claims"]} == {("原装键盘", "included")}
    assert (
        tuple(
            connection.execute(
                """
            SELECT normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
                (created.job_id,),
            ).fetchone()
        )
        == identity_before
    )
    assert (
        tuple(
            tuple(row)
            for row in connection.execute(
                """
            SELECT budget_event_id, reservation_id, navigation_kind, reserved_at,
                   platform_called_at, outcome, job_revision
            FROM budget_event ORDER BY budget_event_id
            """
            )
        )
        == budget_before
    )

    revision_before_repeat = repo.get_job(created.job_id).revision  # type: ignore[union-attr]
    repeated = repo.update_selection_profile(created.job_id, profile, now=now + timedelta(minutes=2))
    repeated_signals = connection.execute(
        "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'collected-item'",
        (created.job_id,),
    ).fetchone()[0]
    assert repeated == updated
    assert repeated_signals == json.dumps(signals, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert repo.get_job(created.job_id).revision == revision_before_repeat  # type: ignore[union-attr]

    connection.execute(
        """
        UPDATE research_item
        SET detail_signals_json = '{"near_new_flags":[]}'
        WHERE job_id = ? AND item_id = 'collected-item'
        """,
        (created.job_id,),
    )
    job_before_repair = repo.get_job(created.job_id)
    assert job_before_repair is not None

    repaired = repo.update_selection_profile(created.job_id, profile, now=now + timedelta(minutes=3))

    job_after_repair = repo.get_job(created.job_id)
    assert repaired == updated
    assert job_after_repair is not None
    assert job_after_repair.revision == job_before_repair.revision + 1
    assert job_after_repair.updated_at == now + timedelta(minutes=3)
    repaired_signals = connection.execute(
        "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'collected-item'",
        (created.job_id,),
    ).fetchone()[0]
    assert json.loads(str(repaired_signals))["computed_at"] == (now + timedelta(minutes=3)).isoformat(
        timespec="milliseconds"
    )
    assert (
        tuple(
            connection.execute(
                "SELECT normalized_request_hash, requirement_json FROM research_job WHERE job_id = ?",
                (created.job_id,),
            ).fetchone()
        )
        == identity_before
    )
    assert (
        tuple(
            tuple(row)
            for row in connection.execute(
                """
            SELECT budget_event_id, reservation_id, navigation_kind, reserved_at,
                   platform_called_at, outcome, job_revision
            FROM budget_event ORDER BY budget_event_id
            """
            )
        )
        == budget_before
    )

    repaired_again = repo.update_selection_profile(created.job_id, profile, now=now + timedelta(minutes=4))
    assert repaired_again == updated
    assert repo.get_job(created.job_id) == job_after_repair
    assert (
        connection.execute(
            "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'collected-item'",
            (created.job_id,),
        ).fetchone()[0]
        == repaired_signals
    )


def test_profile_update_reclassifies_existing_items_and_revokes_only_confirmed_hard_failures(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 14, 10, 0, tzinfo=UTC)
    timestamp = now.isoformat(timespec="milliseconds")
    request = ResearchRequest(
        original_keyword="小米pad7S Pro 12+256",
        exclude_terms=("配件", "求购", "维修", "租赁"),
    )
    job = repo.create_or_reuse_job(request, now=now).job
    query = repo.get_query_checkpoints(job.job_id)[0]
    page_id = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 6, 6, 'network_response', '{}', ?)
        """,
        (query.query_id, "a" * 64, timestamp),
    ).lastrowid
    assert page_id is not None
    items = (
        ("old-6s", "小米 Pad 6S Pro 12+256", 230_000, "uncertain", "pending"),
        ("repair-neutral", "小米 Pad 7S Pro 12+256，维修记录可查", 230_000, "excluded", "not_applicable"),
        ("detail-over", "小米 Pad 7S Pro 12+256", 230_000, "relevant", "succeeded"),
        ("detail-defect", "小米 Pad 7S Pro 12+256", 230_000, "relevant", "succeeded"),
        ("detail-low-credit", "小米 Pad 7S Pro 12+256", 230_000, "relevant", "succeeded"),
        ("detail-failed", "小米 Pad 7S Pro 12+256", 230_000, "relevant", "failed"),
    )
    for position, (item_id, title, price_cents, relevance, detail_status) in enumerate(items, start=1):
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO query_item(
                query_id, job_id, item_id, first_page_id, first_position,
                discovered_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (query.query_id, job.job_id, item_id, int(page_id), position, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id,
                query.query_id,
                int(page_id),
                item_id,
                timestamp,
                position,
                title,
                price_cents,
                f"{position:064x}",
                json.dumps({"item_id": item_id, "title": title}, ensure_ascii=False),
            ),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, exclusion_reason,
                detail_status, detail_selected, detail_selection_reason,
                score, rank_position, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 88.0, 1, ?, ?)
            """,
            (
                job.job_id,
                item_id,
                query.query_id,
                relevance,
                "user_exclude_term" if relevance == "excluded" else None,
                detail_status,
                0 if relevance == "excluded" else 1,
                "legacy_excluded" if relevance == "excluded" else "legacy_unfiltered",
                timestamp,
                timestamp,
            ),
        )

    detail_specs: dict[str, tuple[int, str, dict[str, str]]] = {
        "detail-over": (260_000, "个人自用，无磕碰。", {}),
        "detail-defect": (230_000, "个人自用，机身边框有磕碰。", {}),
        "detail-low-credit": (230_000, "个人自用，无磕碰。", {"zhima_level": "芝麻信用一般"}),
    }
    for sequence, (item_id, (detail_price, description, metrics)) in enumerate(detail_specs.items(), start=1):
        budget_event_id = connection.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, reserved_at,
                platform_called_at, outcome, job_revision
            ) VALUES (?, ?, 'detail', ?, ?, 'completed', 0)
            """,
            (f"detail-{sequence}", job.job_id, timestamp, timestamp),
        ).lastrowid
        assert budget_event_id is not None
        attempt_id = connection.execute(
            """
            INSERT INTO detail_attempt(
                job_id, item_id, budget_event_id, attempt_number, status,
                reserved_at, started_at, finished_at
            ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
            """,
            (job.job_id, item_id, int(budget_event_id), timestamp, timestamp, timestamp),
        ).lastrowid
        assert attempt_id is not None
        snapshot = {"seller": {"public_metrics": metrics}}
        connection.execute(
            """
            INSERT INTO item_detail(
                job_id, item_id, attempt_id, collected_at, title, price_cents,
                description, condition_text, detail_snapshot_json
            ) VALUES (?, ?, ?, ?, '小米 Pad 7S Pro 12+256', ?, ?, '95 新', ?)
            """,
            (
                job.job_id,
                item_id,
                int(attempt_id),
                timestamp,
                detail_price,
                description,
                json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
            ),
        )

    failed_budget_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES ('detail-failed', ?, 'detail', ?, ?, 'failed', 0)
        """,
        (job.job_id, timestamp, timestamp),
    ).lastrowid
    assert failed_budget_id is not None
    connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, 'detail-failed', ?, 1, 'permanent_failure', ?, ?, ?, 'parse_failed')
        """,
        (job.job_id, int(failed_budget_id), timestamp, timestamp, timestamp),
    )
    connection.execute(
        """
        UPDATE query_variant SET state = 'collecting', coverage_state = 'collecting',
            page_count = 1, raw_item_count = 6, unique_item_count = 6,
            relevant_item_count = 6, revision = revision + 1
        WHERE query_id = ?
        """,
        (query.query_id,),
    )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'collecting_details', coverage_state = 'collecting', revision = revision + 1
        WHERE job_id = ?
        """,
        (job.job_id,),
    )
    immutable_before = {
        "request": tuple(
            connection.execute(
                "SELECT normalized_request_hash, requirement_json FROM research_job WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
        ),
        "budget": tuple(
            tuple(row) for row in connection.execute("SELECT * FROM budget_event ORDER BY budget_event_id")
        ),
        "attempt": tuple(tuple(row) for row in connection.execute("SELECT * FROM detail_attempt ORDER BY attempt_id")),
        "detail": tuple(tuple(row) for row in connection.execute("SELECT * FROM item_detail ORDER BY detail_id")),
    }
    profile = SelectionProfile.from_explicit(
        max_price_cents=250_000,
        defect_terms=("磕碰", "掉漆", "划痕"),
        accepted_credit_levels=("良好", "优秀", "极好"),
    )

    repo.update_selection_profile(job.job_id, profile, now=now + timedelta(minutes=1))

    decisions = {
        str(row["item_id"]): tuple(row)[1:]
        for row in connection.execute(
            """
            SELECT item_id, relevance, exclusion_reason, detail_status,
                   detail_selected, detail_selection_reason, score, rank_position
            FROM research_item WHERE job_id = ? ORDER BY item_id
            """,
            (job.job_id,),
        )
    }
    assert decisions == {
        "detail-defect": ("relevant", None, "succeeded", 0, "item_defect", None, None),
        "detail-failed": ("relevant", None, "failed", 1, "relevant_in_budget", None, None),
        "detail-low-credit": ("relevant", None, "succeeded", 0, "credit_not_accepted", None, None),
        "detail-over": ("relevant", None, "succeeded", 0, "price_above_maximum", None, None),
        "old-6s": ("excluded", "wrong_model", "not_applicable", 0, "relevance_excluded", None, None),
        "repair-neutral": ("relevant", None, "pending", 1, "relevant_in_budget", None, None),
    }
    query_after = connection.execute(
        "SELECT relevant_item_count FROM query_variant WHERE query_id = ?",
        (query.query_id,),
    ).fetchone()
    assert query_after is not None and int(query_after["relevant_item_count"]) == 5
    low_credit_evidence = json.loads(
        str(
            connection.execute(
                "SELECT selection_evidence_json FROM research_item WHERE job_id = ? AND item_id = 'detail-low-credit'",
                (job.job_id,),
            ).fetchone()[0]
        )
    )
    assert low_credit_evidence["classification_policy_version"] == "2026-07-14"
    assert low_credit_evidence["hard_eligibility"]["reason"] == "credit_not_accepted"
    assert immutable_before == {
        "request": tuple(
            connection.execute(
                "SELECT normalized_request_hash, requirement_json FROM research_job WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()
        ),
        "budget": tuple(
            tuple(row) for row in connection.execute("SELECT * FROM budget_event ORDER BY budget_event_id")
        ),
        "attempt": tuple(tuple(row) for row in connection.execute("SELECT * FROM detail_attempt ORDER BY attempt_id")),
        "detail": tuple(tuple(row) for row in connection.execute("SELECT * FROM item_detail ORDER BY detail_id")),
    }
    revision_before_repeat = repo.get_job(job.job_id).revision  # type: ignore[union-attr]
    repo.update_selection_profile(job.job_id, profile, now=now + timedelta(minutes=2))
    assert repo.get_job(job.job_id).revision == revision_before_repeat  # type: ignore[union-attr]


def test_profile_update_reclassifies_pages_already_saved_during_search_without_navigation(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 14, 11, 0, tzinfo=UTC)
    timestamp = now.isoformat(timespec="milliseconds")
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="小米pad7S Pro 12+256"),
        now=now,
    ).job
    query = repo.get_query_checkpoints(job.job_id)[0]
    page_id = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 1, 1, 'network_response', '{}', ?)
        """,
        (query.query_id, "b" * 64, timestamp),
    ).lastrowid
    assert page_id is not None
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('search-old-6s', ?, ?)",
        (timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO query_item(
            query_id, job_id, item_id, first_page_id, first_position,
            discovered_at, last_seen_at
        ) VALUES (?, ?, 'search-old-6s', ?, 1, ?, ?)
        """,
        (query.query_id, job.job_id, int(page_id), timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, 'search-old-6s', ?, 1, '小米 Pad 6S Pro 12+256',
                  230000, ?, '{}')
        """,
        (job.job_id, query.query_id, int(page_id), timestamp, "c" * 64),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, 'search-old-6s', ?, 'uncertain', 'pending', ?, ?)
        """,
        (job.job_id, query.query_id, timestamp, timestamp),
    )
    connection.execute(
        """
        UPDATE query_variant
        SET state = 'collecting', coverage_state = 'collecting', page_count = 1,
            raw_item_count = 1, unique_item_count = 1, relevant_item_count = 0,
            revision = revision + 1
        WHERE query_id = ?
        """,
        (query.query_id,),
    )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'collecting_search', coverage_state = 'collecting', revision = revision + 1
        WHERE job_id = ?
        """,
        (job.job_id,),
    )

    repo.update_selection_profile(
        job.job_id,
        SelectionProfile.from_explicit(max_price_cents=250_000),
        now=now + timedelta(minutes=1),
    )

    row = connection.execute(
        """
        SELECT relevance, exclusion_reason, detail_selected, detail_status
        FROM research_item WHERE job_id = ? AND item_id = 'search-old-6s'
        """,
        (job.job_id,),
    ).fetchone()
    assert row is not None and tuple(row) == ("excluded", "wrong_model", 0, "not_applicable")
    assert connection.execute("SELECT count(*) FROM budget_event WHERE job_id = ?", (job.job_id,)).fetchone()[0] == 0


def test_candidates_and_profile_refinement_keep_complete_evidence_after_partial_rediscovery(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 14, 9, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米pad7S Pro 12+256",
            alias_keyword="小米 Pad 7S Pro 12+256",
        ),
        now=now,
    ).job
    queries = repo.get_query_checkpoints(job.job_id)
    assert len(queries) == 2
    page_ids: list[int] = []
    for index, query in enumerate(queries, start=1):
        page_id = connection.execute(
            """
            INSERT INTO search_page(
                query_id, page_number, content_fingerprint, raw_item_count,
                new_item_count, source, parsed_snapshot_json, fetched_at
            ) VALUES (?, 1, ?, 1, 1, 'network_response', '{}', ?)
            """,
            (
                query.query_id,
                f"{index:064x}",
                (now + timedelta(minutes=index)).isoformat(timespec="milliseconds"),
            ),
        ).lastrowid
        assert page_id is not None
        page_ids.append(int(page_id))
    item_id = "partial-rediscovery"
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (
            item_id,
            now.isoformat(timespec="milliseconds"),
            (now + timedelta(minutes=2)).isoformat(timespec="milliseconds"),
        ),
    )
    for index, query in enumerate(queries):
        observed_at = (now + timedelta(minutes=index + 1)).isoformat(timespec="milliseconds")
        connection.execute(
            """
            INSERT INTO query_item(
                query_id, job_id, item_id, first_page_id, first_position,
                discovered_at, last_seen_at
            ) VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (query.query_id, job.job_id, item_id, page_ids[index], observed_at, observed_at),
        )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'pending', ?, ?)
        """,
        (
            job.job_id,
            item_id,
            queries[0].query_id,
            now.isoformat(timespec="milliseconds"),
            (now + timedelta(minutes=2)).isoformat(timespec="milliseconds"),
        ),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, original_price_cents, region, thumbnail_url,
            content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, 1, '小米 Pad 7S Pro 12+256', 230000, 269900,
                  '杭州', 'https://gw.alicdn.com/complete.webp', ?, ?)
        """,
        (
            job.job_id,
            queries[0].query_id,
            page_ids[0],
            item_id,
            (now + timedelta(minutes=1)).isoformat(timespec="milliseconds"),
            "a" * 64,
            json.dumps(
                {
                    "item_id": item_id,
                    "title": "小米 Pad 7S Pro 12+256",
                    "description": "机身边框有磕碰",
                },
                ensure_ascii=False,
            ),
        ),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, 1, NULL, NULL, ?, '{}')
        """,
        (
            job.job_id,
            queries[1].query_id,
            page_ids[1],
            item_id,
            (now + timedelta(minutes=2)).isoformat(timespec="milliseconds"),
            "b" * 64,
        ),
    )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'collecting_details', coverage_state = 'collecting', revision = revision + 1
        WHERE job_id = ?
        """,
        (job.job_id,),
    )

    candidate = repo.list_candidates(job.job_id).items[0]
    assert (candidate.title, candidate.price_cents) == ("小米 Pad 7S Pro 12+256", 230_000)

    repo.update_selection_profile(
        job.job_id,
        SelectionProfile.from_explicit(
            min_price_cents=200_000,
            max_price_cents=250_000,
            defect_terms=("磕碰",),
        ),
        now=now + timedelta(minutes=3),
    )
    selection = connection.execute(
        """
        SELECT detail_selected, detail_selection_reason, selection_evidence_json
        FROM research_item WHERE job_id = ? AND item_id = ?
        """,
        (job.job_id, item_id),
    ).fetchone()
    assert selection is not None
    assert (int(selection["detail_selected"]), str(selection["detail_selection_reason"])) == (0, "explicit_defect")
    assert "磕碰" in str(selection["selection_evidence_json"])


def test_detail_signal_recompute_preserves_null_detail_text() -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute(
            """
            CREATE TABLE research_item(
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                detail_signals_json TEXT NOT NULL,
                first_seen_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE item_detail(
                job_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                title TEXT,
                description TEXT,
                condition_text TEXT,
                detail_snapshot_json TEXT
            )
            """
        )
        connection.execute(
            "INSERT INTO research_item VALUES ('job-null', 'item-null', '{}', '2026-07-13T09:00:00.000+00:00')"
        )
        connection.execute("INSERT INTO item_detail VALUES ('job-null', 'item-null', NULL, NULL, NULL, NULL)")
        profile = SelectionProfile.from_explicit(defect_terms=("none",), gift_terms=("none",))

        changed = cast(Any, repository_module)._recompute_existing_detail_signals(
            connection,
            "job-null",
            profile,
            ProductContext.from_keywords("空文本测试"),
            profile_revision=1,
            profile_source="migrated",
            computed_at="2026-07-13T09:01:00.000+00:00",
        )

        payload = json.loads(str(connection.execute("SELECT detail_signals_json FROM research_item").fetchone()[0]))
        assert changed == 1
        assert payload["near_new_flags"] == []
        assert payload["condition_flags"] == []
        assert payload["defect_flags"] == []
        assert payload["accessory_defect_flags"] == []
        assert payload["uncertain_defect_flags"] == []
        assert payload["gift_claims"] == []
    finally:
        connection.close()


def test_active_job_is_reused_after_cache_ttl(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    request = ResearchRequest(original_keyword="长时间活动任务")

    created = repo.create_or_reuse_job(request, now=created_at)
    repeated = repo.create_or_reuse_job(request, now=created_at + timedelta(days=2))

    assert repeated.reused is True
    assert repeated.job.job_id == created.job.job_id
    assert repeated.job.state is TaskState.QUEUED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1


def test_long_running_job_is_reused_for_ten_minutes_after_finishing(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    finished_at = created_at + timedelta(days=2)
    request = ResearchRequest(original_keyword="长任务刚完成")
    created = repo.create_or_reuse_job(request, now=created_at).job
    finished = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=finished_at,
    )

    repeated = repo.create_or_reuse_job(request, now=finished_at + timedelta(minutes=9))

    assert finished.finished_at == finished_at
    assert repeated.reused is True
    assert repeated.job.job_id == created.job_id
    assert repeated.job.state is TaskState.COMPLETED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1


@pytest.mark.parametrize(
    "terminal_state",
    (TaskState.COMPLETED, TaskState.PARTIAL, TaskState.FAILED, TaskState.CANCELLED),
)
def test_terminal_cached_exact_selection_profile_replay_is_side_effect_free(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
    terminal_state: TaskState,
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 14, 6, 0, tzinfo=UTC)
    finished_at = created_at + timedelta(minutes=1)
    request = ResearchRequest(original_keyword=f"终态精确档案-{terminal_state.value}")
    profile = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        defect_terms=("磕碰", "掉漆"),
        gift_terms=("原装键盘",),
    )
    created = repo.create_or_reuse_job(
        request,
        selection_profile=profile,
        now=created_at,
    ).job
    connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'search', ?, ?, 'completed', ?)
        """,
        (
            f"terminal-replay-{terminal_state.value}",
            created.job_id,
            created_at.isoformat(timespec="milliseconds"),
            created_at.isoformat(timespec="milliseconds"),
            created.revision,
        ),
    )
    if terminal_state is TaskState.CANCELLED:
        terminal = repo.cancel_job(created.job_id, now=finished_at)
    else:
        terminal = repo.compare_and_set_job_state(
            created.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=created.revision,
            target_state=terminal_state,
            now=finished_at,
        )

    job_before = tuple(
        connection.execute(
            """
            SELECT state, revision, updated_at, finished_at, cancel_requested,
                   normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
            (created.job_id,),
        ).fetchone()
    )
    profile_before = tuple(
        connection.execute(
            """
            SELECT revision, profile_hash, profile_json, source, created_at, updated_at
            FROM selection_profile WHERE job_id = ?
            """,
            (created.job_id,),
        ).fetchone()
    )
    navigation_before = tuple(
        tuple(row)
        for row in connection.execute(
            """
            SELECT navigation_kind, reserved_at, platform_called_at, outcome, job_revision
            FROM budget_event WHERE job_id = ? ORDER BY budget_event_id
            """,
            (created.job_id,),
        )
    )

    replayed = repo.create_or_reuse_job(
        request,
        selection_profile=profile,
        now=finished_at + timedelta(minutes=9),
    )

    assert replayed.reused is True
    assert replayed.job.job_id == created.job_id
    assert replayed.job.state is terminal_state
    assert replayed.job.revision == terminal.revision
    assert replayed.job.finished_at == finished_at
    assert repo.get_selection_profile(created.job_id) is not None
    assert (
        tuple(
            connection.execute(
                """
            SELECT state, revision, updated_at, finished_at, cancel_requested,
                   normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
                (created.job_id,),
            ).fetchone()
        )
        == job_before
    )
    assert (
        tuple(
            connection.execute(
                """
            SELECT revision, profile_hash, profile_json, source, created_at, updated_at
            FROM selection_profile WHERE job_id = ?
            """,
                (created.job_id,),
            ).fetchone()
        )
        == profile_before
    )
    assert (
        tuple(
            tuple(row)
            for row in connection.execute(
                """
            SELECT navigation_kind, reserved_at, platform_called_at, outcome, job_revision
            FROM budget_event WHERE job_id = ? ORDER BY budget_event_id
            """,
                (created.job_id,),
            )
        )
        == navigation_before
    )

    with pytest.raises(RepositoryError, match="正式候选扫描前"):
        repo.create_or_reuse_job(
            request,
            selection_profile=SelectionProfile.from_explicit(
                min_price_cents=210_000,
                max_price_cents=250_000,
                defect_terms=("磕碰", "掉漆"),
                gift_terms=("原装键盘",),
            ),
            now=finished_at + timedelta(minutes=9, seconds=1),
        )


def test_terminal_cached_replay_requires_exact_canonical_profile_json(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 14, 7, 0, tzinfo=UTC)
    request = ResearchRequest(original_keyword="终态档案规范 JSON")
    profile = SelectionProfile.from_explicit(gift_terms=("原装键盘",))
    created = repo.create_or_reuse_job(request, selection_profile=profile, now=now).job
    repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=now + timedelta(minutes=1),
    )
    different_json = SelectionProfile.from_explicit(gift_terms=("触控笔",)).canonical_json
    connection.execute(
        "UPDATE selection_profile SET profile_json = ? WHERE job_id = ?",
        (different_json, created.job_id),
    )

    with pytest.raises(RepositoryError, match="正式候选扫描前"):
        repo.create_or_reuse_job(
            request,
            selection_profile=profile,
            now=now + timedelta(minutes=2),
        )


def test_terminal_exact_replay_preserves_initial_source_and_direct_update_gate(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _connection, _ = repository
    now = datetime(2026, 7, 14, 7, 30, tzinfo=UTC)
    request = ResearchRequest(
        original_keyword="终态初始档案来源",
        min_price_cents=200_000,
        max_price_cents=250_000,
        condition_terms=("95 新",),
    )
    created = repo.create_or_reuse_job(request, now=now).job
    initial = repo.get_selection_profile(created.job_id)
    assert initial is not None and initial.source == "initial"
    terminal = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=now + timedelta(minutes=1),
    )

    with pytest.raises(RepositoryError, match="正式候选扫描前"):
        repo.update_selection_profile(
            created.job_id,
            initial.profile,
            now=now + timedelta(minutes=2),
        )

    replayed = repo.create_or_reuse_job(
        request,
        selection_profile=initial.profile,
        now=now + timedelta(minutes=2),
    )

    assert replayed.reused is True
    assert replayed.job.revision == terminal.revision
    assert replayed.job.finished_at == terminal.finished_at
    assert repo.get_selection_profile(created.job_id) == initial


def test_terminal_changed_profile_is_rejected_in_cache_and_creates_new_job_after_ttl(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 14, 8, 0, tzinfo=UTC)
    request = ResearchRequest(original_keyword="终态档案缓存边界")
    original = SelectionProfile.from_explicit(min_price_cents=200_000, max_price_cents=250_000)
    changed = SelectionProfile.from_explicit(min_price_cents=210_000, max_price_cents=250_000)
    created = repo.create_or_reuse_job(request, selection_profile=original, now=now).job
    terminal = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=now + timedelta(minutes=1),
    )

    with pytest.raises(RepositoryError, match="正式候选扫描前"):
        repo.create_or_reuse_job(
            request,
            selection_profile=changed,
            now=now + timedelta(minutes=10),
        )

    after_ttl = repo.create_or_reuse_job(
        request,
        selection_profile=changed,
        now=now + timedelta(minutes=11, seconds=1),
    )

    assert after_ttl.reused is False
    assert after_ttl.job.job_id != terminal.job_id
    assert after_ttl.job.state is TaskState.QUEUED
    assert repo.get_selection_profile(after_ttl.job.job_id).profile == changed  # type: ignore[union-attr]
    assert repo.get_job(terminal.job_id) == terminal
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2


def test_terminal_job_is_not_reused_after_finished_cache_ttl(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    finished_at = created_at + timedelta(days=2)
    request = ResearchRequest(original_keyword="已完成缓存过期")
    created = repo.create_or_reuse_job(request, now=created_at).job
    repo.cancel_job(created.job_id, now=finished_at)

    repeated = repo.create_or_reuse_job(request, now=finished_at + timedelta(minutes=11))

    assert repeated.reused is False
    assert repeated.job.job_id != created.job_id
    assert repeated.job.state is TaskState.QUEUED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2


def test_terminal_job_without_finished_at_is_not_reused(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    created_at = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    request = ResearchRequest(original_keyword="终态缺少完成时间")
    created = repo.create_or_reuse_job(request, now=created_at).job
    repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.FAILED,
        now=created_at + timedelta(minutes=1),
    )
    connection.execute(
        "UPDATE research_job SET finished_at = NULL WHERE job_id = ?",
        (created.job_id,),
    )
    connection.commit()

    repeated = repo.create_or_reuse_job(request, now=created_at + timedelta(minutes=2))

    assert repeated.reused is False
    assert repeated.job.job_id != created.job_id
    assert repeated.job.state is TaskState.QUEUED
    assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 2


def test_get_research_request_validates_identity_and_query_sequence(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    created = repo.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7sPRO12+256",
            alias_keyword="小米 7S Pro 12+256",
            exclude_terms=("求购", "配件"),
        ),
        now=now,
    ).job

    restored = repo.get_research_request(created.job_id)
    assert restored.original_keyword == "小米7sPRO12+256"
    assert restored.query_keywords == ("小米7sPRO12+256", "小米 7S Pro 12+256")
    original_json = str(
        connection.execute(
            "SELECT requirement_json FROM research_job WHERE job_id = ?",
            (created.job_id,),
        ).fetchone()[0]
    )
    tampered = json.loads(original_json)
    tampered["exclude_terms"] = ["篡改"]
    connection.execute(
        "UPDATE research_job SET requirement_json = ? WHERE job_id = ?",
        (
            json.dumps(tampered, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            created.job_id,
        ),
    )

    with pytest.raises(RepositoryError, match="完整性"):
        repo.get_research_request(created.job_id)

    connection.execute(
        "UPDATE research_job SET requirement_json = ? WHERE job_id = ?",
        (original_json, created.job_id),
    )
    connection.execute(
        "DELETE FROM query_variant WHERE job_id = ? AND position = 2",
        (created.job_id,),
    )
    with pytest.raises(RepositoryError, match="查询关键词"):
        repo.get_research_request(created.job_id)


def test_concurrent_equal_requests_create_one_job(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initialize_database(config.paths.database_path).close()
    request = ResearchRequest(original_keyword="小米7sPRO12+256")
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)

    barrier = Barrier(8)

    def create_once(_: int) -> tuple[str, bool]:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            result = ResearchRepository(connection).create_or_reuse_job(request, now=now)
            return result.job.job_id, result.reused
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(create_once, range(8)))

    assert len({job_id for job_id, _ in results}) == 1
    assert [reused for _, reused in results].count(False) == 1
    assert [reused for _, reused in results].count(True) == 7


def test_concurrent_plain_and_explicit_requests_keep_one_job_and_the_explicit_profile(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initialize_database(config.paths.database_path).close()
    request = ResearchRequest(original_keyword="并发显式筛选档案")
    profile = SelectionProfile.from_explicit(
        min_price_cents=200_000,
        max_price_cents=250_000,
        gift_terms=("原装键盘",),
    )
    now = datetime(2026, 7, 13, 8, 0, tzinfo=UTC)
    barrier = Barrier(2)

    def create_once(use_profile: bool) -> tuple[str, bool]:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            result = ResearchRepository(connection).create_or_reuse_job(
                request,
                selection_profile=profile if use_profile else None,
                now=now,
            )
            return result.job.job_id, result.reused
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create_once, (False, True)))

    assert len({job_id for job_id, _reused in results}) == 1
    assert sorted(reused for _job_id, reused in results) == [False, True]
    connection = initialize_database(config.paths.database_path)
    try:
        repository = ResearchRepository(connection)
        job_id = results[0][0]
        stored = repository.get_selection_profile(job_id)
        assert stored is not None
        assert stored.source == "refined"
        assert stored.profile_hash == profile.canonical_hash
        assert stored.profile == profile
        assert connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    finally:
        connection.close()


def test_job_and_candidate_cursors_traverse_complete_datasets(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    base_time = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job_ids: list[str] = []
    for index in range(55):
        result = repo.create_or_reuse_job(
            ResearchRequest(original_keyword=f"测试商品 {index:02d}"),
            now=base_time + timedelta(seconds=index),
        )
        job_ids.append(result.job.job_id)

    first_job_page = repo.list_jobs(limit=17)
    added_after_first_page = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="分页后回填旧任务"),
        now=base_time - timedelta(days=1),
    ).job
    seen_jobs = [job.job_id for job in first_job_page.items]
    cursor = first_job_page.next_cursor
    while True:
        page = repo.list_jobs(cursor=cursor, limit=17)
        seen_jobs.extend(job.job_id for job in page.items)
        cursor = page.next_cursor
        if cursor is None:
            assert page.has_more is False
            break
    assert len(seen_jobs) == len(set(seen_jobs)) == 55
    assert set(seen_jobs) == set(job_ids)
    assert added_after_first_page.job_id not in seen_jobs

    candidate_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="候选分页测试"),
        now=base_time + timedelta(hours=1),
    ).job
    candidate_job = repo.compare_and_set_job_state(
        candidate_job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=candidate_job.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=base_time + timedelta(hours=1),
    )
    query_id = repo.get_query_checkpoints(candidate_job.job_id)[0].query_id
    for index in range(123):
        item_id = f"item-{index:03d}"
        timestamp = (base_time + timedelta(microseconds=index)).isoformat(timespec="milliseconds")
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                candidate_job.job_id,
                item_id,
                query_id,
                "relevant" if index % 2 == 0 else "uncertain",
                timestamp,
                timestamp,
            ),
        )

    first_candidate_page = repo.list_candidates(candidate_job.job_id, limit=50)
    assert first_candidate_page.next_cursor is not None
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('item-new', ?, ?)",
        (base_time.isoformat(), base_time.isoformat()),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, 'item-new', ?, 'relevant', ?, ?)
        """,
        (candidate_job.job_id, query_id, base_time.isoformat(), base_time.isoformat()),
    )

    seen_candidates = [candidate.item_id for candidate in first_candidate_page.items]
    candidate_cursor = first_candidate_page.next_cursor
    while True:
        page = repo.list_candidates(candidate_job.job_id, cursor=candidate_cursor, limit=50)
        seen_candidates.extend(candidate.item_id for candidate in page.items)
        candidate_cursor = page.next_cursor
        if candidate_cursor is None:
            assert page.total == 123
            break
    assert len(seen_candidates) == len(set(seen_candidates)) == 123
    assert seen_candidates == sorted(seen_candidates)
    assert "item-new" not in seen_candidates
    assert repo.list_candidates(candidate_job.job_id, relevance="relevant").total == 63

    other_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="另一个任务"),
        now=base_time + timedelta(hours=2),
    ).job
    other_job = repo.compare_and_set_job_state(
        other_job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=other_job.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=base_time + timedelta(hours=2),
    )
    first_page = repo.list_candidates(candidate_job.job_id, limit=1)
    assert first_page.next_cursor is not None
    with pytest.raises(RepositoryError, match="不属于"):
        repo.list_candidates(other_job.job_id, cursor=first_page.next_cursor)
    stale_cursor = first_page.next_cursor
    repo.compare_and_set_job_state(
        candidate_job.job_id,
        expected_state=TaskState.AWAITING_SHORTLIST,
        expected_revision=candidate_job.revision,
        target_state=TaskState.ENRICHING,
    )
    with pytest.raises(RepositoryError, match="数据已变化"):
        repo.list_candidates(candidate_job.job_id, cursor=stale_cursor)
    with pytest.raises(RepositoryError, match="游标"):
        repo.list_jobs(cursor="not-a-valid-cursor")


def test_filtered_job_cursor_rejects_state_drift_and_normalizes_state_scope(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, _, _ = repository
    base_time = datetime(2026, 7, 11, 7, 0, tzinfo=UTC)
    jobs = tuple(
        repo.create_or_reuse_job(
            ResearchRequest(original_keyword=f"状态筛选分页 {index}"),
            now=base_time + timedelta(seconds=index),
        ).job
        for index in range(3)
    )

    first = repo.list_jobs(
        limit=1,
        states=(TaskState.QUEUED, TaskState.FAILED),
    )
    assert first.next_cursor is not None
    normalized = repo.list_jobs(
        cursor=first.next_cursor,
        limit=1,
        states=(TaskState.FAILED, TaskState.QUEUED, TaskState.FAILED),
    )
    assert len(normalized.items) == 1
    with pytest.raises(RepositoryError, match="不属于"):
        repo.list_jobs(
            cursor=first.next_cursor,
            limit=1,
            states=(TaskState.QUEUED,),
        )

    repo.cancel_job(jobs[1].job_id, now=base_time + timedelta(minutes=1))

    with pytest.raises(RepositoryError, match="状态快照已变化"):
        repo.list_jobs(
            cursor=first.next_cursor,
            limit=1,
            states=(TaskState.FAILED, TaskState.QUEUED),
        )


def test_filtered_job_page_uses_one_read_snapshot_during_state_change(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    base_time = datetime(2026, 7, 11, 7, 15, tzinfo=UTC)
    jobs = tuple(
        repo.create_or_reuse_job(
            ResearchRequest(original_keyword=f"并发状态分页 {index}"),
            now=base_time + timedelta(seconds=index),
        ).job
        for index in range(3)
    )
    database_path = Path(str(connection.execute("PRAGMA database_list").fetchone()[2]))
    writer_connection = initialize_database(database_path)
    writer = ResearchRepository(writer_connection)
    mutation_errors: list[BaseException] = []
    mutation_started = False

    def mutate_before_page_rows(statement: str) -> None:
        nonlocal mutation_started
        normalized = " ".join(statement.split()).casefold()
        if mutation_started or "select * from research_job" not in normalized:
            return
        mutation_started = True
        try:
            writer.cancel_job(jobs[-1].job_id, now=base_time + timedelta(minutes=1))
        except BaseException as error:  # pragma: no cover - 断言会保留回调异常
            mutation_errors.append(error)

    connection.set_trace_callback(mutate_before_page_rows)
    try:
        page = repo.list_jobs(limit=1, states=(TaskState.QUEUED,))
    finally:
        connection.set_trace_callback(None)
        writer_connection.close()

    assert mutation_started is True
    assert mutation_errors == []
    assert page.total == 3
    assert [job.job_id for job in page.items] == [jobs[-1].job_id]
    assert connection.in_transaction is False
    assert repo.list_jobs(states=(TaskState.QUEUED,)).total == 2


def test_candidate_scan_includes_snapshots_with_missing_title_or_price(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 7, 30, tzinfo=UTC)
    created = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="nullable snapshot scan"),
        now=now,
    ).job
    job = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=now,
    )
    query_id = repo.get_query_checkpoints(job.job_id)[0].query_id
    page_id = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 2, 2, 'network_response', '{}', ?)
        """,
        (query_id, "a" * 64, now.isoformat(timespec="milliseconds")),
    ).lastrowid
    assert page_id is not None
    candidates = (
        ("scan-missing-title", None, 220_000, "relevant"),
        ("scan-missing-price", "Pad 7S Pro price pending", None, "uncertain"),
    )
    for position, (item_id, title, price_cents, relevance) in enumerate(candidates, start=1):
        timestamp = (now + timedelta(milliseconds=position)).isoformat(timespec="milliseconds")
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, region, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Hangzhou', ?, '{}')
            """,
            (
                job.job_id,
                query_id,
                int(page_id),
                item_id,
                timestamp,
                position,
                title,
                price_cents,
                f"{position:064x}",
            ),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """,
            (job.job_id, item_id, query_id, relevance, timestamp, timestamp),
        )
    connection.execute(
        """
        UPDATE research_job
        SET analysis_version = ?, analysis_revision = revision
        WHERE job_id = ?
        """,
        (CURRENT_ANALYSIS_VERSION, job.job_id),
    )
    connection.commit()

    page = repo.list_candidates(job.job_id, limit=50, relevance="all", order_by="stable")

    assert page.total == 2
    assert [(item.item_id, item.title, item.price_cents) for item in page.items] == [
        ("scan-missing-title", None, 220_000),
        ("scan-missing-price", "Pad 7S Pro price pending", None),
    ]
    proof = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=job.revision,
        expected_total=page.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in page.items),
        next_cursor=None,
        has_more=False,
        now=now + timedelta(seconds=1),
    )
    assert proof.complete is True
    assert proof.processed_unique == proof.expected_total == 2


def test_candidate_scan_proof_persists_exact_fifty_item_cursor_chain(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 8, 0, tzinfo=UTC)
    created = repo.create_or_reuse_job(ResearchRequest(original_keyword="完整候选扫描"), now=now).job
    job = repo.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        now=now,
    )
    query_id = repo.get_query_checkpoints(job.job_id)[0].query_id
    for index in range(55):
        item_id = "best-late" if index == 50 else f"scan-{index:02d}"
        timestamp = (now + timedelta(milliseconds=index)).isoformat(timespec="milliseconds")
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                score, rank_position, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, 'succeeded', ?, ?, ?, ?)
            """,
            (
                job.job_id,
                item_id,
                query_id,
                "uncertain" if index % 7 == 0 else "relevant",
                100.0 if item_id == "best-late" else float(index),
                1 if item_id == "best-late" else index + 2,
                timestamp,
                timestamp,
            ),
        )
    connection.execute(
        """
        UPDATE research_job
        SET analysis_version = ?, analysis_revision = revision
        WHERE job_id = ?
        """,
        (CURRENT_ANALYSIS_VERSION, job.job_id),
    )
    connection.commit()

    first = repo.list_candidates(job.job_id, limit=50, relevance="all", order_by="stable")
    assert first.has_more is True and first.next_cursor is not None
    assert "best-late" not in {candidate.item_id for candidate in first.items}
    first_proof = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=job.revision,
        expected_total=first.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in first.items),
        next_cursor=first.next_cursor,
        has_more=first.has_more,
        now=now,
    )
    assert first_proof.processed_unique == 50
    assert first_proof.page_count == 1
    assert first_proof.complete is False
    assert first_proof.next_cursor == first.next_cursor

    second = repo.list_candidates(
        job.job_id,
        cursor=first_proof.next_cursor,
        limit=50,
        relevance="all",
        order_by="stable",
    )
    assert len(second.items) == 5
    assert "best-late" in {candidate.item_id for candidate in second.items}
    final_proof = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=job.revision,
        expected_total=second.total,
        cursor=first_proof.next_cursor,
        item_ids=tuple(candidate.item_id for candidate in second.items),
        next_cursor=second.next_cursor,
        has_more=second.has_more,
        now=now + timedelta(seconds=1),
    )

    assert final_proof.complete is True
    assert final_proof.processed_unique == final_proof.expected_total == 55
    assert final_proof.page_count == 2
    assert final_proof.next_cursor is None
    assert final_proof.completed_at == now + timedelta(seconds=1)
    assert repo.get_candidate_scan(job.job_id) == final_proof
    stored_ids = [
        str(row["item_id"])
        for row in connection.execute(
            "SELECT item_id FROM candidate_scan_item WHERE job_id = ? ORDER BY ordinal",
            (job.job_id,),
        )
    ]
    assert stored_ids == [candidate.item_id for candidate in (*first.items, *second.items)]
    assert len(stored_ids) == len(set(stored_ids)) == 55

    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (
            "scan-new",
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
        ),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            score, rank_position, first_seen_at, last_seen_at
        ) VALUES (?, 'scan-new', ?, 'relevant', 'succeeded', 50.0, 56, ?, ?)
        """,
        (
            job.job_id,
            query_id,
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
            (now + timedelta(seconds=2)).isoformat(timespec="milliseconds"),
        ),
    )
    connection.execute(
        """
        UPDATE research_job
        SET revision = revision + 1, analysis_version = ?, analysis_revision = revision + 1
        WHERE job_id = ?
        """,
        (CURRENT_ANALYSIS_VERSION, job.job_id),
    )
    connection.commit()
    changed_job = repo.get_job(job.job_id)
    assert changed_job is not None
    assert changed_job.revision == job.revision + 1
    changed_first = repo.list_candidates(job.job_id, limit=50, relevance="all", order_by="stable")
    assert changed_first.total == 56

    restarted = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=changed_job.revision,
        expected_total=changed_first.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in changed_first.items),
        next_cursor=changed_first.next_cursor,
        has_more=changed_first.has_more,
        now=now + timedelta(seconds=3),
    )
    assert restarted.complete is False
    assert restarted.processed_unique == 50
    assert restarted.page_count == 1
    assert restarted.snapshot_revision == changed_job.revision
    assert restarted.expected_total == 56
    assert restarted.started_at == now + timedelta(seconds=3)
    assert restarted.completed_at is None
    restarted_ids = [
        str(row["item_id"])
        for row in connection.execute(
            "SELECT item_id FROM candidate_scan_item WHERE job_id = ? ORDER BY ordinal",
            (job.job_id,),
        )
    ]
    assert restarted_ids == [candidate.item_id for candidate in changed_first.items]

    changed_second = repo.list_candidates(
        job.job_id,
        cursor=restarted.next_cursor,
        limit=50,
        relevance="all",
        order_by="stable",
    )
    assert len(changed_second.items) == 6
    assert "scan-new" in {candidate.item_id for candidate in changed_second.items}

    rebuilt = repo.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=changed_job.revision,
        expected_total=changed_second.total,
        cursor=restarted.next_cursor,
        item_ids=tuple(candidate.item_id for candidate in changed_second.items),
        next_cursor=changed_second.next_cursor,
        has_more=changed_second.has_more,
        now=now + timedelta(seconds=4),
    )
    assert rebuilt.complete is True
    assert rebuilt.processed_unique == rebuilt.expected_total == 56
    connection.execute(
        "UPDATE candidate_scan SET shortlist_bound_at = ? WHERE job_id = ?",
        ((now + timedelta(seconds=5)).isoformat(timespec="milliseconds"), job.job_id),
    )
    connection.commit()
    with pytest.raises(RepositoryError, match="已绑定短名单"):
        repo.record_candidate_scan_page(
            job.job_id,
            snapshot_revision=changed_job.revision,
            expected_total=changed_first.total,
            cursor=None,
            item_ids=tuple(candidate.item_id for candidate in changed_first.items),
            next_cursor=changed_first.next_cursor,
            has_more=changed_first.has_more,
            now=now + timedelta(seconds=6),
        )

    with pytest.raises(CandidateSnapshotChangedError, match="数据已变化"):
        repo.list_candidates(job.job_id, cursor=first.next_cursor, limit=50)


def test_checkpoints_use_compare_and_set_and_risk_pause_cannot_self_resume(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(ResearchRequest(original_keyword="检查点"), now=now).job

    collecting = repo.compare_and_set_job_state(
        job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=job.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        now=now,
        coverage_state="collecting",
    )
    assert collecting.state is TaskState.COLLECTING_SEARCH
    with pytest.raises(RepositoryError, match="200 页"):
        repo.update_query_checkpoint(
            job.job_id,
            1,
            expected_job_revision=collecting.revision,
            expected_query_revision=0,
            state="partial",
            coverage_state="partial",
            page_count=201,
            raw_item_count=201,
            unique_item_count=201,
            relevant_item_count=0,
            stop_reason=StopReason.PAGE_CAP,
            now=now + timedelta(seconds=1),
        )
    with pytest.raises(RepositoryError, match="计数关系"):
        repo.update_query_checkpoint(
            job.job_id,
            1,
            expected_job_revision=collecting.revision,
            expected_query_revision=0,
            state="partial",
            coverage_state="partial",
            page_count=0,
            raw_item_count=1,
            unique_item_count=2,
            relevant_item_count=0,
            stop_reason=StopReason.PARSE_ERROR,
            now=now + timedelta(seconds=2),
        )
    with pytest.raises(RepositoryError, match="自然结束"):
        repo.update_query_checkpoint(
            job.job_id,
            1,
            expected_job_revision=collecting.revision,
            expected_query_revision=0,
            state="completed",
            coverage_state="not_started",
            page_count=0,
            raw_item_count=0,
            unique_item_count=0,
            relevant_item_count=0,
            now=now + timedelta(seconds=3),
        )
    query = repo.update_query_checkpoint(
        job.job_id,
        1,
        expected_job_revision=collecting.revision,
        expected_query_revision=0,
        state="partial",
        coverage_state="partial",
        page_count=0,
        raw_item_count=0,
        unique_item_count=0,
        relevant_item_count=0,
        stop_reason=StopReason.RISK_DETECTED,
        now=now + timedelta(minutes=1),
    )
    assert (query.page_count, query.unique_item_count, query.stop_reason) == (
        0,
        0,
        StopReason.RISK_DETECTED,
    )
    assert query.revision == 1

    with pytest.raises(RepositoryError, match="状态已变化"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=job.revision,
            target_state=TaskState.COLLECTING_DETAILS,
        )
    with pytest.raises(RepositoryError, match="安全闸门"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.COLLECTING_SEARCH,
            expected_revision=collecting.revision,
            target_state=TaskState.WAITING_BUDGET,
        )
    with pytest.raises(RepositoryError, match="安全闸门"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.COLLECTING_SEARCH,
            expected_revision=collecting.revision + 1,
            target_state=TaskState.PAUSED_RISK,
            pause_reason="检测到挑战页",
            now=now + timedelta(minutes=1),
        )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'paused_risk', blocked_from_state = 'collecting_search',
            pause_reason = '检测到挑战页', revision = revision + 1
        WHERE job_id = ?
        """,
        (job.job_id,),
    )
    paused = repo.get_job(job.job_id)
    assert paused is not None
    assert paused.state is TaskState.PAUSED_RISK
    with pytest.raises(RepositoryError, match="诊断流程"):
        repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.PAUSED_RISK,
            expected_revision=paused.revision,
            target_state=TaskState.COLLECTING_SEARCH,
        )
    cancelled = repo.cancel_job(job.job_id, now=now + timedelta(minutes=2))
    assert cancelled.state is TaskState.CANCELLED
    assert cancelled.cancel_requested is True


@pytest.mark.parametrize("operation_scope", ["seller", "shortlist_refresh"])
@pytest.mark.parametrize("phase", ["reserved", "platform_called"])
def test_cancel_job_only_settles_enrichment_attempts_before_platform_call(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
    operation_scope: str,
    phase: str,
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)
    timestamp = now.isoformat(timespec="milliseconds")
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword=f"取消竞态-{operation_scope}-{phase}"),
        now=now,
    ).job
    query_id = repo.get_query_checkpoints(job.job_id)[0].query_id
    item_id = f"item-{operation_scope}-{phase}"
    seller_id = f"seller-{operation_scope}-{phase}"
    connection.execute(
        "UPDATE research_job SET state = 'enriching', coverage_state = 'collecting' WHERE job_id = ?",
        (job.job_id,),
    )
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job.job_id, item_id, query_id, timestamp, timestamp),
    )
    connection.execute(
        "INSERT INTO seller(seller_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (seller_id, timestamp, timestamp),
    )
    detail_budget_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome
        ) VALUES (?, ?, 'detail', ?, ?, 'completed')
        """,
        (f"seed-detail-{operation_scope}-{phase}", job.job_id, timestamp, timestamp),
    ).lastrowid
    assert detail_budget_id is not None
    detail_attempt_id = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job.job_id, item_id, detail_budget_id, timestamp, timestamp, timestamp),
    ).lastrowid
    assert detail_attempt_id is not None
    connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, seller_id, collected_at, title,
            price_cents, description, interaction_metrics_json, detail_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, '离线竞态商品', 230000, '离线详情', '{}', '{}')
        """,
        (job.job_id, item_id, detail_attempt_id, seller_id, timestamp),
    )
    connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, seller_status,
            requested_at, updated_at, availability_requested, availability_status
        ) VALUES (?, ?, 1, 1, ?, ?, ?, ?, ?)
        """,
        (
            job.job_id,
            item_id,
            "collecting" if operation_scope == "seller" else "succeeded",
            timestamp,
            timestamp,
            int(operation_scope == "shortlist_refresh"),
            "collecting" if operation_scope == "shortlist_refresh" else "not_requested",
        ),
    )
    navigation_kind = "seller" if operation_scope == "seller" else "detail"
    operation_id = f"active-{operation_scope}-{phase}"
    active_budget_id = connection.execute(
        """
        INSERT INTO budget_event(reservation_id, job_id, navigation_kind, reserved_at, outcome)
        VALUES (?, ?, ?, ?, 'reserved')
        """,
        (operation_id, job.job_id, navigation_kind, timestamp),
    ).lastrowid
    assert active_budget_id is not None
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = ?, active_operation_kind = ?,
            active_operation_phase = 'reserved', active_job_id = ?,
            active_acquired_at = ?, active_called_at = NULL, updated_at = ?
        WHERE singleton_id = 1
        """,
        (operation_id, navigation_kind, job.job_id, timestamp, timestamp),
    )
    if operation_scope == "seller":
        connection.execute(
            """
            INSERT INTO seller_attempt(
                job_id, seller_id, budget_event_id, attempt_number, status, reserved_at
            ) VALUES (?, ?, ?, 1, 'reserved', ?)
            """,
            (job.job_id, seller_id, active_budget_id, timestamp),
        )
        attempt_table = "seller_attempt"
    else:
        connection.execute(
            """
            INSERT INTO shortlist_refresh_attempt(
                job_id, item_id, budget_event_id, attempt_number, status, reserved_at
            ) VALUES (?, ?, ?, 1, 'reserved', ?)
            """,
            (job.job_id, item_id, active_budget_id, timestamp),
        )
        attempt_table = "shortlist_refresh_attempt"
    if phase == "platform_called":
        connection.execute(
            """
            UPDATE budget_event
            SET outcome = 'platform_called', platform_called_at = ?
            WHERE budget_event_id = ?
            """,
            (timestamp, active_budget_id),
        )
        connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_phase = 'platform_called', active_called_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )

    cancelled = repo.cancel_job(job.job_id, now=now + timedelta(seconds=1))

    attempt = connection.execute(
        f"SELECT status, finished_at, error_code FROM {attempt_table} WHERE budget_event_id = ?",
        (active_budget_id,),
    ).fetchone()
    candidate = connection.execute(
        "SELECT seller_status, availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
        (job.job_id, item_id),
    ).fetchone()
    budget = connection.execute(
        "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
        (active_budget_id,),
    ).fetchone()
    gate = connection.execute(
        "SELECT active_operation_id, active_operation_phase FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()

    assert cancelled.state is TaskState.CANCELLED
    assert attempt is not None and candidate is not None and budget is not None and gate is not None
    if phase == "reserved":
        assert tuple(attempt) == (
            "cancelled",
            (now + timedelta(seconds=1)).isoformat(timespec="milliseconds"),
            "cancelled_before_platform_call",
        )
        expected_candidate_status = ("skipped", "not_requested")
        if operation_scope == "shortlist_refresh":
            expected_candidate_status = ("succeeded", "skipped")
        assert tuple(candidate) == expected_candidate_status
        assert tuple(budget) == ("cancelled_without_call",)
        assert tuple(gate) == (None, None)
    else:
        assert tuple(attempt) == ("reserved", None, None)
        expected_candidate_status = ("collecting", "not_requested")
        if operation_scope == "shortlist_refresh":
            expected_candidate_status = ("succeeded", "collecting")
        assert tuple(candidate) == expected_candidate_status
        assert tuple(budget) == ("platform_called",)
        assert tuple(gate) == (operation_id, "platform_called")


def test_cancel_job_closes_active_terminal_enrichment_repair_once(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 15, 4, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="取消终态证据修复"),
        now=now,
    ).job
    repair_key = "terminal-evidence-parse-invalid-legacy-http-v1"
    source_finished_at = now - timedelta(minutes=5)
    connection.execute(
        """
        UPDATE research_job
        SET state = 'enriching', coverage_state = 'partial',
            coverage_conclusion = '原部分覆盖结论', started_at = ?,
            finished_at = NULL, revision = revision + 1
        WHERE job_id = ?
        """,
        ((now - timedelta(minutes=10)).isoformat(timespec="milliseconds"), job.job_id),
    )
    connection.execute(
        """
        INSERT INTO terminal_enrichment_repair(
            job_id, repair_key, source_state, source_finished_at,
            source_coverage_state, source_coverage_conclusion,
            source_revision, source_analysis_version, started_at
        ) VALUES (?, ?, 'partial', ?, 'partial', '原部分覆盖结论', ?, ?, ?)
        """,
        (
            job.job_id,
            repair_key,
            source_finished_at.isoformat(timespec="milliseconds"),
            job.revision,
            CURRENT_ANALYSIS_VERSION,
            now.isoformat(timespec="milliseconds"),
        ),
    )
    connection.commit()
    cancelled_at = now + timedelta(minutes=1)

    cancelled = repo.cancel_job(job.job_id, now=cancelled_at)
    repeated = repo.cancel_job(job.job_id, now=cancelled_at + timedelta(minutes=1))

    repair = connection.execute(
        """
        SELECT outcome, closed_at FROM terminal_enrichment_repair
        WHERE job_id = ? AND repair_key = ?
        """,
        (job.job_id, repair_key),
    ).fetchone()
    assert repair is not None
    assert tuple(repair) == ("cancelled", cancelled_at.isoformat(timespec="milliseconds"))
    assert cancelled.state is TaskState.CANCELLED
    assert repeated == cancelled


@pytest.mark.parametrize(
    ("state", "blocked_from_state", "resume_offset"),
    [
        (TaskState.WAITING_BUDGET, "collecting_search", timedelta(hours=1)),
        (TaskState.PAUSED_LOGIN, "queued", None),
        (TaskState.PAUSED_RISK, "queued", None),
        (TaskState.COLLECTING_DETAILS, None, None),
        (TaskState.FAILED, None, None),
        (TaskState.CANCELLED, None, None),
    ],
)
def test_candidates_remain_local_readable_during_safety_managed_states(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
    state: TaskState,
    blocked_from_state: str | None,
    resume_offset: timedelta | None,
) -> None:
    repo, connection, _ = repository
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword=f"暂停本地读取-{state.value}"),
        now=now,
    ).job
    query_id = repo.get_query_checkpoints(job.job_id)[0].query_id
    timestamp = now.isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (f"item-{state.value}", timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', ?, ?)
        """,
        (job.job_id, f"item-{state.value}", query_id, timestamp, timestamp),
    )
    resume_at = None if resume_offset is None else (now + resume_offset).isoformat(timespec="milliseconds")
    connection.execute(
        """
        UPDATE research_job
        SET state = ?, blocked_from_state = ?, resume_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (state.value, blocked_from_state, resume_at, job.job_id),
    )
    budget_events_before = int(connection.execute("SELECT count(*) FROM budget_event").fetchone()[0])

    page = repo.list_candidates(job.job_id)

    assert page.total == 1
    assert [candidate.item_id for candidate in page.items] == [f"item-{state.value}"]
    assert int(connection.execute("SELECT count(*) FROM budget_event").fetchone()[0]) == budget_events_before


def test_two_connections_cannot_commit_the_same_revision(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initial_connection = initialize_database(config.paths.database_path)
    try:
        job = (
            ResearchRepository(initial_connection)
            .create_or_reuse_job(
                ResearchRequest(original_keyword="CAS 并发"),
                now=datetime(2026, 7, 11, 6, 0, tzinfo=UTC),
            )
            .job
        )
    finally:
        initial_connection.close()
    barrier = Barrier(2)

    def transition(target_state: TaskState) -> str:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            try:
                ResearchRepository(connection).compare_and_set_job_state(
                    job.job_id,
                    expected_state=TaskState.QUEUED,
                    expected_revision=job.revision,
                    target_state=target_state,
                )
                return "成功"
            except RepositoryError:
                return "冲突"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                transition,
                (TaskState.COLLECTING_SEARCH, TaskState.COLLECTING_DETAILS),
            )
        )
    assert sorted(results) == ["冲突", "成功"]
    final_connection = initialize_database(config.paths.database_path)
    try:
        final_job = ResearchRepository(final_connection).get_job(job.job_id)
        assert final_job is not None
        assert final_job.revision == 1
    finally:
        final_connection.close()


def test_two_connections_cannot_overwrite_the_same_query_checkpoint(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initial_connection = initialize_database(config.paths.database_path)
    try:
        initial_repo = ResearchRepository(initial_connection)
        job = initial_repo.create_or_reuse_job(
            ResearchRequest(original_keyword="查询 CAS"),
            now=datetime(2026, 7, 11, 6, 0, tzinfo=UTC),
        ).job
        job = initial_repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=job.revision,
            target_state=TaskState.COLLECTING_SEARCH,
        )
        query = initial_repo.get_query_checkpoints(job.job_id)[0]
    finally:
        initial_connection.close()
    barrier = Barrier(2)

    def update(_: int) -> str:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            try:
                ResearchRepository(connection).update_query_checkpoint(
                    job.job_id,
                    1,
                    expected_job_revision=job.revision,
                    expected_query_revision=query.revision,
                    state="partial",
                    coverage_state="partial",
                    page_count=0,
                    raw_item_count=0,
                    unique_item_count=0,
                    relevant_item_count=0,
                    stop_reason=StopReason.FETCH_ERROR,
                )
                return "成功"
            except RepositoryError:
                return "冲突"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(update, (1, 2)))
    assert sorted(results) == ["冲突", "成功"]

    final_connection = initialize_database(config.paths.database_path)
    try:
        final_repo = ResearchRepository(final_connection)
        final_query = final_repo.get_query_checkpoints(job.job_id)[0]
        final_job = final_repo.get_job(job.job_id)
        assert final_query.revision == 1
        assert final_query.page_count == 0
        assert final_job is not None
        assert final_job.revision == job.revision + 1
        before_rollback = final_query
        with pytest.raises(RepositoryError, match="终态|已变化"):
            final_repo.update_query_checkpoint(
                job.job_id,
                1,
                expected_job_revision=job.revision,
                expected_query_revision=final_query.revision,
                state="partial",
                coverage_state="partial",
                page_count=0,
                raw_item_count=0,
                unique_item_count=0,
                relevant_item_count=0,
                stop_reason=StopReason.FETCH_ERROR,
            )
        assert final_repo.get_query_checkpoints(job.job_id)[0] == before_rollback
        assert final_repo.get_job(job.job_id) == final_job
    finally:
        final_connection.close()


def test_recording_observations_never_marks_missing_items_as_sold(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, _ = repository
    first_seen = datetime(2026, 7, 1, tzinfo=UTC)
    replayed_older = first_seen - timedelta(days=1)
    seen_again = first_seen + timedelta(days=1)

    assert repo.record_observed_items(("item-a", "item-b"), observed_at=first_seen) == 2
    assert repo.record_observed_items(("item-b",), observed_at=seen_again) == 1
    assert repo.record_observed_items(("item-a",), observed_at=replayed_older) == 1

    rows = {
        str(row["item_id"]): (str(row["first_seen_at"]), str(row["last_seen_at"]))
        for row in connection.execute("SELECT item_id, first_seen_at, last_seen_at FROM catalog_item")
    }
    assert rows["item-a"] == (
        replayed_older.isoformat(timespec="milliseconds"),
        first_seen.isoformat(timespec="milliseconds"),
    )
    assert rows["item-b"] == (
        first_seen.isoformat(timespec="milliseconds"),
        seen_again.isoformat(timespec="milliseconds"),
    )
    assert ITEM_NOT_REDISCOVERED_LABEL == "未再次发现"


def test_cleanup_removes_only_expired_terminal_data_and_never_marks_sold(
    repository: tuple[ResearchRepository, sqlite3.Connection, Path],
) -> None:
    repo, connection, encrypted_session_path = repository
    old_time = datetime(2026, 1, 1, tzinfo=UTC)
    cleanup_time = old_time + timedelta(days=45)

    def create_in_state(keyword: str, state: TaskState) -> str:
        job = repo.create_or_reuse_job(ResearchRequest(original_keyword=keyword), now=old_time).job
        if state is TaskState.CANCELLED:
            return repo.cancel_job(job.job_id, now=old_time).job_id
        if state in {TaskState.WAITING_BUDGET, TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK}:
            blocked_from_state = "collecting_search" if state is TaskState.WAITING_BUDGET else "queued"
            resume_at = (
                (old_time + timedelta(hours=1)).isoformat(timespec="milliseconds")
                if state is TaskState.WAITING_BUDGET
                else None
            )
            connection.execute(
                """
                UPDATE research_job
                SET state = ?, blocked_from_state = ?, resume_at = ?, started_at = ?,
                    updated_at = ?, pause_reason = '保留中的本地状态',
                    revision = revision + 1
                WHERE job_id = ?
                """,
                (
                    state.value,
                    blocked_from_state,
                    resume_at,
                    old_time.isoformat(timespec="milliseconds"),
                    old_time.isoformat(timespec="milliseconds"),
                    job.job_id,
                ),
            )
            return job.job_id
        return repo.compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=job.revision,
            target_state=state,
            now=old_time,
            pause_reason="保留中的本地状态" if state in {TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK} else None,
            coverage_state="partial" if state in {TaskState.PARTIAL, TaskState.FAILED} else None,
        ).job_id

    expired_job_ids = {
        state: create_in_state(f"旧终态-{state.value}", state)
        for state in (TaskState.COMPLETED, TaskState.PARTIAL, TaskState.FAILED, TaskState.CANCELLED)
    }
    active_job_ids = {
        TaskState.QUEUED: repo.create_or_reuse_job(
            ResearchRequest(original_keyword="旧排队任务"),
            now=old_time,
        ).job.job_id,
        **{
            state: create_in_state(f"旧非终态-{state.value}", state)
            for state in (TaskState.WAITING_BUDGET, TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK)
        },
    }
    incomplete_terminal_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="缺少完成时间的异常终态"),
        now=old_time,
    ).job
    connection.execute(
        "UPDATE research_job SET state = 'failed', finished_at = NULL WHERE job_id = ?",
        (incomplete_terminal_job.job_id,),
    )
    recent_job = repo.create_or_reuse_job(
        ResearchRequest(original_keyword="近期任务"),
        now=cleanup_time - timedelta(days=5),
    ).job
    repo.compare_and_set_job_state(
        recent_job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=recent_job.revision,
        target_state=TaskState.COMPLETED,
        now=cleanup_time - timedelta(days=5),
        coverage_state="complete",
    )
    expired_completed_id = expired_job_ids[TaskState.COMPLETED]
    query_id = repo.get_query_checkpoints(expired_completed_id)[0].query_id
    old_timestamp = old_time.isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('old-item', ?, ?)",
        (old_timestamp, old_timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, first_seen_at, last_seen_at
        ) VALUES (?, 'old-item', ?, 'relevant', ?, ?)
        """,
        (expired_completed_id, query_id, old_timestamp, old_timestamp),
    )
    connection.execute(
        """
        INSERT INTO budget_event(reservation_id, job_id, navigation_kind, reserved_at)
        VALUES ('old-budget', ?, 'search', ?)
        """,
        (expired_completed_id, old_timestamp),
    )
    connection.execute(
        "INSERT INTO risk_event(job_id, event_kind, detected_at) VALUES (?, 'challenge', ?)",
        (expired_completed_id, old_timestamp),
    )
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'http_429', detected_at = ?, cleared_at = NULL,
            clear_confirmation = '等待人工确认', updated_at = ?
        WHERE singleton_id = 1
        """,
        (old_timestamp, old_timestamp),
    )
    risk_columns = (
        "singleton_id",
        "paused",
        "reason_code",
        "detected_at",
        "cleared_at",
        "clear_confirmation",
        "updated_at",
    )
    risk_before_row = connection.execute(
        f"SELECT {', '.join(risk_columns)} FROM risk_state WHERE singleton_id = 1"
    ).fetchone()
    assert risk_before_row is not None
    risk_before = tuple(risk_before_row[column] for column in risk_columns)
    encrypted_session_path.write_bytes(b"encrypted-login-state")

    result = repo.cleanup_expired_data(now=cleanup_time)

    assert result.jobs_deleted == 4
    assert result.catalog_items_deleted == 1
    assert all(repo.get_job(job_id) is None for job_id in expired_job_ids.values())
    assert all(repo.get_job(job_id) is not None for job_id in active_job_ids.values())
    assert repo.get_job(incomplete_terminal_job.job_id) is not None
    assert repo.get_job(recent_job.job_id) is not None
    assert connection.execute("SELECT job_id FROM budget_event").fetchone()[0] is None
    assert connection.execute("SELECT job_id FROM risk_event").fetchone()[0] is None
    risk_after_row = connection.execute(
        f"SELECT {', '.join(risk_columns)} FROM risk_state WHERE singleton_id = 1"
    ).fetchone()
    assert risk_after_row is not None
    assert tuple(risk_after_row[column] for column in risk_columns) == risk_before
    assert encrypted_session_path.read_bytes() == b"encrypted-login-state"
    research_columns = {str(row[1]).lower() for row in connection.execute("PRAGMA table_info(research_item)")}
    assert not {"sold", "is_sold", "listing_status", "delisted"} & research_columns
    assert ITEM_NOT_REDISCOVERED_LABEL == "未再次发现"
