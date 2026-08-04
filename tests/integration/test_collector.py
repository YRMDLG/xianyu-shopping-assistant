from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from xianyu_shopping_assistant import collector as collector_module
from xianyu_shopping_assistant.analysis import ResearchAnalyzer
from xianyu_shopping_assistant.collector import (
    ItemDetailCapture,
    ResearchCollector,
    SearchPageCapture,
)
from xianyu_shopping_assistant.models import StopReason, TaskState
from xianyu_shopping_assistant.purchase import (
    ComponentType,
    ConstraintOperator,
    HardwareConstraint,
    PurchaseGoal,
)
from xianyu_shopping_assistant.repository import JobRecord, ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.safety import (
    BusinessCode,
    ChallengeMarker,
    NavigationKind,
    NavigationResponse,
    NavigationScope,
    PlatformNavigationError,
    ReservationDecision,
    ResponseEvidence,
    RiskPausedError,
    SafetyRepository,
    WorkerLeaseLostError,
)
from xianyu_shopping_assistant.search import SearchPageContinuityProof
from xianyu_shopping_assistant.selection import SelectionProfile
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import (
    WORKER_LEASE_TTL,
    ResearchWorker,
    WorkerFence,
    WorkerLeaseRepository,
    WorkerRunAction,
)

pytestmark = pytest.mark.integration

ORIGINAL_KEYWORD = "小米7sPRO12+256"
ALIAS_KEYWORD = "小米 7S Pro 12+256"
PLATFORM_STEP = timedelta(seconds=31)

type SearchKey = tuple[str, int, str | None]


@dataclass(frozen=True, slots=True)
class PlatformCall:
    kind: Literal["search", "detail"]
    keyword: str | None = None
    page_number: int | None = None
    cursor: str | None = None
    item_id: str | None = None


@dataclass(slots=True)
class MutableClock:
    value: datetime

    def __call__(self) -> datetime:
        return self.value

    def advance(self) -> None:
        self.value += PLATFORM_STEP


class FakeCollectorPort:
    def __init__(
        self,
        search_pages: Mapping[SearchKey, SearchPageCapture],
        item_details: Mapping[str, ItemDetailCapture],
        *,
        block_first_call: bool = False,
    ) -> None:
        self._search_pages = dict(search_pages)
        self._item_details = dict(item_details)
        self._block_first_call = block_first_call
        self._blocked_once = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[PlatformCall] = []
        self.active_calls = 0
        self.max_active_calls = 0
        self.failed_search_keys: set[SearchKey] = set()
        self.timeout_search_keys: set[SearchKey] = set()
        self.failed_detail_ids: set[str] = set()
        self.search_evidence: dict[SearchKey, ResponseEvidence] = {}
        self.detail_evidence: dict[str, ResponseEvidence] = {}

    def set_item_detail(self, item_id: str, capture: ItemDetailCapture) -> None:
        self._item_details[item_id] = capture

    def set_search_page(self, key: SearchKey, capture: SearchPageCapture) -> None:
        self._search_pages[key] = capture

    def block_next_call(self) -> None:
        self._block_first_call = True
        self._blocked_once = False
        self.started.clear()
        self.release.clear()

    async def fetch_search_page(
        self,
        *,
        keyword: str,
        page_number: int,
        cursor: str | None,
        continuity_proofs: tuple[SearchPageContinuityProof, ...] = (),
    ) -> NavigationResponse[SearchPageCapture]:
        del continuity_proofs
        key = (keyword, page_number, cursor)
        capture = self._search_pages[key]
        self.calls.append(
            PlatformCall(
                kind="search",
                keyword=keyword,
                page_number=page_number,
                cursor=cursor,
            )
        )
        await self._platform_yield()
        if key in self.timeout_search_keys:
            raise TimeoutError("模拟搜索结果未知")
        if key in self.failed_search_keys:
            raise RuntimeError("模拟搜索平台传输失败")
        evidence = self.search_evidence.get(key, ResponseEvidence(http_status=200))
        return NavigationResponse(value=capture, evidence=evidence)

    async def fetch_item_detail(
        self,
        *,
        item_id: str,
    ) -> NavigationResponse[ItemDetailCapture]:
        capture = self._item_details[item_id]
        self.calls.append(PlatformCall(kind="detail", item_id=item_id))
        await self._platform_yield()
        if item_id in self.failed_detail_ids:
            raise RuntimeError("模拟详情平台传输失败")
        evidence = self.detail_evidence.get(item_id, ResponseEvidence(http_status=200))
        return NavigationResponse(value=capture, evidence=evidence)

    async def _platform_yield(self) -> None:
        self.active_calls += 1
        self.max_active_calls = max(self.max_active_calls, self.active_calls)
        try:
            if self._block_first_call and not self._blocked_once:
                self._blocked_once = True
                self.started.set()
                await self.release.wait()
            await asyncio.sleep(0)
        finally:
            self.active_calls -= 1


@dataclass(slots=True)
class CollectorContext:
    connection: sqlite3.Connection
    repository: ResearchRepository
    port: FakeCollectorPort
    collector: ResearchCollector
    clock: MutableClock
    fence: WorkerFence
    job_id: str


@dataclass(slots=True)
class PreviewContext:
    connection: sqlite3.Connection
    repository: ResearchRepository
    port: FakeCollectorPort
    collector: ResearchCollector
    clock: MutableClock
    fence: WorkerFence


@pytest.fixture
def collector_context(tmp_path: Path) -> Iterator[CollectorContext]:
    connection = initialize_database(tmp_path / "collector.sqlite3")
    repository = ResearchRepository(connection)
    now = datetime(2026, 7, 11, 8, 0, tzinfo=UTC)
    created = repository.create_or_reuse_job(
        ResearchRequest(
            original_keyword=ORIGINAL_KEYWORD,
            alias_keyword=ALIAS_KEYWORD,
            exclude_terms=("配件", "求购", "维修", "租赁"),
        ),
        now=now,
    ).job
    active = repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        coverage_state="collecting",
        now=now,
    )
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("collector-test", now=now)
    clock = MutableClock(now)
    port = FakeCollectorPort(_search_pages(), _item_details())
    collector = ResearchCollector(connection, port, clock=clock, login_available=lambda: True)
    try:
        yield CollectorContext(
            connection=connection,
            repository=repository,
            port=port,
            collector=collector,
            clock=clock,
            fence=lease.fence,
            job_id=active.job_id,
        )
    finally:
        connection.close()


@pytest.fixture
def preview_context(tmp_path: Path) -> Iterator[PreviewContext]:
    connection = initialize_database(tmp_path / "preview.sqlite3")
    repository = ResearchRepository(connection)
    now = datetime(2026, 8, 5, 4, 30, tzinfo=UTC)
    clock = MutableClock(now)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("preview-test", now=now)
    port = FakeCollectorPort({}, {})
    collector = ResearchCollector(connection, port, clock=clock, login_available=lambda: True)
    try:
        yield PreviewContext(
            connection=connection,
            repository=repository,
            port=port,
            collector=collector,
            clock=clock,
            fence=lease.fence,
        )
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_calibrated_page_is_promoted_without_another_navigation(
    preview_context: PreviewContext,
) -> None:
    context = preview_context
    keyword = "DDR4 3200 16G 笔记本内存"
    goal = _memory_purchase_goal()
    context.port.set_search_page(
        (keyword, 1, None),
        _search_capture(
            [
                _search_item(
                    f"laptop-memory-{index}",
                    f"品牌{index} DDR4 3200 16G 笔记本内存 SO-DIMM",
                    "168",
                )
                for index in range(10)
            ],
            total_count=10,
        ),
    )
    draft = context.repository.create_research_draft(
        "为 FA506IV 购买两根兼容内存",
        goal,
        explicit_keyword=keyword,
        now=context.clock.value,
    )

    probe = await context.collector.run_query_probe(
        draft.draft_id,
        keyword,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    assert probe.status == "accepted"
    assert context.port.calls == [PlatformCall("search", keyword, 1, None)]

    created = context.repository.create_or_reuse_job(
        ResearchRequest(original_keyword=keyword),
        now=context.clock.value,
    ).job
    context.repository.save_purchase_goal(created.job_id, goal, source="draft", now=context.clock.value)
    context.repository.bind_research_draft_job(draft.draft_id, created.job_id, now=context.clock.value)
    active = context.repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        coverage_state="collecting",
        now=context.clock.value,
    )
    calls_before = len(context.port.calls)
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)

    await context.collector.run_step(active, worker_fence=context.fence, now=context.clock.value)

    assert len(context.port.calls) == calls_before
    promoted = context.repository.get_query_probe(probe.probe_id)
    assert promoted is not None
    assert promoted.promoted_query_id is not None
    assert promoted.promoted_page_id is not None
    assert context.connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 1
    event = context.connection.execute(
        "SELECT budget_event_id, job_id, outcome FROM budget_event WHERE navigation_kind = 'search'"
    ).fetchone()
    assert event is not None
    assert event["job_id"] is None
    assert event["outcome"] == "completed"
    assert (
        context.connection.execute(
            "SELECT budget_event_id FROM query_probe WHERE probe_id = ?",
            (probe.probe_id,),
        ).fetchone()[0]
        == event["budget_event_id"]
    )


