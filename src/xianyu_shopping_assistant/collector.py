from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

from xianyu_shopping_assistant.calibration import (
    CalibrationDecision,
    CalibrationSample,
    evaluate_keyword_sample,
)
from xianyu_shopping_assistant.config import normalize_allowed_image_url
from xianyu_shopping_assistant.details import (
    POLICY_VERSION,
    DetailParseError,
    ParsedItemDetail,
    classify_item_detail_exclusion,
    classify_search_item,
    parse_item_detail,
)
from xianyu_shopping_assistant.models import StopReason, TaskState
from xianyu_shopping_assistant.repository import (
    JobRecord,
    QueryCheckpoint,
    QueryProbeRecord,
    RepositoryError,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.safety import (
    BudgetWaitingError,
    GuardedPlatformNavigator,
    GuardedQueryProbeNavigator,
    LoginPausedError,
    NavigationKind,
    NavigationResponse,
    PlatformNavigationError,
    ReservationUsedError,
    RiskPausedError,
    SafetyInputError,
    SafetyRepository,
    classify_risk,
)
from xianyu_shopping_assistant.search import (
    ParsedSearchItem,
    ParsedSearchPage,
    SearchContinuityError,
    SearchPageContinuityProof,
    SearchStateError,
    apply_search_page_checkpoint,
    parse_search_page,
    restore_query_probe_page,
    restore_search_continuity_proofs,
    restore_search_pagination_state,
    validate_search_continuity_page,
)
from xianyu_shopping_assistant.selection import (
    ProductContext,
    SelectionPriority,
    SelectionProfile,
    evaluate_hard_eligibility,
    evaluate_list_candidate,
    extract_detail_signals,
    rank_list_candidate_for_detail,
    serialize_detail_signals,
)
from xianyu_shopping_assistant.snapshot_evidence import JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE
from xianyu_shopping_assistant.worker import WorkerFence, WorkerLeaseRepository

_TERMINAL_QUERY_STATES: Final = frozenset({"completed", "partial"})
_ELIGIBLE_RELEVANCE: Final = frozenset({"relevant", "uncertain"})


class CollectorError(RuntimeError):
    """表示两阶段采集无法安全推进。"""


class CollectorStateError(CollectorError):
    """表示持久任务状态不满足当前阶段不变量。"""


class CollectorPersistenceError(CollectorError):
    """表示采集检查点无法原子写入。"""


class CollectorRunBusyError(CollectorError):
    """表示同一采集器实例已在执行步骤。"""


@dataclass(frozen=True, slots=True)
class SearchPageCapture:
    """页面自然搜索响应及可选结构化 DOM 证据。"""

    network_payload: object | None
    dom_payload: object | None
    continuity_page_number: int | None = None


@dataclass(frozen=True, slots=True)
class ItemDetailCapture:
    """页面自然详情响应及可选结构化 DOM 证据。"""

    network_payload: object | None
    dom_payload: object | None


class CollectorPlatform(Protocol):
    """采集器唯一允许调用的平台传输端口。"""

    async def fetch_search_page(
        self,
        *,
        keyword: str,
        page_number: int,
        cursor: str | None,
        continuity_proofs: tuple[SearchPageContinuityProof, ...] = (),
    ) -> NavigationResponse[SearchPageCapture]: ...

    async def fetch_item_detail(
        self,
        *,
        item_id: str,
    ) -> NavigationResponse[ItemDetailCapture]: ...


@dataclass(frozen=True, slots=True)
class _DetailCollectionResult:
    detail: ParsedItemDetail | None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _SearchCollectionResult:
    page: ParsedSearchPage | None
    continuity_proof: SearchPageContinuityProof | None = None


@dataclass(frozen=True, slots=True)
class _QueryProbeCollectionResult:
    page: ParsedSearchPage | None
    decision: CalibrationDecision | None
    fetched_at: datetime


class ResearchCollector:
    """每步最多执行一次平台访问的可恢复两阶段采集器。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        platform: CollectorPlatform,
        *,
        clock: Callable[[], datetime] | None = None,
        login_available: Callable[[], bool] | None = None,
    ) -> None:
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise CollectorStateError("数据库连接必须启用外键约束。")
        self._connection = connection
        self._platform = platform
        self._clock = clock or (lambda: datetime.now(UTC))
        self._login_available = login_available if login_available is not None else (lambda: False)
        self._jobs = ResearchRepository(connection)
        self._leases = WorkerLeaseRepository(connection)
        self._safety = SafetyRepository(connection)
        self._run_lock = asyncio.Lock()

    async def run_query_probe(
        self,
        draft_id: str,
        keyword: str,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> QueryProbeRecord:
        """创建或续跑一次只访问第一页的草稿关键词预览。"""
        if self._run_lock.locked():
            raise CollectorRunBusyError("同一采集器实例已有步骤正在执行。")
        async with self._run_lock:
            current_time = _ensure_utc(now)
            pause = self._safety.get_pause_snapshot()
            if pause.risk_paused:
                raise RiskPausedError("平台风险已暂停，doctor 确认前禁止关键词预览。")
            if pause.login_paused:
                raise LoginPausedError("登录态已暂停，请先明确扫码恢复。")
            probes = self._jobs.list_query_probes(draft_id)
            probe = next(
                (
                    candidate
                    for candidate in probes
                    if candidate.keyword == keyword.strip() and candidate.status == "collecting"
                ),
                None,
            )
            if probe is None:
                probe = self._jobs.begin_query_probe(draft_id, keyword, now=current_time)
            if not self._login_available():
                self._safety.pause_query_probe_for_missing_login(
                    probe.probe_id,
                    worker_fence=worker_fence,
                    now=current_time,
                )
                raise LoginPausedError("本地没有可用登录态，关键词预览已暂停等待扫码。")

            sequence = (
                int(
                    self._connection.execute(
                        """
                        SELECT count(*) FROM budget_event
                        WHERE job_id IS NULL AND navigation_kind = 'search'
                        """
                    ).fetchone()[0]
                )
                + 1
            )
            operation_key = f"query-preview-{probe.probe_id}-{sequence}"
            draft = self._jobs.get_research_draft(draft_id)
            if draft is None:
                raise CollectorStateError("研究草稿不存在。")

            async def fetch_parse_and_calibrate() -> NavigationResponse[_QueryProbeCollectionResult]:
                response = await self._platform.fetch_search_page(
                    keyword=probe.keyword,
                    page_number=1,
                    cursor=None,
                    continuity_proofs=(),
                )
                if classify_risk(response.evidence) is not None:
                    return NavigationResponse(
                        value=_QueryProbeCollectionResult(
                            page=None,
                            decision=None,
                            fetched_at=_ensure_utc(self._clock()),
                        ),
                        evidence=response.evidence,
                    )
                if response.value.continuity_page_number is not None:
                    raise CollectorStateError("关键词预览禁止恢复或访问非第一页。")
                page = parse_search_page(
                    response.value.network_payload,
                    response.value.dom_payload,
                    cursor_in=None,
                )
                samples = tuple(CalibrationSample(item_id=item.item_id, title=item.title) for item in page.items)
                decision = evaluate_keyword_sample(probe.keyword, draft.purchase_goal, samples)
                return NavigationResponse(
                    value=_QueryProbeCollectionResult(
                        page=page,
                        decision=decision,
                        fetched_at=_ensure_utc(self._clock()),
                    ),
                    evidence=response.evidence,
                )

            def commit_probe(
                _connection: sqlite3.Connection,
                result: _QueryProbeCollectionResult,
                _budget_event_id: int,
            ) -> None:
                if result.page is None or result.decision is None:
                    raise CollectorPersistenceError("风险响应不得进入关键词预览成功检查点。")
                self._jobs.apply_query_probe_completion(
                    probe.probe_id,
                    result.decision,
                    source=result.page.source.value,
                    parsed_snapshot=result.page.snapshot,
                    fetched_at=result.fetched_at,
                    now=_ensure_utc(self._clock()),
                )

            def fail_probe(
                _connection: sqlite3.Connection,
                budget_event_id: int,
                status: str,
                reason: str,
            ) -> None:
                self._jobs.apply_query_probe_failure(
                    probe.probe_id,
                    budget_event_id=budget_event_id,
                    status=status,
                    reason=reason,
                    now=_ensure_utc(self._clock()),
                )

            navigator = GuardedQueryProbeNavigator(
                self._safety,
                worker_fence,
                clock=self._clock,
            )
            await navigator.execute(
                probe_id=probe.probe_id,
                operation_key=operation_key,
                operation=fetch_parse_and_calibrate,
                commit_success=commit_probe,
                failure_checkpoint=fail_probe,
                now=current_time,
            )
            completed = self._jobs.get_query_probe(probe.probe_id)
            if completed is None:
                raise CollectorPersistenceError("关键词预览完成后无法读取检查点。")
            return completed

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        """刷新持久状态后推进一个本地阶段或一个平台导航。"""
        if self._run_lock.locked():
            raise CollectorRunBusyError("同一采集器实例已有步骤正在执行。")
        async with self._run_lock:
            current_time = _ensure_utc(now)
            fresh = self._jobs.get_job(job.job_id)
            if fresh is None or fresh.cancel_requested or fresh.state is TaskState.CANCELLED:
                return
            if fresh.revision != job.revision or fresh.state is not job.state:
                return
            if fresh.state is TaskState.COLLECTING_SEARCH:
                await self._run_search_step(fresh, worker_fence=worker_fence, now=current_time)
            elif fresh.state is TaskState.COLLECTING_DETAILS:
                await self._run_detail_step(fresh, worker_fence=worker_fence, now=current_time)

    async def _run_search_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        queries = self._jobs.get_query_checkpoints(job.job_id)
        query = next((item for item in queries if item.state not in _TERMINAL_QUERY_STATES), None)
        if query is None:
            request = self._jobs.get_research_request(job.job_id)
            self._finalize_search_stage(job, request, worker_fence=worker_fence, now=now)
            return

        pagination = restore_search_pagination_state(self._connection, query.query_id)
        if pagination.page_count == 0 and self._promote_calibrated_first_page(
            job,
            query,
            worker_fence=worker_fence,
        ):
            return
        if not self._ensure_login(job, worker_fence=worker_fence):
            return
        continuity_proofs = restore_search_continuity_proofs(self._connection, query.query_id)
        page_number = pagination.page_count + 1
        cursor = None if pagination.page_count == 0 else pagination.next_cursor
        continuity_failure = False
        attempt_number = (
            int(
                self._connection.execute(
                    "SELECT count(*) FROM budget_event WHERE job_id = ? AND navigation_kind = 'search'",
                    (job.job_id,),
                ).fetchone()[0]
            )
            + 1
        )
        operation_key = f"search-{job.job_id}-{query.query_id}-{page_number}-{attempt_number}"

        async def fetch_and_parse() -> NavigationResponse[_SearchCollectionResult]:
            nonlocal continuity_failure
            try:
                response = await self._platform.fetch_search_page(
                    keyword=query.keyword,
                    page_number=page_number,
                    cursor=cursor,
                    continuity_proofs=continuity_proofs,
                )
            except SearchContinuityError:
                continuity_failure = True
                raise
            if classify_risk(response.evidence) is not None:
                return NavigationResponse(
                    value=_SearchCollectionResult(page=None, continuity_proof=None),
                    evidence=response.evidence,
                )
            recovery_page_number = response.value.continuity_page_number
            recovery_proof: SearchPageContinuityProof | None = None
            parse_cursor = cursor
            if recovery_page_number is not None:
                if not 1 <= recovery_page_number <= len(continuity_proofs):
                    continuity_failure = True
                    raise SearchContinuityError("平台返回了未持久化的恢复页码。")
                recovery_proof = continuity_proofs[recovery_page_number - 1]
                parse_cursor = recovery_proof.cursor_in
            parsed = parse_search_page(
                response.value.network_payload,
                response.value.dom_payload,
                cursor_in=parse_cursor,
            )
            if recovery_proof is not None and classify_risk(response.evidence) is None:
                try:
                    validate_search_continuity_page(parsed, recovery_proof)
                except SearchContinuityError:
                    continuity_failure = True
                    raise
            result = _SearchCollectionResult(
                page=None if recovery_proof is not None else parsed,
                continuity_proof=recovery_proof,
            )
            return NavigationResponse(value=result, evidence=response.evidence)

        def commit_page(connection: sqlite3.Connection, result: _SearchCollectionResult) -> None:
            if result.continuity_proof is not None:
                _commit_search_continuity_checkpoint(
                    connection,
                    job=job,
                    query=query,
                    proof=result.continuity_proof,
                )
                return
            if result.page is None:
                raise CollectorPersistenceError("搜索导航既没有新页面，也没有连续性恢复证明。")
            apply_search_page_checkpoint(
                connection,
                job_id=job.job_id,
                query_id=query.query_id,
                expected_job_revision=job.revision,
                expected_query_revision=query.revision,
                page=result.page,
                observed_at=_ensure_utc(self._clock()),
            )

        navigator = GuardedPlatformNavigator(
            self._safety,
            worker_fence,
            clock=self._clock,
        )
        await self._run_navigation(
            navigator.execute(
                job_id=job.job_id,
                expected_job_revision=job.revision,
                kind=NavigationKind.SEARCH,
                operation_key=operation_key,
                operation=fetch_and_parse,
                commit_success=commit_page,
                failure_checkpoint=lambda connection, budget_event_id: _commit_search_failure(
                    connection,
                    budget_event_id=budget_event_id,
                    job=job,
                    query=query,
                    observed_at=_ensure_utc(self._clock()),
                    continuity_failure=continuity_failure,
                ),
                cancelled_checkpoint=lambda connection, budget_event_id: _commit_search_cancelled(
                    connection,
                    budget_event_id=budget_event_id,
                    job=job,
                    query=query,
                ),
                now=now,
            ),
            job_id=job.job_id,
            operation_key=operation_key,
            failure_checkpoint_is_settled=lambda: self._search_failure_is_settled(
                query,
                continuity_failure=continuity_failure,
            ),
            cancellation_checkpoint_is_settled=lambda: self._search_cancellation_is_settled(query),
        )

    def _promote_calibrated_first_page(
        self,
        job: JobRecord,
        query: QueryCheckpoint,
        *,
        worker_fence: WorkerFence,
    ) -> bool:
        """在联网前把通过校准且验真的第一页转为正式搜索检查点。"""
        probe = self._jobs.get_promotable_query_probe(job.job_id, query.keyword)
        if probe is None:
            return False
        if (
            probe.parsed_snapshot is None
            or probe.content_fingerprint is None
            or probe.source is None
            or probe.fetched_at is None
        ):
            raise CollectorStateError("通过校准的关键词预览缺少可复用证据。")
        try:
            page = restore_query_probe_page(
                probe.parsed_snapshot,
                expected_content_fingerprint=probe.content_fingerprint,
            )
        except SearchStateError:
            raise CollectorStateError("通过校准的第一页快照验真失败，禁止重新联网掩盖错误。") from None
        if page.source.value != probe.source:
            raise CollectorStateError("关键词预览来源与快照不一致。")
        try:
            with self._leases.fenced_transaction(worker_fence, now=_ensure_utc(self._clock())):
                commit = apply_search_page_checkpoint(
                    self._connection,
                    job_id=job.job_id,
                    query_id=query.query_id,
                    expected_job_revision=job.revision,
                    expected_query_revision=query.revision,
                    page=page,
                    observed_at=probe.fetched_at,
                )
                self._jobs.apply_query_probe_promotion(
                    probe.probe_id,
                    job_id=job.job_id,
                    query_id=query.query_id,
                    page_id=commit.page_id,
                )
        except (RepositoryError, SearchStateError):
            raise CollectorPersistenceError("关键词预览第一页无法原子转入正式任务。") from None
        return True

    def _finalize_search_stage(
        self,
        job: JobRecord,
        request: ResearchRequest,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        profile_record = self._jobs.ensure_selection_profile(job.job_id, now=now)
        product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
        with self._leases.fenced_transaction(worker_fence, now=now):
            _require_job_state(
                self._connection,
                job,
                expected_state=TaskState.COLLECTING_SEARCH,
            )
            unfinished = int(
                self._connection.execute(
                    "SELECT count(*) FROM query_variant WHERE job_id = ? AND state NOT IN ('completed', 'partial')",
                    (job.job_id,),
                ).fetchone()[0]
            )
            if unfinished:
                raise CollectorStateError("仍有关键词未形成终止检查点，禁止开始详情阶段。")

            for row in _classification_rows(self._connection, job.job_id):
                item = _search_item_from_row(row)
                decision = classify_search_item(
                    item,
                    target_model=request.original_keyword,
                    exclude_terms=request.exclude_terms,
                )
                selection = evaluate_list_candidate(
                    item,
                    decision.relevance,
                    profile_record.profile,
                    product_context=product_context,
                )
                detail_status = "pending" if selection.selected else "not_applicable"
                selection_evidence = {
                    "profile_hash": profile_record.profile_hash,
                    "profile_revision": profile_record.revision,
                    "profile_source": profile_record.source,
                    "classification_policy_version": POLICY_VERSION,
                    "selected": selection.selected,
                    "priority": int(selection.priority),
                    "reason": selection.reason,
                    "evidence": list(selection.evidence),
                }
                self._connection.execute(
                    """
                    UPDATE research_item
                    SET relevance = ?, exclusion_reason = ?, detail_status = ?,
                        detail_selected = ?, detail_selection_reason = ?,
                        detail_priority = ?, selection_evidence_json = ?
                    WHERE job_id = ? AND item_id = ?
                    """,
                    (
                        decision.relevance.value,
                        decision.exclusion_reason,
                        detail_status,
                        int(selection.selected),
                        selection.reason,
                        int(selection.priority),
                        _canonical_json(selection_evidence),
                        job.job_id,
                        item.item_id,
                    ),
                )

            self._connection.execute(
                """
                UPDATE query_variant
                SET relevant_item_count = (
                        SELECT count(*)
                        FROM query_item qi
                        JOIN research_item ri
                          ON ri.job_id = qi.job_id AND ri.item_id = qi.item_id
                        WHERE qi.query_id = query_variant.query_id
                          AND ri.relevance = 'relevant'
                    ),
                    revision = revision + 1
                WHERE job_id = ?
                """,
                (job.job_id,),
            )
            partial_queries = int(
                self._connection.execute(
                    "SELECT count(*) FROM query_variant WHERE job_id = ? AND state = 'partial'",
                    (job.job_id,),
                ).fetchone()[0]
            )
            coverage_state = "partial" if partial_queries else "complete"
            conclusion = (
                "至少一个关键词未自然完整结束，当前结果仅为部分覆盖。"
                if partial_queries
                else "全部关键词均自然结束，列表阶段覆盖完整。"
            )
            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = 'collecting_details', coverage_state = ?,
                    coverage_conclusion = ?, updated_at = ?, revision = revision + 1
                WHERE job_id = ? AND state = 'collecting_search' AND revision = ?
                  AND cancel_requested = 0
                """,
                (
                    coverage_state,
                    conclusion,
                    _format_time(now),
                    job.job_id,
                    job.revision,
                ),
            )
            if cursor.rowcount != 1:
                raise CollectorPersistenceError("列表冻结时任务状态已变化，全部分类已回滚。")

    async def _run_detail_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        profile_record = self._jobs.ensure_selection_profile(job.job_id, now=now)
        request = self._jobs.get_research_request(job.job_id)
        product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
        candidate = _next_detail_candidate(
            self._connection,
            job.job_id,
            request=request,
            profile=profile_record.profile,
        )
        if candidate is None:
            self._finalize_detail_stage(job, worker_fence=worker_fence, now=now)
            return
        if not self._ensure_login(job, worker_fence=worker_fence):
            return

        item_id = str(candidate["item_id"])
        sequence = (
            int(
                self._connection.execute(
                    "SELECT count(*) FROM budget_event WHERE job_id = ? AND navigation_kind = 'detail'",
                    (job.job_id,),
                ).fetchone()[0]
            )
            + 1
        )
        item_key = sha256(item_id.encode("utf-8")).hexdigest()[:16]
        operation_key = f"detail-{job.job_id}-{sequence}-{item_key}"

        async def fetch_and_parse() -> NavigationResponse[_DetailCollectionResult]:
            response = await self._platform.fetch_item_detail(item_id=item_id)
            try:
                detail = parse_item_detail(
                    response.value.network_payload,
                    response.value.dom_payload,
                    expected_item_id=item_id,
                )
            except DetailParseError:
                result = _DetailCollectionResult(detail=None, error_code="detail_parse_error")
            else:
                result = _DetailCollectionResult(detail=detail)
            return NavigationResponse(value=result, evidence=response.evidence)

        navigator = GuardedPlatformNavigator(
            self._safety,
            worker_fence,
            clock=self._clock,
        )
        await self._run_navigation(
            navigator.execute(
                job_id=job.job_id,
                expected_job_revision=job.revision,
                kind=NavigationKind.DETAIL,
                operation_key=operation_key,
                operation=fetch_and_parse,
                prepare_call=lambda connection, budget_event_id: _prepare_detail_attempt(
                    connection,
                    budget_event_id=budget_event_id,
                    job_id=job.job_id,
                    item_id=item_id,
                ),
                commit_success=lambda connection, result: _commit_detail_result(
                    connection,
                    budget_event_id=_budget_event_id(connection, operation_key),
                    job=job,
                    item_id=item_id,
                    result=result,
                    profile=profile_record.profile,
                    product_context=product_context,
                    profile_revision=profile_record.revision,
                    profile_source=profile_record.source,
                    observed_at=_ensure_utc(self._clock()),
                ),
                failure_checkpoint=lambda connection, budget_event_id: _commit_detail_failure(
                    connection,
                    budget_event_id=budget_event_id,
                    job=job,
                    item_id=item_id,
                    error_code="platform_navigation_failed",
                    observed_at=_ensure_utc(self._clock()),
                ),
                cancelled_checkpoint=lambda connection, budget_event_id: _commit_detail_cancelled(
                    connection,
                    budget_event_id=budget_event_id,
                    job_id=job.job_id,
                    item_id=item_id,
                    observed_at=_ensure_utc(self._clock()),
                ),
                now=now,
            ),
            job_id=job.job_id,
            operation_key=operation_key,
            failure_checkpoint_is_settled=lambda: self._detail_failure_is_settled(
                job.job_id,
                item_id,
                operation_key,
            ),
            cancellation_checkpoint_is_settled=lambda: self._detail_cancellation_is_settled(
                job.job_id,
                item_id,
                operation_key,
            ),
        )

    async def _run_navigation(
        self,
        navigation: Awaitable[object],
        *,
        job_id: str,
        operation_key: str,
        failure_checkpoint_is_settled: Callable[[], bool],
        cancellation_checkpoint_is_settled: Callable[[], bool],
    ) -> None:
        """只收敛已经由安全层完整落盘的可恢复结果。"""
        try:
            await navigation
        except BudgetWaitingError:
            if self._job_state_is_settled(
                job_id,
                TaskState.WAITING_BUDGET,
            ) or self._job_cancelled_is_settled(job_id):
                return
            raise
        except LoginPausedError:
            if self._pause_is_settled(job_id, TaskState.PAUSED_LOGIN):
                return
            raise
        except RiskPausedError:
            if self._pause_is_settled(job_id, TaskState.PAUSED_RISK):
                return
            raise
        except SafetyInputError:
            if self._job_cancelled_is_settled(job_id):
                return
            raise
        except ReservationUsedError:
            if self._cancelled_before_call_is_settled(job_id, operation_key) and cancellation_checkpoint_is_settled():
                return
            raise
        except PlatformNavigationError:
            if self._known_failure_is_settled(job_id, operation_key) and (
                failure_checkpoint_is_settled() or cancellation_checkpoint_is_settled()
            ):
                return
            raise

    def _job_state_is_settled(self, job_id: str, expected_state: TaskState) -> bool:
        job = self._connection.execute(
            "SELECT state, resume_at FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        gate = self._connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        if job is None or gate is None or gate["active_operation_id"] is not None:
            return False
        if str(job["state"]) != expected_state.value:
            return False
        return expected_state is not TaskState.WAITING_BUDGET or job["resume_at"] is not None

    def _pause_is_settled(self, job_id: str, expected_state: TaskState) -> bool:
        job = self._connection.execute(
            "SELECT state FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        gate = self._connection.execute(
            "SELECT active_operation_id, login_paused FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        risk = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
        if job is None or gate is None or risk is None or gate["active_operation_id"] is not None:
            return False
        job_state = TaskState(str(job["state"]))
        if job_state not in {expected_state, TaskState.CANCELLED}:
            return False
        if expected_state is TaskState.PAUSED_LOGIN:
            return bool(gate["login_paused"])
        return expected_state is TaskState.PAUSED_RISK and bool(risk["paused"])

    def _job_cancelled_is_settled(self, job_id: str) -> bool:
        job = self._connection.execute(
            "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        gate = self._connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        inflight = self._connection.execute(
            "SELECT 1 FROM budget_event WHERE outcome IN ('reserved', 'platform_called') LIMIT 1"
        ).fetchone()
        return bool(
            job is not None
            and gate is not None
            and str(job["state"]) == TaskState.CANCELLED.value
            and bool(job["cancel_requested"])
            and gate["active_operation_id"] is None
            and inflight is None
        )

    def _known_failure_is_settled(self, job_id: str, operation_key: str) -> bool:
        event = self._connection.execute(
            "SELECT job_id, outcome FROM budget_event WHERE reservation_id = ?",
            (operation_key,),
        ).fetchone()
        gate = self._connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        return bool(
            event is not None
            and gate is not None
            and str(event["job_id"]) == job_id
            and str(event["outcome"]) == "failed"
            and gate["active_operation_id"] is None
        )

    def _cancelled_before_call_is_settled(self, job_id: str, operation_key: str) -> bool:
        event = self._connection.execute(
            "SELECT job_id, outcome FROM budget_event WHERE reservation_id = ?",
            (operation_key,),
        ).fetchone()
        job = self._connection.execute(
            "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        gate = self._connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        return bool(
            event is not None
            and job is not None
            and gate is not None
            and str(event["job_id"]) == job_id
            and str(event["outcome"]) == "cancelled_without_call"
            and str(job["state"]) == TaskState.CANCELLED.value
            and bool(job["cancel_requested"])
            and gate["active_operation_id"] is None
        )

    def _search_failure_is_settled(
        self,
        query: QueryCheckpoint,
        *,
        continuity_failure: bool,
    ) -> bool:
        row = self._connection.execute(
            "SELECT state, stop_reason, revision FROM query_variant WHERE query_id = ? AND job_id = ?",
            (query.query_id, query.job_id),
        ).fetchone()
        expected_reason = StopReason.PARSE_ERROR if continuity_failure else StopReason.FETCH_ERROR
        return bool(
            row is not None
            and str(row["state"]) == "partial"
            and str(row["stop_reason"]) == expected_reason.value
            and int(row["revision"]) == query.revision + 1
        )

    def _search_cancellation_is_settled(self, query: QueryCheckpoint) -> bool:
        row = self._connection.execute(
            "SELECT state, stop_reason FROM query_variant WHERE query_id = ? AND job_id = ?",
            (query.query_id, query.job_id),
        ).fetchone()
        return bool(row is not None and str(row["state"]) == "partial" and str(row["stop_reason"]) == "cancelled")

    def _detail_failure_is_settled(self, job_id: str, item_id: str, operation_key: str) -> bool:
        row = self._connection.execute(
            """
            SELECT attempt.status, item.detail_status
            FROM budget_event event
            JOIN detail_attempt attempt ON attempt.budget_event_id = event.budget_event_id
            JOIN research_item item
              ON item.job_id = attempt.job_id AND item.item_id = attempt.item_id
            WHERE event.reservation_id = ? AND attempt.job_id = ? AND attempt.item_id = ?
            """,
            (operation_key, job_id, item_id),
        ).fetchone()
        return bool(
            row is not None and str(row["status"]) == "permanent_failure" and str(row["detail_status"]) == "failed"
        )

    def _detail_cancellation_is_settled(self, job_id: str, item_id: str, operation_key: str) -> bool:
        row = self._connection.execute(
            """
            SELECT attempt.status, attempt.error_code
            FROM budget_event event
            JOIN detail_attempt attempt ON attempt.budget_event_id = event.budget_event_id
            WHERE event.reservation_id = ? AND attempt.job_id = ? AND attempt.item_id = ?
            """,
            (operation_key, job_id, item_id),
        ).fetchone()
        return bool(
            row is not None
            and str(row["status"]) == "cancelled"
            and str(row["error_code"]) == "cancelled_before_platform_call"
        )

    def _ensure_login(self, job: JobRecord, *, worker_fence: WorkerFence) -> bool:
        try:
            available = self._login_available()
        except Exception:
            available = False
        if available:
            return True
        try:
            self._safety.pause_for_missing_login(
                job.job_id,
                expected_job_revision=job.revision,
                worker_fence=worker_fence,
                now=_ensure_utc(self._clock()),
            )
        except SafetyInputError:
            if not self._job_cancelled_is_settled(job.job_id):
                raise
        return False

    def _finalize_detail_stage(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        with self._leases.fenced_transaction(worker_fence, now=now):
            row = _require_job_state(
                self._connection,
                job,
                expected_state=TaskState.COLLECTING_DETAILS,
            )
            invalid_closure = int(
                self._connection.execute(
                    """
                    SELECT count(*) FROM research_item
                    WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
                      AND (
                          (detail_selected = 1 AND detail_status = 'not_applicable')
                          OR (detail_selected = 0 AND detail_status = 'pending')
                      )
                    """,
                    (job.job_id,),
                ).fetchone()[0]
            )
            if invalid_closure:
                raise CollectorStateError("候选筛选状态闭包不一致，禁止结束详情阶段。")
            pending = int(
                self._connection.execute(
                    """
                    SELECT count(*) FROM research_item
                    WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
                      AND detail_selected = 1 AND detail_status = 'pending'
                    """,
                    (job.job_id,),
                ).fetchone()[0]
            )
            if pending:
                raise CollectorStateError("仍有相关或不确定商品等待详情，禁止结束详情阶段。")
            _refresh_query_relevant_counts(self._connection, job.job_id)
            failed = int(
                self._connection.execute(
                    "SELECT count(*) FROM research_item WHERE job_id = ? AND detail_status = 'failed'",
                    (job.job_id,),
                ).fetchone()[0]
            )
            unique_items = int(
                self._connection.execute(
                    "SELECT count(*) FROM research_item WHERE job_id = ?",
                    (job.job_id,),
                ).fetchone()[0]
            )
            coverage_state = "partial" if str(row["coverage_state"]) == "partial" or failed else "complete"
            conclusion = str(row["coverage_conclusion"] or "")
            if failed:
                conclusion = f"{conclusion} 共有 {failed} 个候选详情未能形成完整结构化证据。".strip()
            target_state = "awaiting_shortlist" if unique_items else "enriching"
            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = ?, coverage_state = ?,
                    coverage_conclusion = ?, updated_at = ?, revision = revision + 1
                WHERE job_id = ? AND state = 'collecting_details' AND revision = ?
                  AND cancel_requested = 0
                """,
                (
                    target_state,
                    coverage_state,
                    conclusion,
                    _format_time(now),
                    job.job_id,
                    job.revision,
                ),
            )
            if cursor.rowcount != 1:
                raise CollectorPersistenceError("详情阶段结束时任务状态已变化，转换已回滚。")


def _classification_rows(connection: sqlite3.Connection, job_id: str) -> tuple[sqlite3.Row, ...]:
    rows = connection.execute(
        f"""
        WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE}
        SELECT
            ri.item_id,
            COALESCE(qi.first_position, 1) AS first_position,
            snapshot.title,
            snapshot.price_cents,
            snapshot.original_price_cents,
            snapshot.region,
            snapshot.thumbnail_url,
            snapshot.list_position,
            snapshot.list_snapshot_json
        FROM research_item ri
        LEFT JOIN query_item qi
          ON qi.query_id = ri.first_query_id AND qi.item_id = ri.item_id
        LEFT JOIN latest_item_snapshot_evidence snapshot
          ON snapshot.job_id = ri.job_id AND snapshot.item_id = ri.item_id
        WHERE ri.job_id = ?1
        ORDER BY ri.first_seen_at, ri.item_id
        """,
        (job_id,),
    )
    return tuple(rows)


def _next_detail_candidate(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    request: ResearchRequest,
    profile: SelectionProfile,
) -> sqlite3.Row | None:
    rows = tuple(
        connection.execute(
            f"""
            WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE}
            SELECT
                ri.item_id,
                ri.detail_priority,
                ri.first_seen_at,
                COALESCE(qi.first_position, 1) AS first_position,
                snapshot.title,
                snapshot.price_cents,
                snapshot.original_price_cents,
                snapshot.region,
                snapshot.thumbnail_url,
                snapshot.list_position,
                snapshot.list_snapshot_json
            FROM research_item ri
            LEFT JOIN query_item qi
              ON qi.query_id = ri.first_query_id AND qi.item_id = ri.item_id
            LEFT JOIN latest_item_snapshot_evidence snapshot
              ON snapshot.job_id = ri.job_id AND snapshot.item_id = ri.item_id
            WHERE ri.job_id = ?1 AND ri.relevance IN ('relevant', 'uncertain')
              AND ri.detail_selected = 1 AND ri.detail_status = 'pending'
            """,
            (job_id,),
        )
    )
    if not rows:
        return None

    gift_terms = tuple(sorted({*request.include_terms, *profile.gift_terms}))

    def sort_key(row: sqlite3.Row) -> tuple[int, int, int, int, int, str, str]:
        rank = rank_list_candidate_for_detail(
            _search_item_from_row(row),
            preferred_min_price_cents=request.min_price_cents,
            preferred_max_price_cents=request.max_price_cents,
            gift_terms=gift_terms,
        )
        return (
            int(row["detail_priority"]),
            *rank.sort_key,
            str(row["first_seen_at"]),
            str(row["item_id"]),
        )

    return min(rows, key=sort_key)


def _commit_search_continuity_checkpoint(
    connection: sqlite3.Connection,
    *,
    job: JobRecord,
    query: QueryCheckpoint,
    proof: SearchPageContinuityProof,
) -> None:
    """校验恢复证明仍属于当前版本，但不重复累计已提交搜索页。"""
    stored_job = connection.execute(
        "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    stored_query = connection.execute(
        "SELECT job_id, state, revision FROM query_variant WHERE query_id = ?",
        (query.query_id,),
    ).fetchone()
    if (
        stored_job is None
        or str(stored_job["state"]) != TaskState.COLLECTING_SEARCH.value
        or int(stored_job["revision"]) != job.revision
        or bool(stored_job["cancel_requested"])
        or stored_query is None
        or str(stored_query["job_id"]) != job.job_id
        or str(stored_query["state"]) not in {"pending", "collecting"}
        or int(stored_query["revision"]) != query.revision
    ):
        raise CollectorPersistenceError("搜索连续性恢复时任务或关键词检查点已经变化。")
    proofs = restore_search_continuity_proofs(connection, query.query_id)
    if proof.page_number > len(proofs) or proofs[proof.page_number - 1] != proof:
        raise CollectorPersistenceError("搜索连续性恢复证明与当前数据库检查点不一致。")


def _commit_search_failure(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    query: QueryCheckpoint,
    observed_at: datetime,
    continuity_failure: bool = False,
) -> None:
    event = connection.execute(
        "SELECT job_id, navigation_kind, outcome FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    stored_query = connection.execute(
        "SELECT job_id, state, stop_reason, revision FROM query_variant WHERE query_id = ?",
        (query.query_id,),
    ).fetchone()
    stored_job = connection.execute(
        "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    job_is_active = bool(
        stored_job is not None
        and str(stored_job["state"]) == TaskState.COLLECTING_SEARCH.value
        and int(stored_job["revision"]) == job.revision
        and not bool(stored_job["cancel_requested"])
    )
    job_is_cancelled = bool(
        stored_job is not None
        and str(stored_job["state"]) == TaskState.CANCELLED.value
        and bool(stored_job["cancel_requested"])
    )
    cancelled_query_is_settled = bool(
        job_is_cancelled
        and stored_query is not None
        and str(stored_query["job_id"]) == job.job_id
        and str(stored_query["state"]) == "partial"
        and str(stored_query["stop_reason"]) == "cancelled"
    )
    if (
        event is None
        or str(event["job_id"]) != job.job_id
        or str(event["navigation_kind"]) != "search"
        or str(event["outcome"]) != "platform_called"
        or stored_query is None
        or str(stored_query["job_id"]) != job.job_id
        or not (job_is_active or job_is_cancelled)
    ):
        raise CollectorPersistenceError("搜索失败事件与关键词检查点不一致。")
    if cancelled_query_is_settled:
        return
    if str(stored_query["state"]) not in {"pending", "collecting"} or int(stored_query["revision"]) != query.revision:
        raise CollectorPersistenceError("搜索失败事件与关键词检查点不一致。")
    timestamp = _format_time(observed_at)
    stop_reason = StopReason.PARSE_ERROR if continuity_failure else StopReason.FETCH_ERROR
    query_cursor = connection.execute(
        """
        UPDATE query_variant
        SET state = 'partial', coverage_state = 'partial', stop_reason = ?,
            started_at = COALESCE(started_at, ?), finished_at = ?, revision = revision + 1
        WHERE query_id = ? AND job_id = ? AND revision = ?
          AND state IN ('pending', 'collecting')
        """,
        (stop_reason.value, timestamp, timestamp, query.query_id, job.job_id, query.revision),
    )
    if job_is_active:
        coverage_conclusion = (
            "至少一个关键词的跨进程搜索连续性证明校验失败，当前结果仅为部分覆盖。"
            if continuity_failure
            else "至少一个关键词平台访问失败，当前结果仅为部分覆盖。"
        )
        job_cursor = connection.execute(
            """
            UPDATE research_job
            SET coverage_state = 'partial',
                coverage_conclusion = ?,
                updated_at = ?, revision = revision + 1
            WHERE job_id = ? AND state = 'collecting_search' AND revision = ?
              AND cancel_requested = 0
            """,
            (coverage_conclusion, timestamp, job.job_id, job.revision),
        )
        job_updated = job_cursor.rowcount == 1
    else:
        job_updated = True
    if query_cursor.rowcount != 1 or not job_updated:
        raise CollectorPersistenceError("搜索失败检查点提交竞争失败，全部变更已回滚。")


def _commit_search_cancelled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    query: QueryCheckpoint,
) -> None:
    event = connection.execute(
        "SELECT job_id, navigation_kind, outcome FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    stored_job = connection.execute(
        "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    stored_query = connection.execute(
        "SELECT job_id, state, stop_reason FROM query_variant WHERE query_id = ?",
        (query.query_id,),
    ).fetchone()
    if (
        event is None
        or str(event["job_id"]) != job.job_id
        or str(event["navigation_kind"]) != "search"
        or str(event["outcome"]) != "platform_called"
        or stored_job is None
        or str(stored_job["state"]) != TaskState.CANCELLED.value
        or not bool(stored_job["cancel_requested"])
        or stored_query is None
        or str(stored_query["job_id"]) != job.job_id
        or str(stored_query["state"]) != "partial"
        or str(stored_query["stop_reason"]) != "cancelled"
    ):
        raise CollectorPersistenceError("搜索取消检查点与已授权预算事件不一致。")


def _search_item_from_row(row: sqlite3.Row) -> ParsedSearchItem:
    first_position = int(row["first_position"])
    raw_position = first_position if row["list_position"] is None else int(row["list_position"])
    raw_snapshot = row["list_snapshot_json"]
    snapshot: dict[str, object]
    if raw_snapshot is None:
        snapshot = {"item_id": str(row["item_id"]), "title": row["title"]}
    else:
        try:
            decoded: object = json.loads(str(raw_snapshot))
        except json.JSONDecodeError:
            decoded = None
        mapping = _as_mapping(decoded)
        snapshot = {"item_id": str(row["item_id"]), "title": row["title"]} if mapping is None else dict(mapping)
    return ParsedSearchItem(
        item_id=str(row["item_id"]),
        title=None if row["title"] is None else str(row["title"]),
        price_cents=None if row["price_cents"] is None else int(row["price_cents"]),
        original_price_cents=(None if row["original_price_cents"] is None else int(row["original_price_cents"])),
        region=None if row["region"] is None else str(row["region"]),
        thumbnail_url=None if row["thumbnail_url"] is None else str(row["thumbnail_url"]),
        raw_position=raw_position,
        first_position=first_position,
        list_snapshot=snapshot,
    )


def _prepare_detail_attempt(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    item_id: str,
) -> None:
    event = connection.execute(
        "SELECT job_id, navigation_kind, outcome, reserved_at FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    candidate = connection.execute(
        """
        SELECT relevance, detail_selected, detail_status
        FROM research_item WHERE job_id = ? AND item_id = ?
        """,
        (job_id, item_id),
    ).fetchone()
    if (
        event is None
        or str(event["job_id"]) != job_id
        or str(event["navigation_kind"]) != "detail"
        or str(event["outcome"]) != "reserved"
        or candidate is None
        or str(candidate["relevance"]) not in _ELIGIBLE_RELEVANCE
        or not bool(candidate["detail_selected"])
        or str(candidate["detail_status"]) != "pending"
    ):
        raise CollectorStateError("详情预算预留与候选检查点不一致。")
    attempt_number = int(
        connection.execute(
            "SELECT COALESCE(max(attempt_number), 0) + 1 FROM detail_attempt WHERE job_id = ? AND item_id = ?",
            (job_id, item_id),
        ).fetchone()[0]
    )
    connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status, reserved_at
        ) VALUES (?, ?, ?, ?, 'reserved', ?)
        """,
        (job_id, item_id, budget_event_id, attempt_number, str(event["reserved_at"])),
    )


