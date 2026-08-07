from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

import pytest
from mcp.types import ImageContent
from PIL import Image
from pydantic import JsonValue

from xianyu_shopping_assistant.analysis import ResearchAnalyzer, is_analysis_snapshot_current
from xianyu_shopping_assistant.collector import (
    ItemDetailCapture,
    ResearchCollector,
    SearchPageCapture,
)
from xianyu_shopping_assistant.config import ALLOWED_IMAGE_HOSTS, AppConfig, load_config
from xianyu_shopping_assistant.enrichment import (
    ImageFetchCapture,
    ImageFetcher,
    ImageStore,
    ResearchEnricher,
    ResearchPipeline,
    SellerProfileCapture,
)
from xianyu_shopping_assistant.mcp_server import create_mcp_server
from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.registry import RichToolResult
from xianyu_shopping_assistant.repository import JobRecord, QueryProbeRecord, ResearchRepository
from xianyu_shopping_assistant.safety import (
    BusinessCode,
    ChallengeMarker,
    NavigationResponse,
    ResponseEvidence,
    SafetyRepository,
    classify_risk,
)
from xianyu_shopping_assistant.search import SearchContinuityError, SearchPageContinuityProof
from xianyu_shopping_assistant.service import AssistantService
from xianyu_shopping_assistant.session import LoginOpenResult, LoginState
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import (
    ResearchWorker,
    WorkerFence,
    WorkerLeaseRepository,
    WorkerRunResult,
)

pytestmark = pytest.mark.e2e

ORIGINAL_KEYWORD = "小米7sPRO12+256"
ALIAS_KEYWORD = "小米 7S Pro 12+256"
PLATFORM_STEP = timedelta(seconds=41)
FIXTURE_PATH = Path(__file__).parents[1] / "fixtures" / "research_scenarios.json"
MANIFEST_PATH = Path(__file__).parents[2] / "generated" / "tool_manifest.json"

type SearchKey = tuple[str, int, str | None]
type Scenario = dict[str, object]


@dataclass(frozen=True, slots=True)
class PlatformCall:
    kind: Literal["search", "search_recovery", "detail", "seller"]
    keyword: str | None = None
    page_number: int | None = None
    cursor: str | None = None
    item_id: str | None = None
    seller_id: str | None = None


@dataclass(slots=True)
class MutableClock:
    value: datetime

    def __call__(self) -> datetime:
        return self.value


class MutableLoginSession:
    def __init__(self, state: LoginState = LoginState.SAVED) -> None:
        self.state = state
        self.open_calls: list[bool] = []

    def status(self) -> LoginState:
        return self.state

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        self.open_calls.append(confirm)
        return LoginOpenResult(
            opened=True,
            state=self.state,
            message="离线登录态已就绪。",
        )


class ScenarioPlatform:
    """把 JSON fixture 转成已解析平台边界，记录每一次潜在平台访问。"""

    def __init__(
        self,
        scenario: Mapping[str, object],
        *,
        calls: list[PlatformCall] | None = None,
    ) -> None:
        self._scenario = scenario
        self.search_pages: dict[SearchKey, tuple[SearchPageCapture, ResponseEvidence]] = {}
        self._next_search_cursors: dict[SearchKey, str | None] = {}
        self.detail_pages: dict[str, tuple[ItemDetailCapture, ResponseEvidence]] = {}
        self.detail_failures: set[str] = set()
        self.seller_pages: dict[str, tuple[SellerProfileCapture, ResponseEvidence]] = {}
        self.calls = [] if calls is None else calls
        self.closed = False
        self._search_keyword: str | None = None
        self._search_page_number = 0
        self._search_cursor: str | None = None

        search_entries = _object_list(scenario.get("search_pages"), "search_pages")
        for raw_entry in search_entries:
            keyword = _required_text(raw_entry.get("keyword"), "搜索关键词")
            page_number = _required_int(raw_entry.get("page_number"), "搜索页码")
            cursor = _optional_text(raw_entry.get("cursor"), "搜索游标")
            key = (keyword, page_number, cursor)
            self.search_pages[key] = (
                SearchPageCapture(
                    network_payload=raw_entry.get("network_payload"),
                    dom_payload=raw_entry.get("dom_payload"),
                ),
                _response_evidence(raw_entry.get("evidence")),
            )
            next_entry = next(
                (
                    candidate
                    for candidate in search_entries
                    if candidate.get("keyword") == keyword and candidate.get("page_number") == page_number + 1
                ),
                None,
            )
            self._next_search_cursors[key] = (
                None if next_entry is None else _optional_text(next_entry.get("cursor"), "下一页搜索游标")
            )

        for raw_entry in _object_list(scenario.get("details"), "details"):
            item_id = _required_text(raw_entry.get("item_id"), "详情商品 ID")
            if raw_entry.get("error") == "runtime":
                self.detail_failures.add(item_id)
                continue
            self.detail_pages[item_id] = (
                ItemDetailCapture(
                    network_payload=raw_entry.get("network_payload"),
                    dom_payload=raw_entry.get("dom_payload"),
                ),
                _response_evidence(raw_entry.get("evidence")),
            )

        for raw_entry in _object_list(scenario.get("seller_profiles", []), "seller_profiles"):
            seller_id = _required_text(raw_entry.get("seller_id"), "卖家 ID")
            final_url = _optional_text(raw_entry.get("final_url"), "卖家最终地址")
            self.seller_pages[seller_id] = (
                SellerProfileCapture(
                    final_url=final_url or f"https://www.goofish.com/personal?userId={seller_id}",
                    network_payload=raw_entry.get("network_payload"),
                    dom_payload=raw_entry.get("dom_payload"),
                ),
                _response_evidence(raw_entry.get("evidence")),
            )

    async def fetch_search_page(
        self,
        *,
        keyword: str,
        page_number: int,
        cursor: str | None,
        continuity_proofs: tuple[SearchPageContinuityProof, ...] = (),
    ) -> NavigationResponse[SearchPageCapture]:
        direct_continuation = page_number == 1
        if page_number > 1:
            direct_continuation = (
                self._search_keyword == keyword
                and self._search_page_number == page_number - 1
                and self._search_cursor == cursor
            )
        continuity_page_number: int | None = None
        if page_number > 1 and not direct_continuation:
            if len(continuity_proofs) != page_number - 1 or continuity_proofs[-1].cursor_out != cursor:
                raise SearchContinuityError("模拟生产平台缺少完整连续性证明")
            if (
                self._search_keyword == keyword
                and 1 <= self._search_page_number < len(continuity_proofs)
                and self._search_cursor == continuity_proofs[self._search_page_number - 1].cursor_out
            ):
                proof = continuity_proofs[self._search_page_number]
            else:
                proof = continuity_proofs[0]
            key = (keyword, proof.page_number, proof.cursor_in)
            continuity_page_number = proof.page_number
        else:
            key = (keyword, page_number, cursor)
        self.calls.append(
            PlatformCall(
                kind="search_recovery" if continuity_page_number is not None else "search",
                keyword=keyword,
                page_number=key[1],
                cursor=key[2],
            )
        )
        capture, evidence = self.search_pages[key]
        await _yield_platform()
        if classify_risk(evidence) is None:
            self._search_keyword = keyword
            self._search_page_number = key[1]
            self._search_cursor = self._next_search_cursors[key]
        return NavigationResponse(
            value=SearchPageCapture(
                network_payload=capture.network_payload,
                dom_payload=capture.dom_payload,
                continuity_page_number=continuity_page_number,
            ),
            evidence=evidence,
        )

    async def fetch_item_detail(self, *, item_id: str) -> NavigationResponse[ItemDetailCapture]:
        self.calls.append(PlatformCall(kind="detail", item_id=item_id))
        await _yield_platform()
        if item_id in self.detail_failures:
            raise RuntimeError("模拟详情平台传输失败")
        capture, evidence = self.detail_pages[item_id]
        return NavigationResponse(value=capture, evidence=evidence)

    async def fetch_seller_profile(
        self,
        seller_id: str,
    ) -> NavigationResponse[SellerProfileCapture]:
        self.calls.append(PlatformCall(kind="seller", seller_id=seller_id))
        await _yield_platform()
        if seller_id not in self.seller_pages:
            raise RuntimeError("模拟卖家 fixture 缺失")
        capture, evidence = self.seller_pages[seller_id]
        return NavigationResponse(value=capture, evidence=evidence)

    async def aclose(self) -> None:
        self.closed = True

    def restart(self) -> ScenarioPlatform:
        """模拟生产进程重建平台适配器，只保留外部可观察调用日志。"""
        self.closed = True
        return ScenarioPlatform(self._scenario, calls=self.calls)


class ScenarioImageFetcher:
    """返回内存中的干净 JPEG，确保 E2E 永远不产生真实网络访问。"""

    def __init__(self, scenario: Mapping[str, object]) -> None:
        self.calls: list[str] = []
        self.allowed_urls = frozenset(_object(scenario.get("images", {}), "images"))
        output = BytesIO()
        Image.new("RGB", (16, 10), color=(36, 112, 180)).save(output, format="JPEG", quality=90)
        self._body = output.getvalue()

    async def fetch(self, source_url: str) -> ImageFetchCapture:
        self.calls.append(source_url)
        if source_url not in self.allowed_urls:
            raise RuntimeError("模拟图片 URL 未在 fixture 中声明")
        return ImageFetchCapture(
            status_code=200,
            final_url=source_url,
            content_type="image/jpeg",
            content_length=len(self._body),
            body=self._body,
        )