@pytest.mark.asyncio
async def test_preview_rejects_desktop_dominated_16x2_without_formal_job(
    preview_context: PreviewContext,
) -> None:
    context = preview_context
    keyword = "16X2"
    titles = (
        "金士顿 DDR4 3200 16G 台式机内存条",
        "海盗船 DDR4 3200 16GB×2 台式机套条",
        "三星 DDR4 2666 16G 台式机 DIMM",
        "服务器 REG ECC 16G 内存",
        "DDR4 台式机内存散热马甲",
        "金士顿 16G 台式内存条",
        "三星 DDR4 3200 16G 笔记本内存 SO-DIMM",
        "海力士 DDR4 3200 16GB 笔记本内存 SO-DIMM",
        "DDR4 16G 内存条，规格看图",
        "笔记本内存盒 空盒",
    )
    context.port.set_search_page(
        (keyword, 1, None),
        _search_capture(
            [_search_item(f"mixed-{index}", title, "160") for index, title in enumerate(titles)],
            total_count=len(titles),
            next_cursor="must-not-be-visited",
        ),
    )
    draft = context.repository.create_research_draft(
        "为笔记本购买 16GB×2 内存",
        _memory_purchase_goal(),
        explicit_keyword=keyword,
        now=context.clock.value,
    )

    probe = await context.collector.run_query_probe(
        draft.draft_id,
        keyword,
        worker_fence=context.fence,
        now=context.clock.value,
    )

    assert probe.status == "rejected"
    assert len(context.port.calls) == 1
    assert context.port.calls[0] == PlatformCall("search", keyword, 1, None)
    stored_draft = context.repository.get_research_draft(draft.draft_id)
    assert stored_draft is not None and stored_draft.job_id is None
    assert context.connection.execute("SELECT count(*) FROM research_job").fetchone()[0] == 0
    assert context.connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    [
        ResponseEvidence(http_status=403),
        ResponseEvidence(http_status=429),
        ResponseEvidence(http_status=200, visible_challenge=ChallengeMarker.BAXIA_DIALOG),
    ],
)
async def test_preview_risk_blocks_second_probe_without_external_call(
    preview_context: PreviewContext,
    evidence: ResponseEvidence,
) -> None:
    context = preview_context
    first_keyword = "DDR4 3200 16G 笔记本内存"
    context.port.set_search_page(
        (first_keyword, 1, None),
        _search_capture([], total_count=0),
    )
    context.port.search_evidence[(first_keyword, 1, None)] = evidence
    first_draft = context.repository.create_research_draft(
        "第一次预览",
        _memory_purchase_goal(),
        now=context.clock.value,
    )

    with pytest.raises(RiskPausedError):
        await context.collector.run_query_probe(
            first_draft.draft_id,
            first_keyword,
            worker_fence=context.fence,
            now=context.clock.value,
        )
    first_probe = context.repository.list_query_probes(first_draft.draft_id)[0]
    assert first_probe.status == "paused_risk"
    assert len(context.port.calls) == 1

    second_draft = context.repository.create_research_draft(
        "第二次预览",
        _memory_purchase_goal(),
        now=context.clock.value,
    )
    with pytest.raises(RiskPausedError):
        await context.collector.run_query_probe(
            second_draft.draft_id,
            "DDR4 笔记本内存",
            worker_fence=context.fence,
            now=context.clock.value,
        )
    assert len(context.port.calls) == 1
    assert context.repository.list_query_probes(second_draft.draft_id) == ()


def test_reserved_preview_crash_releases_probe_for_a_new_reservation(
    preview_context: PreviewContext,
) -> None:
    context = preview_context
    draft = context.repository.create_research_draft(
        "调用前中断",
        _memory_purchase_goal(),
        now=context.clock.value,
    )
    probe = context.repository.begin_query_probe(
        draft.draft_id,
        "DDR4 笔记本内存",
        now=context.clock.value,
    )
    first_key = f"query-preview-{probe.probe_id}-1"
    SafetyRepository(context.connection).reserve_query_probe(
        probe.probe_id,
        first_key,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    context.clock.value += WORKER_LEASE_TTL + timedelta(milliseconds=1)

    takeover = WorkerLeaseRepository(context.connection).acquire_or_takeover(
        "preview-takeover-before-call",
        now=context.clock.value,
    )

    recovered = context.repository.get_query_probe(probe.probe_id)
    assert takeover.recovery.reserved_cancelled == 1
    assert recovered is not None
    assert recovered.status == "collecting"
    assert (
        context.connection.execute(
            "SELECT budget_event_id FROM query_probe WHERE probe_id = ?",
            (probe.probe_id,),
        ).fetchone()[0]
        is None
    )
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE reservation_id = ?",
            (first_key,),
        ).fetchone()[0]
        == "cancelled_without_call"
    )


def test_called_preview_crash_fails_probe_and_starts_recovery_quarantine(
    preview_context: PreviewContext,
) -> None:
    context = preview_context
    draft = context.repository.create_research_draft(
        "调用后中断",
        _memory_purchase_goal(),
        now=context.clock.value,
    )
    probe = context.repository.begin_query_probe(
        draft.draft_id,
        "DDR4 笔记本内存",
        now=context.clock.value,
    )
    operation_key = f"query-preview-{probe.probe_id}-1"
    safety = SafetyRepository(context.connection)
    safety.reserve_query_probe(
        probe.probe_id,
        operation_key,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    safety.authorize_query_probe_call(
        probe.probe_id,
        operation_key,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    context.clock.value += WORKER_LEASE_TTL + timedelta(milliseconds=1)

    takeover = WorkerLeaseRepository(context.connection).acquire_or_takeover(
        "preview-takeover-after-call",
        now=context.clock.value,
    )

    recovered = context.repository.get_query_probe(probe.probe_id)
    stored_draft = context.repository.get_research_draft(draft.draft_id)
    assert takeover.recovery.platform_called_failed == 1
    assert takeover.recovery.quarantine_until is not None
    assert recovered is not None
    assert (recovered.status, recovered.decision_reason) == (
        "failed",
        "worker_crash_after_platform_call",
    )
    assert stored_draft is not None and stored_draft.state == "draft"
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE reservation_id = ?",
            (operation_key,),
        ).fetchone()[0]
        == "failed"
    )