def _commit_detail_result(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    item_id: str,
    result: _DetailCollectionResult,
    profile: SelectionProfile,
    product_context: ProductContext,
    profile_revision: int,
    profile_source: str,
    observed_at: datetime,
) -> None:
    detail = result.detail
    if detail is None:
        _commit_detail_failure(
            connection,
            budget_event_id=budget_event_id,
            job=job,
            item_id=item_id,
            error_code=result.error_code or "detail_parse_error",
            observed_at=observed_at,
        )
        return

    snapshot = _detail_snapshot(detail)
    if detail.title is None or detail.price_cents is None or detail.description is None:
        _commit_detail_failure(
            connection,
            budget_event_id=budget_event_id,
            job=job,
            item_id=item_id,
            error_code="detail_required_fields_missing",
            observed_at=observed_at,
            detail_snapshot=snapshot,
        )
        return

    event, attempt = _detail_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job.job_id,
        item_id=item_id,
    )
    timestamp = _format_time(observed_at)
    seller_id = _safe_seller_id(detail)
    if seller_id is not None:
        connection.execute(
            """
            INSERT INTO seller(seller_id, first_seen_at, last_seen_at)
            VALUES (?, ?, ?)
            ON CONFLICT(seller_id) DO UPDATE SET
                first_seen_at = min(seller.first_seen_at, excluded.first_seen_at),
                last_seen_at = max(seller.last_seen_at, excluded.last_seen_at)
            """,
            (seller_id, timestamp, timestamp),
        )
    safe_details = {
        "source": detail.source.value,
        "is_partial": detail.is_partial,
        "issues": list(detail.issues),
    }
    cursor = connection.execute(
        """
        UPDATE detail_attempt
        SET status = 'succeeded', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = NULL, safe_details_json = ?
        WHERE attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            _canonical_json(safe_details),
            int(attempt["attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise CollectorPersistenceError("详情尝试状态已变化，禁止重复提交。")
    detail_cursor = connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, seller_id, collected_at, title,
            price_cents, original_price_cents, description, condition_text,
            published_at, interaction_metrics_json, detail_snapshot_json,
            availability_status, public_comments_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job.job_id,
            item_id,
            int(attempt["attempt_id"]),
            seller_id,
            timestamp,
            detail.title,
            detail.price_cents,
            detail.original_price_cents,
            detail.description,
            detail.condition_text,
            detail.published_at,
            _canonical_json(detail.interaction_metrics),
            _canonical_json(snapshot),
            detail.availability_status.value,
            _canonical_json(list(detail.public_comments)),
        ),
    )
    detail_id = detail_cursor.lastrowid
    if detail_id is None:
        raise CollectorPersistenceError("详情记录未生成本地标识。")
    for position, image_url in enumerate(detail.image_urls, start=1):
        if normalize_allowed_image_url(image_url) != image_url:
            raise CollectorPersistenceError("详情图片地址未保持规范化 HTTPS。")
        host = urlsplit(image_url).hostname
        if host is None:
            raise CollectorPersistenceError("详情图片域名未通过持久化白名单。")
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, collected_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'metadata_only', ?)
            """,
            (int(detail_id), job.job_id, item_id, position, image_url, host.lower(), timestamp),
        )
    try:
        request = ResearchRepository(connection).get_research_request(job.job_id)
    except RepositoryError as error:
        raise CollectorPersistenceError("详情提交时研究条件无法通过完整性校验。") from error
    exclusion = classify_item_detail_exclusion(
        detail,
        target_model=request.original_keyword,
        exclude_terms=request.exclude_terms,
    )
    detail_signals = extract_detail_signals(
        detail.title,
        detail.description,
        detail.condition_text,
        None if detail.seller is None else detail.seller.public_metrics,
        profile,
        product_context=product_context,
    )
    serialized_signals = serialize_detail_signals(
        detail_signals,
        profile=profile,
        profile_revision=profile_revision,
        profile_source=profile_source,
        calculation_source="detail_capture",
        computed_at=timestamp,
    )
    if exclusion is None:
        selection_row = connection.execute(
            """
            SELECT relevance, detail_selected, detail_selection_reason, detail_priority,
                   selection_evidence_json
            FROM research_item WHERE job_id = ? AND item_id = ?
            """,
            (job.job_id, item_id),
        ).fetchone()
        if selection_row is None:
            raise CollectorPersistenceError("详情提交时无法读取候选筛选证据。")
        selection_evidence = _json_object(str(selection_row["selection_evidence_json"]))
        hard_eligibility = evaluate_hard_eligibility(
            profile=profile,
            profile_revision=profile_revision,
            relevance=str(selection_row["relevance"]),
            detail_status="succeeded",
            detail_selected=bool(selection_row["detail_selected"]),
            availability_status=detail.availability_status.value,
            price_cents=detail.price_cents,
            selection_evidence=selection_evidence,
            detail_signals=serialized_signals,
        )
        selection_evidence["hard_eligibility"] = {
            "eligible": hard_eligibility.eligible,
            "evidence_valid": hard_eligibility.evidence_valid,
            "reason": hard_eligibility.reason,
            "evidence": list(hard_eligibility.evidence),
        }
        selected = hard_eligibility.eligible
        selection_reason = str(selection_row["detail_selection_reason"]) if selected else hard_eligibility.reason
        selection_priority = int(selection_row["detail_priority"]) if selected else int(SelectionPriority.EXCLUDED)
        selection_evidence.update(
            {
                "selected": selected,
                "reason": selection_reason,
                "priority": selection_priority,
            }
        )
        item_cursor = connection.execute(
            """
            UPDATE research_item
            SET detail_status = 'succeeded', detail_signals_json = ?,
                detail_selected = ?, detail_selection_reason = ?, detail_priority = ?,
                selection_evidence_json = ?, last_seen_at = max(last_seen_at, ?)
            WHERE job_id = ? AND item_id = ? AND relevance IN ('relevant', 'uncertain')
              AND detail_selected = 1 AND detail_status = 'pending'
            """,
            (
                _canonical_json(serialized_signals),
                int(selected),
                selection_reason,
                selection_priority,
                _canonical_json(selection_evidence),
                timestamp,
                job.job_id,
                item_id,
            ),
        )
    else:
        item_cursor = connection.execute(
            """
            UPDATE research_item
            SET relevance = 'excluded', exclusion_reason = ?, detail_status = 'succeeded',
                detail_selected = 0, detail_selection_reason = 'detail_excluded',
                detail_signals_json = ?, last_seen_at = max(last_seen_at, ?)
            WHERE job_id = ? AND item_id = ? AND relevance IN ('relevant', 'uncertain')
              AND detail_selected = 1 AND detail_status = 'pending'
            """,
            (
                exclusion.exclusion_reason,
                _canonical_json(serialized_signals),
                timestamp,
                job.job_id,
                item_id,
            ),
        )
    if item_cursor.rowcount != 1:
        raise CollectorPersistenceError("详情提交时候选分类或状态已变化。")
    if exclusion is not None:
        _refresh_query_relevant_counts(connection, job.job_id, item_id=item_id)
    connection.execute(
        "UPDATE catalog_item SET last_seen_at = max(last_seen_at, ?) WHERE item_id = ?",
        (timestamp, item_id),
    )
    _bump_detail_job(connection, job, observed_at)