class ImmediatePreviewSubmitter:
    """在单步 E2E harness 中用已持有的 fence 执行一次预览。"""

    def __init__(
        self,
        collector: ResearchCollector,
        fence_provider: Callable[[], WorkerFence],
        clock: MutableClock,
        advance_after_call: Callable[[], None],
    ) -> None:
        self._collector = collector
        self._fence_provider = fence_provider
        self._clock = clock
        self._advance_after_call = advance_after_call

    async def run_query_probe(self, draft_id: str, keyword: str) -> QueryProbeRecord:
        result = await self._collector.run_query_probe(
            draft_id,
            keyword,
            worker_fence=self._fence_provider(),
            now=self._clock.value,
        )
        self._advance_after_call()
        return result


class E2EHarness:
    """用两个真实 SQLite 连接驱动 MCP 风格入口和单步 worker。"""

    def __init__(
        self,
        tmp_path: Path,
        scenario: Scenario,
        *,
        login_state: LoginState = LoginState.SAVED,
    ) -> None:
        self.config: AppConfig = load_config({"LOCALAPPDATA": str(tmp_path)})
        self.config.paths.ensure_directories()
        self.clock = MutableClock(datetime.now(UTC).replace(microsecond=0))
        self.login = MutableLoginSession(login_state)
        self.platform = ScenarioPlatform(scenario)
        self.image_fetcher: ImageFetcher = ScenarioImageFetcher(scenario)
        self.service_connection = initialize_database(self.config.paths.database_path)
        self.worker_connection = initialize_database(self.config.paths.database_path)

        def login_available() -> bool:
            return self.login.status() is LoginState.SAVED

        self._login_available = login_available
        service_collector = ResearchCollector(
            self.service_connection,
            self.platform,
            clock=self.clock,
            login_available=self._login_available,
        )
        service_enricher = ResearchEnricher(
            self.service_connection,
            self.platform,
            self.image_fetcher,
            ImageStore(self.config.paths.images_dir),
            detail_platform=self.platform,
            clock=self.clock,
            login_available=self._login_available,
        )
        self.service = AssistantService(
            self.service_connection,
            self.login,
            exports_dir=self.config.paths.exports_dir,
            images_dir=self.config.paths.images_dir,
            enrichment_submitter=service_enricher,
            preview_submitter=ImmediatePreviewSubmitter(
                service_collector,
                lambda: self.fence,
                self.clock,
                lambda: self._advance_to(self.clock.value + PLATFORM_STEP),
            ),
        )
        self.repository: ResearchRepository
        self.analyzer: ResearchAnalyzer
        self.worker: ResearchWorker
        self.leases: WorkerLeaseRepository
        self.fence: WorkerFence
        self._assemble_worker()
        lease = self.leases.acquire_or_takeover("e2e-worker-a", now=self.clock.value)
        self.fence = lease.fence
        self.job_id: str | None = None
        self._closed = False

    def _assemble_worker(self) -> None:
        self.repository = ResearchRepository(self.worker_connection)
        collector = ResearchCollector(
            self.worker_connection,
            self.platform,
            clock=self.clock,
            login_available=self._login_available,
        )
        enricher = ResearchEnricher(
            self.worker_connection,
            self.platform,
            self.image_fetcher,
            ImageStore(self.config.paths.images_dir),
            detail_platform=self.platform,
            clock=self.clock,
            login_available=self._login_available,
        )
        self.analyzer = ResearchAnalyzer(self.worker_connection)
        pipeline = ResearchPipeline(collector, enricher, finalizer=self.analyzer)
        safety = SafetyRepository(self.worker_connection)
        self.worker = ResearchWorker(
            self.worker_connection,
            safety,
            pipeline,
            clock=self.clock,
        )
        self.leases = WorkerLeaseRepository(self.worker_connection)

    async def invoke(
        self,
        tool_name: str,
        arguments: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        result = await self.service.registry.invoke(tool_name, arguments)
        assert isinstance(result, dict)
        return result

    async def invoke_rich(
        self,
        tool_name: str,
        arguments: Mapping[str, JsonValue],
    ) -> RichToolResult:
        result = await self.service.registry.invoke(tool_name, arguments)
        assert isinstance(result, RichToolResult)
        return result

    async def start(self, request: Mapping[str, JsonValue]) -> str:
        progress = await self.invoke("xianyu_start_research", request)
        job_id = _required_text(progress.get("job_id"), "任务 ID")
        self.job_id = job_id
        return job_id

    def job(self) -> JobRecord:
        assert self.job_id is not None
        job = self.repository.get_job(self.job_id)
        assert job is not None
        return job

    async def step(self) -> WorkerRunResult:
        self.leases.heartbeat(self.fence, now=self.clock.value)
        calls_before = len(self.platform.calls)
        result = await self.worker.run_once(self.fence, now=self.clock.value)
        assert len(self.platform.calls) <= calls_before + 1
        target = self.clock.value + PLATFORM_STEP
        if result.next_wake_at is not None and result.next_wake_at > target:
            target = result.next_wake_at
        self._advance_to(target)
        return result

    def _advance_to(self, target: datetime) -> None:
        while target - self.clock.value > timedelta(seconds=40):
            self.clock.value += timedelta(seconds=40)
            self.leases.heartbeat(self.fence, now=self.clock.value)
        self.clock.value = target

    async def drive_until(
        self,
        predicate: Callable[[JobRecord], bool],
        *,
        max_steps: int = 120,
    ) -> JobRecord:
        for _ in range(max_steps):
            current = self.job()
            if predicate(current):
                return current
            await self.step()
        pytest.fail("离线研究任务未在固定步骤内收敛。")

    async def drive_to_scored_shortlist(self) -> JobRecord:
        assert self.job_id is not None
        return await self.drive_until(
            lambda job: (
                job.state is TaskState.AWAITING_SHORTLIST
                and is_analysis_snapshot_current(self.worker_connection, job.job_id)
            )
        )

    async def drive_to_terminal(self) -> JobRecord:
        return await self.drive_until(lambda job: job.state in {TaskState.COMPLETED, TaskState.PARTIAL})

    async def submit_ranked_shortlist(self, *, include_images: bool) -> tuple[str, ...]:
        assert self.job_id is not None
        scan = self.repository.get_candidate_scan(self.job_id)
        if scan is None or not scan.complete:
            await self.list_all_candidates()
        ranked = self.analyzer.get_ranked_candidates(self.job_id)
        assert ranked
        candidate_ids = tuple(candidate.item_id for candidate in ranked[:3])
        image_ids: tuple[str, ...] = ()
        if include_images:
            image_ids = tuple(
                item_id
                for item_id in candidate_ids
                if self.worker_connection.execute(
                    "SELECT 1 FROM item_image WHERE job_id = ? AND item_id = ? LIMIT 1",
                    (self.job_id, item_id),
                ).fetchone()
                is not None
            )[:2]
        arguments: dict[str, JsonValue] = {
            "job_id": self.job_id,
            "seller_candidate_ids": list(candidate_ids),
        }
        if image_ids:
            arguments["image_candidate_ids"] = list(image_ids)
        await self.invoke("xianyu_enrich_candidates", arguments)
        return candidate_ids

    async def list_all_candidates(self) -> tuple[str, ...]:
        items = await self.scan_all_candidate_items()
        return tuple(_required_text(item.get("candidate_id"), "候选 ID") for item in items)

    async def scan_all_candidate_items(self) -> tuple[dict[str, object], ...]:
        assert self.job_id is not None
        cursor: str | None = None
        candidate_items: list[dict[str, object]] = []
        seen_cursors: set[str] = set()
        snapshot_revision: int | None = None
        total: int | None = None
        while True:
            arguments: dict[str, JsonValue] = {
                "job_id": self.job_id,
                "cursor": cursor,
                "limit": 50,
                "relevance": "all",
                "order_by": "stable",
                "projection": "scan",
            }
            page = await self.invoke("xianyu_list_candidates", arguments)
            page_revision = _required_int(page.get("snapshot_revision"), "候选快照版本")
            page_total = _required_int(page.get("total"), "候选总数")
            if snapshot_revision is None:
                snapshot_revision = page_revision
                total = page_total
            assert page_revision == snapshot_revision
            assert page_total == total
            page_items = _object_list(page.get("items"), "候选列表")
            page_ids = [_required_text(item.get("candidate_id"), "候选 ID") for item in page_items]
            assert len(page_ids) == len(set(page_ids))
            seen_ids = {_required_text(item.get("candidate_id"), "候选 ID") for item in candidate_items}
            assert seen_ids.isdisjoint(page_ids)
            candidate_items.extend(page_items)
            proof = _object(page.get("scan_proof"), "候选扫描证明")
            assert _required_int(proof.get("processed_unique"), "扫描唯一数") == len(candidate_items)
            assert _required_int(proof.get("expected_total"), "扫描期望总数") == total
            cursor = _optional_text(page.get("next_cursor"), "候选游标")
            if cursor is None:
                assert page.get("has_more") is False
                assert proof.get("complete") is True
                assert len(candidate_items) == total
                return tuple(candidate_items)
            assert page.get("has_more") is True
            assert page_items
            assert cursor not in seen_cursors
            seen_cursors.add(cursor)

    def crash_and_reopen_worker(self, owner_id: str) -> None:
        row = self.worker_connection.execute(
            "SELECT expires_at FROM worker_lease WHERE lease_name = 'platform'"
        ).fetchone()
        assert row is not None
        expires_at = datetime.fromisoformat(str(row["expires_at"]))
        self.worker_connection.close()
        self.platform = self.platform.restart()
        self.clock.value = expires_at
        self.worker_connection = initialize_database(self.config.paths.database_path)
        self._assemble_worker()
        lease = self.leases.acquire_or_takeover(owner_id, now=self.clock.value)
        assert lease.took_over is True
        assert lease.recovery.reserved_cancelled == 0
        assert lease.recovery.platform_called_failed == 0
        self.fence = lease.fence

    def reopen_service(self) -> None:
        """模拟新 Codex 任务重新建立 MCP 服务和只读分析缓存。"""
        self.service.close()
        self.service_connection = initialize_database(self.config.paths.database_path)
        service_enricher = ResearchEnricher(
            self.service_connection,
            self.platform,
            self.image_fetcher,
            ImageStore(self.config.paths.images_dir),
            detail_platform=self.platform,
            clock=self.clock,
            login_available=self._login_available,
        )
        self.service = AssistantService(
            self.service_connection,
            self.login,
            exports_dir=self.config.paths.exports_dir,
            images_dir=self.config.paths.images_dir,
            enrichment_submitter=service_enricher,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self.worker_connection.close()
        self.service.close()
        await self.platform.aclose()
        self._closed = True


@pytest.fixture(scope="module")
def research_scenarios() -> dict[str, Scenario]:
    payload = cast(dict[str, object], json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
    assert payload.get("schema_version") == 1
    scenarios = _object(payload.get("scenarios"), "scenarios")
    return {name: _object(value, f"scenario:{name}") for name, value in scenarios.items()}


def _large_candidate_scenario() -> Scenario:
    search_items: list[dict[str, object]] = []
    details: list[dict[str, object]] = []
    for index in range(55):
        item_id = f"candidate-{index:02d}"
        is_late_best = index == 50
        search_items.append(
            {
                "itemId": item_id,
                "title": ("小米7sPRO12+256 一手自用全套" if is_late_best else f"小米7sPRO12+256 自用平板 {index:02d}"),
                "price": "1500",
                "oriPrice": "2299",
                "region": "杭州",
            }
        )
        item_detail: dict[str, object] = {
            "itemId": item_id,
            "title": (
                "小米 7S Pro 12+256 一手自用全套" if is_late_best else f"小米 7S Pro 12+256 自用平板 {index:02d}"
            ),
            "desc": (
                "本人一手自用，屏幕和机身完好，触控、网络、扬声器、电池及充电功能正常，"
                "无拆无修无进水，原盒、充电器、购机凭证齐全，支持当面验机。"
                if is_late_best
                else "个人自用，功能正常。"
            ),
            "soldPrice": "1500",
        }
        seller: dict[str, object] = {
            "sellerId": f"seller-{index:02d}",
            "nick": f"公开卖家{index:02d}",
        }
        if is_late_best:
            item_detail.update(
                {
                    "originalPrice": "2299",
                    "publishedAt": "2026-07-12T08:30:00+08:00",
                    "wantCnt": 31,
                    "collectCnt": 18,
                    "browseCnt": 520,
                    "itemLabelExtList": [{"propertyText": "成色", "text": "95 新"}],
                    "imageInfos": [{"url": "https://gw.alicdn.com/fixture/candidate-50-1.jpg"}],
                }
            )
            seller.update(
                {
                    "publishCity": "杭州",
                    "replyRatio24h": "98%",
                    "userRegDay": 2300,
                }
            )
        details.append(
            {
                "item_id": item_id,
                "network_payload": {"data": {"itemDO": item_detail, "sellerDO": seller}},
                "dom_payload": None,
                "evidence": {"http_status": 200},
            }
        )
    return {
        "request": {
            "original_keyword": ORIGINAL_KEYWORD,
            "exclude_terms": ["配件", "求购", "维修", "租赁"],
        },
        "search_pages": [
            {
                "keyword": ORIGINAL_KEYWORD,
                "page_number": 1,
                "cursor": None,
                "network_payload": {
                    "data": {
                        "resultList": search_items,
                        "hasMore": False,
                        "totalCount": 55,
                    }
                },
                "dom_payload": None,
                "evidence": {"http_status": 200},
            }
        ],
        "details": details,
        "seller_profiles": [],
        "images": {},
    }


@pytest.mark.asyncio
async def test_first_page_snapshot_is_ready_during_search_without_extra_platform_calls(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    expected = _object(scenario.get("expected"), "market.expected")
    harness = E2EHarness(tmp_path, scenario)
    request = _json_mapping(_object(scenario.get("request"), "market.request"))
    try:
        job_id = await harness.start(request)
        before_capture = await harness.invoke(
            "xianyu_get_research_progress",
            {"job_id": job_id, "wait_seconds": 0},
        )
        assert _object(before_capture.get("first_page_snapshot"), "采集前首屏快照")["ready"] is False
        assert harness.platform.calls == []

        await harness.step()
        await harness.step()

        first_search_call = PlatformCall(
            kind="search",
            keyword=ORIGINAL_KEYWORD,
            page_number=1,
            cursor=None,
        )
        assert harness.job().state is TaskState.COLLECTING_SEARCH
        assert harness.platform.calls == [first_search_call]
        query_rows_before = tuple(
            tuple(row)
            for row in harness.worker_connection.execute(
                """
                SELECT position, state, page_count, stop_reason
                FROM query_variant WHERE job_id = ? ORDER BY position
                """,
                (job_id,),
            )
        )
        assert query_rows_before == ((1, "collecting", 1, None), (2, "pending", 0, None))
        calls_before = tuple(harness.platform.calls)
        budget_before = _called_budget_count(harness.worker_connection)
        pages_before = _sql_count(harness.worker_connection, "search_page", job_id)

        progress = await harness.invoke(
            "xianyu_get_research_progress",
            {"job_id": job_id, "wait_seconds": 0},
        )

        snapshot = _object(progress.get("first_page_snapshot"), "首屏快照")
        top_items = _object_list(snapshot.get("top_items"), "首屏候选")
        first_page_ids = {"m7-alpha", "m7-accessory", "m7-ambiguous"}
        assert progress["state"] == "collecting_search"
        assert snapshot["ready"] is True
        assert snapshot["keyword"] == ORIGINAL_KEYWORD
        assert snapshot["source"] == "network_response"
        assert snapshot["coverage"] == "first_page_only"
        assert snapshot["raw_items"] == snapshot["parsed_items"] == len(first_page_ids)
        assert {_required_text(item.get("candidate_id"), "首屏候选 ID") for item in top_items} <= first_page_ids
        assert "m7-accessory" not in {_required_text(item.get("candidate_id"), "首屏候选 ID") for item in top_items}
        assert tuple(harness.platform.calls) == calls_before
        assert _called_budget_count(harness.worker_connection) == budget_before == 1
        assert _sql_count(harness.worker_connection, "search_page", job_id) == pages_before == 1
        query_rows_after = tuple(
            tuple(row)
            for row in harness.worker_connection.execute(
                """
                SELECT position, state, page_count, stop_reason
                FROM query_variant WHERE job_id = ? ORDER BY position
                """,
                (job_id,),
            )
        )
        assert query_rows_after == query_rows_before

        await harness.step()
        assert harness.platform.calls == [
            first_search_call,
            PlatformCall(
                kind="search",
                keyword=ORIGINAL_KEYWORD,
                page_number=2,
                cursor="market-original-page-2",
            ),
        ]
        collecting_details = await harness.drive_until(lambda job: job.state is TaskState.COLLECTING_DETAILS)
        assert collecting_details.state is TaskState.COLLECTING_DETAILS
        assert len(harness.platform.calls) == _required_int(expected.get("search_calls"), "预期搜索调用数")
        assert all(call.kind == "search" for call in harness.platform.calls)
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_market_workflow_resumes_without_replay_and_exports_complete_dataset(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    expected = _object(scenario.get("expected"), "market.expected")
    harness = E2EHarness(tmp_path, scenario)
    request = _json_mapping(_object(scenario.get("request"), "market.request"))
    try:
        job_id = await harness.start(request)
        assert request["original_keyword"] == ORIGINAL_KEYWORD
        assert request["alias_keyword"] == ALIAS_KEYWORD

        await harness.drive_until(lambda job: job.state is TaskState.COLLECTING_DETAILS)
        expected_search_call_count = _required_int(expected.get("search_calls"), "预期搜索调用数")
        assert len(harness.platform.calls) == expected_search_call_count
        assert all(call.kind == "search" for call in harness.platform.calls)
        page_count_before = _sql_count(harness.worker_connection, "search_page", job_id)
        called_before = _called_budget_count(harness.worker_connection)

        harness.crash_and_reopen_worker("e2e-worker-b")
        assert _sql_count(harness.worker_connection, "search_page", job_id) == page_count_before
        assert page_count_before == expected_search_call_count
        assert _called_budget_count(harness.worker_connection) == called_before == expected_search_call_count

        scored = await harness.drive_to_scored_shortlist()
        assert scored.state is TaskState.AWAITING_SHORTLIST

        search_calls = [call for call in harness.platform.calls if call.kind == "search"]
        detail_calls = [call for call in harness.platform.calls if call.kind == "detail"]
        expected_search_calls = [
            (
                _required_text(entry.get("keyword"), "fixture 搜索关键词"),
                _required_int(entry.get("page_number"), "fixture 搜索页码"),
                _optional_text(entry.get("cursor"), "fixture 搜索游标"),
            )
            for entry in _object_list(scenario.get("search_pages"), "market.search_pages")
        ]
        assert [(call.keyword, call.page_number, call.cursor) for call in search_calls] == expected_search_calls
        assert len(search_calls) == _required_int(expected.get("search_calls"), "预期搜索调用数")
        first_detail = next(index for index, call in enumerate(harness.platform.calls) if call.kind == "detail")
        assert all(call.kind == "search" for call in harness.platform.calls[:first_detail])
        assert len(detail_calls) == len({call.item_id for call in detail_calls})
        assert sum(call == search_calls[0] for call in search_calls) == 1

        query_rows = harness.worker_connection.execute(
            """
            SELECT keyword, page_count, stop_reason FROM query_variant
            WHERE job_id = ? ORDER BY position
            """,
            (job_id,),
        ).fetchall()
        assert [str(row["keyword"]) for row in query_rows] == [ORIGINAL_KEYWORD, ALIAS_KEYWORD]
        expected_page_counts = [
            sum(keyword == expected_keyword for keyword, _, _ in expected_search_calls)
            for expected_keyword in (ORIGINAL_KEYWORD, ALIAS_KEYWORD)
        ]
        assert [int(row["page_count"]) for row in query_rows] == expected_page_counts
        assert [str(row["stop_reason"]) for row in query_rows] == ["natural_end", "natural_end"]
        repeated_items = harness.worker_connection.execute(
            """
            SELECT item_id, count(DISTINCT query_id) AS query_count
            FROM query_item WHERE job_id = ? GROUP BY item_id HAVING query_count > 1
            """,
            (job_id,),
        ).fetchall()
        assert {str(row["item_id"]) for row in repeated_items} == set(
            _text_list(expected.get("cross_keyword_duplicates"), "预期跨词重复商品")
        )
        assert any(
            str(row["source"]) == "dom_fallback"
            for row in harness.worker_connection.execute(
                "SELECT source FROM search_page WHERE query_id IN (SELECT query_id FROM query_variant WHERE job_id = ?)",
                (job_id,),
            )
        ) or any(
            json.loads(str(row["detail_snapshot_json"])).get("source") == "dom_fallback"
            for row in harness.worker_connection.execute(
                "SELECT detail_snapshot_json FROM item_detail WHERE job_id = ?",
                (job_id,),
            )
        )
        failed_details = harness.worker_connection.execute(
            "SELECT item_id FROM research_item WHERE job_id = ? AND detail_status = 'failed'",
            (job_id,),
        ).fetchall()
        assert {str(row["item_id"]) for row in failed_details} == set(
            _text_list(expected.get("failed_detail_item_ids"), "预期详情失败商品")
        )
        excluded_items = harness.worker_connection.execute(
            "SELECT item_id FROM research_item WHERE job_id = ? AND relevance = 'excluded'",
            (job_id,),
        ).fetchall()
        assert {str(row["item_id"]) for row in excluded_items} == set(
            _text_list(expected.get("excluded_item_ids"), "预期排除商品")
        )
        failed_item_id = str(failed_details[0]["item_id"])
        assert sum(call.item_id == failed_item_id for call in detail_calls) == 1

        all_candidate_ids = await harness.list_all_candidates()
        unique_count = _sql_count(harness.worker_connection, "research_item", job_id)
        assert len(all_candidate_ids) == len(set(all_candidate_ids)) == unique_count
        expected_item_ids = set(_text_list(expected.get("all_item_ids"), "预期完整商品 ID"))
        assert set(all_candidate_ids) == expected_item_ids

        expected_ranking = tuple(_text_list(expected.get("ranked_item_ids"), "预期评分顺序"))
        ranked = harness.analyzer.get_ranked_candidates(job_id)
        assert ranked is not None
        assert tuple(candidate.item_id for candidate in ranked) == expected_ranking
        ranked_page = await harness.invoke(
            "xianyu_list_candidates",
            {
                "job_id": job_id,
                "limit": 50,
                "relevance": "all",
                "order_by": "score_desc",
            },
        )
        ranked_mcp_ids = tuple(
            _required_text(item.get("candidate_id"), "评分候选 ID")
            for item in _object_list(ranked_page.get("items"), "评分候选")
            if item.get("score") is not None
        )
        assert ranked_mcp_ids == expected_ranking

        shortlist_ids = await harness.submit_ranked_shortlist(include_images=True)
        assert shortlist_ids == tuple(_text_list(expected.get("shortlist_item_ids"), "预期短名单"))
        terminal = await harness.drive_to_terminal()
        assert terminal.state is TaskState.PARTIAL

        harness.reopen_service()
        resumed = await harness.invoke(
            "xianyu_get_research_progress",
            {"job_id": job_id, "wait_seconds": 0},
        )
        replay_request = _object(resumed.get("research_request"), "可重放研究请求")
        assert replay_request == {
            "original_keyword": ORIGINAL_KEYWORD,
            "alias_keyword": ALIAS_KEYWORD,
            "requirement": "",
            "min_price": None,
            "max_price": None,
            "region": None,
            "condition_terms": [],
            "include_terms": [],
            "exclude_terms": ["求购", "租赁", "维修", "配件"],
        }
        request_fingerprint = _required_text(resumed.get("request_fingerprint"), "请求指纹")
        assert len(request_fingerprint) == 64
        assert all(character in "0123456789abcdef" for character in request_fingerprint)
        finished_at = datetime.fromisoformat(
            _required_text(resumed.get("finished_at"), "任务完成时间").replace("Z", "+00:00")
        )
        assert terminal.finished_at == finished_at
        assert datetime.now(UTC) <= finished_at + timedelta(minutes=10)
        resumed_shortlist = _object_list(resumed.get("shortlist"), "持久短名单")
        assert tuple(_required_text(item.get("candidate_id"), "短名单候选 ID") for item in resumed_shortlist) == (
            shortlist_ids
        )

        report = await harness.invoke(
            "xianyu_get_research_report",
            {"job_id": job_id, "include_top_candidates": True},
        )
        assert _object(report.get("research_request"), "报告研究请求") == replay_request
        assert report.get("request_fingerprint") == request_fingerprint
        assert report.get("finished_at") == resumed.get("finished_at")
        navigation_counts = _object(report.get("platform_navigation_counts"), "平台导航计数")
        expected_navigation_counts = {
            "search": sum(call.kind == "search" for call in harness.platform.calls),
            "detail": sum(call.kind == "detail" for call in harness.platform.calls),
            "seller": sum(call.kind == "seller" for call in harness.platform.calls),
        }
        expected_navigation_counts["total"] = sum(expected_navigation_counts.values())
        assert navigation_counts == expected_navigation_counts
        _assert_query_summaries(report, expected)
        counts = _object(report.get("counts"), "report.counts")
        expected_count_keys = (
            "raw_items",
            "unique_items",
            "relevant_items",
            "uncertain_items",
            "excluded_items",
            "details_attempted",
            "details_succeeded",
            "scored_items",
        )
        for key in expected_count_keys:
            assert counts[key] == _required_int(expected.get(key), f"预期计数 {key}")
        assert counts["unique_items"] == unique_count
        assert counts["details_attempted"] == _sql_count(
            harness.worker_connection,
            "detail_attempt",
            job_id,
        )
        assert counts["details_succeeded"] == _sql_count(
            harness.worker_connection,
            "item_detail",
            job_id,
        )
        assert counts["scored_items"] == int(
            harness.worker_connection.execute(
                "SELECT count(*) FROM research_item WHERE job_id = ? AND score IS NOT NULL",
                (job_id,),
            ).fetchone()[0]
        )
        seller_calls = [call for call in harness.platform.calls if call.kind == "seller"]
        image_calls = cast(ScenarioImageFetcher, harness.image_fetcher).calls
        expected_seller_ids = tuple(_text_list(expected.get("seller_ids"), "预期卖家 ID"))
        expected_image_urls = tuple(_text_list(expected.get("image_urls"), "预期图片 URL"))
        assert tuple(call.seller_id for call in seller_calls) == expected_seller_ids
        assert tuple(image_calls) == expected_image_urls
        assert counts["sellers_attempted"] == len(expected_seller_ids)
        assert counts["sellers_succeeded"] == counts["sellers_attempted"]
        assert counts["images_attempted"] == len(expected_image_urls)
        assert counts["images_succeeded"] == counts["images_attempted"]
        assert counts["images_succeeded"] == int(
            harness.worker_connection.execute(
                "SELECT count(*) FROM item_image WHERE job_id = ? AND status = 'cached'",
                (job_id,),
            ).fetchone()[0]
        )
        top_candidates = _object_list(report.get("top_candidates"), "top_candidates")
        assert tuple(_required_text(item.get("candidate_id"), "报告候选 ID") for item in top_candidates) == (
            expected_ranking
        )
        assert report.get("detail_success_rate") is not None
        assert report.get("seller_success_rate") is not None

        details = await harness.invoke(
            "xianyu_get_candidate_details",
            {
                "job_id": job_id,
                "candidate_ids": list(shortlist_ids),
                "snapshot_revision": _required_int(resumed.get("revision"), "终态进度 revision"),
            },
        )
        detail_items = _object_list(details.get("items"), "candidate_details")
        assert len(detail_items) == len(shortlist_ids)
        for detail_item in detail_items:
            summary = _object(detail_item.get("summary"), "详情候选摘要")
            assert summary.get("candidate_id") == detail_item.get("candidate_id")
            assert _required_text(summary.get("item_url"), "候选链接").startswith("https://www.goofish.com/item?")
            assert summary.get("price_percentile") is not None
            assert _object_list(summary.get("score_components"), "评分组成")
            assert isinstance(summary.get("risk_labels"), list)
            assert _object(summary.get("evidence"), "候选证据")
        image_ids = tuple(
            item_id
            for item_id in shortlist_ids
            if harness.worker_connection.execute(
                "SELECT 1 FROM item_image WHERE job_id = ? AND item_id = ? AND status = 'cached' LIMIT 1",
                (job_id, item_id),
            ).fetchone()
            is not None
        )
        assert image_ids
        rich_images = await harness.invoke_rich(
            "xianyu_get_candidate_images",
            {
                "job_id": job_id,
                "candidate_ids": list(image_ids),
                "max_images_per_candidate": 5,
            },
        )
        assert rich_images.attachments
        assert all(attachment.mime_type == "image/jpeg" for attachment in rich_images.attachments)

        jsonl_export = await harness.invoke(
            "xianyu_export_dataset",
            {"job_id": job_id, "format": "jsonl", "include_excluded": True},
        )
        csv_export = await harness.invoke(
            "xianyu_export_dataset",
            {"job_id": job_id, "format": "csv", "include_excluded": True},
        )
        _assert_export(jsonl_export, expected_item_ids=expected_item_ids)
        _assert_export(csv_export, expected_item_ids=expected_item_ids)

        calls_before_cache = tuple(harness.platform.calls)
        images_before_cache = tuple(cast(ScenarioImageFetcher, harness.image_fetcher).calls)
        cached = await harness.invoke("xianyu_start_research", request)
        assert cached["job_id"] == job_id
        assert cached["cache_reused"] is True
        assert _object(cached.get("research_request"), "缓存研究请求") == replay_request
        assert cached.get("request_fingerprint") == request_fingerprint
        assert cached.get("finished_at") == resumed.get("finished_at")
        assert _object(cached.get("platform_navigation_counts"), "缓存平台导航计数") == navigation_counts
        await harness.step()
        assert tuple(harness.platform.calls) == calls_before_cache
        assert tuple(cast(ScenarioImageFetcher, harness.image_fetcher).calls) == images_before_cache
        assert _called_budget_count(harness.worker_connection) == len(
            [call for call in harness.platform.calls if call.kind in {"search", "detail", "seller"}]
        )
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_terminal_repair_reaches_cached_mcp_image_attachment(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "market.request")))
        await harness.drive_to_scored_shortlist()
        await harness.list_all_candidates()
        ranked = harness.analyzer.get_ranked_candidates(job_id)
        assert ranked is not None
        candidate_id = next(
            candidate.item_id
            for candidate in ranked
            if harness.worker_connection.execute(
                "SELECT 1 FROM item_image WHERE job_id = ? AND item_id = ? AND position <= 5 LIMIT 1",
                (job_id, candidate.item_id),
            ).fetchone()
            is not None
        )
        await harness.invoke(
            "xianyu_enrich_candidates",
            {
                "job_id": job_id,
                "seller_candidate_ids": [candidate_id],
                "image_candidate_ids": [candidate_id],
                "availability_candidate_ids": [candidate_id],
            },
        )
        current = harness.repository.get_job(job_id)
        assert current is not None and current.state is TaskState.ENRICHING
        timestamp = harness.clock.value.isoformat(timespec="milliseconds")
        harness.worker_connection.execute(
            """
            UPDATE candidate_enrichment
            SET seller_status = 'succeeded', image_status = 'failed',
                availability_status = 'succeeded', updated_at = ?
            WHERE job_id = ? AND item_id = ?
            """,
            (timestamp, job_id, candidate_id),
        )
        harness.worker_connection.execute(
            """
            UPDATE item_image
            SET source_url = replace(source_url, 'https://', 'http://'),
                status = 'rejected', rejection_reason = 'image_policy_rejected',
                collected_at = ?
            WHERE job_id = ? AND item_id = ? AND position <= 5
            """,
            (timestamp, job_id, candidate_id),
        )
        event_id = harness.worker_connection.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, reserved_at,
                platform_called_at, outcome
            ) VALUES (?, ?, 'detail', ?, ?, 'completed')
            """,
            (f"legacy-refresh-{candidate_id}", job_id, timestamp, timestamp),
        ).lastrowid
        assert event_id is not None
        legacy_payload = json.dumps(
            {
                "source": "network_response",
                "availability_status": "unknown",
                "issues": ["availability_status_invalid"],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        attempt_id = harness.worker_connection.execute(
            """
            INSERT INTO shortlist_refresh_attempt(
                job_id, item_id, budget_event_id, attempt_number, status,
                reserved_at, started_at, finished_at, safe_details_json
            ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?, ?)
            """,
            (job_id, candidate_id, event_id, timestamp, timestamp, timestamp, legacy_payload),
        ).lastrowid
        assert attempt_id is not None
        harness.worker_connection.execute(
            """
            INSERT INTO shortlist_refresh_snapshot(
                refresh_attempt_id, job_id, item_id, availability_status,
                checked_at, title, price_cents, source, refresh_snapshot_json
            ) VALUES (?, ?, ?, 'unknown', ?, '旧刷新快照', 230000,
                      'network_response', ?)
            """,
            (attempt_id, job_id, candidate_id, timestamp, legacy_payload),
        )
        harness.worker_connection.commit()
        terminal_report = harness.analyzer.finalize(
            job_id,
            worker_fence=harness.fence,
            now=harness.clock.value,
            _expected_revision=current.revision,
        )
        source_terminal = harness.repository.get_job(job_id)
        assert source_terminal is not None and terminal_report.state is source_terminal.state

        harness.platform.detail_pages[candidate_id] = (
            ItemDetailCapture(
                network_payload={
                    "data": {
                        "item": {
                            "itemId": candidate_id,
                            "title": "小米 Pad 7S Pro 12+256",
                            "price": "2300",
                            "availabilityStatus": "available",
                        }
                    }
                },
                dom_payload=None,
            ),
            ResponseEvidence(http_status=200),
        )
        reopened = await harness.invoke(
            "xianyu_enrich_candidates",
            {
                "job_id": job_id,
                "seller_candidate_ids": [candidate_id],
                "image_candidate_ids": [candidate_id],
                "availability_candidate_ids": [candidate_id],
                "retry_failed": True,
                "confirm_retry": True,
            },
        )
        assert reopened["state"] == "enriching"
        repaired_terminal = await harness.drive_to_terminal()
        assert repaired_terminal.state is source_terminal.state
        assert (
            harness.worker_connection.execute(
                "SELECT count(*) FROM shortlist_refresh_snapshot WHERE job_id = ? AND item_id = ?",
                (job_id, candidate_id),
            ).fetchone()[0]
            == 2
        )
        assert (
            harness.worker_connection.execute(
                """
            SELECT availability_status FROM latest_shortlist_refresh_snapshot
            WHERE job_id = ? AND item_id = ?
            """,
                (job_id, candidate_id),
            ).fetchone()[0]
            == "available"
        )
        assert (
            harness.worker_connection.execute(
                "SELECT outcome FROM terminal_enrichment_repair WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0]
            == "completed"
        )
        assert (
            harness.worker_connection.execute(
                "SELECT count(*) FROM item_image WHERE job_id = ? AND item_id = ? AND status = 'cached'",
                (job_id, candidate_id),
            ).fetchone()[0]
            >= 1
        )

        harness.reopen_service()
        progress = await harness.invoke("xianyu_get_research_progress", {"job_id": job_id})
        details = await harness.invoke(
            "xianyu_get_candidate_details",
            {
                "job_id": job_id,
                "candidate_ids": [candidate_id],
                "snapshot_revision": _required_int(progress.get("revision"), "修复后终态 revision"),
            },
        )
        detail = _object(_object_list(details.get("items"), "修复后候选详情")[0], "修复后候选")
        availability = _object(detail.get("availability"), "修复后在售证据")
        assert availability.get("initial_status") == "unknown"
        assert availability.get("refresh_status") == "succeeded"
        assert availability.get("status") == "available"

        exported = await harness.invoke(
            "xianyu_export_dataset",
            {"job_id": job_id, "format": "jsonl", "include_excluded": True},
        )
        export_path = Path(_required_text(exported.get("path"), "修复后导出路径"))
        records = tuple(json.loads(line) for line in export_path.read_text(encoding="utf-8").splitlines())
        candidate_record = next(
            record
            for record in records
            if record.get("record_type") == "candidate" and record.get("item_id") == candidate_id
        )
        refresh_record = _object(candidate_record.get("availability_refresh"), "修复后导出在售刷新")
        refresh_snapshot = _object(refresh_record.get("snapshot"), "修复后导出在售快照")
        assert refresh_snapshot.get("availability_status") == "available"
        assert len(cast(list[object], refresh_record["attempts"])) == 2

        server = create_mcp_server(harness.service, manifest_path=MANIFEST_PATH)
        image_result = await server.call_tool(
            "xianyu_get_candidate_images",
            {
                "job_id": job_id,
                "candidate_ids": [candidate_id],
                "max_images_per_candidate": 5,
            },
        )
        assert image_result.isError is False
        image_blocks = [block for block in image_result.content if isinstance(block, ImageContent)]
        assert image_blocks
        assert all(block.mimeType == "image/jpeg" and block.data for block in image_blocks)
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_complete_scan_keeps_late_best_candidate_in_rolling_shortlist(tmp_path: Path) -> None:
    scenario = _large_candidate_scenario()
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "large.request")))
        awaiting = await harness.drive_to_scored_shortlist()
        assert awaiting.state is TaskState.AWAITING_SHORTLIST
        assert len([call for call in harness.platform.calls if call.kind == "search"]) == 1
        assert len([call for call in harness.platform.calls if call.kind == "detail"]) == 55

        all_items = await harness.scan_all_candidate_items()
        assert len(all_items) == 55
        assert _required_text(all_items[50].get("candidate_id"), "后页最佳候选 ID") == "candidate-50"
        assert all(
            key not in item
            for item in all_items
            for key in ("item_url", "seller_signal", "score_components", "evidence")
        )

        rolling_shortlist: list[dict[str, object]] = []
        for offset in range(0, len(all_items), 50):
            rolling_shortlist.extend(
                item
                for item in all_items[offset : offset + 50]
                if item.get("relevance") in {"relevant", "uncertain"}
                and item.get("detail_status") == "succeeded"
                and item.get("score") is not None
                and item.get("rank_position") is not None
            )
            rolling_shortlist.sort(
                key=lambda item: _required_number(item.get("score"), "候选评分"),
                reverse=True,
            )
            del rolling_shortlist[20:]
            assert len(rolling_shortlist) <= 20

        shortlist_ids = [
            _required_text(item.get("candidate_id"), "滚动短名单候选 ID") for item in rolling_shortlist[:3]
        ]
        assert "candidate-50" in shortlist_ids
        details = await harness.invoke(
            "xianyu_get_candidate_details",
            _json_mapping(
                {
                    "job_id": job_id,
                    "candidate_ids": shortlist_ids,
                    "snapshot_revision": awaiting.revision,
                }
            ),
        )
        assert {
            _required_text(item.get("candidate_id"), "短名单详情候选 ID")
            for item in _object_list(details.get("items"), "短名单详情")
        } == set(shortlist_ids)

        enriched = await harness.invoke(
            "xianyu_enrich_candidates",
            _json_mapping({"job_id": job_id, "seller_candidate_ids": shortlist_ids}),
        )
        assert enriched.get("state") == TaskState.ENRICHING.value
        assert "candidate-50" in {
            _required_text(item.get("candidate_id"), "持久短名单候选 ID")
            for item in _object_list(enriched.get("shortlist"), "持久短名单")
        }
        proof = _object(enriched.get("candidate_scan"), "绑定后的候选扫描证明")
        assert proof.get("complete") is True
        assert proof.get("processed_unique") == proof.get("expected_total") == 55
        assert proof.get("shortlist_bound_at") is not None
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_mid_query_process_restart_revalidates_each_committed_page_then_continues_without_recollecting(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "market.request")))
        await harness.step()
        await harness.step()
        await harness.step()
        first_call = PlatformCall(kind="search", keyword=ORIGINAL_KEYWORD, page_number=1)
        second_call = PlatformCall(
            kind="search",
            keyword=ORIGINAL_KEYWORD,
            page_number=2,
            cursor="market-original-page-2",
        )
        assert harness.platform.calls == [first_call, second_call]

        harness.crash_and_reopen_worker("mid-query-worker-b")
        first_page_key = (ORIGINAL_KEYWORD, 1, None)
        first_page_capture, first_page_evidence = harness.platform.search_pages[first_page_key]
        harness.platform.search_pages[first_page_key] = (
            _with_search_telemetry(first_page_capture, "recovered-session"),
            first_page_evidence,
        )
        await harness.step()
        first_recovery = PlatformCall(
            kind="search_recovery",
            keyword=ORIGINAL_KEYWORD,
            page_number=1,
        )
        assert harness.platform.calls == [first_call, second_call, first_recovery]
        assert _called_budget_count(harness.worker_connection) == 3
        original_query = harness.worker_connection.execute(
            """
            SELECT state, page_count, raw_item_count, stop_reason FROM query_variant
            WHERE job_id = ? AND position = 1
            """,
            (job_id,),
        ).fetchone()
        assert original_query is not None
        assert tuple(original_query) == ("collecting", 2, 6, None)
        assert _sql_count(harness.worker_connection, "search_page", job_id) == 2
        assert _sql_count(harness.worker_connection, "query_item", job_id) == 6
        assert (
            harness.worker_connection.execute(
                "SELECT outcome FROM budget_event WHERE job_id = ? ORDER BY budget_event_id DESC LIMIT 1",
                (job_id,),
            ).fetchone()[0]
            == "completed"
        )

        await harness.step()
        second_recovery = PlatformCall(
            kind="search_recovery",
            keyword=ORIGINAL_KEYWORD,
            page_number=2,
            cursor="market-original-page-2",
        )
        assert harness.platform.calls == [first_call, second_call, first_recovery, second_recovery]
        assert _called_budget_count(harness.worker_connection) == 4
        assert _sql_count(harness.worker_connection, "search_page", job_id) == 2
        assert _sql_count(harness.worker_connection, "query_item", job_id) == 6
        unchanged_counts = harness.worker_connection.execute(
            "SELECT page_count, raw_item_count FROM query_variant WHERE job_id = ? AND position = 1",
            (job_id,),
        ).fetchone()
        assert unchanged_counts is not None and tuple(unchanged_counts) == (2, 6)

        await harness.drive_to_scored_shortlist()
        search_calls = [call for call in harness.platform.calls if call.kind == "search"]
        assert search_calls == [
            first_call,
            second_call,
            PlatformCall(
                kind="search",
                keyword=ORIGINAL_KEYWORD,
                page_number=3,
                cursor="market-original-page-3",
            ),
            PlatformCall(kind="search", keyword=ALIAS_KEYWORD, page_number=1),
            PlatformCall(
                kind="search",
                keyword=ALIAS_KEYWORD,
                page_number=2,
                cursor="market-alias-page-2",
            ),
        ]
        assert [call for call in harness.platform.calls if call.kind == "search_recovery"] == [
            first_recovery,
            second_recovery,
        ]
        assert sum(call == first_call for call in search_calls) == 1
        assert sum(call == second_call for call in search_calls) == 1
        assert (
            harness.worker_connection.execute(
                "SELECT count(*) FROM budget_event WHERE job_id = ? AND navigation_kind = 'search'",
                (job_id,),
            ).fetchone()[0]
            == len(search_calls) + 2
        )
        alias_query = harness.worker_connection.execute(
            """
            SELECT state, page_count, stop_reason FROM query_variant
            WHERE job_id = ? AND position = 2
            """,
            (job_id,),
        ).fetchone()
        assert alias_query is not None and tuple(alias_query) == ("completed", 2, "natural_end")
        original_query = harness.worker_connection.execute(
            """
            SELECT state, page_count, stop_reason FROM query_variant
            WHERE job_id = ? AND position = 1
            """,
            (job_id,),
        ).fetchone()
        assert original_query is not None and tuple(original_query) == ("partial", 3, "natural_end")

        await harness.submit_ranked_shortlist(include_images=False)
        terminal = await harness.drive_to_terminal()
        assert terminal.state is TaskState.PARTIAL
        assert terminal.coverage_state == "partial"
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_mid_query_restart_with_drifted_recovery_page_marks_continuity_partial(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "market.request")))
        await harness.step()
        await harness.step()
        harness.crash_and_reopen_worker("drifted-recovery-worker")

        original_key = (ORIGINAL_KEYWORD, 1, None)
        alias_key = (ALIAS_KEYWORD, 1, None)
        _, original_evidence = harness.platform.search_pages[original_key]
        drifted_capture, _ = harness.platform.search_pages[alias_key]
        harness.platform.search_pages[original_key] = (drifted_capture, original_evidence)

        await harness.step()

        query = harness.worker_connection.execute(
            """
            SELECT state, coverage_state, page_count, stop_reason
            FROM query_variant WHERE job_id = ? AND position = 1
            """,
            (job_id,),
        ).fetchone()
        job = harness.job()
        assert query is not None and tuple(query) == ("partial", "partial", 1, "parse_error")
        assert job.coverage_state == "partial"
        assert "跨进程搜索连续性证明校验失败" in (job.coverage_conclusion or "")
        assert _sql_count(harness.worker_connection, "search_page", job_id) == 1
        assert _sql_count(harness.worker_connection, "query_item", job_id) == 3
        assert [call.kind for call in harness.platform.calls] == ["search", "search_recovery"]
        failed = harness.worker_connection.execute(
            """
            SELECT outcome, platform_called_at FROM budget_event
            WHERE job_id = ? ORDER BY budget_event_id DESC LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        assert failed is not None and failed["outcome"] == "failed" and failed["platform_called_at"] is not None

        await harness.step()
        assert harness.platform.calls[-1] == PlatformCall(kind="search", keyword=ALIAS_KEYWORD, page_number=1)
        assert len([call for call in harness.platform.calls if call.kind == "search_recovery"]) == 1
        unchanged = harness.worker_connection.execute(
            "SELECT state, page_count, stop_reason FROM query_variant WHERE job_id = ? AND position = 1",
            (job_id,),
        ).fetchone()
        assert unchanged is not None and tuple(unchanged) == ("partial", 1, "parse_error")
    finally:
        await harness.close()


@pytest.mark.parametrize(
    "risk_evidence",
    [
        ResponseEvidence(http_status=403),
        ResponseEvidence(http_status=429),
        ResponseEvidence(visible_challenge=ChallengeMarker.BAXIA_DIALOG),
    ],
    ids=("http-403", "http-429", "visible-challenge"),
)
@pytest.mark.asyncio
async def test_risk_during_search_recovery_persists_pause_and_prevents_later_calls(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
    risk_evidence: ResponseEvidence,
) -> None:
    scenario = research_scenarios["market"]
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "market.request")))
        await harness.step()
        await harness.step()
        harness.crash_and_reopen_worker("risk-recovery-worker")

        key = (ORIGINAL_KEYWORD, 1, None)
        capture, _ = harness.platform.search_pages[key]
        harness.platform.search_pages[key] = (capture, risk_evidence)
        await harness.step()

        paused = harness.job()
        assert paused.state is TaskState.PAUSED_RISK
        assert paused.blocked_from_state is TaskState.COLLECTING_SEARCH
        query = harness.worker_connection.execute(
            """
            SELECT state, page_count, raw_item_count, stop_reason
            FROM query_variant WHERE job_id = ? AND position = 1
            """,
            (job_id,),
        ).fetchone()
        assert query is not None and tuple(query) == ("partial", 1, 3, "fetch_error")
        assert _sql_count(harness.worker_connection, "search_page", job_id) == 1
        assert _sql_count(harness.worker_connection, "query_item", job_id) == 3
        assert (
            harness.worker_connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()[0] == 1
        )
        calls_after_pause = tuple(harness.platform.calls)

        await harness.step()
        assert tuple(harness.platform.calls) == calls_after_pause
        harness.crash_and_reopen_worker("risk-recovery-worker-b")
        await harness.step()
        assert tuple(harness.platform.calls) == calls_after_pause
        assert [call.kind for call in calls_after_pause] == ["search", "search_recovery"]
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_duplicate_page_stops_partial_without_requesting_third_page(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["duplicate"]
    expected = _object(scenario.get("expected"), "duplicate.expected")
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "duplicate.request")))
        await harness.drive_to_scored_shortlist()
        await harness.submit_ranked_shortlist(include_images=False)
        terminal = await harness.drive_to_terminal()

        search_calls = [call for call in harness.platform.calls if call.kind == "search"]
        assert len(search_calls) == _required_int(expected.get("search_calls"), "预期重复页搜索调用数")
        assert all(call.page_number in {1, 2} for call in search_calls)
        query = harness.worker_connection.execute(
            "SELECT page_count, stop_reason, coverage_state FROM query_variant WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        assert query is not None
        assert tuple(query) == (
            2,
            _required_text(expected.get("stop_reason"), "预期重复页停止原因"),
            _required_text(expected.get("coverage_state"), "预期重复页覆盖状态"),
        )
        assert terminal.state is TaskState.PARTIAL
        report = await harness.invoke(
            "xianyu_get_research_report",
            {"job_id": job_id, "include_top_candidates": False},
        )
        assert report["state"] == "partial"
        _assert_query_summaries(report, expected)
        counts = _object(report.get("counts"), "duplicate.counts")
        assert counts["raw_items"] == _required_int(expected.get("raw_items"), "预期重复页原始数")
        assert counts["unique_items"] == _required_int(expected.get("unique_items"), "预期重复页去重数")
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_empty_market_completes_with_metadata_only_export(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["empty"]
    expected = _object(scenario.get("expected"), "empty.expected")
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "empty.request")))
        terminal = await harness.drive_to_terminal()
        assert terminal.state is TaskState.COMPLETED
        assert [call.kind for call in harness.platform.calls] == ["search"] * _required_int(
            expected.get("search_calls"), "预期空市场搜索调用数"
        )

        report = await harness.invoke(
            "xianyu_get_research_report",
            {"job_id": job_id, "include_top_candidates": True},
        )
        _assert_query_summaries(report, expected)
        counts = _object(report.get("counts"), "empty.counts")
        assert counts["raw_items"] == _required_int(expected.get("raw_items"), "预期空市场原始数")
        assert counts["unique_items"] == _required_int(expected.get("unique_items"), "预期空市场去重数")
        assert counts["details_attempted"] == _required_int(expected.get("details_attempted"), "预期空市场详情调用数")
        assert _object(report.get("price_statistics"), "empty.price_statistics")["sample_size"] == 0
        assert report["top_candidates"] == []

        exported = await harness.invoke(
            "xianyu_export_dataset",
            {"job_id": job_id, "format": "jsonl", "include_excluded": True},
        )
        _assert_export(exported, expected_item_ids=set())
        path = Path(_required_text(exported.get("path"), "导出路径"))
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert len(records) == 1
        assert records[0]["record_type"] == "research_metadata"
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_cancelled_job_never_adds_another_platform_call(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "market.request")))
        await harness.step()
        await harness.step()
        assert len(harness.platform.calls) == 1
        budget_before = _called_budget_count(harness.worker_connection)

        cancelled = await harness.invoke(
            "xianyu_cancel_research",
            {"job_id": job_id, "confirm": True},
        )
        assert cancelled["state"] == "cancelled"
        for _ in range(3):
            await harness.step()

        assert len(harness.platform.calls) == 1
        assert _called_budget_count(harness.worker_connection) == budget_before
        query = harness.worker_connection.execute(
            "SELECT state, stop_reason FROM query_variant WHERE job_id = ? ORDER BY position LIMIT 1",
            (job_id,),
        ).fetchone()
        gate = harness.worker_connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        assert query is not None and tuple(query) == ("partial", "cancelled")
        assert gate is not None and gate["active_operation_id"] is None
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_missing_login_pauses_before_any_platform_or_budget_call(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["empty"]
    harness = E2EHarness(tmp_path, scenario, login_state=LoginState.NOT_LOGGED_IN)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "empty.request")))
        await harness.step()
        await harness.step()
        assert harness.job().state is TaskState.PAUSED_LOGIN
        assert harness.platform.calls == []
        assert _called_budget_count(harness.worker_connection) == 0
        gate = harness.worker_connection.execute(
            "SELECT login_paused, active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        assert gate is not None and tuple(gate) == (1, None)

        harness.crash_and_reopen_worker("missing-login-worker-b")
        await harness.step()
        assert harness.platform.calls == []
        assert harness.repository.get_job(job_id) is not None
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_seller_risk_blocks_pending_images_before_and_after_worker_restart(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
) -> None:
    scenario = research_scenarios["market"]
    harness = E2EHarness(tmp_path, scenario)
    try:
        job_id = await harness.start(_json_mapping(_object(scenario.get("request"), "market.request")))
        await harness.drive_to_scored_shortlist()
        shortlist_ids = await harness.submit_ranked_shortlist(include_images=True)
        pending_images = int(
            harness.worker_connection.execute(
                """
                SELECT count(*) FROM item_image
                WHERE job_id = ? AND item_id IN (?, ?) AND status = 'metadata_only'
                """,
                (job_id, shortlist_ids[0], shortlist_ids[1]),
            ).fetchone()[0]
        )
        assert pending_images > 0
        first_seller = harness.worker_connection.execute(
            "SELECT seller_id FROM item_detail WHERE job_id = ? AND item_id = ?",
            (job_id, shortlist_ids[0]),
        ).fetchone()
        assert first_seller is not None and first_seller["seller_id"] is not None
        seller_id = str(first_seller["seller_id"])
        capture, _ = harness.platform.seller_pages[seller_id]
        harness.platform.seller_pages[seller_id] = (capture, ResponseEvidence(http_status=429))

        await harness.step()
        assert harness.job().state is TaskState.PAUSED_RISK
        image_fetcher = cast(ScenarioImageFetcher, harness.image_fetcher)
        assert image_fetcher.calls == []
        platform_calls = tuple(harness.platform.calls)
        called_budget = _called_budget_count(harness.worker_connection)
        assert platform_calls[-1] == PlatformCall(kind="seller", seller_id=seller_id)
        assert called_budget == len(platform_calls)

        for _ in range(3):
            await harness.step()
        assert tuple(harness.platform.calls) == platform_calls
        assert image_fetcher.calls == []
        assert _called_budget_count(harness.worker_connection) == called_budget

        harness.crash_and_reopen_worker("seller-risk-worker-b")
        await harness.step()
        assert tuple(harness.platform.calls) == platform_calls
        assert image_fetcher.calls == []
        assert _called_budget_count(harness.worker_connection) == called_budget
        assert (
            int(
                harness.worker_connection.execute(
                    "SELECT count(*) FROM item_image WHERE job_id = ? AND status = 'metadata_only'",
                    (job_id,),
                ).fetchone()[0]
            )
            >= pending_images
        )
    finally:
        await harness.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evidence", "expected_state", "expected_reason"),
    (
        (ResponseEvidence(visible_challenge=ChallengeMarker.BAXIA_DIALOG), TaskState.PAUSED_RISK, "challenge"),
        (ResponseEvidence(http_status=403), TaskState.PAUSED_RISK, "http_403"),
        (ResponseEvidence(http_status=429), TaskState.PAUSED_RISK, "http_429"),
        (
            ResponseEvidence(business_codes=(BusinessCode.SESSION_EXPIRED,)),
            TaskState.PAUSED_LOGIN,
            "login_required",
        ),
    ),
)
async def test_risk_pause_persists_across_polling_new_jobs_and_worker_restart(
    tmp_path: Path,
    research_scenarios: dict[str, Scenario],
    evidence: ResponseEvidence,
    expected_state: TaskState,
    expected_reason: str,
) -> None:
    scenario = research_scenarios["empty"]
    harness = E2EHarness(tmp_path, scenario)
    first_key = (ORIGINAL_KEYWORD, 1, None)
    capture, _ = harness.platform.search_pages[first_key]
    harness.platform.search_pages[first_key] = (capture, evidence)
    try:
        request = _json_mapping(_object(scenario.get("request"), "empty.request"))
        job_id = await harness.start(request)
        await harness.step()
        await harness.step()

        assert harness.job().state is expected_state
        assert len(harness.platform.calls) == 1
        called_count = _called_budget_count(harness.worker_connection)
        assert called_count == 1
        event = harness.worker_connection.execute(
            """
            SELECT outcome, platform_called_at FROM budget_event
            WHERE job_id = ? ORDER BY budget_event_id
            """,
            (job_id,),
        ).fetchone()
        assert event is not None
        assert event["outcome"] == "failed"
        assert event["platform_called_at"] is not None
        gate = harness.worker_connection.execute(
            "SELECT active_operation_id, login_paused FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        risk = harness.worker_connection.execute(
            "SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1"
        ).fetchone()
        assert gate is not None and gate["active_operation_id"] is None
        assert risk is not None
        if expected_state is TaskState.PAUSED_LOGIN:
            assert gate["login_paused"] == 1
            assert risk["paused"] == 0
        else:
            assert gate["login_paused"] == 0
            assert tuple(risk) == (1, expected_reason)
        risk_events = harness.worker_connection.execute(
            "SELECT event_kind, safe_details_json FROM risk_event ORDER BY risk_event_id"
        ).fetchall()
        assert len(risk_events) == 1
        assert risk_events[0]["event_kind"] == expected_reason
        safe_details = str(risk_events[0]["safe_details_json"]).casefold()
        assert all(secret not in safe_details for secret in ("cookie", "token", "authorization", "https://"))

        for _ in range(3):
            await harness.step()
        second_request = dict(request)
        second_request["requirement"] = f"风险暂停后的新任务-{expected_reason}"
        second = await harness.invoke("xianyu_start_research", second_request)
        assert second["job_id"] != job_id
        await harness.step()
        assert len(harness.platform.calls) == 1
        assert _called_budget_count(harness.worker_connection) == called_count

        harness.crash_and_reopen_worker(f"risk-worker-{expected_reason}")
        await harness.step()
        assert len(harness.platform.calls) == 1
        assert _called_budget_count(harness.worker_connection) == called_count
    finally:
        await harness.close()