@pytest.mark.asyncio
async def test_two_phase_collection_preserves_queries_deduplicates_and_persists_details(
    collector_context: CollectorContext,
) -> None:
    context = collector_context

    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)

    search_calls = [call for call in context.port.calls if call.kind == "search"]
    detail_calls = [call for call in context.port.calls if call.kind == "detail"]
    assert [(call.keyword, call.page_number, call.cursor) for call in search_calls] == [
        (ORIGINAL_KEYWORD, 1, None),
        (ORIGINAL_KEYWORD, 2, "original-page-2"),
        (ALIAS_KEYWORD, 1, None),
    ]
    assert len({call.keyword for call in search_calls}) == 2
    first_detail_index = next(index for index, call in enumerate(context.port.calls) if call.kind == "detail")
    assert all(call.kind == "search" for call in context.port.calls[:first_detail_index])
    assert {call.item_id for call in detail_calls} == {"item-a", "item-c", "item-e"}
    assert len(detail_calls) == len({call.item_id for call in detail_calls}) == 3

    research_items = context.connection.execute(
        """
        SELECT item_id, relevance, exclusion_reason, detail_status
        FROM research_item WHERE job_id = ? ORDER BY item_id
        """,
        (context.job_id,),
    ).fetchall()
    assert [tuple(row) for row in research_items] == [
        ("item-a", "relevant", None, "succeeded"),
        ("item-b", "excluded", "user_exclude_term", "not_applicable"),
        ("item-c", "uncertain", None, "succeeded"),
        ("item-d", "excluded", "user_exclude_term", "not_applicable"),
        ("item-e", "relevant", None, "succeeded"),
    ]
    profile = context.repository.ensure_selection_profile(context.job_id, now=context.clock.value)
    selection_evidence = [
        json.loads(str(row[0]))
        for row in context.connection.execute(
            "SELECT selection_evidence_json FROM research_item WHERE job_id = ?",
            (context.job_id,),
        )
    ]
    assert selection_evidence
    assert all(evidence["profile_hash"] == profile.profile_hash for evidence in selection_evidence)
    assert all(evidence["profile_revision"] == profile.revision for evidence in selection_evidence)
    assert all(evidence["profile_source"] == profile.source for evidence in selection_evidence)
    detail_signals = [
        (json.loads(str(row[0])), str(row[1]))
        for row in context.connection.execute(
            """
            SELECT item.detail_signals_json, detail.collected_at
            FROM research_item item
            JOIN item_detail detail
              ON detail.job_id = item.job_id AND detail.item_id = item.item_id
            WHERE item.job_id = ?
            """,
            (context.job_id,),
        )
    ]
    assert detail_signals
    assert all(signals["profile_hash"] == profile.profile_hash for signals, _collected_at in detail_signals)
    assert all(signals["profile_revision"] == profile.revision for signals, _collected_at in detail_signals)
    assert all(signals["profile_source"] == profile.source for signals, _collected_at in detail_signals)
    assert all(signals["calculation_source"] == "detail_capture" for signals, _collected_at in detail_signals)
    assert all(signals["computed_at"] == collected_at for signals, collected_at in detail_signals)
    assert (
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 5
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM query_item WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 7
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM item_detail WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 3
    )
    assert [
        str(row[0])
        for row in context.connection.execute(
            "SELECT source_url FROM item_image WHERE job_id = ? ORDER BY item_id, position",
            (context.job_id,),
        )
    ] == [
        "https://gw.alicdn.com/item-a-1.jpg",
        "https://gw.alicdn.com/item-c-1.jpg",
        "https://gw.alicdn.com/item-e-1.jpg",
    ]
    assert [
        tuple(row)
        for row in context.connection.execute(
            "SELECT item_id, status FROM detail_attempt WHERE job_id = ? ORDER BY item_id",
            (context.job_id,),
        )
    ] == [
        ("item-a", "succeeded"),
        ("item-c", "succeeded"),
        ("item-e", "succeeded"),
    ]
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND outcome = 'completed'",
            (context.job_id,),
        ).fetchone()[0]
        == 6
    )
    assert [
        tuple(row)
        for row in context.connection.execute(
            "SELECT position, relevant_item_count FROM query_variant WHERE job_id = ? ORDER BY position",
            (context.job_id,),
        )
    ] == [(1, 1), (2, 2)]