def _refresh_query_relevant_counts(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    item_id: str | None = None,
) -> None:
    parameters: tuple[object, ...] = (job_id,)
    scope = ""
    if item_id is not None:
        scope = """
          AND EXISTS (
                SELECT 1 FROM query_item changed
                WHERE changed.query_id = query.query_id
                  AND changed.job_id = query.job_id AND changed.item_id = ?
              )
        """
        parameters = (job_id, item_id)
    query_rows = connection.execute(
        f"""
        SELECT query.query_id, query.revision, query.relevant_item_count,
               count(CASE WHEN item.relevance = 'relevant' THEN 1 END) AS final_relevant_count
        FROM query_variant query
        LEFT JOIN query_item relation ON relation.query_id = query.query_id
        LEFT JOIN research_item item
          ON item.job_id = relation.job_id AND item.item_id = relation.item_id
        WHERE query.job_id = ? {scope}
        GROUP BY query.query_id, query.revision, query.relevant_item_count
        """,
        parameters,
    ).fetchall()
    for query_row in query_rows:
        final_count = int(query_row["final_relevant_count"])
        if final_count == int(query_row["relevant_item_count"]):
            continue
        query_cursor = connection.execute(
            """
            UPDATE query_variant
            SET relevant_item_count = ?, revision = revision + 1
            WHERE query_id = ? AND job_id = ? AND revision = ?
            """,
            (final_count, int(query_row["query_id"]), job_id, int(query_row["revision"])),
        )
        if query_cursor.rowcount != 1:
            raise CollectorPersistenceError("详情排除更新关键词计数时检查点已变化。")