async def _yield_platform() -> None:
    import asyncio

    await asyncio.sleep(0)


def _with_search_telemetry(capture: SearchPageCapture, telemetry_token: str) -> SearchPageCapture:
    network_payload = _json_mapping(_object(capture.network_payload, "搜索网络响应"))
    network_payload["traceId"] = f"trace-{telemetry_token}"
    data = _object(network_payload.get("data"), "搜索网络响应 data")
    for position, item in enumerate(_object_list(data.get("resultList"), "搜索结果"), start=1):
        item["clickParam"] = {
            "args": {
                "search_id": telemetry_token,
                "rn": f"rn-{telemetry_token}",
                "spm": f"spm-{telemetry_token}",
                "position": position,
            }
        }
        item_id = _required_text(item.get("itemId"), "搜索商品 ID")
        item["targetUrl"] = f"https://www.goofish.com/item?id={item_id}&track={telemetry_token}"
    return SearchPageCapture(
        network_payload=network_payload,
        dom_payload=capture.dom_payload,
        continuity_page_number=capture.continuity_page_number,
    )


def _response_evidence(value: object) -> ResponseEvidence:
    if value is None:
        return ResponseEvidence(http_status=200)
    raw = _object(value, "evidence")
    status_value = raw.get("http_status", 200)
    http_status = None if status_value is None else _required_int(status_value, "HTTP 状态")
    challenge_value = _optional_text(raw.get("visible_challenge"), "挑战标记")
    codes_value = raw.get("business_codes", [])
    codes = tuple(BusinessCode(_required_text(code, "业务码")) for code in _list(codes_value, "business_codes"))
    return ResponseEvidence(
        http_status=http_status,
        visible_challenge=None if challenge_value is None else ChallengeMarker(challenge_value),
        business_codes=codes,
    )


