from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, cast

from xianyu_shopping_assistant.config import DEFAULT_SAFETY_POLICY
from xianyu_shopping_assistant.effective_values import JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.purchase import (
    EvidenceSource as PurchaseEvidenceSource,
)
from xianyu_shopping_assistant.purchase import (
    PurchaseCandidate,
    PurchaseGoal,
    extract_compatibility_evidence,
    generate_purchase_options,
    normalize_offer,
)
from xianyu_shopping_assistant.repository import (
    JobRecord,
    RepositoryError,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.selection import HardEligibility, SelectionProfile, evaluate_hard_eligibility
from xianyu_shopping_assistant.snapshot_evidence import JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE
from xianyu_shopping_assistant.text_matching import matching_unnegated_terms, normalize_match_text
from xianyu_shopping_assistant.worker import WorkerFence, WorkerLeaseRepository

MINIMUM_PRICE_SAMPLE_SIZE: Final = 8
LOW_PRICE_SCORE_CAP: Final = 55.0
REPORT_TOP_CANDIDATE_LIMIT: Final = 20
FRONTIER_CANDIDATE_LIMIT: Final = 20
REQUIREMENT_MATCH_SCORE_MAX: Final = 12.0
INCLUDED_GIFT_SCORE_PER_TERM: Final = 1.5
INCLUDED_GIFT_SCORE_MAX: Final = 4.0
REQUIREMENT_DETAIL_SUMMARY_LIMIT: Final = 1000
_TERMINAL_EVIDENCE_STATES: Final = frozenset({"not_requested", "succeeded", "failed", "skipped"})


class AnalysisError(RuntimeError):
    """表示本地市场分析无法形成一致结果。"""


class AnalysisInputError(AnalysisError, ValueError):
    """表示分析入口收到无效输入。"""


class AnalysisStateError(AnalysisError):
    """表示任务状态或持久证据尚不允许分析。"""


class AnalysisPersistenceError(AnalysisError):
    """表示评分、排名或分析标记未能原子落库。"""


class EvidenceSource(StrEnum):
    """报告中每条证据的固定来源。"""

    LIST = "list"
    DETAIL = "detail"
    SELLER = "seller"
    DERIVED = "derived"


@dataclass(frozen=True, slots=True)
class EvidenceValue:
    """一个带来源且不参与指令执行的商品事实。"""

    value: object
    source: EvidenceSource


@dataclass(frozen=True, slots=True)
class ScoreComponent:
    """评分组件的最终分值、原始分值和证据闭包。"""

    name: str
    value: float
    evidence_keys: tuple[str, ...]
    raw_value: float
    reason: str


@dataclass(frozen=True, slots=True)
class PriceStatistics:
    """当前相关候选池的价格分布，金额单位为元。"""

    sample_size: int
    minimum: float | None
    q1: float | None
    median: float | None
    q3: float | None
    maximum: float | None
    low_outlier_threshold: float | None


@dataclass(frozen=True, slots=True)
class QueryCoverage:
    """单个实际搜索词的采集覆盖摘要。"""

    position: int
    keyword: str
    pages: int
    raw_items: int
    unique_items: int
    relevant_items: int
    coverage: str
    stop_reason: str | None


@dataclass(frozen=True, slots=True)
class ReportCounts:
    """研究报告中互不隐藏失败的计数集合。"""

    raw_items: int
    unique_items: int
    relevant_items: int
    uncertain_items: int
    excluded_items: int
    details_attempted: int
    details_succeeded: int
    scored_items: int
    sellers_attempted: int
    sellers_succeeded: int
    images_attempted: int
    images_succeeded: int


@dataclass(frozen=True, slots=True)
class CandidateAnalysis:
    """一个详情成功候选的透明评分与展示证据。"""

    item_id: str
    title: str
    price_cents: int
    original_price_cents: int | None
    description: str
    condition_text: str | None
    published_at: str | None
    region: str | None
    seller_id: str | None
    seller_signal: str | None
    description_completeness: float
    price_percentile: float | None
    preference_match_ratio: float | None
    score: float
    rank_position: int
    score_components: tuple[ScoreComponent, ...]
    evidence: dict[str, EvidenceValue]
    risk_labels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ResearchReport:
    """可从 SQLite 单一快照确定性重建的完整市场报告。"""

    job_id: str
    state: TaskState
    analysis_version: int
    collected_from: datetime
    collected_to: datetime
    cache_reused: bool
    coverage_conclusion: str
    counts: ReportCounts
    queries: tuple[QueryCoverage, ...]
    price_statistics: PriceStatistics
    detail_success_rate: float | None
    seller_success_rate: float | None
    image_success_rate: float | None
    top_candidates: tuple[CandidateAnalysis, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _PriceDistribution:
    prices_cents: tuple[int, ...]
    q1_cents: float | None
    q3_cents: float | None
    low_outlier_threshold_cents: float | None


@dataclass(frozen=True, slots=True)
class _PreferenceEvaluation:
    """结构化购买偏好的确定性命中结果。"""

    points: float
    ratio: float
    evidence: dict[str, EvidenceValue]
    evidence_keys: tuple[str, ...]
    risk_labels: tuple[str, ...]
    active_dimension_count: int


@dataclass(frozen=True, slots=True)
class _GiftEvaluation:
    """当前筛选档案下明确随商品附赠的确定性加分。"""

    points: float
    evidence: dict[str, EvidenceValue]
    evidence_keys: tuple[str, ...]
    included_term_count: int


def calculate_price_statistics(prices_cents: Sequence[int]) -> PriceStatistics:
    """用确定性的 Type-7 线性分位数计算当前候选池价格。"""
    prices = _validated_prices(prices_cents)
    if not prices:
        return PriceStatistics(
            sample_size=0,
            minimum=None,
            q1=None,
            median=None,
            q3=None,
            maximum=None,
            low_outlier_threshold=None,
        )
    q1_cents = _type7_quantile(prices, 0.25)
    median_cents = _type7_quantile(prices, 0.5)
    q3_cents = _type7_quantile(prices, 0.75)
    threshold_cents = _low_outlier_threshold(prices, q1_cents, q3_cents)
    return PriceStatistics(
        sample_size=len(prices),
        minimum=prices[0] / 100,
        q1=q1_cents / 100,
        median=median_cents / 100,
        q3=q3_cents / 100,
        maximum=prices[-1] / 100,
        low_outlier_threshold=None if threshold_cents is None else threshold_cents / 100,
    )


def select_candidate_frontier(
    candidates: Sequence[CandidateAnalysis],
    *,
    limit: int = FRONTIER_CANDIDATE_LIMIT,
) -> tuple[CandidateAnalysis, ...]:
    """从完整本地分析集归并一个结构化条件优先的多样调查前沿。"""
    if type(limit) is not int or not 1 <= limit <= FRONTIER_CANDIDATE_LIMIT:
        raise AnalysisInputError(f"调查前沿上限必须是 1 到 {FRONTIER_CANDIDATE_LIMIT} 的整数。")

    buckets: dict[tuple[bool, float], list[CandidateAnalysis]] = {}
    for candidate in candidates:
        ratio = candidate.preference_match_ratio or 0.0
        key = (_price_requires_review(candidate), -ratio)
        buckets.setdefault(key, []).append(candidate)

    selected: list[CandidateAnalysis] = []
    for key in sorted(buckets):
        remaining = limit - len(selected)
        if remaining == 0:
            break
        selected.extend(_diversified_frontier_bucket(buckets[key], limit=remaining))
    return tuple(selected)


def is_analysis_snapshot_current(connection: sqlite3.Connection, job_id: str) -> bool:
    """验证任务 marker、评分、证据闭包和透明排序公式仍完全一致。"""
    normalized_job_id = _validate_identifier(job_id, "任务 ID")
    row = connection.execute(
        "SELECT * FROM research_job WHERE job_id = ?",
        (normalized_job_id,),
    ).fetchone()
    return bool(row is not None and _analysis_snapshot_is_valid(connection, row))


class ResearchAnalyzer:
    """在本地快照上计算透明评分，并原子持久化稳定排名。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise AnalysisStateError("数据库连接必须启用外键约束。")
        self._connection = connection
        self._jobs = ResearchRepository(connection)
        self._leases = WorkerLeaseRepository(connection)

    def ensure_scored(
        self,
        job_id: str,
        *,
        worker_fence: WorkerFence | None = None,
        now: datetime | None = None,
    ) -> JobRecord:
        """确保等待短名单或终态任务已有当前版本评分。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        job = self._jobs.get_job(normalized_job_id)
        if job is None:
            raise AnalysisInputError("研究任务不存在。")
        if job.state is TaskState.AWAITING_SHORTLIST:
            row = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (normalized_job_id,),
            ).fetchone()
            if row is not None and _analysis_snapshot_is_valid(self._connection, row):
                return job
            if worker_fence is None:
                raise AnalysisStateError("等待短名单阶段只能由持有 worker fence 的本地分析步骤写入评分。")
            return self.score_snapshot(
                normalized_job_id,
                worker_fence=worker_fence,
                now=now,
                _expected_revision=job.revision,
            )
        if job.state in {TaskState.COMPLETED, TaskState.PARTIAL}:
            if self.get_report(normalized_job_id) is None:
                self.finalize(normalized_job_id, now=now)
            refreshed = self._jobs.get_job(normalized_job_id)
            if refreshed is None:
                raise AnalysisPersistenceError("报告补算后无法读取研究任务。")
            return refreshed
        raise AnalysisStateError("当前任务状态不能生成或读取市场评分。")

    def score_snapshot(
        self,
        job_id: str,
        *,
        worker_fence: WorkerFence,
        now: datetime | None = None,
        _expected_revision: int | None = None,
    ) -> JobRecord:
        """在短名单选择前 fenced 计算全市场排名；空候选直接形成终态报告。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        current_time = _ensure_utc(now)
        with self._write_transaction(worker_fence, now=current_time):
            row = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (normalized_job_id,),
            ).fetchone()
            if row is None:
                raise AnalysisInputError("研究任务不存在。")
            revision = int(row["revision"])
            if _expected_revision is not None and revision != _expected_revision:
                raise AnalysisStateError("任务版本已变化，本次分析不会使用陈旧快照。")
            if TaskState(str(row["state"])) is not TaskState.AWAITING_SHORTLIST:
                raise AnalysisStateError("只有等待短名单的任务可以生成选择前评分。")
            if bool(row["cancel_requested"]):
                raise AnalysisStateError("任务已请求取消，禁止继续生成排名。")
            if _analysis_snapshot_is_valid(self._connection, row):
                current = self._jobs.get_job(normalized_job_id)
                if current is None:
                    raise AnalysisPersistenceError("已评分任务无法读取。")
                return current

            candidates = _calculate_ranked_candidates(self._connection, normalized_job_id)
            _persist_ranking(self._connection, normalized_job_id, candidates)
            _persist_purchase_analysis(
                self._connection,
                normalized_job_id,
                candidates,
                analysis_revision=revision + 1,
                now=current_time,
            )
            counts = _load_counts(self._connection, normalized_job_id)
            queries = _load_queries(self._connection, normalized_job_id)
            coverage_partial = _coverage_is_partial(row, counts, queries)
            target_state = TaskState.AWAITING_SHORTLIST
            coverage_state = str(row["coverage_state"])
            finished_at = row["finished_at"]
            if not candidates:
                target_state = TaskState.PARTIAL if coverage_partial else TaskState.COMPLETED
                coverage_state = "partial" if coverage_partial else "complete"
                finished_at = _format_time(current_time)
            conclusion = _coverage_conclusion(row, counts, queries)
            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = ?, coverage_state = ?, updated_at = ?, finished_at = ?,
                    coverage_conclusion = ?, analysis_version = ?,
                    analysis_revision = revision + 1, revision = revision + 1
                WHERE job_id = ? AND revision = ? AND state = 'awaiting_shortlist'
                  AND cancel_requested = 0
                """,
                (
                    target_state.value,
                    coverage_state,
                    _format_time(current_time),
                    finished_at,
                    conclusion,
                    CURRENT_ANALYSIS_VERSION,
                    normalized_job_id,
                    revision,
                ),
            )
            if cursor.rowcount != 1:
                raise AnalysisPersistenceError("选择前分析提交时任务状态已变化，全部评分已回滚。")
            updated = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (normalized_job_id,),
            ).fetchone()
            if updated is None or not _analysis_snapshot_is_valid(self._connection, updated):
                raise AnalysisPersistenceError("选择前分析标记与持久排名不一致。")

        result = self._jobs.get_job(normalized_job_id)
        if result is None:
            raise AnalysisPersistenceError("选择前分析完成后无法读取研究任务。")
        return result

    def finalize(
        self,
        job_id: str,
        *,
        worker_fence: WorkerFence | None = None,
        now: datetime | None = None,
        _expected_revision: int | None = None,
    ) -> ResearchReport:
        """评分并终结活动任务，或为已有终态任务补建本地报告。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        current_time = _ensure_utc(now)
        existing = self.get_report(normalized_job_id)
        if existing is not None:
            return existing

        with self._write_transaction(worker_fence, now=current_time):
            row = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (normalized_job_id,),
            ).fetchone()
            if row is None:
                raise AnalysisInputError("研究任务不存在。")
            revision = int(row["revision"])
            if _expected_revision is not None and revision != _expected_revision:
                raise AnalysisStateError("任务版本已变化，本次分析不会使用陈旧快照。")
            state = TaskState(str(row["state"]))
            if state not in {TaskState.ENRICHING, TaskState.COMPLETED, TaskState.PARTIAL}:
                raise AnalysisStateError("当前任务状态不能生成市场报告。")
            if bool(row["cancel_requested"]):
                raise AnalysisStateError("任务已请求取消，禁止继续生成排名。")
            if state is TaskState.ENRICHING:
                if worker_fence is None:
                    raise AnalysisStateError("补证据阶段只能由持有 worker fence 的分析步骤终结。")
                if not _enrichment_evidence_complete(self._connection, normalized_job_id):
                    raise AnalysisStateError("短名单卖家、图片或在售刷新证据尚未全部终结。")
            terminal_repair = (
                _active_terminal_enrichment_repair(
                    self._connection,
                    normalized_job_id,
                    current_revision=revision,
                )
                if state is TaskState.ENRICHING
                else None
            )
            if terminal_repair is not None and not _terminal_repair_targets_complete(
                self._connection,
                normalized_job_id,
                repair_key=str(terminal_repair["repair_key"]),
            ):
                raise AnalysisStateError("终态证据修复目标尚未全部终结。")
            if _analysis_snapshot_is_valid(self._connection, row):
                return self._build_report(row)

            self._jobs.recompute_refreshed_candidate_derivations(
                normalized_job_id,
                now=current_time,
            )
            candidates = _calculate_ranked_candidates(self._connection, normalized_job_id)
            _persist_ranking(self._connection, normalized_job_id, candidates)
            _persist_purchase_analysis(
                self._connection,
                normalized_job_id,
                candidates,
                analysis_revision=revision + 1,
                now=current_time,
            )
            counts = _load_counts(self._connection, normalized_job_id)
            queries = _load_queries(self._connection, normalized_job_id)
            coverage_partial = _coverage_is_partial(row, counts, queries)
            target_state = state
            coverage_state = str(row["coverage_state"])
            finished_at = row["finished_at"]
            persisted_at = current_time
            conclusion = _coverage_conclusion(row, counts, queries)
            if state is TaskState.ENRICHING:
                _, collected_to = _collection_window(self._connection, row)
                persisted_at = max(current_time, collected_to)
                if terminal_repair is None:
                    target_state = TaskState.PARTIAL if coverage_partial else TaskState.COMPLETED
                    coverage_state = "partial" if coverage_partial else "complete"
                else:
                    target_state = TaskState(str(terminal_repair["source_state"]))
                    coverage_state = str(terminal_repair["source_coverage_state"])
                    conclusion = str(terminal_repair["source_coverage_conclusion"])
                    source_finished_at = _parse_time(str(terminal_repair["source_finished_at"]))
                    persisted_at = max(persisted_at, source_finished_at)
                finished_at = _format_time(persisted_at)

            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = ?, coverage_state = ?, updated_at = ?, finished_at = ?,
                    coverage_conclusion = ?, analysis_version = ?,
                    analysis_revision = revision + 1, revision = revision + 1
                WHERE job_id = ? AND revision = ? AND state = ? AND cancel_requested = 0
                """,
                (
                    target_state.value,
                    coverage_state,
                    _format_time(persisted_at),
                    finished_at,
                    conclusion,
                    CURRENT_ANALYSIS_VERSION,
                    normalized_job_id,
                    revision,
                    state.value,
                ),
            )
            if cursor.rowcount != 1:
                raise AnalysisPersistenceError("分析提交时任务状态已变化，全部评分已回滚。")
            if terminal_repair is not None:
                repair_cursor = self._connection.execute(
                    """
                    UPDATE terminal_enrichment_repair
                    SET outcome = 'completed', closed_at = ?
                    WHERE job_id = ? AND repair_key = ? AND outcome = 'active'
                      AND closed_at IS NULL
                    """,
                    (
                        finished_at,
                        normalized_job_id,
                        str(terminal_repair["repair_key"]),
                    ),
                )
                if repair_cursor.rowcount != 1:
                    raise AnalysisPersistenceError("终态证据修复账本关闭失败，全部评分已回滚。")
            updated = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (normalized_job_id,),
            ).fetchone()
            if updated is None or not _analysis_snapshot_is_valid(self._connection, updated):
                raise AnalysisPersistenceError("分析版本标记与持久排名不一致。")
            return self._build_report(updated)

    def get_report(self, job_id: str) -> ResearchReport | None:
        """在一个只读 SQLite 快照内确定性重建已评分报告。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        if self._connection.in_transaction:
            return self._get_report_in_current_snapshot(normalized_job_id)
        with self._read_transaction():
            return self._get_report_in_current_snapshot(normalized_job_id)

    def _get_report_in_current_snapshot(self, job_id: str) -> ResearchReport | None:
        row = self._connection.execute(
            "SELECT * FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if (
            row is None
            or str(row["state"]) not in {TaskState.COMPLETED.value, TaskState.PARTIAL.value}
            or not _analysis_snapshot_is_valid(self._connection, row)
        ):
            return None
        return self._build_report(row)

    def get_provisional_candidates(self, job_id: str) -> tuple[CandidateAnalysis, ...]:
        """只读计算当前成功详情的暂定排名，不创建分析标记或持久排名。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        if self._connection.in_transaction:
            return _calculate_ranked_candidates(self._connection, normalized_job_id)
        with self._read_transaction():
            return _calculate_ranked_candidates(self._connection, normalized_job_id)

    def count_provisional_preference_ready(self, job_id: str) -> int:
        """统计已有详情中同时满足当前结构化购买偏好的候选。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        request = self._jobs.get_research_request(normalized_job_id)
        profile_record = self._jobs.get_selection_profile(normalized_job_id)
        if profile_record is None:
            raise AnalysisStateError("当前筛选档案缺失，无法统计暂定合格候选。")
        candidates = self.get_provisional_candidates(normalized_job_id)
        return sum(
            _candidate_is_preference_ready(candidate, request, profile_record.profile) for candidate in candidates
        )

    def get_ranked_candidates(self, job_id: str) -> tuple[CandidateAnalysis, ...] | None:
        """读取当前仍通过完整性校验的全部本地评分候选。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        if self._connection.in_transaction:
            return self._get_ranked_candidates_in_current_snapshot(normalized_job_id)
        with self._read_transaction():
            return self._get_ranked_candidates_in_current_snapshot(normalized_job_id)

    def _get_ranked_candidates_in_current_snapshot(
        self,
        job_id: str,
    ) -> tuple[CandidateAnalysis, ...] | None:
        row = self._connection.execute(
            "SELECT * FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None or not _analysis_snapshot_is_valid(self._connection, row):
            return None
        return _calculate_ranked_candidates(
            self._connection,
            job_id,
            use_persisted_rank=True,
        )

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        """按任务阶段执行选择前评分，或在补证据终结后生成最终报告。"""
        current_time = _ensure_utc(now)
        fresh = self._jobs.get_job(job.job_id)
        if fresh is None or fresh.cancel_requested or fresh.revision != job.revision:
            return
        if fresh.state is TaskState.AWAITING_SHORTLIST:
            self.score_snapshot(
                fresh.job_id,
                worker_fence=worker_fence,
                now=current_time,
                _expected_revision=fresh.revision,
            )
        elif fresh.state is TaskState.ENRICHING and _enrichment_evidence_complete(
            self._connection,
            fresh.job_id,
        ):
            self.finalize(
                fresh.job_id,
                worker_fence=worker_fence,
                now=current_time,
                _expected_revision=fresh.revision,
            )

    def _build_report(self, job_row: sqlite3.Row) -> ResearchReport:
        job_id = str(job_row["job_id"])
        counts = _load_counts(self._connection, job_id)
        queries = _load_queries(self._connection, job_id)
        price_statistics = calculate_price_statistics(_price_sample(self._connection, job_id))
        candidates = _calculate_ranked_candidates(self._connection, job_id, use_persisted_rank=True)
        collected_from, collected_to = _collection_window(self._connection, job_row)
        warnings = _report_warnings(counts, queries, candidates, price_statistics)
        return ResearchReport(
            job_id=job_id,
            state=TaskState(str(job_row["state"])),
            analysis_version=int(job_row["analysis_version"]),
            collected_from=collected_from,
            collected_to=collected_to,
            cache_reused=bool(job_row["cache_reused"]),
            coverage_conclusion=str(job_row["coverage_conclusion"] or "覆盖结论尚未记录。"),
            counts=counts,
            queries=queries,
            price_statistics=price_statistics,
            detail_success_rate=_success_rate(counts.details_succeeded, counts.details_attempted),
            seller_success_rate=_success_rate(counts.sellers_succeeded, counts.sellers_attempted),
            image_success_rate=_success_rate(counts.images_succeeded, counts.images_attempted),
            top_candidates=candidates[:REPORT_TOP_CANDIDATE_LIMIT],
            warnings=warnings,
        )

    @contextmanager
    def _write_transaction(
        self,
        worker_fence: WorkerFence | None,
        *,
        now: datetime,
    ) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            raise AnalysisStateError("分析仓库不能嵌套未完成事务。")
        if worker_fence is not None:
            with self._leases.fenced_transaction(worker_fence, now=now):
                yield
            return
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            yield
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise

    @contextmanager
    def _read_transaction(self) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            raise AnalysisStateError("报告读取不能嵌套未完成事务。")
        try:
            self._connection.execute("BEGIN")
            yield
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise


def _calculate_ranked_candidates(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    use_persisted_rank: bool = False,
) -> tuple[CandidateAnalysis, ...]:
    all_rows = _candidate_rows(connection, job_id)
    expected = int(
        connection.execute(
            """
            SELECT count(*) FROM research_item
            WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
              AND detail_status = 'succeeded'
            """,
            (job_id,),
        ).fetchone()[0]
    )
    if len(all_rows) != expected:
        raise AnalysisPersistenceError("详情成功标记与详情证据或成功尝试不一致。")
    repository = ResearchRepository(connection)
    try:
        request = repository.get_research_request(job_id)
        profile_record = repository.get_selection_profile(job_id)
    except RepositoryError:
        raise AnalysisPersistenceError("研究条件无法通过完整性校验，禁止生成候选评分。") from None
    if profile_record is None:
        raise AnalysisPersistenceError("当前筛选档案缺失，禁止生成候选评分。")
    evaluated_rows = tuple(
        (row, _hard_eligibility_for_row(row, profile_record.profile, profile_record.revision)) for row in all_rows
    )
    if any(not decision.evidence_valid for _row, decision in evaluated_rows):
        raise AnalysisPersistenceError("候选硬资格证据不完整或已过期，禁止生成静默缩水的评分报告。")
    rows = tuple(row for row, decision in evaluated_rows if decision.eligible)
    distribution = _price_distribution(_price_sample(connection, job_id))
    candidates = tuple(_analyze_candidate(row, distribution, request, profile_record.profile) for row in rows)
    if use_persisted_rank:
        expected = sorted(candidates, key=_candidate_sort_key)
        rows_by_item = {str(row["item_id"]): row for row in rows}
        persisted: list[CandidateAnalysis] = []
        for expected_rank, candidate in enumerate(expected, start=1):
            row = rows_by_item[candidate.item_id]
            if row["score"] is None or row["rank_position"] is None:
                raise AnalysisPersistenceError("已标记完成的报告包含未持久化评分。")
            score = float(row["score"])
            if not math.isclose(score, candidate.score, rel_tol=0.0, abs_tol=1e-4):
                raise AnalysisPersistenceError("持久评分与当前公平证据不一致。")
            if int(row["rank_position"]) != expected_rank:
                raise AnalysisPersistenceError("持久排名与当前透明排序公式不一致。")
            persisted.append(replace(candidate, score=score, rank_position=expected_rank))
        return tuple(persisted)

    ordered = sorted(candidates, key=_candidate_sort_key)
    return tuple(replace(candidate, rank_position=rank) for rank, candidate in enumerate(ordered, start=1))


def _analyze_candidate(
    row: sqlite3.Row,
    distribution: _PriceDistribution,
    request: ResearchRequest,
    profile: SelectionProfile,
) -> CandidateAnalysis:
    item_id = str(row["item_id"])
    title = str(row["effective_title"])
    price_cents = int(row["effective_price_cents"])
    initial_title = str(row["initial_title"])
    initial_price_cents = int(row["initial_price_cents"])
    refresh_title_applied = bool(
        row["refresh_attempt_id"] is not None
        and row["refreshed_title"] is not None
        and str(row["refreshed_title"]).strip()
    )
    refresh_price_applied = bool(row["refresh_attempt_id"] is not None and row["refreshed_price_cents"] is not None)
    description = str(row["description"])
    condition = None if row["condition_text"] is None else str(row["condition_text"])
    published_at = None if row["published_at"] is None else str(row["published_at"])
    seller_id = None if row["seller_id"] is None else str(row["seller_id"])
    region = None if row["region"] is None else str(row["region"])
    interaction_metrics = _json_object(row["interaction_metrics_json"])
    detail_snapshot = _json_object(row["detail_snapshot_json"])
    detail_signals = _json_object(row["detail_signals_json"])
    detail_seller = _mapping(detail_snapshot.get("seller"))
    detail_seller_name = _optional_text(None if detail_seller is None else detail_seller.get("display_name"))
    detail_seller_metrics = _mapping(None if detail_seller is None else detail_seller.get("public_metrics")) or {}
    profile_name = _optional_text(row["seller_profile_name"])
    profile_metrics = _json_object(row["seller_profile_metrics_json"])
    description_completeness = round(_description_completeness(description), 4)
    percentile = None if price_cents <= 0 else round(_price_percentile(distribution.prices_cents, price_cents), 6)
    is_low_outlier = bool(
        price_cents > 0
        and distribution.low_outlier_threshold_cents is not None
        and price_cents < distribution.low_outlier_threshold_cents
    )
    image_count = int(row["detail_image_count"])
    relevance = str(row["relevance"])

    evidence: dict[str, EvidenceValue] = {
        "relevance": EvidenceValue(relevance, EvidenceSource.DERIVED),
        "list_title": EvidenceValue(str(row["list_title"] or ""), EvidenceSource.LIST),
        "list_price_cents": EvidenceValue(int(row["list_price_cents"] or 0), EvidenceSource.LIST),
        "region": EvidenceValue(region, EvidenceSource.LIST),
        "title": EvidenceValue(title, EvidenceSource.DERIVED if refresh_title_applied else EvidenceSource.DETAIL),
        "price_cents": EvidenceValue(
            price_cents,
            EvidenceSource.DERIVED if refresh_price_applied else EvidenceSource.DETAIL,
        ),
        "initial_detail_title": EvidenceValue(initial_title, EvidenceSource.DETAIL),
        "initial_detail_price_cents": EvidenceValue(initial_price_cents, EvidenceSource.DETAIL),
        "refresh_title_applied": EvidenceValue(refresh_title_applied, EvidenceSource.DERIVED),
        "refresh_price_applied": EvidenceValue(refresh_price_applied, EvidenceSource.DERIVED),
        "description": EvidenceValue(description, EvidenceSource.DETAIL),
        "condition_text": EvidenceValue(condition, EvidenceSource.DETAIL),
        "published_at": EvidenceValue(published_at, EvidenceSource.DETAIL),
        "interaction_metrics": EvidenceValue(_canonical_json(interaction_metrics), EvidenceSource.DETAIL),
        "detail_seller_id": EvidenceValue(seller_id, EvidenceSource.DETAIL),
        "detail_seller_public_metrics": EvidenceValue(
            _canonical_json(detail_seller_metrics),
            EvidenceSource.DETAIL,
        ),
        "detail_selection_signals": EvidenceValue(_canonical_json(detail_signals), EvidenceSource.DERIVED),
        "description_completeness": EvidenceValue(description_completeness, EvidenceSource.DERIVED),
        "condition_text_present": EvidenceValue(condition is not None, EvidenceSource.DERIVED),
        "interaction_metric_count": EvidenceValue(len(interaction_metrics), EvidenceSource.DERIVED),
        "published_at_present": EvidenceValue(published_at is not None, EvidenceSource.DERIVED),
        "detail_image_count": EvidenceValue(image_count, EvidenceSource.DERIVED),
        "original_price_present": EvidenceValue(row["original_price_cents"] is not None, EvidenceSource.DERIVED),
        "detail_seller_id_present": EvidenceValue(seller_id is not None, EvidenceSource.DERIVED),
        "detail_seller_display_name_present": EvidenceValue(
            detail_seller_name is not None,
            EvidenceSource.DERIVED,
        ),
        "detail_seller_public_metric_count": EvidenceValue(len(detail_seller_metrics), EvidenceSource.DERIVED),
        "price_percentile": EvidenceValue(percentile, EvidenceSource.DERIVED),
        "price_sample_size": EvidenceValue(len(distribution.prices_cents), EvidenceSource.DERIVED),
        "price_low_outlier_threshold_cents": EvidenceValue(
            distribution.low_outlier_threshold_cents,
            EvidenceSource.DERIVED,
        ),
    }
    if profile_name is not None:
        evidence["seller_profile_display_name"] = EvidenceValue(profile_name, EvidenceSource.SELLER)
    if profile_metrics:
        evidence["seller_profile_metrics"] = EvidenceValue(
            _canonical_json(profile_metrics),
            EvidenceSource.SELLER,
        )
    requirement = request.requirement.strip()
    if requirement:
        evidence["user_requirement"] = EvidenceValue(requirement, EvidenceSource.DERIVED)
        evidence["requirement_detail_summary"] = EvidenceValue(
            _requirement_detail_summary(
                title=title,
                price_cents=price_cents,
                region=region,
                condition=condition,
                description=description,
            ),
            EvidenceSource.DERIVED,
        )
    preference = _evaluate_preferences(
        request,
        profile,
        detail_signals,
        title=title,
        price_cents=price_cents,
        region=region,
        condition=condition,
        description=description,
    )
    if preference is not None:
        evidence.update(preference.evidence)
    gift_evaluation = _evaluate_included_gifts(profile, detail_signals)
    if gift_evaluation is not None:
        evidence.update(gift_evaluation.evidence)

    match_points = 30.0 if relevance == "relevant" else 18.0
    evidence_points = round(
        description_completeness * 15
        + (5 if condition is not None else 0)
        + (5 if interaction_metrics else 0)
        + (4 if published_at is not None else 0)
        + (3 if image_count else 0)
        + (3 if row["original_price_cents"] is not None else 0),
        4,
    )
    if price_cents <= 0:
        price_points = 0.0
        price_reason = "价格为零或不可比较，不给予低价优势。"
    elif len(distribution.prices_cents) < MINIMUM_PRICE_SAMPLE_SIZE:
        price_points = 12.0
        price_reason = "可比较正价样本不足 8 个，统一使用 12 分中性价格分。"
    elif is_low_outlier:
        price_points = 0.0
        price_reason = "价格低于当前相关候选池 Tukey 下界，价格分记为零并要求人工核验。"
    else:
        if percentile is None:
            raise AnalysisStateError("可比较价格缺少百分位。")
        price_points = round(4 + 21 * (1 - percentile), 4)
        price_reason = "依据当前相关候选池价格百分位计算，正常偏低区间获得更高分。"
    seller_points = round(
        (4 if seller_id is not None else 0)
        + (2 if detail_seller_name is not None else 0)
        + min(len(detail_seller_metrics), 4),
        4,
    )

    component_specs: list[tuple[str, float, tuple[str, ...], str]] = [
        ("match", match_points, ("relevance",), "依据列表阶段的相关或不确定分类。"),
        (
            "evidence",
            evidence_points,
            (
                "description_completeness",
                "condition_text_present",
                "interaction_metric_count",
                "published_at_present",
                "detail_image_count",
                "original_price_present",
            ),
            "依据所有详情成功候选同等可得的描述、成色、互动、时间和图片 URL 元数据。",
        ),
        (
            "price_position",
            price_points,
            (
                "price_cents",
                "price_percentile",
                "price_sample_size",
                "price_low_outlier_threshold_cents",
            ),
            price_reason,
        ),
        (
            "seller_evidence",
            seller_points,
            (
                "detail_seller_id_present",
                "detail_seller_display_name_present",
                "detail_seller_public_metric_count",
            ),
            "只使用详情页随商品返回的最小卖家公开字段。",
        ),
    ]
    if preference is not None:
        condition_note = (
            "；成色维度只读取当前筛选档案的持久详情信号，多个同义近新词仅计一个维度" if profile.condition_terms else ""
        )
        component_specs.append(
            (
                "requirement_match",
                preference.points,
                preference.evidence_keys,
                (
                    f"按 {preference.active_dimension_count} 个已结构化购买偏好等权计算{condition_note}；"
                    "自由文本要求仅作为证据，不参与自动语义加分。"
                ),
            )
        )
    if gift_evaluation is not None:
        component_specs.append(
            (
                "included_gifts",
                gift_evaluation.points,
                gift_evaluation.evidence_keys,
                (
                    f"当前筛选档案中有 {gift_evaluation.included_term_count} 个不同赠品词项被明确标为 included；"
                    f"每项 {INCLUDED_GIFT_SCORE_PER_TERM:g} 分、合计最多 {INCLUDED_GIFT_SCORE_MAX:g} 分，"
                    "付费、单卖或不确定归属均不加分。"
                ),
            )
        )

    raw_values = tuple(spec[1] for spec in component_specs)
    final_values = raw_values
    cap_applied = (is_low_outlier or price_cents <= 0) and sum(raw_values) > LOW_PRICE_SCORE_CAP
    if cap_applied:
        evidence["score_cap"] = EvidenceValue(LOW_PRICE_SCORE_CAP, EvidenceSource.DERIVED)
        scale = LOW_PRICE_SCORE_CAP / sum(raw_values)
        scaled = [round(value * scale, 4) for value in raw_values]
        reconciliation_index = max(index for index, value in enumerate(raw_values) if value > 0)
        scaled[reconciliation_index] = round(
            LOW_PRICE_SCORE_CAP - sum(value for index, value in enumerate(scaled) if index != reconciliation_index),
            4,
        )
        final_values = tuple(scaled)

    components = tuple(
        ScoreComponent(
            name=spec[0],
            value=final,
            evidence_keys=spec[2] + (("score_cap",) if cap_applied else ()),
            raw_value=raw,
            reason=(
                f"{spec[3]} 价格不可比较或异常低价触发 {LOW_PRICE_SCORE_CAP:.0f} 分上限。" if cap_applied else spec[3]
            ),
        )
        for spec, final, raw in zip(
            component_specs,
            final_values,
            raw_values,
            strict=True,
        )
    )
    score = round(sum(component.value for component in components), 4)
    risks: list[str] = []
    if price_cents <= 0:
        risks.append("price_not_comparable")
    if len(distribution.prices_cents) < MINIMUM_PRICE_SAMPLE_SIZE:
        risks.append("price_sample_insufficient")
    if is_low_outlier:
        risks.append("price_low_outlier")
    if description_completeness < 0.35:
        risks.append("description_sparse")
    if condition is None:
        risks.append("condition_missing")
    if preference is not None:
        risks.extend(preference.risk_labels)
    if detail_signals.get("credit_accepted") is None:
        risks.append("credit_unknown")
    if detail_signals.get("credit_conflict") is True:
        risks.append("credit_conflict")
    if detail_signals.get("accessory_defect_flags"):
        risks.append("accessory_defect_reported")
    if detail_signals.get("uncertain_defect_flags"):
        risks.append("defect_ownership_uncertain")
    if str(row["availability_status"]) == "unknown":
        risks.append("availability_unknown")
    if detail_snapshot.get("is_partial") is True:
        risks.append("detail_partial")
    if str(row["seller_status"] or "") == "failed":
        risks.append("seller_enrichment_failed")
    if str(row["image_status"] or "") == "failed":
        risks.append("image_enrichment_failed")
    elif int(row["failed_image_count"]) > 0:
        risks.append("image_enrichment_partial")

    return CandidateAnalysis(
        item_id=item_id,
        title=title,
        price_cents=price_cents,
        original_price_cents=(None if row["original_price_cents"] is None else int(row["original_price_cents"])),
        description=description,
        condition_text=condition,
        published_at=published_at,
        region=region,
        seller_id=seller_id,
        seller_signal=_seller_signal(
            seller_id=seller_id,
            detail_name=detail_seller_name,
            detail_metrics=detail_seller_metrics,
            profile_name=profile_name,
            profile_metrics=profile_metrics,
            seller_status=None if row["seller_status"] is None else str(row["seller_status"]),
        ),
        description_completeness=description_completeness,
        price_percentile=percentile,
        preference_match_ratio=None if preference is None else preference.ratio,
        score=score,
        rank_position=0,
        score_components=components,
        evidence=evidence,
        risk_labels=tuple(risks),
    )


def _candidate_sort_key(candidate: CandidateAnalysis) -> tuple[bool, float, int, str]:
    return (_price_requires_review(candidate), -candidate.score, candidate.price_cents, candidate.item_id)


def _candidate_is_preference_ready(
    candidate: CandidateAnalysis,
    request: ResearchRequest,
    profile: SelectionProfile,
) -> bool:
    """判断暂定候选是否已有足够证据支撑用户的结构化偏好。"""
    if request.min_price_cents is not None and candidate.price_cents < request.min_price_cents:
        return False
    if request.max_price_cents is not None and candidate.price_cents > request.max_price_cents:
        return False
    signals_evidence = candidate.evidence.get("detail_selection_signals")
    if signals_evidence is None or type(signals_evidence.value) is not str:
        return False
    signals = _json_object(signals_evidence.value)
    if profile.condition_terms and not signals.get("condition_flags"):
        return False
    if profile.accepted_credit_levels and (
        signals.get("credit_accepted") is not True or signals.get("credit_conflict") is True
    ):
        return False
    return not (signals.get("defect_flags") or signals.get("uncertain_defect_flags"))


def _price_requires_review(candidate: CandidateAnalysis) -> bool:
    return bool({"price_low_outlier", "price_not_comparable"}.intersection(candidate.risk_labels))


def _diversified_frontier_bucket(
    candidates: Sequence[CandidateAnalysis],
    *,
    limit: int,
) -> tuple[CandidateAnalysis, ...]:
    """在相同安全层和偏好满足度层内轮转总分、价格与不确定项。"""
    by_score = sorted(candidates, key=lambda candidate: (candidate.rank_position, candidate.item_id))
    by_price = sorted(
        candidates,
        key=lambda candidate: (
            candidate.price_cents <= 0,
            candidate.price_cents,
            candidate.rank_position,
            candidate.item_id,
        ),
    )
    uncertain = sorted(
        (candidate for candidate in candidates if _candidate_relevance(candidate) == "uncertain"),
        key=lambda candidate: (candidate.rank_position, candidate.item_id),
    )
    lanes = (by_score, by_price, uncertain)
    positions = [0] * len(lanes)
    selected: list[CandidateAnalysis] = []
    selected_ids: set[str] = set()

    while len(selected) < min(limit, len(candidates)):
        progressed = False
        for lane_index, lane in enumerate(lanes):
            position = positions[lane_index]
            while position < len(lane) and lane[position].item_id in selected_ids:
                position += 1
            positions[lane_index] = position
            if position >= len(lane):
                continue
            candidate = lane[position]
            positions[lane_index] += 1
            selected.append(candidate)
            selected_ids.add(candidate.item_id)
            progressed = True
            if len(selected) == min(limit, len(candidates)):
                break
        if not progressed:
            raise AnalysisPersistenceError("调查前沿归并未能覆盖当前确定性分层。")
    return tuple(selected)


def _candidate_relevance(candidate: CandidateAnalysis) -> str:
    evidence = candidate.evidence.get("relevance")
    value = None if evidence is None else evidence.value
    if value not in {"relevant", "uncertain"}:
        raise AnalysisPersistenceError("评分候选缺少有效相关性证据。")
    return str(value)


def _candidate_rows(connection: sqlite3.Connection, job_id: str) -> tuple[sqlite3.Row, ...]:
    return tuple(
        connection.execute(
            f"""
            WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE},
                 {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT
                item.item_id, item.relevance, item.detail_status, item.detail_selected,
                item.selection_evidence_json, item.detail_signals_json,
                item.score, item.rank_position,
                effective.initial_title, effective.initial_price_cents,
                effective.refreshed_title, effective.refreshed_price_cents,
                effective.refresh_attempt_id,
                effective.effective_title, effective.effective_price_cents,
                detail.original_price_cents, detail.description, detail.condition_text,
                detail.published_at, detail.interaction_metrics_json,
                detail.detail_snapshot_json, detail.seller_id,
                effective.effective_availability_status AS availability_status,
                snapshot.title AS list_title, snapshot.price_cents AS list_price_cents,
                snapshot.region,
                enrichment.seller_status, enrichment.image_status,
                seller_snapshot.display_name AS seller_profile_name,
                seller_snapshot.public_metrics_json AS seller_profile_metrics_json,
                (SELECT count(*) FROM item_image image
                 WHERE image.job_id = item.job_id AND image.item_id = item.item_id) AS detail_image_count,
                (SELECT count(*) FROM item_image image
                 WHERE image.job_id = item.job_id AND image.item_id = item.item_id
                   AND image.status IN ('rejected', 'failed')) AS failed_image_count
            FROM research_item item
            JOIN item_detail detail
              ON detail.job_id = item.job_id AND detail.item_id = item.item_id
            JOIN detail_attempt attempt
              ON attempt.attempt_id = detail.attempt_id AND attempt.status = 'succeeded'
            JOIN effective_item_values effective
              ON effective.job_id = item.job_id AND effective.item_id = item.item_id
            LEFT JOIN latest_item_snapshot_evidence snapshot
              ON snapshot.job_id = item.job_id AND snapshot.item_id = item.item_id
            LEFT JOIN candidate_enrichment enrichment
              ON enrichment.job_id = item.job_id AND enrichment.item_id = item.item_id
            LEFT JOIN seller_snapshot
              ON seller_snapshot.job_id = item.job_id AND seller_snapshot.seller_id = detail.seller_id
            WHERE item.job_id = ?1 AND item.relevance IN ('relevant', 'uncertain')
              AND item.detail_status = 'succeeded'
            ORDER BY item.item_id
            """,
            (job_id,),
        )
    )


def _hard_eligibility_for_row(
    row: sqlite3.Row,
    profile: SelectionProfile,
    profile_revision: int,
) -> HardEligibility:
    return evaluate_hard_eligibility(
        profile=profile,
        profile_revision=profile_revision,
        relevance=str(row["relevance"]),
        detail_status=str(row["detail_status"]),
        detail_selected=bool(row["detail_selected"]),
        availability_status=str(row["availability_status"]),
        price_cents=int(row["effective_price_cents"]),
        selection_evidence=_json_object(row["selection_evidence_json"]),
        detail_signals=_json_object(row["detail_signals_json"]),
    )


def _persist_ranking(
    connection: sqlite3.Connection,
    job_id: str,
    candidates: tuple[CandidateAnalysis, ...],
) -> None:
    connection.execute(
        "UPDATE research_item SET score = NULL, rank_position = NULL WHERE job_id = ?",
        (job_id,),
    )
    for candidate in candidates:
        cursor = connection.execute(
            """
            UPDATE research_item SET score = ?, rank_position = ?
            WHERE job_id = ? AND item_id = ? AND relevance IN ('relevant', 'uncertain')
              AND detail_status = 'succeeded'
            """,
            (candidate.score, candidate.rank_position, job_id, candidate.item_id),
        )
        if cursor.rowcount != 1:
            raise AnalysisPersistenceError("候选评分集合在提交期间发生变化。")


def _persist_purchase_analysis(
    connection: sqlite3.Connection,
    job_id: str,
    candidates: tuple[CandidateAnalysis, ...],
    *,
    analysis_revision: int,
    now: datetime,
) -> None:
    """把 v0.2 详情证据归一化并生成当前分析修订的购买方案。"""
    try:
        goal_record = ResearchRepository(connection).get_purchase_goal(job_id)
    except RepositoryError:
        return
    if not isinstance(goal_record.goal, PurchaseGoal):
        return
    goal = goal_record.goal
    timestamp = _format_time(now)
    connection.execute("DELETE FROM purchase_option WHERE job_id = ?", (job_id,))
    connection.execute("DELETE FROM compatibility_evidence WHERE job_id = ?", (job_id,))
    connection.execute("DELETE FROM normalized_offer WHERE job_id = ?", (job_id,))
    purchase_candidates: list[PurchaseCandidate] = []
    for candidate in candidates:
        evidence = extract_compatibility_evidence(
            goal.component_type,
            title=candidate.title,
            description=candidate.description[:10_000],
            source=PurchaseEvidenceSource.DETAIL,
        )
        offer = normalize_offer(
            title=candidate.title[:10_000],
            description=candidate.description[:10_000],
            listed_price_cents=candidate.price_cents,
            target_quantity=goal.target_quantity,
            seller_id=candidate.seller_id,
            part_number=None,
        )
        connection.execute(
            """
            INSERT INTO normalized_offer(
                job_id, item_id, analysis_version, offer_kind,
                included_quantity_min, included_quantity_max, available_quantity,
                unit_price_cents, shipping_cents, add_on_cents,
                total_price_min_cents, total_price_max_cents, price_confidence,
                seller_id, part_number, evidence_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                candidate.item_id,
                CURRENT_ANALYSIS_VERSION,
                offer.offer_kind.value,
                offer.included_quantity_min,
                offer.included_quantity_max,
                offer.available_quantity,
                offer.unit_price_cents,
                offer.shipping_cents,
                offer.add_on_cents,
                offer.total_price_min_cents,
                offer.total_price_max_cents,
                offer.price_confidence.value,
                offer.seller_id,
                offer.part_number,
                json.dumps({"evidence": list(offer.evidence)}, ensure_ascii=False, sort_keys=True),
                timestamp,
            ),
        )
        for item in evidence:
            value = list(item.value) if isinstance(item.value, tuple) else item.value
            connection.execute(
                """
                INSERT INTO compatibility_evidence(
                    job_id, item_id, attribute_key, value_json, source,
                    confidence, conflict, evidence_text, collected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    candidate.item_id,
                    item.attribute_key,
                    json.dumps(value, ensure_ascii=False, sort_keys=True),
                    item.source.value,
                    item.confidence.value,
                    int(item.conflict),
                    item.evidence_text,
                    timestamp,
                ),
            )
        purchase_candidates.append(
            PurchaseCandidate(
                item_id=candidate.item_id,
                offer=offer,
                compatibility_evidence=evidence,
                item_score=candidate.score,
            )
        )
    options = generate_purchase_options(goal, tuple(purchase_candidates))
    for rank_position, option in enumerate(options, start=1):
        connection.execute(
            """
            INSERT INTO purchase_option(
                option_id, job_id, rank_position, option_kind, status, target_quantity,
                total_price_min_cents, total_price_max_cents, compatibility_status,
                pairing_confidence, score, analysis_revision, evidence_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                option.option_id,
                job_id,
                rank_position,
                option.option_kind.value,
                option.status.value,
                option.target_quantity,
                option.total_price_min_cents,
                option.total_price_max_cents,
                option.compatibility_status.value,
                option.pairing_confidence.value,
                option.score,
                analysis_revision,
                json.dumps({"evidence": list(option.evidence)}, ensure_ascii=False, sort_keys=True),
                timestamp,
                timestamp,
            ),
        )
        for position, item in enumerate(option.items, start=1):
            connection.execute(
                """
                INSERT INTO purchase_option_item(option_id, job_id, item_id, position, quantity)
                VALUES (?, ?, ?, ?, ?)
                """,
                (option.option_id, job_id, item.item_id, position, item.quantity),
            )


def _analysis_marker_is_valid(connection: sqlite3.Connection, job_row: sqlite3.Row) -> bool:
    state = TaskState(str(job_row["state"]))
    if (
        state not in {TaskState.AWAITING_SHORTLIST, TaskState.COMPLETED, TaskState.PARTIAL}
        or state in {TaskState.COMPLETED, TaskState.PARTIAL}
        and job_row["finished_at"] is None
        or int(job_row["analysis_version"]) != CURRENT_ANALYSIS_VERSION
        or int(job_row["analysis_revision"]) != int(job_row["revision"])
    ):
        return False
    job_id = str(job_row["job_id"])
    try:
        candidates = _calculate_ranked_candidates(connection, job_id, use_persisted_rank=True)
    except AnalysisPersistenceError:
        return False
    shape = connection.execute(
        """
        SELECT
            sum(CASE WHEN score IS NOT NULL AND rank_position IS NOT NULL THEN 1 ELSE 0 END) AS scored,
            sum(CASE WHEN (score IS NULL) != (rank_position IS NULL) THEN 1 ELSE 0 END) AS incomplete_scores
        FROM research_item WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    if shape is None:
        return False
    if int(shape["scored"] or 0) != len(candidates) or int(shape["incomplete_scores"] or 0) != 0:
        return False
    if int(job_row["workflow_version"]) == 2:
        normalized_count = int(
            connection.execute(
                "SELECT count(*) FROM normalized_offer WHERE job_id = ? AND analysis_version = ?",
                (job_id, CURRENT_ANALYSIS_VERSION),
            ).fetchone()[0]
        )
        stale_options = int(
            connection.execute(
                "SELECT count(*) FROM purchase_option WHERE job_id = ? AND analysis_revision != ?",
                (job_id, int(job_row["revision"])),
            ).fetchone()[0]
        )
        if normalized_count != len(candidates) or stale_options != 0:
            return False
    return True


def _analysis_snapshot_is_valid(connection: sqlite3.Connection, job_row: sqlite3.Row) -> bool:
    return _analysis_marker_is_valid(connection, job_row)


def _enrichment_evidence_complete(connection: sqlite3.Connection, job_id: str) -> bool:
    rows = tuple(
        connection.execute(
            """
            SELECT seller_status, image_status, availability_status
            FROM candidate_enrichment WHERE job_id = ?
            """,
            (job_id,),
        )
    )
    if rows:
        return all(
            str(row["seller_status"]) in _TERMINAL_EVIDENCE_STATES
            and str(row["image_status"]) in _TERMINAL_EVIDENCE_STATES
            and str(row["availability_status"]) in _TERMINAL_EVIDENCE_STATES
            for row in rows
        )
    empty_shortlist = connection.execute(
        """
        SELECT 1 FROM candidate_scan
        WHERE job_id = ? AND complete = 1 AND shortlist_bound_at IS NOT NULL
        """,
        (job_id,),
    ).fetchone()
    if empty_shortlist is not None:
        return True
    unique_items = int(
        connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
    )
    return unique_items == 0


def _active_terminal_enrichment_repair(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    current_revision: int,
) -> sqlite3.Row | None:
    rows = tuple(
        connection.execute(
            """
            SELECT repair_key, source_state, source_finished_at,
                   source_coverage_state, source_coverage_conclusion,
                   source_revision, source_analysis_version, started_at
            FROM terminal_enrichment_repair
            WHERE job_id = ? AND outcome = 'active' AND closed_at IS NULL
            ORDER BY repair_key
            """,
            (job_id,),
        )
    )
    if len(rows) > 1:
        raise AnalysisPersistenceError("研究任务存在多个活动的终态证据修复账本。")
    if not rows:
        return None
    repair = rows[0]
    source_state = str(repair["source_state"])
    coverage_state = str(repair["source_coverage_state"])
    conclusion = str(repair["source_coverage_conclusion"])
    source_revision = int(repair["source_revision"])
    if (
        source_state not in {TaskState.COMPLETED.value, TaskState.PARTIAL.value}
        or coverage_state not in {"complete", "partial"}
        or not conclusion.strip()
        or source_revision >= current_revision
        or int(repair["source_analysis_version"]) != CURRENT_ANALYSIS_VERSION
    ):
        raise AnalysisPersistenceError("终态证据修复账本与当前任务版本不一致。")
    _parse_time(str(repair["source_finished_at"]))
    _parse_time(str(repair["started_at"]))
    return repair


def _terminal_repair_targets_complete(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    repair_key: str,
) -> bool:
    rows = tuple(
        connection.execute(
            """
            SELECT target.kind, target.image_id,
                   candidate.availability_status AS candidate_availability_status,
                   candidate.image_status AS candidate_image_status,
                   image.status AS image_evidence_status
            FROM terminal_enrichment_repair_target target
            LEFT JOIN candidate_enrichment candidate
              ON candidate.job_id = target.job_id AND candidate.item_id = target.item_id
            LEFT JOIN item_image image
              ON image.image_id = target.image_id
             AND image.job_id = target.job_id AND image.item_id = target.item_id
            WHERE target.job_id = ? AND target.repair_key = ?
            ORDER BY target.repair_target_id
            """,
            (job_id, repair_key),
        )
    )
    if not rows:
        return False
    for target in rows:
        kind = str(target["kind"])
        if kind == "availability":
            if target["image_id"] is not None or str(target["candidate_availability_status"]) not in {
                "succeeded",
                "failed",
            }:
                return False
        elif kind == "image":
            if (
                target["image_id"] is None
                or str(target["candidate_image_status"]) not in {"succeeded", "failed"}
                or str(target["image_evidence_status"]) not in {"cached", "rejected", "failed"}
            ):
                return False
        else:
            return False
    return True


def _load_counts(connection: sqlite3.Connection, job_id: str) -> ReportCounts:
    raw_items = int(
        connection.execute(
            "SELECT COALESCE(sum(raw_item_count), 0) FROM query_variant WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
    )
    item_counts = connection.execute(
        """
        SELECT count(*) AS total,
               sum(relevance = 'relevant') AS relevant,
               sum(relevance = 'uncertain') AS uncertain,
               sum(relevance = 'excluded') AS excluded,
               sum(
                   relevance IN ('relevant', 'uncertain')
                   AND detail_status = 'succeeded'
                   AND score IS NOT NULL
                   AND rank_position IS NOT NULL
               ) AS scored
        FROM research_item WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    detail_counts = connection.execute(
        """
        SELECT count(DISTINCT item_id) AS attempted,
               count(DISTINCT CASE WHEN status = 'succeeded' THEN item_id END) AS succeeded
        FROM detail_attempt WHERE job_id = ?
        """,
        (job_id,),
    ).fetchone()
    seller_counts = connection.execute(
        """
        SELECT count(DISTINCT attempt.seller_id) AS attempted,
               count(DISTINCT CASE WHEN snapshot.seller_snapshot_id IS NOT NULL
                                   THEN attempt.seller_id END) AS succeeded
        FROM seller_attempt attempt
        JOIN budget_event event ON event.budget_event_id = attempt.budget_event_id
        LEFT JOIN seller_snapshot snapshot
          ON snapshot.job_id = attempt.job_id AND snapshot.seller_id = attempt.seller_id
        WHERE attempt.job_id = ? AND event.platform_called_at IS NOT NULL
        """,
        (job_id,),
    ).fetchone()
    image_counts = connection.execute(
        """
        SELECT sum(image.status IN ('cached', 'rejected', 'failed')) AS attempted,
               sum(image.status = 'cached') AS succeeded
        FROM candidate_enrichment enrichment
        JOIN item_image image
          ON image.job_id = enrichment.job_id AND image.item_id = enrichment.item_id
        WHERE enrichment.job_id = ? AND enrichment.image_requested = 1
          AND image.position <= ?
        """,
        (job_id, DEFAULT_SAFETY_POLICY.max_images_per_candidate),
    ).fetchone()
    if item_counts is None or detail_counts is None or seller_counts is None or image_counts is None:
        raise AnalysisPersistenceError("报告计数查询未返回稳定结果。")
    return ReportCounts(
        raw_items=raw_items,
        unique_items=int(item_counts["total"] or 0),
        relevant_items=int(item_counts["relevant"] or 0),
        uncertain_items=int(item_counts["uncertain"] or 0),
        excluded_items=int(item_counts["excluded"] or 0),
        details_attempted=int(detail_counts["attempted"] or 0),
        details_succeeded=int(detail_counts["succeeded"] or 0),
        scored_items=int(item_counts["scored"] or 0),
        sellers_attempted=int(seller_counts["attempted"] or 0),
        sellers_succeeded=int(seller_counts["succeeded"] or 0),
        images_attempted=int(image_counts["attempted"] or 0),
        images_succeeded=int(image_counts["succeeded"] or 0),
    )


def _load_queries(connection: sqlite3.Connection, job_id: str) -> tuple[QueryCoverage, ...]:
    return tuple(
        QueryCoverage(
            position=int(row["position"]),
            keyword=str(row["keyword"]),
            pages=int(row["page_count"]),
            raw_items=int(row["raw_item_count"]),
            unique_items=int(row["unique_item_count"]),
            relevant_items=int(row["relevant_item_count"]),
            coverage=str(row["coverage_state"]),
            stop_reason=None if row["stop_reason"] is None else str(row["stop_reason"]),
        )
        for row in connection.execute(
            "SELECT * FROM query_variant WHERE job_id = ? ORDER BY position",
            (job_id,),
        )
    )


def _price_sample(connection: sqlite3.Connection, job_id: str) -> tuple[int, ...]:
    return tuple(
        int(row[0])
        for row in connection.execute(
            f"""
            WITH {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT effective.effective_price_cents
            FROM research_item item
            JOIN effective_item_values effective
              ON effective.job_id = item.job_id AND effective.item_id = item.item_id
            WHERE item.job_id = ?1 AND item.relevance = 'relevant'
              AND item.detail_status = 'succeeded' AND effective.effective_price_cents > 0
            ORDER BY effective.effective_price_cents, item.item_id
            """,
            (job_id,),
        )
    )


def _price_distribution(prices_cents: Sequence[int]) -> _PriceDistribution:
    prices = _validated_prices(prices_cents)
    if not prices:
        return _PriceDistribution((), None, None, None)
    q1 = _type7_quantile(prices, 0.25)
    q3 = _type7_quantile(prices, 0.75)
    return _PriceDistribution(prices, q1, q3, _low_outlier_threshold(prices, q1, q3))


def _validated_prices(prices_cents: Sequence[int]) -> tuple[int, ...]:
    if isinstance(prices_cents, (str, bytes, bytearray)):
        raise AnalysisInputError("价格样本必须是整数序列。")
    values = tuple(prices_cents)
    if any(type(value) is not int or value <= 0 for value in values):
        raise AnalysisInputError("价格样本必须全部为正整数分值。")
    return tuple(sorted(values))


def _type7_quantile(sorted_values: tuple[int, ...], probability: float) -> float:
    if not sorted_values or not 0 <= probability <= 1:
        raise AnalysisInputError("分位数输入无效。")
    position = (len(sorted_values) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def _low_outlier_threshold(
    prices: tuple[int, ...],
    q1_cents: float,
    q3_cents: float,
) -> float | None:
    iqr = q3_cents - q1_cents
    if len(prices) < MINIMUM_PRICE_SAMPLE_SIZE or iqr <= 0:
        return None
    return q1_cents - 1.5 * iqr


def _price_percentile(sorted_prices: tuple[int, ...], price_cents: int) -> float:
    if len(sorted_prices) <= 1:
        return 0.5
    less = sum(value < price_cents for value in sorted_prices)
    equal = sum(value == price_cents for value in sorted_prices)
    if equal:
        return (less + (equal - 1) / 2) / (len(sorted_prices) - 1)
    if price_cents <= sorted_prices[0]:
        return 0.0
    if price_cents >= sorted_prices[-1]:
        return 1.0
    upper_index = less
    lower_index = upper_index - 1
    lower_price = sorted_prices[lower_index]
    upper_price = sorted_prices[upper_index]
    fraction = (price_cents - lower_price) / (upper_price - lower_price)
    return (lower_index + fraction) / (len(sorted_prices) - 1)


def _evaluate_preferences(
    request: ResearchRequest,
    profile: SelectionProfile,
    detail_signals: Mapping[str, object],
    *,
    title: str,
    price_cents: int,
    region: str | None,
    condition: str | None,
    description: str,
) -> _PreferenceEvaluation | None:
    """将结构化偏好转换为等权、可解释且有上限的命中分。"""
    dimension_ratios: list[float] = []
    evidence: dict[str, EvidenceValue] = {}
    evidence_keys: list[str] = []
    mismatch_labels: list[str] = []

    if request.min_price_cents is not None or request.max_price_cents is not None:
        price_match = bool(
            price_cents > 0
            and (request.min_price_cents is None or price_cents >= request.min_price_cents)
            and (request.max_price_cents is None or price_cents <= request.max_price_cents)
        )
        evidence["preference_price_range_cents"] = EvidenceValue(
            {"minimum": request.min_price_cents, "maximum": request.max_price_cents},
            EvidenceSource.DERIVED,
        )
        evidence["preference_price_match"] = EvidenceValue(price_match, EvidenceSource.DERIVED)
        evidence_keys.extend(("preference_price_range_cents", "preference_price_match"))
        dimension_ratios.append(1.0 if price_match else 0.0)
        if not price_match:
            mismatch_labels.append("price_preference_mismatch")

    if request.region is not None:
        region_match = _normalized_contains(region, request.region)
        evidence["preference_region"] = EvidenceValue(request.region, EvidenceSource.DERIVED)
        evidence["preference_region_match"] = EvidenceValue(region_match, EvidenceSource.DERIVED)
        evidence_keys.extend(("preference_region", "preference_region_match"))
        dimension_ratios.append(1.0 if region_match else 0.0)
        if not region_match:
            mismatch_labels.append("region_preference_mismatch")

    searchable_detail = (title, condition or "", description)
    if profile.condition_terms:
        condition_matches, condition_signal_evidence = _persisted_condition_matches(profile, detail_signals)
        condition_ratio = 1.0 if condition_matches else 0.0
        evidence["preference_condition_terms"] = EvidenceValue(list(profile.condition_terms), EvidenceSource.DERIVED)
        evidence["preference_condition_matches"] = EvidenceValue(list(condition_matches), EvidenceSource.DERIVED)
        evidence["selection_profile_condition_evidence"] = EvidenceValue(
            list(condition_signal_evidence),
            EvidenceSource.DERIVED,
        )
        evidence_keys.extend(
            (
                "preference_condition_terms",
                "preference_condition_matches",
                "selection_profile_condition_evidence",
            )
        )
        dimension_ratios.append(condition_ratio)
        if not condition_matches:
            mismatch_labels.append("condition_preference_mismatch")

    if request.include_terms:
        include_matches = matching_unnegated_terms(request.include_terms, searchable_detail)
        include_ratio = len(include_matches) / len(request.include_terms)
        evidence["preference_include_terms"] = EvidenceValue(list(request.include_terms), EvidenceSource.DERIVED)
        evidence["preference_include_matches"] = EvidenceValue(list(include_matches), EvidenceSource.DERIVED)
        evidence_keys.extend(("preference_include_terms", "preference_include_matches"))
        dimension_ratios.append(include_ratio)
        if include_ratio < 1:
            mismatch_labels.append("include_preference_mismatch")

    if not dimension_ratios:
        return None
    ratio = round(sum(dimension_ratios) / len(dimension_ratios), 6)
    evidence["preference_match_ratio"] = EvidenceValue(ratio, EvidenceSource.DERIVED)
    evidence_keys.append("preference_match_ratio")
    risk_labels = tuple(mismatch_labels)
    if ratio < 1:
        risk_labels = ("preference_mismatch", *risk_labels)
    return _PreferenceEvaluation(
        points=round(REQUIREMENT_MATCH_SCORE_MAX * ratio, 4),
        ratio=ratio,
        evidence=evidence,
        evidence_keys=tuple(evidence_keys),
        risk_labels=risk_labels,
        active_dimension_count=len(dimension_ratios),
    )


def _persisted_condition_matches(
    profile: SelectionProfile,
    detail_signals: Mapping[str, object],
) -> tuple[tuple[str, ...], tuple[dict[str, str], ...]]:
    raw_flags = detail_signals.get("condition_flags")
    if not isinstance(raw_flags, Sequence) or isinstance(raw_flags, (str, bytes, bytearray)):
        raise AnalysisPersistenceError("当前筛选档案的持久成色信号格式无效，禁止生成评分。")
    allowed = {normalize_match_text(term): term for term in profile.condition_terms}
    matched: dict[str, dict[str, str]] = {}
    for raw_flag in cast(Sequence[object], raw_flags):
        if not isinstance(raw_flag, Mapping):
            raise AnalysisPersistenceError("当前筛选档案的持久成色信号格式无效，禁止生成评分。")
        flag = cast(Mapping[object, object], raw_flag)
        term = flag.get("term")
        snippet = flag.get("evidence")
        if type(term) is not str or not term or type(snippet) is not str or not snippet:
            raise AnalysisPersistenceError("当前筛选档案的持久成色信号格式无效，禁止生成评分。")
        normalized = normalize_match_text(term)
        canonical_term = allowed.get(normalized)
        if canonical_term is None:
            raise AnalysisPersistenceError("持久成色信号不属于当前筛选档案，禁止生成评分。")
        matched.setdefault(normalized, {"term": canonical_term, "evidence": snippet})
    ordered = tuple(term for term in profile.condition_terms if normalize_match_text(term) in matched)
    signal_evidence = tuple(matched[normalize_match_text(term)] for term in ordered)
    return ordered, signal_evidence


def _evaluate_included_gifts(
    profile: SelectionProfile,
    detail_signals: Mapping[str, object],
) -> _GiftEvaluation | None:
    if not profile.gift_terms:
        return None
    raw_claims = detail_signals.get("gift_claims")
    if not isinstance(raw_claims, Sequence) or isinstance(raw_claims, (str, bytes, bytearray)):
        raise AnalysisPersistenceError("当前筛选档案的持久赠品信号格式无效，禁止生成评分。")
    allowed = {normalize_match_text(term): term for term in profile.gift_terms}
    claims: list[dict[str, str]] = []
    dispositions_by_term: dict[str, set[str]] = {}
    valid_dispositions = {"included", "add_on", "separate", "uncertain"}
    for raw_claim in cast(Sequence[object], raw_claims):
        if not isinstance(raw_claim, Mapping):
            raise AnalysisPersistenceError("当前筛选档案的持久赠品信号格式无效，禁止生成评分。")
        claim = cast(Mapping[object, object], raw_claim)
        term = claim.get("term")
        disposition = claim.get("disposition")
        snippet = claim.get("evidence")
        if (
            type(term) is not str
            or not term
            or type(disposition) is not str
            or disposition not in valid_dispositions
            or type(snippet) is not str
            or not snippet
        ):
            raise AnalysisPersistenceError("当前筛选档案的持久赠品信号格式无效，禁止生成评分。")
        normalized = normalize_match_text(term)
        canonical_term = allowed.get(normalized)
        if canonical_term is None:
            raise AnalysisPersistenceError("持久赠品信号不属于当前筛选档案，禁止生成评分。")
        normalized_claim = {
            "term": canonical_term,
            "disposition": disposition,
            "evidence": snippet,
        }
        claims.append(normalized_claim)
        dispositions_by_term.setdefault(normalized, set()).add(disposition)

    included_terms = tuple(
        term for term in profile.gift_terms if dispositions_by_term.get(normalize_match_text(term)) == {"included"}
    )
    points = round(
        min(INCLUDED_GIFT_SCORE_MAX, INCLUDED_GIFT_SCORE_PER_TERM * len(included_terms)),
        4,
    )
    evidence = {
        "selection_profile_gift_terms": EvidenceValue(list(profile.gift_terms), EvidenceSource.DERIVED),
        "selection_profile_gift_claims": EvidenceValue(claims, EvidenceSource.DERIVED),
        "selection_profile_included_gift_terms": EvidenceValue(list(included_terms), EvidenceSource.DERIVED),
    }
    return _GiftEvaluation(
        points=points,
        evidence=evidence,
        evidence_keys=tuple(evidence),
        included_term_count=len(included_terms),
    )


def _normalized_contains(actual: str | None, requested: str) -> bool:
    normalized_actual = normalize_match_text(actual or "")
    normalized_requested = normalize_match_text(requested)
    return bool(normalized_requested and normalized_requested in normalized_actual)


def _requirement_detail_summary(
    *,
    title: str,
    price_cents: int,
    region: str | None,
    condition: str | None,
    description: str,
) -> str:
    """生成固定长度的本地详情摘要，不对自由要求作语义推断。"""
    price = f"{price_cents // 100}" if price_cents % 100 == 0 else f"{price_cents / 100:.2f}"
    prefix = f"标题：{title}；价格：{price} 元；地区：{region or '未知'}；成色：{condition or '未知'}；描述摘要："
    remaining = max(0, REQUIREMENT_DETAIL_SUMMARY_LIMIT - len(prefix))
    return f"{prefix}{description[:remaining]}"


def _description_completeness(description: str) -> float:
    normalized = "".join(description.casefold().split())
    length_score = min(len(normalized) / 80, 1.0) * 0.5
    categories = (
        ("外观", "成色", "划痕", "痕迹", "屏幕"),
        ("功能", "正常", "触控", "电池", "充电"),
        ("拆", "修", "维修", "进水"),
        ("自用", "一手", "购买", "凭证", "包装", "配件", "原盒"),
    )
    signal_score = sum(any(term in normalized for term in category) for category in categories) * 0.125
    return min(length_score + signal_score, 1.0)


def _seller_signal(
    *,
    seller_id: str | None,
    detail_name: str | None,
    detail_metrics: Mapping[str, object],
    profile_name: str | None,
    profile_metrics: Mapping[str, object],
    seller_status: str | None,
) -> str | None:
    if profile_name is not None or profile_metrics:
        observations: list[str] = []
        if profile_name is not None:
            observations.append(f"卖家主页公开昵称：{profile_name}")
        if profile_metrics:
            observations.append(f"卖家主页公开指标 {len(profile_metrics)} 项")
        return "；".join(observations) + "；这些观察不能推出个人身份或可信度。"
    if seller_status == "failed":
        return "卖家主页补证据失败；失败不等于卖家存在负面事实。"
    if detail_name is not None or detail_metrics:
        observations = []
        if detail_name is not None:
            observations.append(f"详情公开昵称：{detail_name}")
        if detail_metrics:
            observations.append(f"详情公开卖家字段 {len(detail_metrics)} 项")
        return "；".join(observations) + "；这些观察不能推出个人身份或可信度。"
    if seller_id is not None:
        return "详情提供卖家标识，但没有足够公开指标判断卖家性质或可信度。"
    return None


def _coverage_is_partial(
    job_row: sqlite3.Row,
    counts: ReportCounts,
    queries: tuple[QueryCoverage, ...],
) -> bool:
    return bool(
        str(job_row["coverage_state"]) == "partial"
        or counts.details_succeeded < counts.details_attempted
        or any(query.coverage != "complete" for query in queries)
    )


def _coverage_conclusion(
    job_row: sqlite3.Row,
    counts: ReportCounts,
    queries: tuple[QueryCoverage, ...],
) -> str:
    existing = str(job_row["coverage_conclusion"] or "").strip()
    if existing:
        return existing
    if any(query.coverage != "complete" for query in queries):
        return "至少一个关键词未自然结束，本报告仅代表已采集到的部分覆盖。"
    failures = counts.details_attempted - counts.details_succeeded
    if failures:
        return f"列表覆盖完整，但共有 {failures} 个候选详情未能形成结构化证据。"
    return "所有关键词均自然结束，列表与详情覆盖完整。"


def _report_warnings(
    counts: ReportCounts,
    queries: tuple[QueryCoverage, ...],
    candidates: tuple[CandidateAnalysis, ...],
    price_statistics: PriceStatistics,
) -> tuple[str, ...]:
    warnings: list[str] = []
    partial_queries = sum(query.coverage != "complete" for query in queries)
    if partial_queries:
        warnings.append(f"有 {partial_queries} 个关键词未形成完整覆盖，不能将报告解释为平台全部商品。")
    detail_failures = counts.details_attempted - counts.details_succeeded
    if detail_failures:
        warnings.append(f"有 {detail_failures} 个候选详情失败，失败项未进入价格样本和排名。")
    seller_failures = counts.sellers_attempted - counts.sellers_succeeded
    if seller_failures:
        warnings.append(f"卖家补证据有 {seller_failures} 个公开主页未成功读取，未据此扣减商品分数。")
    image_failures = counts.images_attempted - counts.images_succeeded
    if image_failures:
        warnings.append(f"图片补证据有 {image_failures} 张未成功净化，未据此扣减商品分数。")
    noncomparable_prices = sum("price_not_comparable" in candidate.risk_labels for candidate in candidates)
    if noncomparable_prices:
        warnings.append(f"有 {noncomparable_prices} 个候选价格为零或不可比较，价格分记为零并要求人工核实。")
    if price_statistics.sample_size < MINIMUM_PRICE_SAMPLE_SIZE:
        warnings.append(
            f"可比较正价样本仅 {price_statistics.sample_size} 个，正价候选统一使用中性价格分且不判断异常低价。"
        )
    outliers = sum("price_low_outlier" in candidate.risk_labels for candidate in candidates)
    if outliers:
        warnings.append(f"有 {outliers} 个候选低于当前相关候选池 Tukey 下界，需要人工核验而非自动判定捡漏。")
    if counts.scored_items > REPORT_TOP_CANDIDATE_LIMIT:
        warnings.append(
            f"报告仅包含前 {REPORT_TOP_CANDIDATE_LIMIT} 个评分摘要；全部 {counts.scored_items} 个候选需通过分页接口读取。"
        )
    return tuple(warnings)


def _collection_window(
    connection: sqlite3.Connection,
    job_row: sqlite3.Row,
) -> tuple[datetime, datetime]:
    started = _parse_optional_time(job_row["started_at"]) or _parse_time(str(job_row["created_at"]))
    rows = connection.execute(
        """
        SELECT fetched_at AS observed_at FROM search_page page
        JOIN query_variant query ON query.query_id = page.query_id WHERE query.job_id = ?
        UNION ALL SELECT finished_at FROM query_variant WHERE job_id = ? AND finished_at IS NOT NULL
        UNION ALL SELECT collected_at FROM item_detail WHERE job_id = ?
        UNION ALL SELECT finished_at FROM detail_attempt WHERE job_id = ? AND finished_at IS NOT NULL
        UNION ALL SELECT updated_at FROM candidate_enrichment WHERE job_id = ?
        UNION ALL SELECT collected_at FROM seller_snapshot WHERE job_id = ?
        UNION ALL SELECT finished_at FROM seller_attempt WHERE job_id = ? AND finished_at IS NOT NULL
        UNION ALL SELECT collected_at FROM item_image WHERE job_id = ?
        UNION ALL SELECT checked_at FROM shortlist_refresh_snapshot WHERE job_id = ?
        UNION ALL SELECT finished_at FROM shortlist_refresh_attempt WHERE job_id = ? AND finished_at IS NOT NULL
        """,
        (str(job_row["job_id"]),) * 10,
    )
    observed = tuple(_parse_time(str(row["observed_at"])) for row in rows if row["observed_at"] is not None)
    return started, max(observed, default=started)


def _success_rate(succeeded: int, attempted: int) -> float | None:
    return None if attempted == 0 else succeeded / attempted


def _json_object(value: object) -> dict[str, object]:
    if value is None:
        return {}
    try:
        parsed = cast(object, json.loads(str(value)))
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    mapping = _mapping(parsed)
    return {} if mapping is None else dict(mapping)


def _mapping(value: object | None) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    mapping = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in mapping):
        return None
    return cast(Mapping[str, object], mapping)


def _optional_text(value: object | None) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _canonical_json(value: Mapping[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _validate_identifier(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise AnalysisInputError(f"{label}必须是字符串。")
    stripped = value.strip()
    if not stripped or len(stripped) > 128 or any(ord(character) < 32 for character in stripped):
        raise AnalysisInputError(f"{label}无效。")
    return stripped


def _ensure_utc(value: datetime | None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise AnalysisInputError("时间必须包含时区。")
    return current.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse_time(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        raise AnalysisPersistenceError("数据库包含无效时间。") from None


def _parse_optional_time(value: object | None) -> datetime | None:
    return None if value is None else _parse_time(str(value))