def _commit_detail_failure(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    item_id: str,
    error_code: str,
    observed_at: datetime,
    detail_snapshot: dict[str, object] | None = None,
) -> None:
    event, attempt = _detail_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job.job_id,
        item_id=item_id,
    )
    timestamp = _format_time(observed_at)
    safe_details: dict[str, object] = {"error_code": error_code}
    if detail_snapshot is not None:
        safe_details["detail_snapshot"] = detail_snapshot
    cursor = connection.execute(
        """
        UPDATE detail_attempt
        SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = ?, safe_details_json = ?
        WHERE attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            error_code,
            _canonical_json(safe_details),
            int(attempt["attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise CollectorPersistenceError("失败详情尝试状态已变化，禁止重复提交。")
    connection.execute(
        "UPDATE research_item SET detail_status = 'failed' WHERE job_id = ? AND item_id = ? AND detail_status = 'pending'",
        (job.job_id, item_id),
    )
    _bump_detail_job(connection, job, observed_at, allow_cancelled=True)


def _commit_detail_cancelled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    item_id: str,
    observed_at: datetime,
) -> None:
    event, attempt = _detail_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job_id,
        item_id=item_id,
    )
    job = connection.execute(
        "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if job is None or str(job["state"]) != TaskState.CANCELLED.value or not bool(job["cancel_requested"]):
        raise CollectorPersistenceError("详情取消检查点缺少已取消任务。")
    timestamp = _format_time(observed_at)
    cursor = connection.execute(
        """
        UPDATE detail_attempt
        SET status = 'cancelled', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = 'cancelled_during_platform_call',
            safe_details_json = '{"error_code":"cancelled_during_platform_call"}'
        WHERE attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            int(attempt["attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise CollectorPersistenceError("详情取消尝试状态已变化，禁止重复提交。")
    connection.execute(
        "UPDATE research_item SET detail_status = 'failed' WHERE job_id = ? AND item_id = ? AND detail_status = 'pending'",
        (job_id, item_id),
    )


def _detail_event_and_attempt(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    item_id: str,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    event = connection.execute(
        "SELECT * FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    attempt = connection.execute(
        "SELECT * FROM detail_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    if (
        event is None
        or attempt is None
        or str(event["job_id"]) != job_id
        or str(event["navigation_kind"]) != "detail"
        or str(event["outcome"]) != "platform_called"
        or str(attempt["job_id"]) != job_id
        or str(attempt["item_id"]) != item_id
        or str(attempt["status"]) != "reserved"
    ):
        raise CollectorPersistenceError("详情尝试与已授权预算事件不一致。")
    return event, attempt


def _bump_detail_job(
    connection: sqlite3.Connection,
    job: JobRecord,
    observed_at: datetime,
    *,
    allow_cancelled: bool = False,
) -> None:
    cursor = connection.execute(
        """
        UPDATE research_job
        SET updated_at = ?, revision = revision + 1
        WHERE job_id = ? AND state = 'collecting_details' AND revision = ?
          AND cancel_requested = 0
        """,
        (_format_time(observed_at), job.job_id, job.revision),
    )
    if cursor.rowcount == 1:
        return
    if allow_cancelled:
        row = connection.execute(
            "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()
        if row is not None and str(row["state"]) == TaskState.CANCELLED.value and bool(row["cancel_requested"]):
            return
    raise CollectorPersistenceError("详情提交时任务状态已变化，全部变更已回滚。")


def _budget_event_id(connection: sqlite3.Connection, reservation_id: str) -> int:
    row = connection.execute(
        "SELECT budget_event_id FROM budget_event WHERE reservation_id = ?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        raise CollectorPersistenceError("详情预算事件不存在。")
    return int(row["budget_event_id"])


def _detail_snapshot(detail: ParsedItemDetail) -> dict[str, object]:
    seller = None
    if detail.seller is not None:
        seller = {
            "seller_id": detail.seller.seller_id,
            "display_name": detail.seller.display_name,
            "public_metrics": detail.seller.public_metrics,
        }
    return {
        "source": detail.source.value,
        "item_id": detail.item_id,
        "title": detail.title,
        "price_cents": detail.price_cents,
        "original_price_cents": detail.original_price_cents,
        "description": detail.description,
        "condition_text": detail.condition_text,
        "published_at": detail.published_at,
        "availability_status": detail.availability_status.value,
        "interaction_metrics": detail.interaction_metrics,
        "image_urls": list(detail.image_urls),
        "public_comments": list(detail.public_comments),
        "seller": seller,
        "is_partial": detail.is_partial,
        "issues": list(detail.issues),
    }


def _safe_seller_id(detail: ParsedItemDetail) -> str | None:
    if detail.seller is None or detail.seller.seller_id is None:
        return None
    seller_id = detail.seller.seller_id
    return seller_id if 1 <= len(seller_id) <= 128 else None


def _require_job_state(
    connection: sqlite3.Connection,
    job: JobRecord,
    *,
    expected_state: TaskState,
) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    if (
        row is None
        or TaskState(str(row["state"])) is not expected_state
        or int(row["revision"]) != job.revision
        or bool(row["cancel_requested"])
    ):
        raise CollectorStateError("研究任务状态已变化，旧采集步骤禁止提交。")
    return row


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    raw_mapping = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in raw_mapping):
        return None
    return cast(Mapping[str, object], raw_mapping)


def _canonical_json(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise CollectorPersistenceError("采集检查点包含不可序列化字段。") from None


def _json_object(value: str) -> dict[str, object]:
    try:
        parsed: object = json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    mapping = _as_mapping(parsed)
    return {} if mapping is None else dict(mapping)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise CollectorStateError("采集时间必须包含时区。")
    return value.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return _ensure_utc(value).isoformat(timespec="milliseconds")