def _assert_export(payload: Mapping[str, JsonValue], *, expected_item_ids: set[str]) -> None:
    path = Path(_required_text(payload.get("path"), "导出路径"))
    digest = _required_text(payload.get("sha256"), "导出 SHA-256")
    expected_records = len(expected_item_ids)
    assert path.is_file()
    assert sha256(path.read_bytes()).hexdigest() == digest
    assert payload.get("record_count") == expected_records
    exported_text = path.read_text(encoding="utf-8")
    forbidden_fields = (
        "source_url",
        "cached_name",
        "cached_relative_name",
        "local_path",
        "authorization",
        "cookie",
    )
    assert all(forbidden not in exported_text.casefold() for forbidden in forbidden_fields)
    if payload.get("format") == "jsonl":
        rows = [json.loads(line) for line in exported_text.splitlines()]
        metadata_rows = [row for row in rows if row["record_type"] == "research_metadata"]
        candidate_rows = [row for row in rows if row["record_type"] == "candidate"]
        assert len(rows) == expected_records + 1
        assert len(metadata_rows) == 1
        assert metadata_rows[0]["candidate_record_count"] == expected_records
        assert len(candidate_rows) == expected_records
        assert {str(row["item_id"]) for row in candidate_rows} == expected_item_ids
        thumbnail_count = sum(_assert_safe_exported_thumbnail_fields(row) for row in candidate_rows)
        assert thumbnail_count > 0 if expected_records else thumbnail_count == 0
    else:
        with path.open("r", encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
            fieldnames = reader.fieldnames
        assert fieldnames is not None
        assert "thumbnail_url" in fieldnames
        assert all(forbidden not in name.casefold() for name in fieldnames for forbidden in forbidden_fields)
        metadata_rows = [row for row in rows if row["record_type"] == "research_metadata"]
        candidate_rows = [row for row in rows if row["record_type"] == "candidate"]
        assert len(rows) == expected_records + 1
        assert len(metadata_rows) == 1
        assert len(candidate_rows) == expected_records
        assert {row["item_id"] for row in candidate_rows} == expected_item_ids
        thumbnail_count = 0
        for row in candidate_rows:
            thumbnail_count += _assert_safe_exported_thumbnail_fields({"thumbnail_url": row["thumbnail_url"]})
            for column in ("list_evidence", "query_occurrences"):
                if row[column]:
                    thumbnail_count += _assert_safe_exported_thumbnail_fields(json.loads(row[column]))
        assert thumbnail_count > 0 if expected_records else thumbnail_count == 0


def _assert_safe_exported_thumbnail_fields(value: object) -> int:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        count = 0
        for key, nested in mapping.items():
            if key == "thumbnail_url":
                if isinstance(nested, Mapping):
                    thumbnail = cast(Mapping[object, object], nested).get("value")
                else:
                    thumbnail = nested
                if thumbnail is not None and thumbnail != "":
                    assert isinstance(thumbnail, str)
                    parsed = urlsplit(thumbnail)
                    assert 1 <= len(thumbnail) <= 4096
                    assert parsed.scheme == "https"
                    assert parsed.hostname in ALLOWED_IMAGE_HOSTS
                    assert parsed.username is None
                    assert parsed.password is None
                    assert parsed.port in {None, 443}
                    assert parsed.path not in {"", "/"}
                    assert not parsed.fragment
                    count += 1
            count += _assert_safe_exported_thumbnail_fields(cast(object, nested))
        return count
    if isinstance(value, list):
        return sum(_assert_safe_exported_thumbnail_fields(item) for item in cast(list[object], value))
    return 0


def _assert_query_summaries(report: Mapping[str, JsonValue], expected: Mapping[str, object]) -> None:
    fields = (
        "keyword",
        "pages",
        "raw_items",
        "unique_items",
        "relevant_items",
        "stop_reason",
        "coverage",
    )
    actual_summaries = [
        {field: summary.get(field) for field in fields}
        for summary in _object_list(report.get("queries"), "报告关键词统计")
    ]
    expected_summaries = [
        {field: summary.get(field) for field in fields}
        for summary in _object_list(expected.get("query_summaries"), "预期关键词统计")
    ]
    assert actual_summaries == expected_summaries


def _sql_count(connection: sqlite3.Connection, table: str, job_id: str) -> int:
    allowed = {"search_page", "query_item", "research_item", "detail_attempt", "item_detail"}
    assert table in allowed
    if table == "search_page":
        row = connection.execute(
            """
            SELECT count(*) FROM search_page
            WHERE query_id IN (SELECT query_id FROM query_variant WHERE job_id = ?)
            """,
            (job_id,),
        ).fetchone()
    else:
        row = connection.execute(f"SELECT count(*) FROM {table} WHERE job_id = ?", (job_id,)).fetchone()
    assert row is not None
    return int(row[0])


def _called_budget_count(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT count(*) FROM budget_event WHERE platform_called_at IS NOT NULL").fetchone()
    assert row is not None
    return int(row[0])


def _json_mapping(value: Mapping[str, object]) -> dict[str, JsonValue]:
    return cast(dict[str, JsonValue], json.loads(json.dumps(value, ensure_ascii=False)))


def _object(value: object, label: str) -> dict[str, object]:
    assert isinstance(value, dict), f"{label} 必须是对象"
    return cast(dict[str, object], value)


def _list(value: object, label: str) -> list[object]:
    assert isinstance(value, list), f"{label} 必须是数组"
    return cast(list[object], value)


def _object_list(value: object, label: str) -> list[dict[str, object]]:
    return [_object(item, label) for item in _list(value, label)]


def _text_list(value: object, label: str) -> list[str]:
    return [_required_text(item, label) for item in _list(value, label)]


def _required_text(value: object, label: str) -> str:
    assert isinstance(value, str) and value, f"{label} 必须是非空字符串"
    return value


def _optional_text(value: object, label: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, label)


def _required_int(value: object, label: str) -> int:
    assert type(value) is int, f"{label} 必须是整数"
    return value


def _required_number(value: object, label: str) -> float:
    assert isinstance(value, (int, float)) and not isinstance(value, bool), f"{label} 必须是数字"
    return float(value)