@pytest.mark.asyncio
async def test_detail_classification_keeps_complete_fields_after_partial_rediscovery(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    complete = _search_item(
        "item-a",
        "小米 Pad 7S Pro 12+256 近乎全新无磕碰",
        "2300",
    )
    context.port.set_search_page(
        (ORIGINAL_KEYWORD, 1, None),
        _search_capture([complete], total_count=1, next_cursor="original-page-2"),
    )
    context.port.set_search_page(
        (ORIGINAL_KEYWORD, 2, "original-page-2"),
        _search_capture([{"itemId": "item-a"}], total_count=1),
    )
    context.port.set_search_page(
        (ALIAS_KEYWORD, 1, None),
        _search_capture([{"itemId": "item-a"}], total_count=1),
    )

    await _run_until_state(context, TaskState.COLLECTING_DETAILS)

    assert all(call.kind == "search" for call in context.port.calls)
    rows = cast(Any, collector_module)._classification_rows(context.connection, context.job_id)
    assert len(rows) == 1
    row = rows[0]
    assert str(row["title"]) == complete["title"]
    assert int(row["price_cents"]) == 230_000
    assert str(row["region"]) == "杭州"
    assert str(row["thumbnail_url"]) == "https://gw.alicdn.com/item-a-list.jpg"
    assert json.loads(str(row["list_snapshot_json"])) == complete


@pytest.mark.asyncio
async def test_accessory_defects_remain_in_detail_queue_and_do_not_become_body_flags(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    context.repository.update_selection_profile(
        context.job_id,
        SelectionProfile.from_explicit(
            defect_terms=("磕碰", "划痕"),
            gift_terms=("保护壳", "键盘", "触控笔", "充电器"),
        ),
        now=context.clock.value,
    )
    accessory_title = "小米7sPRO12+256 平板无磕碰，赠送保护壳有划痕/键盘有磕碰"
    context.port.set_search_page(
        (ORIGINAL_KEYWORD, 1, None),
        _search_capture(
            [
                _search_item("item-a", accessory_title, "1599"),
                _search_item("item-b", "小米7sPRO12+256 配件专拍", "99"),
            ],
            total_count=4,
            next_cursor="original-page-2",
        ),
    )
    context.port.set_search_page(
        (ALIAS_KEYWORD, 1, None),
        _search_capture(
            [
                _search_item("item-a", accessory_title, "1599"),
                _search_item("item-e", "小米 7S Pro 12+256 九五新", "1699"),
                _search_item("item-b", "小米7sPRO12+256 配件专拍", "99"),
            ],
            total_count=3,
        ),
    )
    context.port.set_item_detail(
        "item-a",
        _detail_capture(
            "item-a",
            "1599",
            description="平板本体无磕碰，赠送保护壳有划痕/键盘有磕碰。",
        ),
    )

    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)

    assert "item-a" in {call.item_id for call in context.port.calls if call.kind == "detail"}
    row = context.connection.execute(
        """
        SELECT detail_selected, detail_status, selection_evidence_json, detail_signals_json
        FROM research_item WHERE job_id = ? AND item_id = 'item-a'
        """,
        (context.job_id,),
    ).fetchone()
    assert row is not None
    selection_evidence = json.loads(str(row["selection_evidence_json"]))
    detail_signals = json.loads(str(row["detail_signals_json"]))
    assert (int(row["detail_selected"]), str(row["detail_status"])) == (1, "succeeded")
    assert selection_evidence["reason"] == "relevant_in_budget"
    assert any(value.startswith("accessory_defect=") for value in selection_evidence["evidence"])
    assert detail_signals["defect_flags"] == []
    assert {flag["term"] for flag in detail_signals["accessory_defect_flags"]} == {"划痕"}
    assert {flag["term"] for flag in detail_signals["uncertain_defect_flags"]} == {"磕碰"}


@pytest.mark.asyncio
async def test_detail_queue_prioritizes_high_potential_items_within_the_same_lane(
    collector_context: CollectorContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = collector_context
    context.repository.update_selection_profile(
        context.job_id,
        SelectionProfile.from_explicit(gift_terms=("原装键盘",)),
        now=context.clock.value,
    )
    sparse_gift = _search_item(
        "gift-sparse",
        "小米7sPRO12+256 近乎全新，赠送原装键盘",
        "2300",
    )
    sparse_gift.pop("region")
    sparse_gift.pop("thumbnail_url")
    context.port.set_search_page(
        (ORIGINAL_KEYWORD, 1, None),
        _search_capture(
            [
                _search_item("plain", "小米7sPRO12+256 自用平板", "2300"),
                _search_item("near-new", "小米7sPRO12+256 近乎全新", "2300"),
                sparse_gift,
                _search_item(
                    "gift-complete",
                    "小米7sPRO12+256 近乎全新，赠送原装键盘",
                    "2300",
                ),
                _search_item(
                    "below-band",
                    "小米7sPRO12+256 近乎全新，赠送原装键盘",
                    "1900",
                ),
            ],
            total_count=5,
        ),
    )
    context.port.set_search_page(
        (ALIAS_KEYWORD, 1, None),
        _search_capture([], total_count=0),
    )
    for item_id in ("plain", "near-new", "gift-sparse", "gift-complete", "below-band"):
        price = "1900" if item_id == "below-band" else "2300"
        context.port.set_item_detail(item_id, _detail_capture(item_id, price))

    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    preferred_request = ResearchRequest(
        original_keyword=ORIGINAL_KEYWORD,
        alias_keyword=ALIAS_KEYWORD,
        min_price_cents=200_000,
        max_price_cents=250_000,
        include_terms=("原装键盘",),
        exclude_terms=("配件", "求购", "维修", "租赁"),
    )

    def get_preferred_request(_job_id: str) -> ResearchRequest:
        return preferred_request

    monkeypatch.setattr(
        cast(Any, context.collector)._jobs,
        "get_research_request",
        get_preferred_request,
    )
    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)

    detail_ids = [call.item_id for call in context.port.calls if call.kind == "detail"]
    assert detail_ids == ["gift-complete", "gift-sparse", "near-new", "plain", "below-band"]
    assert len(context.port.calls) == 7
    priorities = context.connection.execute(
        """
        SELECT DISTINCT detail_priority FROM research_item
        WHERE job_id = ? AND detail_selected = 1
        """,
        (context.job_id,),
    ).fetchall()
    assert [int(row[0]) for row in priorities] == [0]


@pytest.mark.asyncio
async def test_detail_exclusion_is_persisted_and_refreshes_query_counts(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.set_item_detail(
        "item-a",
        _detail_capture(
            "item-a",
            "1599",
            description="屏幕维修过，目前可以正常使用。",
        ),
    )

    revisions_before = {
        int(row["position"]): int(row["revision"])
        for row in context.connection.execute(
            "SELECT position, revision FROM query_variant WHERE job_id = ?",
            (context.job_id,),
        )
    }
    await _run_one_step(context, context.collector)
    collecting = context.repository.get_job(context.job_id)
    assert collecting is not None and collecting.state is TaskState.COLLECTING_DETAILS
    counts_after_detail = [
        tuple(row)
        for row in context.connection.execute(
            """
            SELECT position, relevant_item_count, revision
            FROM query_variant WHERE job_id = ? ORDER BY position
            """,
            (context.job_id,),
        )
    ]
    assert [(position, relevant) for position, relevant, _revision in counts_after_detail] == [(1, 0), (2, 1)]
    assert all(revision == revisions_before[position] + 1 for position, _relevant, revision in counts_after_detail)

    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)

    item = context.connection.execute(
        """
        SELECT relevance, exclusion_reason, detail_status
        FROM research_item WHERE job_id = ? AND item_id = 'item-a'
        """,
        (context.job_id,),
    ).fetchone()
    assert item is not None
    assert tuple(item) == ("excluded", "detail_user_exclude_term", "succeeded")
    final_query_counts = [
        tuple(row)
        for row in context.connection.execute(
            """
            SELECT position, relevant_item_count, revision
            FROM query_variant WHERE job_id = ? ORDER BY position
            """,
            (context.job_id,),
        )
    ]
    assert final_query_counts == counts_after_detail
    assert (
        context.connection.execute(
            """
            SELECT count(*) FROM research_item
            WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
              AND detail_status = 'succeeded'
            """,
            (context.job_id,),
        ).fetchone()[0]
        == 2
    )
    ResearchAnalyzer(context.connection).ensure_scored(
        context.job_id,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM detail_attempt WHERE job_id = ? AND status = 'succeeded'",
            (context.job_id,),
        ).fetchone()[0]
        == 3
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ? AND score IS NOT NULL",
            (context.job_id,),
        ).fetchone()[0]
        == 2
    )


@pytest.mark.asyncio
async def test_known_detail_failure_atomically_finishes_attempt_without_replay(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.failed_detail_ids.add("item-a")
    job = context.repository.get_job(context.job_id)
    assert job is not None
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)

    await context.collector.run_step(
        job,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    context.clock.advance()

    attempt = context.connection.execute(
        "SELECT status, error_code FROM detail_attempt WHERE job_id = ? AND item_id = 'item-a'",
        (context.job_id,),
    ).fetchone()
    event = context.connection.execute(
        "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'detail'",
        (context.job_id,),
    ).fetchone()
    assert attempt is not None and tuple(attempt) == (
        "permanent_failure",
        "platform_navigation_failed",
    )
    assert event is not None and event["outcome"] == "failed"
    assert (
        context.connection.execute(
            "SELECT detail_status FROM research_item WHERE job_id = ? AND item_id = 'item-a'",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )
    assert (
        context.connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        is None
    )

    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)
    detail_ids = [call.item_id for call in context.port.calls if call.kind == "detail"]
    assert detail_ids.count("item-a") == 1


@pytest.mark.asyncio
async def test_all_detail_failures_still_wait_for_complete_candidate_scan(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.failed_detail_ids.update({"item-a", "item-c", "item-e"})

    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)

    detail_ids = [call.item_id for call in context.port.calls if call.kind == "detail"]
    assert all(isinstance(item_id, str) for item_id in detail_ids)
    assert sorted(item_id for item_id in detail_ids if isinstance(item_id, str)) == ["item-a", "item-c", "item-e"]
    assert (
        context.connection.execute(
            "SELECT count(*) FROM item_detail WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )
    assert [
        tuple(row)
        for row in context.connection.execute(
            """
            SELECT item_id, detail_status FROM research_item
            WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
            ORDER BY item_id
            """,
            (context.job_id,),
        )
    ] == [
        ("item-a", "failed"),
        ("item-c", "failed"),
        ("item-e", "failed"),
    ]
    job = context.repository.get_job(context.job_id)
    assert job is not None
    assert job.state is TaskState.AWAITING_SHORTLIST
    assert job.coverage_state == "partial"
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.asyncio
async def test_list_filter_skips_every_detail_but_still_waits_for_complete_candidate_scan(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    context.repository.update_selection_profile(
        context.job_id,
        SelectionProfile.from_explicit(
            min_price_cents=200_000,
            max_price_cents=250_000,
        ),
        now=context.clock.value,
    )

    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)

    assert [call for call in context.port.calls if call.kind == "detail"] == []
    counts = context.connection.execute(
        """
        SELECT count(*) AS unique_items,
               sum(relevance IN ('relevant', 'uncertain')) AS eligible_items,
               sum(
                   relevance IN ('relevant', 'uncertain')
                   AND detail_selected = 0
                   AND detail_status = 'not_applicable'
               ) AS skipped_items
        FROM research_item WHERE job_id = ?
        """,
        (context.job_id,),
    ).fetchone()
    assert counts is not None
    assert tuple(counts) == (5, 3, 3)
    current = context.repository.get_job(context.job_id)
    assert current is not None and current.state is TaskState.AWAITING_SHORTLIST
    assert current.finished_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail_selected", "detail_status"),
    [
        (1, "not_applicable"),
        (0, "pending"),
    ],
)
async def test_detail_stage_refuses_inconsistent_selection_status_closure(
    collector_context: CollectorContext,
    detail_selected: int,
    detail_status: str,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.connection.execute(
        """
        UPDATE research_item
        SET detail_selected = 0, detail_status = 'not_applicable'
        WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
        """,
        (context.job_id,),
    )
    candidate = context.connection.execute(
        """
        SELECT item_id FROM research_item
        WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
        ORDER BY item_id LIMIT 1
        """,
        (context.job_id,),
    ).fetchone()
    assert candidate is not None
    context.connection.execute(
        """
        UPDATE research_item SET detail_selected = ?, detail_status = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (detail_selected, detail_status, context.job_id, str(candidate["item_id"])),
    )
    context.connection.commit()
    current = context.repository.get_job(context.job_id)
    assert current is not None

    with pytest.raises(collector_module.CollectorStateError, match="筛选状态闭包"):
        await context.collector.run_step(
            current,
            worker_fence=context.fence,
            now=context.clock.value,
        )


@pytest.mark.asyncio
async def test_known_search_failure_marks_query_partial_and_never_replays_page(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    failed_key = (ORIGINAL_KEYWORD, 1, None)
    context.port.failed_search_keys.add(failed_key)
    job = context.repository.get_job(context.job_id)
    assert job is not None

    await context.collector.run_step(
        job,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    context.clock.advance()

    first_query = context.repository.get_query_checkpoints(context.job_id)[0]
    assert (first_query.state, first_query.coverage_state, first_query.stop_reason) == (
        "partial",
        "partial",
        StopReason.FETCH_ERROR,
    )
    await _run_until_state(context, TaskState.AWAITING_SHORTLIST)
    failed_calls = [call for call in context.port.calls if (call.keyword, call.page_number, call.cursor) == failed_key]
    assert len(failed_calls) == 1


@pytest.mark.asyncio
async def test_unknown_search_timeout_keeps_platform_call_unsettled(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    first_key = (ORIGINAL_KEYWORD, 1, None)
    context.port.timeout_search_keys.add(first_key)
    job = context.repository.get_job(context.job_id)
    assert job is not None

    with pytest.raises(PlatformNavigationError, match="调用结果未知"):
        await context.collector.run_step(
            job,
            worker_fence=context.fence,
            now=context.clock.value,
        )

    event = context.connection.execute(
        "SELECT reservation_id, outcome FROM budget_event WHERE job_id = ?",
        (context.job_id,),
    ).fetchone()
    gate = context.connection.execute(
        "SELECT active_operation_id, active_operation_phase FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    first_query = context.repository.get_query_checkpoints(context.job_id)[0]
    assert event is not None and gate is not None
    assert tuple(event)[1] == "platform_called"
    assert tuple(gate) == (event["reservation_id"], "platform_called")
    assert first_query.state == "pending"


@pytest.mark.asyncio
async def test_login_risk_finishes_search_checkpoint_before_persistent_pause(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    first_key = (ORIGINAL_KEYWORD, 1, None)
    context.port.search_evidence[first_key] = ResponseEvidence(
        business_codes=(BusinessCode.SESSION_EXPIRED,),
    )
    job = context.repository.get_job(context.job_id)
    assert job is not None

    await context.collector.run_step(
        job,
        worker_fence=context.fence,
        now=context.clock.value,
    )

    first_query = context.repository.get_query_checkpoints(context.job_id)[0]
    paused = context.repository.get_job(context.job_id)
    assert (first_query.state, first_query.stop_reason) == ("partial", StopReason.FETCH_ERROR)
    assert paused is not None and paused.state is TaskState.PAUSED_LOGIN
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'search'",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM search_page WHERE query_id = ?",
            (first_query.query_id,),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.asyncio
async def test_search_risk_with_discarded_payload_pauses_before_parsing(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    first_key = (ORIGINAL_KEYWORD, 1, None)
    context.port.set_search_page(first_key, SearchPageCapture(network_payload=None, dom_payload=None))
    context.port.search_evidence[first_key] = ResponseEvidence(http_status=403)
    job = context.repository.get_job(context.job_id)
    assert job is not None

    await context.collector.run_step(
        job,
        worker_fence=context.fence,
        now=context.clock.value,
    )

    paused = context.repository.get_job(context.job_id)
    query = context.repository.get_query_checkpoints(context.job_id)[0]
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    assert (query.state, query.stop_reason, query.page_count) == ("partial", StopReason.FETCH_ERROR, 0)
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'search'",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )


@pytest.mark.asyncio
async def test_http_risk_finishes_detail_attempt_before_persistent_pause(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.detail_evidence["item-a"] = ResponseEvidence(http_status=403)
    job = context.repository.get_job(context.job_id)
    assert job is not None

    await context.collector.run_step(
        job,
        worker_fence=context.fence,
        now=context.clock.value,
    )

    attempt = context.connection.execute(
        "SELECT status, error_code FROM detail_attempt WHERE job_id = ? AND item_id = 'item-a'",
        (context.job_id,),
    ).fetchone()
    paused = context.repository.get_job(context.job_id)
    assert attempt is not None and tuple(attempt) == (
        "permanent_failure",
        "platform_navigation_failed",
    )
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'detail'",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )


@pytest.mark.asyncio
async def test_login_signal_during_cancel_still_persists_global_pause(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    first_key = (ORIGINAL_KEYWORD, 1, None)
    context.port.block_next_call()
    context.port.search_evidence[first_key] = ResponseEvidence(
        business_codes=(BusinessCode.SESSION_EXPIRED,),
    )
    job = context.repository.get_job(context.job_id)
    assert job is not None
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)
    running = asyncio.create_task(
        context.collector.run_step(
            job,
            worker_fence=context.fence,
            now=context.clock.value,
        )
    )
    await asyncio.wait_for(context.port.started.wait(), timeout=1)

    context.repository.cancel_job(context.job_id, now=context.clock.value)
    context.port.release.set()
    await asyncio.wait_for(running, timeout=1)

    cancelled = context.repository.get_job(context.job_id)
    query = context.repository.get_query_checkpoints(context.job_id)[0]
    pause = SafetyRepository(context.connection).get_pause_snapshot()
    assert cancelled is not None and cancelled.state is TaskState.CANCELLED
    assert (query.state, query.stop_reason) == ("partial", StopReason.CANCELLED)
    assert pause.login_paused is True
    assert pause.risk_paused is False
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )
    assert (
        context.connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        is None
    )


@pytest.mark.asyncio
async def test_http_risk_during_detail_cancel_finishes_attempt_and_persists_pause(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.block_next_call()
    context.port.detail_evidence["item-a"] = ResponseEvidence(http_status=403)
    job = context.repository.get_job(context.job_id)
    assert job is not None
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)
    running = asyncio.create_task(
        context.collector.run_step(
            job,
            worker_fence=context.fence,
            now=context.clock.value,
        )
    )
    await asyncio.wait_for(context.port.started.wait(), timeout=1)

    context.repository.cancel_job(context.job_id, now=context.clock.value)
    context.port.release.set()
    await asyncio.wait_for(running, timeout=1)

    cancelled = context.repository.get_job(context.job_id)
    attempt = context.connection.execute(
        "SELECT status, error_code FROM detail_attempt WHERE job_id = ? AND item_id = 'item-a'",
        (context.job_id,),
    ).fetchone()
    pause = SafetyRepository(context.connection).get_pause_snapshot()
    assert cancelled is not None and cancelled.state is TaskState.CANCELLED
    assert attempt is not None and tuple(attempt) == (
        "permanent_failure",
        "platform_navigation_failed",
    )
    assert pause.risk_paused is True
    assert (
        context.connection.execute(
            "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'detail'",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )
    assert (
        context.connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        is None
    )


@pytest.mark.asyncio
async def test_normal_detail_response_during_cancel_writes_cancelled_checkpoint(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.block_next_call()
    job = context.repository.get_job(context.job_id)
    assert job is not None
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)
    running = asyncio.create_task(
        context.collector.run_step(
            job,
            worker_fence=context.fence,
            now=context.clock.value,
        )
    )
    await asyncio.wait_for(context.port.started.wait(), timeout=1)

    context.repository.cancel_job(context.job_id, now=context.clock.value)
    context.port.release.set()
    await asyncio.wait_for(running, timeout=1)

    attempt = context.connection.execute(
        "SELECT status, error_code FROM detail_attempt WHERE job_id = ? AND item_id = 'item-a'",
        (context.job_id,),
    ).fetchone()
    event = context.connection.execute(
        "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'detail'",
        (context.job_id,),
    ).fetchone()
    assert attempt is not None and tuple(attempt) == (
        "cancelled",
        "cancelled_during_platform_call",
    )
    assert event is not None and event["outcome"] == "failed"
    assert (
        context.connection.execute(
            "SELECT count(*) FROM item_detail WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        context.connection.execute(
            "SELECT detail_status FROM research_item WHERE job_id = ? AND item_id = 'item-a'",
            (context.job_id,),
        ).fetchone()[0]
        == "failed"
    )
    assert (
        context.connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        is None
    )


@pytest.mark.asyncio
async def test_partial_detail_without_core_fields_is_saved_without_fabricated_item_detail(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    context.port.set_item_detail(
        "item-a",
        ItemDetailCapture(
            network_payload={
                "data": {
                    "itemDO": {
                        "itemId": "item-a",
                        "desc": "只有描述，标题和价格缺失。",
                    }
                }
            },
            dom_payload=None,
        ),
    )

    await _run_one_step(context, context.collector)

    attempt = context.connection.execute(
        "SELECT status, error_code, safe_details_json FROM detail_attempt WHERE job_id = ? AND item_id = 'item-a'",
        (context.job_id,),
    ).fetchone()
    assert attempt is not None
    assert tuple(attempt)[:2] == ("permanent_failure", "detail_required_fields_missing")
    safe_details = json.loads(str(attempt["safe_details_json"]))
    assert safe_details["detail_snapshot"]["title"] is None
    assert safe_details["detail_snapshot"]["price_cents"] is None
    assert (
        context.connection.execute(
            "SELECT count(*) FROM item_detail WHERE job_id = ? AND item_id = 'item-a'",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.asyncio
async def test_stale_fence_cannot_finalize_search_stage(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_call_count(context, 3)
    stale_job = context.repository.get_job(context.job_id)
    assert stale_job is not None and stale_job.state is TaskState.COLLECTING_SEARCH
    context.clock.value += WORKER_LEASE_TTL + timedelta(milliseconds=1)
    WorkerLeaseRepository(context.connection).acquire_or_takeover(
        "collector-new-owner",
        now=context.clock.value,
    )

    with pytest.raises(WorkerLeaseLostError):
        await context.collector.run_step(
            stale_job,
            worker_fence=context.fence,
            now=context.clock.value,
        )

    unchanged = context.repository.get_job(context.job_id)
    assert unchanged is not None and unchanged.state is TaskState.COLLECTING_SEARCH
    assert (
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ? AND relevance != 'uncertain'",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.asyncio
async def test_missing_local_login_pauses_without_platform_or_budget_call(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    collector = ResearchCollector(
        context.connection,
        context.port,
        clock=context.clock,
        login_available=lambda: False,
    )
    job = context.repository.get_job(context.job_id)
    assert job is not None

    await collector.run_step(job, worker_fence=context.fence, now=context.clock.value)

    paused = context.repository.get_job(context.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_LOGIN
    assert paused.blocked_from_state is TaskState.COLLECTING_SEARCH
    assert context.port.calls == []
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        context.connection.execute("SELECT login_paused FROM platform_gate WHERE singleton_id = 1").fetchone()[0] == 1
    )


@pytest.mark.asyncio
async def test_default_login_check_fails_closed_without_platform_call(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    collector = ResearchCollector(context.connection, context.port, clock=context.clock)
    job = context.repository.get_job(context.job_id)
    assert job is not None

    await collector.run_step(job, worker_fence=context.fence, now=context.clock.value)

    paused = context.repository.get_job(context.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_LOGIN
    assert context.port.calls == []
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.asyncio
async def test_restart_uses_search_and_detail_checkpoints_without_replay(
    collector_context: CollectorContext,
) -> None:
    context = collector_context

    await _run_until_call_count(context, 1)
    first_query = context.repository.get_query_checkpoints(context.job_id)[0]
    assert (first_query.position, first_query.page_count, first_query.state) == (1, 1, "collecting")
    assert (
        context.connection.execute(
            "SELECT count(*) FROM search_page WHERE query_id = ?",
            (first_query.query_id,),
        ).fetchone()[0]
        == 1
    )

    restarted_search = ResearchCollector(
        context.connection,
        context.port,
        clock=context.clock,
        login_available=lambda: True,
    )
    await _run_until_call_count(context, 3, collector=restarted_search)
    assert context.port.calls[:3] == [
        PlatformCall("search", ORIGINAL_KEYWORD, 1, None),
        PlatformCall("search", ORIGINAL_KEYWORD, 2, "original-page-2"),
        PlatformCall("search", ALIAS_KEYWORD, 1, None),
    ]
    assert [query.state for query in context.repository.get_query_checkpoints(context.job_id)] == [
        "completed",
        "completed",
    ]

    await _run_until_call_count(context, 4, collector=restarted_search)
    first_detail_id = context.port.calls[3].item_id
    assert first_detail_id in {"item-a", "item-c", "item-e"}
    assert (
        context.connection.execute(
            "SELECT count(*) FROM item_detail WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 1
    )
    assert (
        context.connection.execute(
            "SELECT detail_status FROM research_item WHERE job_id = ? AND item_id = ?",
            (context.job_id, first_detail_id),
        ).fetchone()[0]
        == "succeeded"
    )

    restarted_detail = ResearchCollector(
        context.connection,
        context.port,
        clock=context.clock,
        login_available=lambda: True,
    )
    await _run_until_state(
        context,
        TaskState.AWAITING_SHORTLIST,
        collector=restarted_detail,
    )
    detail_ids = [call.item_id for call in context.port.calls if call.kind == "detail"]
    assert detail_ids.count(first_detail_id) == 1
    assert len(detail_ids) == len(set(detail_ids)) == 3
    assert (
        context.connection.execute(
            "SELECT count(*) FROM item_detail WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 3
    )


@pytest.mark.asyncio
async def test_worker_loop_survives_budget_wait_and_resumes_at_deadline(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    WorkerLeaseRepository(context.connection).release(context.fence, now=context.clock.value)
    worker = ResearchWorker(
        context.connection,
        SafetyRepository(context.connection),
        context.collector,
        clock=context.clock,
    )
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.001))
    try:
        waiting_job = await _wait_for_job_state(context, TaskState.WAITING_BUDGET)

        assert waiting_job.resume_at is not None
        assert not worker_task.done()
        assert context.port.calls == [PlatformCall("search", ORIGINAL_KEYWORD, 1, None)]

        context.clock.value = waiting_job.resume_at
        await _wait_for_platform_call_count(context.port, 2)

        assert not worker_task.done()
        assert context.port.calls == [
            PlatformCall("search", ORIGINAL_KEYWORD, 1, None),
            PlatformCall("search", ORIGINAL_KEYWORD, 2, "original-page-2"),
        ]
    finally:
        stop_event.set()
        await asyncio.wait_for(worker_task, timeout=1)


@pytest.mark.asyncio
async def test_worker_loop_survives_normal_response_after_job_cancel(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    context.port.block_next_call()
    WorkerLeaseRepository(context.connection).release(context.fence, now=context.clock.value)
    worker = ResearchWorker(
        context.connection,
        SafetyRepository(context.connection),
        context.collector,
        clock=context.clock,
    )
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.001))
    try:
        await asyncio.wait_for(context.port.started.wait(), timeout=1)
        context.repository.cancel_job(context.job_id, now=context.clock.value)
        context.port.release.set()
        await _wait_for_platform_gate_release(context)

        cancelled = context.repository.get_job(context.job_id)
        query = context.repository.get_query_checkpoints(context.job_id)[0]
        assert cancelled is not None and cancelled.state is TaskState.CANCELLED
        assert (query.state, query.stop_reason) == ("partial", StopReason.CANCELLED)
        assert (
            context.connection.execute(
                "SELECT outcome FROM budget_event WHERE job_id = ?",
                (context.job_id,),
            ).fetchone()[0]
            == "failed"
        )
        assert context.port.calls == [PlatformCall("search", ORIGINAL_KEYWORD, 1, None)]
        assert not worker_task.done()
    finally:
        stop_event.set()
        context.port.release.set()
        await asyncio.wait_for(worker_task, timeout=1)


@pytest.mark.asyncio
async def test_worker_loop_survives_known_search_failure_after_job_cancel(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    context.port.block_next_call()
    context.port.failed_search_keys.add((ORIGINAL_KEYWORD, 1, None))
    WorkerLeaseRepository(context.connection).release(context.fence, now=context.clock.value)
    worker = ResearchWorker(
        context.connection,
        SafetyRepository(context.connection),
        context.collector,
        clock=context.clock,
    )
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.001))
    try:
        await asyncio.wait_for(context.port.started.wait(), timeout=1)
        context.repository.cancel_job(context.job_id, now=context.clock.value)
        context.port.release.set()
        await _wait_for_platform_gate_release(context)

        cancelled = context.repository.get_job(context.job_id)
        query = context.repository.get_query_checkpoints(context.job_id)[0]
        assert cancelled is not None and cancelled.state is TaskState.CANCELLED
        assert (query.state, query.stop_reason) == ("partial", StopReason.CANCELLED)
        assert (
            context.connection.execute(
                "SELECT outcome FROM budget_event WHERE job_id = ?",
                (context.job_id,),
            ).fetchone()[0]
            == "failed"
        )
        assert context.port.calls == [PlatformCall("search", ORIGINAL_KEYWORD, 1, None)]
        assert not worker_task.done()
    finally:
        stop_event.set()
        context.port.release.set()
        await asyncio.wait_for(worker_task, timeout=1)


@pytest.mark.asyncio
async def test_cancel_before_reserve_is_zero_call_and_worker_step_survives(
    collector_context: CollectorContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = collector_context
    original_reserve = SafetyRepository.reserve
    cancelled_once = False

    def cancel_before_reserve(
        safety: SafetyRepository,
        job_id: str,
        kind: NavigationKind,
        reservation_id: str,
        *,
        expected_job_revision: int,
        scope: NavigationScope = NavigationScope.DEFAULT,
        worker_fence: WorkerFence | None = None,
        prepare_call: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> ReservationDecision:
        nonlocal cancelled_once
        if not cancelled_once:
            cancelled_once = True
            context.repository.cancel_job(context.job_id, now=context.clock.value)
        return original_reserve(
            safety,
            job_id,
            kind,
            reservation_id,
            expected_job_revision=expected_job_revision,
            scope=scope,
            worker_fence=worker_fence,
            prepare_call=prepare_call,
            now=now,
        )

    monkeypatch.setattr(SafetyRepository, "reserve", cancel_before_reserve)
    worker = ResearchWorker(
        context.connection,
        SafetyRepository(context.connection),
        context.collector,
        clock=context.clock,
    )

    result = await worker.run_once(context.fence, now=context.clock.value)

    cancelled = context.repository.get_job(context.job_id)
    query = context.repository.get_query_checkpoints(context.job_id)[0]
    assert result.action is WorkerRunAction.RAN_STEP
    assert result.state is TaskState.CANCELLED
    assert cancelled is not None and cancelled.state is TaskState.CANCELLED
    assert (query.state, query.stop_reason) == ("partial", StopReason.CANCELLED)
    assert context.port.calls == []
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        context.connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        is None
    )


@pytest.mark.asyncio
async def test_cancel_between_detail_reserve_and_authorize_is_fully_settled(
    collector_context: CollectorContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = collector_context
    await _run_until_state(context, TaskState.COLLECTING_DETAILS)
    calls_before = tuple(context.port.calls)
    original_authorize = SafetyRepository.authorize_platform_call
    cancelled_once = False

    def cancel_before_authorize(
        safety: SafetyRepository,
        reservation_id: str,
        *,
        scope: NavigationScope = NavigationScope.DEFAULT,
        worker_fence: WorkerFence | None = None,
        now: datetime | None = None,
    ) -> None:
        nonlocal cancelled_once
        if not cancelled_once:
            cancelled_once = True
            context.repository.cancel_job(context.job_id, now=context.clock.value)
        original_authorize(
            safety,
            reservation_id,
            scope=scope,
            worker_fence=worker_fence,
            now=now,
        )

    monkeypatch.setattr(SafetyRepository, "authorize_platform_call", cancel_before_authorize)
    worker = ResearchWorker(
        context.connection,
        SafetyRepository(context.connection),
        context.collector,
        clock=context.clock,
    )

    result = await worker.run_once(context.fence, now=context.clock.value)

    attempt = context.connection.execute(
        "SELECT status, error_code FROM detail_attempt WHERE job_id = ?",
        (context.job_id,),
    ).fetchone()
    event = context.connection.execute(
        "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'detail'",
        (context.job_id,),
    ).fetchone()
    cancelled = context.repository.get_job(context.job_id)
    assert result.action is WorkerRunAction.RAN_STEP
    assert result.state is TaskState.CANCELLED
    assert cancelled is not None and cancelled.state is TaskState.CANCELLED
    assert attempt is not None and tuple(attempt) == (
        "cancelled",
        "cancelled_before_platform_call",
    )
    assert event is not None and event["outcome"] == "cancelled_without_call"
    assert (
        context.connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        is None
    )
    assert tuple(context.port.calls) == calls_before


@pytest.mark.asyncio
async def test_reserved_search_crash_uses_new_attempt_key_after_takeover(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    job = context.repository.get_job(context.job_id)
    query = context.repository.get_query_checkpoints(context.job_id)[0]
    assert job is not None
    first_key = f"search-{job.job_id}-{query.query_id}-1-1"
    SafetyRepository(context.connection).reserve(
        job.job_id,
        NavigationKind.SEARCH,
        first_key,
        expected_job_revision=job.revision,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    context.clock.value += WORKER_LEASE_TTL + timedelta(milliseconds=1)
    takeover = WorkerLeaseRepository(context.connection).acquire_or_takeover(
        "collector-search-takeover",
        now=context.clock.value,
    )
    context.fence = takeover.fence

    await _run_one_step(context, context.collector)

    assert context.port.calls == [PlatformCall("search", ORIGINAL_KEYWORD, 1, None)]
    assert [
        tuple(row)
        for row in context.connection.execute(
            "SELECT reservation_id, outcome FROM budget_event WHERE job_id = ? ORDER BY budget_event_id",
            (context.job_id,),
        )
    ] == [
        (first_key, "cancelled_without_call"),
        (f"search-{job.job_id}-{query.query_id}-1-2", "completed"),
    ]


@pytest.mark.asyncio
async def test_platform_calls_are_globally_serial_across_collector_instances(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    blocking_port = FakeCollectorPort(
        _search_pages(),
        _item_details(),
        block_first_call=True,
    )
    first_collector = ResearchCollector(
        context.connection,
        blocking_port,
        clock=context.clock,
        login_available=lambda: True,
    )
    second_collector = ResearchCollector(
        context.connection,
        blocking_port,
        clock=context.clock,
        login_available=lambda: True,
    )
    job = context.repository.get_job(context.job_id)
    assert job is not None

    first = asyncio.create_task(
        first_collector.run_step(
            job,
            worker_fence=context.fence,
            now=context.clock.value,
        )
    )
    await asyncio.wait_for(blocking_port.started.wait(), timeout=1)
    second = asyncio.create_task(
        second_collector.run_step(
            job,
            worker_fence=context.fence,
            now=context.clock.value,
        )
    )
    await asyncio.sleep(0)

    assert blocking_port.active_calls == 1
    assert blocking_port.max_active_calls == 1
    assert len(blocking_port.calls) == 1

    blocking_port.release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert not isinstance(results[0], BaseException)
    assert blocking_port.max_active_calls == 1


@pytest.mark.asyncio
async def test_cancelled_job_never_adds_another_platform_call(
    collector_context: CollectorContext,
) -> None:
    context = collector_context
    await _run_until_call_count(context, 1)
    selected_before_cancel = context.repository.get_job(context.job_id)
    assert selected_before_cancel is not None
    context.repository.cancel_job(context.job_id, now=context.clock.value)
    calls_before = tuple(context.port.calls)
    budget_events_before = context.connection.execute(
        "SELECT count(*) FROM budget_event WHERE job_id = ?",
        (context.job_id,),
    ).fetchone()[0]

    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)
    await context.collector.run_step(
        selected_before_cancel,
        worker_fence=context.fence,
        now=context.clock.value,
    )

    assert tuple(context.port.calls) == calls_before
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == budget_events_before
    )
    cancelled = context.repository.get_job(context.job_id)
    assert cancelled is not None
    assert cancelled.state is TaskState.CANCELLED


async def _run_until_state(
    context: CollectorContext,
    target: TaskState,
    *,
    collector: ResearchCollector | None = None,
) -> None:
    selected_collector = context.collector if collector is None else collector
    for _ in range(30):
        job = context.repository.get_job(context.job_id)
        assert job is not None
        if job.state is target:
            return
        await _run_one_step(context, selected_collector)
    pytest.fail(f"采集任务未在固定步骤内进入 {target.value}")


async def _wait_for_job_state(context: CollectorContext, target: TaskState) -> JobRecord:
    for _ in range(1000):
        job = context.repository.get_job(context.job_id)
        assert job is not None
        if job.state is target:
            return job
        await asyncio.sleep(0.001)
    pytest.fail(f"worker 未在固定时间内进入 {target.value}")


async def _wait_for_platform_call_count(port: FakeCollectorPort, target: int) -> None:
    for _ in range(1000):
        if len(port.calls) >= target:
            assert len(port.calls) == target
            return
        await asyncio.sleep(0.001)
    pytest.fail(f"worker 未在固定时间内完成第 {target} 次平台访问")


async def _wait_for_platform_gate_release(context: CollectorContext) -> None:
    for _ in range(1000):
        active = context.connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()[0]
        if active is None:
            return
        await asyncio.sleep(0.001)
    pytest.fail("worker 未在固定时间内释放平台闸门")


async def _run_until_call_count(
    context: CollectorContext,
    target: int,
    *,
    collector: ResearchCollector | None = None,
) -> None:
    selected_collector = context.collector if collector is None else collector
    for _ in range(20):
        if len(context.port.calls) >= target:
            assert len(context.port.calls) == target
            return
        await _run_one_step(context, selected_collector)
    pytest.fail(f"采集器未在固定步骤内完成第 {target} 次平台访问")


async def _run_one_step(
    context: CollectorContext,
    collector: ResearchCollector,
) -> None:
    job = context.repository.get_job(context.job_id)
    assert job is not None
    calls_before = len(context.port.calls)
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)
    await collector.run_step(
        job,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    assert len(context.port.calls) <= calls_before + 1
    context.clock.advance()


def _search_pages() -> dict[SearchKey, SearchPageCapture]:
    return {
        (ORIGINAL_KEYWORD, 1, None): _search_capture(
            [
                _search_item("item-a", "小米7sPRO12+256 近乎全新自用平板", "1599"),
                _search_item("item-b", "小米7sPRO12+256 配件专拍", "99"),
            ],
            total_count=4,
            next_cursor="original-page-2",
        ),
        (ORIGINAL_KEYWORD, 2, "original-page-2"): _search_capture(
            [
                _search_item("item-c", "小米平板 12+256 自用，型号见详情", "1499"),
                _search_item("item-d", "求购 小米7sPRO12+256，预算合适", "1200"),
            ],
            total_count=4,
        ),
        (ALIAS_KEYWORD, 1, None): _search_capture(
            [
                _search_item("item-a", "小米7sPRO12+256 近乎全新自用平板", "1599"),
                _search_item("item-e", "小米 7S Pro 12+256 九五新", "1699"),
                _search_item("item-b", "小米7sPRO12+256 配件专拍", "99"),
            ],
            total_count=3,
        ),
    }


def _memory_purchase_goal() -> PurchaseGoal:
    return PurchaseGoal(
        component_type=ComponentType.MEMORY,
        target_quantity=2,
        hard_constraints=(
            HardwareConstraint("memory.generation", ConstraintOperator.EQUALS, "DDR4"),
            HardwareConstraint("memory.form_factor", ConstraintOperator.EQUALS, "SO-DIMM"),
            HardwareConstraint("memory.capacity_gb", ConstraintOperator.EQUALS, 16, "GB"),
            HardwareConstraint("memory.jedec_speed_mt_s", ConstraintOperator.EQUALS, 3200, "MT/s"),
            HardwareConstraint("memory.voltage_v", ConstraintOperator.EQUALS, 1.2, "V"),
            HardwareConstraint("memory.ecc", ConstraintOperator.EQUALS, False),
        ),
    )


def _search_capture(
    items: list[dict[str, object]],
    *,
    total_count: int,
    next_cursor: str | None = None,
) -> SearchPageCapture:
    data: dict[str, object] = {
        "resultList": items,
        "hasMore": next_cursor is not None,
        "totalCount": total_count,
    }
    if next_cursor is not None:
        data["nextCursor"] = next_cursor
    return SearchPageCapture(network_payload={"data": data}, dom_payload=None)


def _search_item(item_id: str, title: str, price: str) -> dict[str, object]:
    return {
        "itemId": item_id,
        "title": title,
        "price": price,
        "region": "杭州",
        "thumbnail_url": f"https://gw.alicdn.com/{item_id}-list.jpg",
    }


def _item_details() -> dict[str, ItemDetailCapture]:
    return {
        item_id: _detail_capture(item_id, price)
        for item_id, price in (
            ("item-a", "1599"),
            ("item-c", "1499"),
            ("item-e", "1699"),
        )
    }


def _detail_capture(
    item_id: str,
    price: str,
    *,
    description: str | None = None,
) -> ItemDetailCapture:
    return ItemDetailCapture(
        network_payload={
            "data": {
                "itemDO": {
                    "itemId": item_id,
                    "title": "小米 7S Pro 12+256 自用平板",
                    "desc": description or f"{item_id} 个人自用，功能正常，无拆无修。",
                    "soldPrice": price,
                    "originalPrice": "2299",
                    "publishedAt": "2026-07-10T08:30:00+08:00",
                    "wantCnt": "18",
                    "collectCnt": 9,
                    "browseCnt": 321,
                    "itemLabelExtList": [
                        {"propertyText": "成色", "text": "95 新"},
                    ],
                    "imageInfos": [
                        {"url": f"http://gw.alicdn.com/{item_id}-1.jpg"},
                    ],
                },
                "sellerDO": {
                    "sellerId": f"seller-{item_id}",
                    "nick": f"卖家-{item_id}",
                    "publishCity": "杭州",
                    "replyRatio24h": "95%",
                },
            }
        },
        dom_payload=None,
    )
