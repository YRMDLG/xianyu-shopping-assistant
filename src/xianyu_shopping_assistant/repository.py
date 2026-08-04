from __future__ import annotations

import base64
import json
import sqlite3
import unicodedata
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import isfinite
from typing import Final, cast
from uuid import uuid4

from xianyu_shopping_assistant.calibration import CalibrationDecision
from xianyu_shopping_assistant.config import DEFAULT_SAFETY_POLICY
from xianyu_shopping_assistant.details import (
    POLICY_VERSION,
    ClassificationDecision,
    classify_item_detail_fields,
    classify_search_item,
)
from xianyu_shopping_assistant.effective_values import JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, StopReason, TaskState
from xianyu_shopping_assistant.purchase import (
    CompatibilityStatus,
    ComponentType,
    ConstraintOperator,
    DeviceProfile,
    HardwareAttribute,
    HardwareConstraint,
    HardwarePreference,
    PairingConfidence,
    PreferenceStrength,
    PurchaseGoal,
    PurchaseOptionItem,
    PurchaseOptionKind,
    PurchaseOptionStatus,
)
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.selection import (
    ProductContext,
    PublicCreditLevel,
    SelectionPriority,
    SelectionProfile,
    evaluate_hard_eligibility,
    evaluate_list_candidate,
    extract_detail_signals,
    serialize_detail_signals,
)
from xianyu_shopping_assistant.snapshot_evidence import JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE

ITEM_NOT_REDISCOVERED_LABEL: Final = "未再次发现"
_TERMINAL_STATES: Final = frozenset(
    {
        TaskState.COMPLETED,
        TaskState.PARTIAL,
        TaskState.FAILED,
        TaskState.CANCELLED,
    }
)
_QUERY_STATES: Final = frozenset({"pending", "collecting", "completed", "partial"})
_COVERAGE_STATES: Final = frozenset({"not_started", "collecting", "complete", "partial"})
_RELEVANCE_FILTERS: Final = frozenset({"all", "relevant", "uncertain", "excluded"})
_CANDIDATE_ORDERS: Final = frozenset({"stable", "score_desc", "price_asc", "price_desc"})
_SAFETY_MANAGED_STATES: Final = frozenset(
    {
        TaskState.WAITING_BUDGET,
        TaskState.PAUSED_LOGIN,
        TaskState.PAUSED_RISK,
    }
)
_CANDIDATE_READ_STATES: Final = frozenset(
    {
        TaskState.WAITING_BUDGET,
        TaskState.COLLECTING_DETAILS,
        TaskState.AWAITING_SHORTLIST,
        TaskState.ENRICHING,
        TaskState.COMPLETED,
        TaskState.PARTIAL,
        TaskState.PAUSED_LOGIN,
        TaskState.PAUSED_RISK,
        TaskState.FAILED,
        TaskState.CANCELLED,
    }
)
_MAX_QUERY_PAGE_COUNT: Final = 200


class RepositoryError(RuntimeError):
    """表示仓库输入、状态或持久化操作无效。"""


class CandidateSnapshotChangedError(RepositoryError):
    """表示候选分页游标或扫描证明不再属于当前任务快照。"""


@dataclass(frozen=True, slots=True)
class ResearchRequest:
    """创建研究任务所需且会参与缓存键计算的只读条件。"""

    original_keyword: str
    alias_keyword: str | None = None
    requirement: str = ""
    min_price_cents: int | None = None
    max_price_cents: int | None = None
    region: str | None = None
    condition_terms: tuple[str, ...] = ()
    include_terms: tuple[str, ...] = ()
    exclude_terms: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_text(self.original_keyword, "原始关键词", 120, required=True)
        _validate_text(self.alias_keyword, "别名关键词", 120)
        _validate_text(self.requirement, "购买要求", 1000, allow_blank=True)
        _validate_text(self.region, "地区", 80)
        _validate_terms(self.condition_terms, "成色词", 10)
        _validate_terms(self.include_terms, "包含词", 20)
        _validate_terms(self.exclude_terms, "排除词", 30)
        if self.min_price_cents is not None and self.min_price_cents < 0:
            raise RepositoryError("最低价格不能为负数。")
        if self.max_price_cents is not None and self.max_price_cents < 0:
            raise RepositoryError("最高价格不能为负数。")
        if (
            self.min_price_cents is not None
            and self.max_price_cents is not None
            and self.max_price_cents < self.min_price_cents
        ):
            raise RepositoryError("最高价格不能小于最低价格。")

    @property
    def query_keywords(self) -> tuple[str, ...]:
        """返回原词优先且最多两个的实际查询序列。"""
        if self.alias_keyword is None or self.alias_keyword == self.original_keyword:
            return (self.original_keyword,)
        return (self.original_keyword, self.alias_keyword)


@dataclass(frozen=True, slots=True)
class SelectionProfileRecord:
    """与原始请求指纹分离的版本化本地筛选档案。"""

    job_id: str
    revision: int
    profile_hash: str
    profile: SelectionProfile
    source: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DeviceProfileRecord:
    """设备档案当前版本及其持久化时间。"""

    profile: DeviceProfile
    revision: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class LegacySingleItemGoal:
    """旧任务的只读单件目标，不具备进入 v0.2 组合引擎的硬件证据。"""

    selection_profile: SelectionProfile
    target_quantity: int = 1

    @property
    def canonical_json(self) -> str:
        """返回包含来源类型的稳定兼容 JSON。"""
        return json.dumps(
            {
                "version": 1,
                "kind": "legacy_single_item",
                "target_quantity": self.target_quantity,
                "selection_profile": json.loads(self.selection_profile.canonical_json),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @property
    def canonical_hash(self) -> str:
        """返回兼容目标的内容哈希。"""
        return sha256(self.canonical_json.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PurchaseGoalRecord:
    """一次任务的 v0.2 购买目标或旧任务只读兼容投影。"""

    job_id: str
    goal_hash: str
    goal: PurchaseGoal | LegacySingleItemGoal
    source: str
    device_profile_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ResearchDraftRecord:
    """正式任务创建前、最多三次预览的持久研究草稿。"""

    draft_id: str
    request_text: str
    explicit_keyword: str | None
    component_type: ComponentType
    purchase_goal: PurchaseGoal
    device_profile_id: str | None
    state: str
    attempt_count: int
    accepted_count: int
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    job_id: str | None


@dataclass(frozen=True, slots=True)
class QueryProbeRecord:
    """一个关键词的一页预览及校准统计。"""

    probe_id: int
    draft_id: str
    attempt_number: int
    keyword: str
    status: str
    content_fingerprint: str | None
    raw_item_count: int
    strong_match_count: int
    uncertain_count: int
    conflict_count: int
    decision_reason: str | None
    source: str | None
    parsed_snapshot: dict[str, object] | None
    started_at: datetime | None
    fetched_at: datetime | None
    finished_at: datetime | None
    promoted_query_id: int | None
    promoted_page_id: int | None


@dataclass(frozen=True, slots=True)
class PurchaseOptionRecord:
    """一个已持久化购买方案及其任务快照版本。"""

    option_id: str
    job_id: str
    rank_position: int | None
    option_kind: PurchaseOptionKind
    status: PurchaseOptionStatus
    items: tuple[PurchaseOptionItem, ...]
    target_quantity: int
    total_price_min_cents: int | None
    total_price_max_cents: int | None
    compatibility_status: CompatibilityStatus
    pairing_confidence: PairingConfidence
    score: float | None
    analysis_revision: int
    evidence: tuple[str, ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class JobRecord:
    """持久研究任务的公共快照。"""

    job_id: str
    normalized_request_hash: str
    original_keyword: str
    revision: int
    analysis_version: int
    analysis_revision: int
    workflow_version: int
    state: TaskState
    coverage_state: str
    cache_reused: bool
    cancel_requested: bool
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    resume_at: datetime | None
    pause_reason: str | None
    coverage_conclusion: str | None
    blocked_from_state: TaskState | None


@dataclass(frozen=True, slots=True)
class QueryCheckpoint:
    """单个关键词的可恢复采集检查点。"""

    query_id: int
    job_id: str
    revision: int
    position: int
    keyword: str
    state: str
    coverage_state: str
    page_count: int
    raw_item_count: int
    unique_item_count: int
    relevant_item_count: int
    stop_reason: StopReason | None


@dataclass(frozen=True, slots=True)
class FirstPageSnapshotRecord:
    """原始关键词首个已提交列表页的只读快照。"""

    job_id: str
    query_id: int
    keyword: str
    page_id: int
    fetched_at: datetime
    source: str
    raw_item_count: int
    platform_item_count: int | None
    items: tuple[ParsedSearchItem, ...]


@dataclass(frozen=True, slots=True)
class CandidateRecord:
    """用于分页审阅的紧凑任务候选。"""

    job_id: str
    item_id: str
    title: str | None
    price_cents: int | None
    relevance: str
    exclusion_reason: str | None
    detail_status: str
    score: float | None
    rank_position: int | None
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True, slots=True)
class CandidateScanRecord:
    """由服务端签发页面形成的完整候选扫描证明。"""

    job_id: str
    snapshot_revision: int
    expected_total: int
    processed_unique: int
    page_count: int
    next_cursor: str | None
    complete: bool
    started_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    shortlist_bound_at: datetime | None


@dataclass(frozen=True, slots=True)
class Page[T]:
    """带稳定游标和完整总数的本地分页。"""

    items: tuple[T, ...]
    next_cursor: str | None
    total: int

    @property
    def has_more(self) -> bool:
        """表示是否仍存在下一页。"""
        return self.next_cursor is not None


@dataclass(frozen=True, slots=True)
class CreateJobResult:
    """任务创建或缓存复用结果。"""

    job: JobRecord
    reused: bool


@dataclass(frozen=True, slots=True)
class CleanupResult:
    """30 天保留清理实际删除的本地记录数。"""

    jobs_deleted: int
    catalog_items_deleted: int
    sellers_deleted: int


class ResearchRepository:
    """管理研究任务、检查点、候选分页和固定保留期。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise RepositoryError("数据库连接必须启用外键约束。")
        self._connection = connection

    def create_or_reuse_job(
        self,
        request: ResearchRequest,
        *,
        selection_profile: SelectionProfile | None = None,
        now: datetime | None = None,
    ) -> CreateJobResult:
        """原子创建或复用任务，并可在同一事务内应用显式筛选档案。"""
        explicit_profile = None if selection_profile is None else _require_selection_profile(selection_profile)
        current_time = _ensure_utc(now)
        created_at = _format_time(current_time)
        cutoff = _format_time(current_time - timedelta(seconds=DEFAULT_SAFETY_POLICY.cache_ttl_seconds))
        request_hash, requirement_json = _request_identity(request)

        with self._transaction():
            cached = self._connection.execute(
                """
                SELECT * FROM research_job
                WHERE normalized_request_hash = ?
                  AND original_keyword = ?
                  AND requirement_json = ?
                  AND (
                        state NOT IN ('completed', 'partial', 'failed', 'cancelled')
                        OR (finished_at IS NOT NULL AND finished_at >= ?)
                      )
                ORDER BY
                    CASE
                        WHEN state IN ('completed', 'partial', 'failed', 'cancelled') THEN 1
                        ELSE 0
                    END,
                    COALESCE(finished_at, updated_at) DESC,
                    job_id DESC
                LIMIT 1
                """,
                (request_hash, request.original_keyword, requirement_json, cutoff),
            ).fetchone()
            if cached is not None:
                if explicit_profile is not None:
                    self._update_selection_profile_in_transaction(
                        cached,
                        explicit_profile,
                        timestamp=created_at,
                        allow_terminal_exact_replay=True,
                    )
                self._connection.execute(
                    "UPDATE research_job SET cache_reused = 1 WHERE job_id = ?",
                    (cached["job_id"],),
                )
                refreshed = self._connection.execute(
                    "SELECT * FROM research_job WHERE job_id = ?",
                    (cached["job_id"],),
                ).fetchone()
                return CreateJobResult(job=_job_from_row(refreshed), reused=True)

            job_id = uuid4().hex
            self._connection.execute(
                """
                INSERT INTO research_job(
                    job_id, normalized_request_hash, original_keyword, requirement_json,
                    state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?)
                """,
                (job_id, request_hash, request.original_keyword, requirement_json, created_at, created_at),
            )
            for position, keyword in enumerate(request.query_keywords, start=1):
                self._connection.execute(
                    "INSERT INTO query_variant(job_id, position, keyword) VALUES (?, ?, ?)",
                    (job_id, position, keyword),
                )
            profile = _initial_selection_profile(request) if explicit_profile is None else explicit_profile
            profile_source = "initial" if explicit_profile is None else "refined"
            self._connection.execute(
                """
                INSERT INTO selection_profile(
                    job_id, revision, profile_hash, profile_json, source,
                    created_at, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    profile.canonical_hash,
                    profile.canonical_json,
                    profile_source,
                    created_at,
                    created_at,
                ),
            )
            row = self._connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone()
            return CreateJobResult(job=_job_from_row(row), reused=False)

    def create_or_reuse_purchase_job(
        self,
        request: ResearchRequest,
        purchase_goal: PurchaseGoal,
        *,
        draft_id: str,
        selection_profile: SelectionProfile | None = None,
        now: datetime | None = None,
    ) -> CreateJobResult:
        """从已校准草稿原子创建 v0.2 任务，同一草稿重放时返回原任务。"""
        purchase_goal = _require_purchase_goal(purchase_goal)
        explicit_profile = None if selection_profile is None else _require_selection_profile(selection_profile)
        if len(draft_id) != 32:
            raise RepositoryError("研究草稿 ID 无效。")
        current_time = _ensure_utc(now)
        timestamp = _format_time(current_time)
        request_hash, requirement_json = _purchase_request_identity(request, purchase_goal)
        initial_row = self._connection.execute(
            "SELECT * FROM research_draft WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
        if initial_row is None:
            raise RepositoryError("研究草稿不存在。")
        initial_draft = _research_draft_from_row(initial_row)
        if current_time >= initial_draft.expires_at and initial_draft.state != "started":
            with self._transaction():
                self._connection.execute(
                    "UPDATE research_draft SET state = 'expired', updated_at = ? WHERE draft_id = ?",
                    (timestamp, draft_id),
                )
            raise RepositoryError("研究草稿已过期。")

        with self._transaction():
            draft_row = self._connection.execute(
                "SELECT * FROM research_draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if draft_row is None:
                raise RepositoryError("研究草稿不存在。")
            draft = _research_draft_from_row(draft_row)
            if current_time >= draft.expires_at and draft.state != "started":
                raise RepositoryError("研究草稿已过期。")
            if (
                draft.purchase_goal.canonical_hash != purchase_goal.canonical_hash
                or draft.purchase_goal.canonical_json != purchase_goal.canonical_json
            ):
                raise RepositoryError("正式任务购买目标与研究草稿不一致。")
            accepted_keywords = tuple(
                str(row["keyword"])
                for row in self._connection.execute(
                    """
                    SELECT keyword FROM query_probe
                    WHERE draft_id = ? AND status = 'accepted'
                    ORDER BY attempt_number
                    """,
                    (draft_id,),
                )
            )
            if not accepted_keywords or accepted_keywords != request.query_keywords:
                raise RepositoryError("正式任务关键词必须逐项等于通过校准的关键词。")
            if draft.explicit_keyword is not None and accepted_keywords[0] != draft.explicit_keyword:
                raise RepositoryError("用户明确关键词必须是通过校准的第一个正式关键词。")

            if draft.state == "started" and draft.job_id is not None:
                job_row = self._connection.execute(
                    "SELECT * FROM research_job WHERE job_id = ?",
                    (draft.job_id,),
                ).fetchone()
                goal_row = self._connection.execute(
                    "SELECT * FROM purchase_goal WHERE job_id = ?",
                    (draft.job_id,),
                ).fetchone()
                if job_row is None or goal_row is None:
                    raise RepositoryError("已启动研究草稿的正式任务不完整。")
                stored_goal = _purchase_goal_from_row(goal_row)
                stored_queries = tuple(
                    str(row["keyword"])
                    for row in self._connection.execute(
                        "SELECT keyword FROM query_variant WHERE job_id = ? ORDER BY position",
                        (draft.job_id,),
                    )
                )
                if (
                    int(job_row["workflow_version"]) != 2
                    or str(job_row["normalized_request_hash"]) != request_hash
                    or str(job_row["requirement_json"]) != requirement_json
                    or stored_goal.goal_hash != purchase_goal.canonical_hash
                    or stored_goal.goal.canonical_json != purchase_goal.canonical_json
                    or stored_goal.source != "draft"
                    or stored_goal.device_profile_id != draft.device_profile_id
                    or stored_queries != accepted_keywords
                ):
                    raise RepositoryError("已启动研究草稿与正式任务身份不一致。")
                if explicit_profile is not None:
                    self._update_selection_profile_in_transaction(
                        job_row,
                        explicit_profile,
                        timestamp=timestamp,
                        allow_terminal_exact_replay=True,
                    )
                self._connection.execute(
                    "UPDATE research_job SET cache_reused = 1 WHERE job_id = ?",
                    (draft.job_id,),
                )
                refreshed = self._connection.execute(
                    "SELECT * FROM research_job WHERE job_id = ?",
                    (draft.job_id,),
                ).fetchone()
                if refreshed is None:
                    raise RepositoryError("复用的正式任务无法读取。")
                return CreateJobResult(job=_job_from_row(refreshed), reused=True)

            if draft.state != "ready" or draft.job_id is not None:
                raise RepositoryError("研究草稿尚未通过校准或已经终结。")
            if draft.device_profile_id is not None:
                profile_row = self._connection.execute(
                    "SELECT * FROM device_profile WHERE profile_id = ?",
                    (draft.device_profile_id,),
                ).fetchone()
                if profile_row is None:
                    raise RepositoryError("研究草稿引用的设备档案不存在。")
                if _device_profile_from_row(profile_row).profile.component_type is not purchase_goal.component_type:
                    raise RepositoryError("设备档案与购买目标的部件类型不一致。")

            job_id = uuid4().hex
            self._connection.execute(
                """
                INSERT INTO research_job(
                    job_id, normalized_request_hash, original_keyword, requirement_json,
                    workflow_version, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 2, 'queued', ?, ?)
                """,
                (job_id, request_hash, request.original_keyword, requirement_json, timestamp, timestamp),
            )
            for position, keyword in enumerate(accepted_keywords, start=1):
                self._connection.execute(
                    "INSERT INTO query_variant(job_id, position, keyword) VALUES (?, ?, ?)",
                    (job_id, position, keyword),
                )
            profile = _initial_selection_profile(request) if explicit_profile is None else explicit_profile
            profile_source = "initial" if explicit_profile is None else "refined"
            self._connection.execute(
                """
                INSERT INTO selection_profile(
                    job_id, revision, profile_hash, profile_json, source,
                    created_at, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    profile.canonical_hash,
                    profile.canonical_json,
                    profile_source,
                    timestamp,
                    timestamp,
                ),
            )
            self._connection.execute(
                """
                INSERT INTO purchase_goal(
                    job_id, schema_version, goal_hash, goal_json, source,
                    device_profile_id, created_at, updated_at
                ) VALUES (?, 1, ?, ?, 'draft', ?, ?, ?)
                """,
                (
                    job_id,
                    purchase_goal.canonical_hash,
                    purchase_goal.canonical_json,
                    draft.device_profile_id,
                    timestamp,
                    timestamp,
                ),
            )
            cursor = self._connection.execute(
                """
                UPDATE research_draft
                SET state = 'started', job_id = ?, updated_at = ?
                WHERE draft_id = ? AND state = 'ready' AND job_id IS NULL
                """,
                (job_id, timestamp, draft_id),
            )
            if cursor.rowcount != 1:
                raise RepositoryError("研究草稿绑定正式任务时状态发生变化。")
            row = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("v0.2 正式任务创建失败。")
            return CreateJobResult(job=_job_from_row(row), reused=False)

    def get_job(self, job_id: str) -> JobRecord | None:
        """按 ID 读取一个任务。"""
        row = self._connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone()
        return None if row is None else _job_from_row(row)

    def get_research_request(self, job_id: str) -> ResearchRequest:
        """严格恢复创建任务时持久化的规范化研究条件。"""
        row = self._connection.execute(
            """
            SELECT original_keyword, normalized_request_hash, requirement_json, workflow_version
            FROM research_job WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("研究任务不存在。")
        request = _request_from_json(
            str(row["requirement_json"]),
            expected_original_keyword=str(row["original_keyword"]),
        )
        workflow_version = int(row["workflow_version"])
        if workflow_version == 1:
            request_hash, canonical_json = _request_identity(request)
        elif workflow_version == 2:
            goal_row = self._connection.execute(
                "SELECT * FROM purchase_goal WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if goal_row is None:
                raise RepositoryError("v0.2 研究任务缺少购买目标。")
            goal_record = _purchase_goal_from_row(goal_row)
            if not isinstance(goal_record.goal, PurchaseGoal):
                raise RepositoryError("v0.2 研究任务购买目标类型无效。")
            request_hash, canonical_json = _purchase_request_identity(request, goal_record.goal)
        else:
            raise RepositoryError("研究任务工作流版本无效。")
        if request_hash != str(row["normalized_request_hash"]) or canonical_json != str(row["requirement_json"]):
            raise RepositoryError("研究任务条件完整性校验失败。")
        stored_queries = tuple(
            (int(query["position"]), str(query["keyword"]))
            for query in self._connection.execute(
                "SELECT position, keyword FROM query_variant WHERE job_id = ? ORDER BY position",
                (job_id,),
            )
        )
        expected_queries = tuple(enumerate(request.query_keywords, start=1))
        if stored_queries != expected_queries:
            raise RepositoryError("研究任务条件与持久查询关键词不一致。")
        return request

    def ensure_selection_profile(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
    ) -> SelectionProfileRecord:
        """读取筛选档案；旧库任务仅在缺失时由原请求保守补建。"""
        row = self._connection.execute(
            "SELECT * FROM selection_profile WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is not None:
            return _selection_profile_from_row(row)
        request = self.get_research_request(job_id)
        profile = _initial_selection_profile(request)
        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            job = self._connection.execute(
                "SELECT created_at FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise RepositoryError("研究任务不存在。")
            self._connection.execute(
                """
                INSERT INTO selection_profile(
                    job_id, revision, profile_hash, profile_json, source,
                    created_at, updated_at
                ) VALUES (?, 1, ?, ?, 'migrated', ?, ?)
                ON CONFLICT(job_id) DO NOTHING
                """,
                (
                    job_id,
                    profile.canonical_hash,
                    profile.canonical_json,
                    str(job["created_at"]),
                    timestamp,
                ),
            )
            stored = self._connection.execute(
                "SELECT * FROM selection_profile WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if stored is None:
                raise RepositoryError("旧任务筛选档案补建失败。")
            return _selection_profile_from_row(stored)

    def get_selection_profile(self, job_id: str) -> SelectionProfileRecord | None:
        """只读返回任务当前筛选档案，不在读取路径隐式创建记录。"""
        row = self._connection.execute(
            "SELECT * FROM selection_profile WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return None if row is None else _selection_profile_from_row(row)

    def upsert_device_profile(
        self,
        profile: DeviceProfile,
        *,
        now: datetime | None = None,
    ) -> DeviceProfileRecord:
        """按档案 ID 幂等新增或更新，并只在内容变化时递增版本。"""
        profile = _require_device_profile(profile)
        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            stored = self._connection.execute(
                "SELECT * FROM device_profile WHERE profile_id = ?",
                (profile.profile_id,),
            ).fetchone()
            if stored is not None:
                current = _device_profile_from_row(stored)
                if current.profile.canonical_hash == profile.canonical_hash:
                    if current.profile.canonical_json != profile.canonical_json:
                        raise RepositoryError("设备档案哈希冲突。")
                    return current
                revision = current.revision + 1
                created_at = str(stored["created_at"])
            else:
                revision = 1
                created_at = timestamp
            self._connection.execute(
                """
                INSERT INTO device_profile(
                    profile_id, revision, profile_hash, display_name, device_model,
                    component_type, profile_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    revision = excluded.revision,
                    profile_hash = excluded.profile_hash,
                    display_name = excluded.display_name,
                    device_model = excluded.device_model,
                    component_type = excluded.component_type,
                    profile_json = excluded.profile_json,
                    updated_at = excluded.updated_at
                """,
                (
                    profile.profile_id,
                    revision,
                    profile.canonical_hash,
                    profile.display_name,
                    profile.device_model,
                    profile.component_type.value,
                    profile.canonical_json,
                    created_at,
                    timestamp,
                ),
            )
            row = self._connection.execute(
                "SELECT * FROM device_profile WHERE profile_id = ?",
                (profile.profile_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("设备档案保存失败。")
            return _device_profile_from_row(row)

    def list_device_profiles(
        self,
        *,
        component_type: ComponentType | None = None,
    ) -> tuple[DeviceProfileRecord, ...]:
        """按最近更新时间返回本地设备档案，可按部件类型过滤。"""
        if component_type is None:
            rows = self._connection.execute(
                "SELECT * FROM device_profile ORDER BY updated_at DESC, profile_id"
            ).fetchall()
        else:
            rows = self._connection.execute(
                """
                SELECT * FROM device_profile
                WHERE component_type = ?
                ORDER BY updated_at DESC, profile_id
                """,
                (component_type.value,),
            ).fetchall()
        return tuple(_device_profile_from_row(row) for row in rows)

    def save_purchase_goal(
        self,
        job_id: str,
        goal: PurchaseGoal,
        *,
        source: str,
        device_profile_id: str | None = None,
        now: datetime | None = None,
    ) -> PurchaseGoalRecord:
        """把严格 v0.2 购买目标绑定到尚未开始的平台任务。"""
        goal = _require_purchase_goal(goal)
        if source not in {"explicit", "draft"}:
            raise RepositoryError("购买目标来源只能是 explicit 或 draft。")
        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            job = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise RepositoryError("研究任务不存在。")
            request = _request_from_json(
                str(job["requirement_json"]),
                expected_original_keyword=str(job["original_keyword"]),
            )
            purchase_request_hash, requirement_json = _purchase_request_identity(request, goal)
            stored = self._connection.execute(
                "SELECT * FROM purchase_goal WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if stored is not None:
                current = _purchase_goal_from_row(stored)
                same_identity = (
                    current.goal_hash == goal.canonical_hash
                    and current.goal.canonical_json == goal.canonical_json
                    and current.source == source
                    and current.device_profile_id == device_profile_id
                )
                if same_identity:
                    self._connection.execute(
                        """
                        UPDATE research_job
                        SET workflow_version = 2, normalized_request_hash = ?, requirement_json = ?, updated_at = ?
                        WHERE job_id = ?
                        """,
                        (purchase_request_hash, requirement_json, timestamp, job_id),
                    )
                    return current
            if TaskState(str(job["state"])) is not TaskState.QUEUED or bool(job["cancel_requested"]):
                raise RepositoryError("购买目标只能在研究任务排队阶段保存。")
            if device_profile_id is not None:
                profile_row = self._connection.execute(
                    "SELECT * FROM device_profile WHERE profile_id = ?",
                    (device_profile_id,),
                ).fetchone()
                if profile_row is None:
                    raise RepositoryError("引用的设备档案不存在。")
                profile = _device_profile_from_row(profile_row).profile
                if profile.component_type is not goal.component_type:
                    raise RepositoryError("设备档案与购买目标的部件类型不一致。")
            created_at = timestamp if stored is None else str(stored["created_at"])
            self._connection.execute(
                """
                INSERT INTO purchase_goal(
                    job_id, schema_version, goal_hash, goal_json, source,
                    device_profile_id, created_at, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    schema_version = 1,
                    goal_hash = excluded.goal_hash,
                    goal_json = excluded.goal_json,
                    source = excluded.source,
                    device_profile_id = excluded.device_profile_id,
                    updated_at = excluded.updated_at
                """,
                (
                    job_id,
                    goal.canonical_hash,
                    goal.canonical_json,
                    source,
                    device_profile_id,
                    created_at,
                    timestamp,
                ),
            )
            self._connection.execute(
                """
                UPDATE research_job
                SET workflow_version = 2, normalized_request_hash = ?, requirement_json = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (purchase_request_hash, requirement_json, timestamp, job_id),
            )
            row = self._connection.execute(
                "SELECT * FROM purchase_goal WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("购买目标保存失败。")
            return _purchase_goal_from_row(row)

    def get_purchase_goal(self, job_id: str) -> PurchaseGoalRecord:
        """读取 v0.2 目标；旧任务返回只读单件兼容投影且不写数据库。"""
        job = self._connection.execute(
            "SELECT created_at, updated_at FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if job is None:
            raise RepositoryError("研究任务不存在。")
        stored = self._connection.execute(
            "SELECT * FROM purchase_goal WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if stored is not None:
            return _purchase_goal_from_row(stored)
        profile = self.get_selection_profile(job_id)
        if profile is None:
            raise RepositoryError("旧任务缺少筛选档案，无法建立兼容购买目标。")
        goal = LegacySingleItemGoal(selection_profile=profile.profile)
        return PurchaseGoalRecord(
            job_id=job_id,
            goal_hash=goal.canonical_hash,
            goal=goal,
            source="legacy",
            device_profile_id=None,
            created_at=_parse_time(str(job["created_at"])),
            updated_at=_parse_time(str(job["updated_at"])),
        )

    def create_research_draft(
        self,
        request_text: str,
        purchase_goal: PurchaseGoal,
        *,
        explicit_keyword: str | None = None,
        device_profile_id: str | None = None,
        now: datetime | None = None,
        ttl: timedelta = timedelta(hours=24),
    ) -> ResearchDraftRecord:
        """创建尚未产生正式任务的校准草稿。"""
        purchase_goal = _require_purchase_goal(purchase_goal)
        _validate_text(request_text, "自然语言需求", 2000, required=True)
        _validate_text(explicit_keyword, "明确搜索词", 120)
        if not timedelta(minutes=1) <= ttl <= timedelta(days=7):
            raise RepositoryError("研究草稿有效期必须在 1 分钟至 7 天之间。")
        current_time = _ensure_utc(now)
        timestamp = _format_time(current_time)
        expires_at = _format_time(current_time + ttl)
        draft_id = uuid4().hex
        with self._transaction():
            if device_profile_id is not None:
                profile_row = self._connection.execute(
                    "SELECT * FROM device_profile WHERE profile_id = ?",
                    (device_profile_id,),
                ).fetchone()
                if profile_row is None:
                    raise RepositoryError("引用的设备档案不存在。")
                if _device_profile_from_row(profile_row).profile.component_type is not purchase_goal.component_type:
                    raise RepositoryError("设备档案与购买目标的部件类型不一致。")
            self._connection.execute(
                """
                INSERT INTO research_draft(
                    draft_id, request_text, explicit_keyword, component_type,
                    purchase_goal_json, device_profile_id, state, attempt_count,
                    accepted_count, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'draft', 0, 0, ?, ?, ?)
                """,
                (
                    draft_id,
                    request_text.strip(),
                    None if explicit_keyword is None else explicit_keyword.strip(),
                    purchase_goal.component_type.value,
                    purchase_goal.canonical_json,
                    device_profile_id,
                    timestamp,
                    timestamp,
                    expires_at,
                ),
            )
            row = self._connection.execute(
                "SELECT * FROM research_draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("研究草稿创建失败。")
            return _research_draft_from_row(row)

    def get_research_draft(self, draft_id: str) -> ResearchDraftRecord | None:
        """只读返回一个研究草稿。"""
        row = self._connection.execute(
            "SELECT * FROM research_draft WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
        return None if row is None else _research_draft_from_row(row)

    def get_research_draft_for_job(self, job_id: str) -> ResearchDraftRecord | None:
        """返回绑定指定 v0.2 正式任务的唯一校准草稿。"""
        row = self._connection.execute(
            "SELECT * FROM research_draft WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return None if row is None else _research_draft_from_row(row)

    def list_query_probes(self, draft_id: str) -> tuple[QueryProbeRecord, ...]:
        """按尝试顺序返回草稿的全部关键词预览。"""
        if self.get_research_draft(draft_id) is None:
            raise RepositoryError("研究草稿不存在。")
        rows = self._connection.execute(
            "SELECT * FROM query_probe WHERE draft_id = ? ORDER BY attempt_number",
            (draft_id,),
        ).fetchall()
        return tuple(_query_probe_from_row(row) for row in rows)

    def get_query_probe(self, probe_id: int) -> QueryProbeRecord | None:
        """按 ID 读取一个关键词预览。"""
        if type(probe_id) is not int or probe_id < 1:
            raise RepositoryError("关键词预览 ID 无效。")
        row = self._connection.execute(
            "SELECT * FROM query_probe WHERE probe_id = ?",
            (probe_id,),
        ).fetchone()
        return None if row is None else _query_probe_from_row(row)

    def begin_query_probe(
        self,
        draft_id: str,
        keyword: str,
        *,
        now: datetime | None = None,
    ) -> QueryProbeRecord:
        """在平台访问前原子占用一次预览名额。"""
        _validate_text(keyword, "预览关键词", 120, required=True)
        current_time = _ensure_utc(now)
        timestamp = _format_time(current_time)
        initial_row = self._connection.execute(
            "SELECT * FROM research_draft WHERE draft_id = ?",
            (draft_id,),
        ).fetchone()
        if initial_row is None:
            raise RepositoryError("研究草稿不存在。")
        if current_time >= _research_draft_from_row(initial_row).expires_at:
            with self._transaction():
                self._connection.execute(
                    "UPDATE research_draft SET state = 'expired', updated_at = ? WHERE draft_id = ?",
                    (timestamp, draft_id),
                )
            raise RepositoryError("研究草稿已过期。")
        with self._transaction():
            draft_row = self._connection.execute(
                "SELECT * FROM research_draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if draft_row is None:
                raise RepositoryError("研究草稿不存在。")
            draft = _research_draft_from_row(draft_row)
            if draft.state not in {"draft", "ready"}:
                raise RepositoryError("研究草稿当前不能开始新的关键词预览。")
            if draft.attempt_count >= 3:
                raise RepositoryError("研究草稿最多执行三次关键词预览。")
            if draft.accepted_count >= 2:
                raise RepositoryError("研究草稿最多保留两个通过校准的关键词。")
            attempt_number = draft.attempt_count + 1
            try:
                cursor = self._connection.execute(
                    """
                    INSERT INTO query_probe(
                        draft_id, attempt_number, keyword, status, started_at
                    ) VALUES (?, ?, ?, 'collecting', ?)
                    """,
                    (draft_id, attempt_number, keyword.strip(), timestamp),
                )
            except sqlite3.IntegrityError:
                raise RepositoryError("同一研究草稿不能重复预览相同关键词。") from None
            self._connection.execute(
                """
                UPDATE research_draft
                SET state = 'calibrating', attempt_count = ?, updated_at = ?
                WHERE draft_id = ?
                """,
                (attempt_number, timestamp, draft_id),
            )
            probe_id = cursor.lastrowid
            if probe_id is None:
                raise RepositoryError("关键词预览占位失败。")
            row = self._connection.execute(
                "SELECT * FROM query_probe WHERE probe_id = ?",
                (int(probe_id),),
            ).fetchone()
            if row is None:
                raise RepositoryError("关键词预览占位失败。")
            return _query_probe_from_row(row)

    def complete_query_probe(
        self,
        probe_id: int,
        decision: CalibrationDecision,
        *,
        source: str,
        parsed_snapshot: Mapping[str, object],
        fetched_at: datetime,
        now: datetime | None = None,
    ) -> QueryProbeRecord:
        """幂等保存预览页、质量门统计及草稿下一状态。"""
        with self._transaction():
            return self.apply_query_probe_completion(
                probe_id,
                decision,
                source=source,
                parsed_snapshot=parsed_snapshot,
                fetched_at=fetched_at,
                now=now,
            )

    def apply_query_probe_completion(
        self,
        probe_id: int,
        decision: CalibrationDecision,
        *,
        source: str,
        parsed_snapshot: Mapping[str, object],
        fetched_at: datetime,
        now: datetime | None = None,
    ) -> QueryProbeRecord:
        """在安全账本事务内原子保存预览页与校准结论。"""
        if not self._connection.in_transaction:
            raise RepositoryError("关键词预览结算必须加入现有安全事务。")
        if source not in {"network_response", "dom_fallback"}:
            raise RepositoryError("关键词预览来源无效。")
        snapshot_json = _canonical_snapshot_json(parsed_snapshot)
        if len(snapshot_json.encode("utf-8")) > 2 * 1024 * 1024:
            raise RepositoryError("关键词预览快照超过 2 MB。")
        fingerprint = sha256(snapshot_json.encode("utf-8")).hexdigest()
        current_time = _ensure_utc(now)
        fetched_time = _ensure_utc(fetched_at)
        timestamp = _format_time(current_time)
        probe_row = self._connection.execute(
            "SELECT * FROM query_probe WHERE probe_id = ?",
            (probe_id,),
        ).fetchone()
        if probe_row is None:
            raise RepositoryError("关键词预览不存在。")
        probe = _query_probe_from_row(probe_row)
        expected_status = "accepted" if decision.accepted else "rejected"
        if probe.status != "collecting":
            if (
                probe.status == expected_status
                and probe.keyword == decision.keyword
                and probe.content_fingerprint == fingerprint
                and probe.decision_reason == decision.reason.value
            ):
                return probe
            raise RepositoryError("关键词预览已经结算，不能覆盖。")
        if probe.keyword != decision.keyword:
            raise RepositoryError("关键词预览结论与占位关键词不一致。")
        draft_row = self._connection.execute(
            "SELECT * FROM research_draft WHERE draft_id = ?",
            (probe.draft_id,),
        ).fetchone()
        if draft_row is None:
            raise RepositoryError("关键词预览对应的研究草稿不存在。")
        draft = _research_draft_from_row(draft_row)
        accepted_count = draft.accepted_count + int(decision.accepted)
        if accepted_count > 2:
            raise RepositoryError("研究草稿最多保留两个通过校准的关键词。")
        next_state = "ready" if decision.accepted else ("needs_user_input" if draft.attempt_count >= 3 else "draft")
        self._connection.execute(
            """
            UPDATE query_probe
            SET status = ?, content_fingerprint = ?, raw_item_count = ?,
                strong_match_count = ?, uncertain_count = ?, conflict_count = ?,
                decision_reason = ?, source = ?, parsed_snapshot_json = ?,
                fetched_at = ?, finished_at = ?
            WHERE probe_id = ? AND status = 'collecting'
            """,
            (
                expected_status,
                fingerprint,
                decision.raw_item_count,
                decision.strong_match_count,
                decision.uncertain_count,
                decision.conflict_count,
                decision.reason.value,
                source,
                snapshot_json,
                _format_time(fetched_time),
                timestamp,
                probe_id,
            ),
        )
        self._connection.execute(
            """
            UPDATE research_draft
            SET state = ?, accepted_count = ?, updated_at = ?
            WHERE draft_id = ?
            """,
            (next_state, accepted_count, timestamp, probe.draft_id),
        )
        row = self._connection.execute(
            "SELECT * FROM query_probe WHERE probe_id = ?",
            (probe_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("关键词预览结算失败。")
        return _query_probe_from_row(row)

    def apply_query_probe_failure(
        self,
        probe_id: int,
        *,
        budget_event_id: int,
        status: str,
        reason: str,
        now: datetime | None = None,
    ) -> QueryProbeRecord:
        """在安全事务内收敛一次失败或暂停的关键词预览。"""
        if not self._connection.in_transaction:
            raise RepositoryError("关键词预览失败结算必须加入现有安全事务。")
        if status not in {"partial", "paused_login", "paused_risk", "failed"}:
            raise RepositoryError("关键词预览失败状态无效。")
        _validate_text(reason, "关键词预览失败原因", 160, required=True)
        timestamp = _format_time(_ensure_utc(now))
        row = self._connection.execute(
            "SELECT * FROM query_probe WHERE probe_id = ?",
            (probe_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("关键词预览不存在。")
        probe = _query_probe_from_row(row)
        if probe.status != "collecting":
            if probe.status == status and probe.decision_reason == reason:
                return probe
            raise RepositoryError("关键词预览已经结算，不能覆盖失败状态。")
        if row["budget_event_id"] is None or int(row["budget_event_id"]) != budget_event_id:
            raise RepositoryError("关键词预览与安全预算事件绑定不一致。")
        draft_row = self._connection.execute(
            "SELECT * FROM research_draft WHERE draft_id = ?",
            (probe.draft_id,),
        ).fetchone()
        if draft_row is None:
            raise RepositoryError("关键词预览对应的研究草稿不存在。")
        draft = _research_draft_from_row(draft_row)
        next_state = (
            "needs_user_input" if status in {"paused_login", "paused_risk"} or draft.attempt_count >= 3 else "draft"
        )
        self._connection.execute(
            """
            UPDATE query_probe
            SET status = ?, decision_reason = ?, finished_at = ?
            WHERE probe_id = ? AND status = 'collecting' AND budget_event_id = ?
            """,
            (status, reason, timestamp, probe_id, budget_event_id),
        )
        self._connection.execute(
            "UPDATE research_draft SET state = ?, updated_at = ? WHERE draft_id = ?",
            (next_state, timestamp, probe.draft_id),
        )
        updated = self._connection.execute(
            "SELECT * FROM query_probe WHERE probe_id = ?",
            (probe_id,),
        ).fetchone()
        if updated is None:
            raise RepositoryError("关键词预览失败结算后无法读取。")
        return _query_probe_from_row(updated)

    def bind_research_draft_job(
        self,
        draft_id: str,
        job_id: str,
        *,
        now: datetime | None = None,
    ) -> ResearchDraftRecord:
        """把通过校准的关键词原子绑定到尚未启动的 v0.2 正式任务。"""
        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            draft_row = self._connection.execute(
                "SELECT * FROM research_draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            job_row = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if draft_row is None or job_row is None:
                raise RepositoryError("研究草稿或正式任务不存在。")
            draft = _research_draft_from_row(draft_row)
            if draft.state == "started" and draft.job_id == job_id:
                return draft
            if draft.state != "ready" or draft.job_id is not None:
                raise RepositoryError("研究草稿尚未通过校准或已经绑定其他任务。")
            if TaskState(str(job_row["state"])) is not TaskState.QUEUED or bool(job_row["cancel_requested"]):
                raise RepositoryError("只有尚未启动的正式任务可以绑定研究草稿。")
            goal_row = self._connection.execute(
                "SELECT * FROM purchase_goal WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if goal_row is None:
                raise RepositoryError("正式任务尚未保存草稿购买目标。")
            goal = _purchase_goal_from_row(goal_row)
            if (
                goal.source != "draft"
                or goal.goal_hash != draft.purchase_goal.canonical_hash
                or goal.goal.canonical_json != draft.purchase_goal.canonical_json
                or goal.device_profile_id != draft.device_profile_id
            ):
                raise RepositoryError("正式任务购买目标与研究草稿不一致。")
            accepted = self._connection.execute(
                """
                SELECT keyword FROM query_probe
                WHERE draft_id = ? AND status = 'accepted'
                ORDER BY attempt_number
                """,
                (draft_id,),
            ).fetchall()
            accepted_keywords = tuple(str(row["keyword"]) for row in accepted)
            job_keywords = tuple(
                str(row["keyword"])
                for row in self._connection.execute(
                    "SELECT keyword FROM query_variant WHERE job_id = ? ORDER BY position",
                    (job_id,),
                )
            )
            if not accepted_keywords or accepted_keywords != job_keywords:
                raise RepositoryError("正式任务关键词必须逐项等于通过校准的关键词。")
            if draft.explicit_keyword is not None and accepted_keywords[0] != draft.explicit_keyword:
                raise RepositoryError("用户明确关键词必须是通过校准的第一个正式关键词。")
            self._connection.execute(
                """
                UPDATE research_draft
                SET state = 'started', job_id = ?, updated_at = ?
                WHERE draft_id = ? AND state = 'ready' AND job_id IS NULL
                """,
                (job_id, timestamp, draft_id),
            )
            updated = self._connection.execute(
                "SELECT * FROM research_draft WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if updated is None:
                raise RepositoryError("研究草稿绑定正式任务后无法读取。")
            return _research_draft_from_row(updated)

    def get_promotable_query_probe(self, job_id: str, keyword: str) -> QueryProbeRecord | None:
        """读取正式任务当前关键词对应、尚未复用的通过页。"""
        row = self._connection.execute(
            """
            SELECT probe.*
            FROM research_draft draft
            JOIN query_probe probe ON probe.draft_id = draft.draft_id
            WHERE draft.job_id = ? AND draft.state = 'started'
              AND probe.keyword = ? AND probe.status = 'accepted'
              AND probe.promoted_query_id IS NULL AND probe.promoted_page_id IS NULL
            LIMIT 1
            """,
            (job_id, keyword),
        ).fetchone()
        return None if row is None else _query_probe_from_row(row)

    def apply_query_probe_promotion(
        self,
        probe_id: int,
        *,
        job_id: str,
        query_id: int,
        page_id: int,
    ) -> QueryProbeRecord:
        """在搜索页检查点事务内记录预览页已被正式任务复用。"""
        if not self._connection.in_transaction:
            raise RepositoryError("关键词预览页复用必须加入现有 worker 事务。")
        cursor = self._connection.execute(
            """
            UPDATE query_probe
            SET promoted_query_id = ?, promoted_page_id = ?
            WHERE probe_id = ? AND status = 'accepted'
              AND promoted_query_id IS NULL AND promoted_page_id IS NULL
              AND keyword = (
                    SELECT keyword FROM query_variant
                    WHERE query_id = ? AND job_id = ?
                )
              AND draft_id = (
                    SELECT draft_id FROM research_draft
                    WHERE job_id = ? AND state = 'started'
                )
            """,
            (query_id, page_id, probe_id, query_id, job_id, job_id),
        )
        if cursor.rowcount != 1:
            raise RepositoryError("关键词预览页与正式任务绑定不一致。")
        row = self._connection.execute(
            "SELECT * FROM query_probe WHERE probe_id = ?",
            (probe_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("关键词预览页复用后无法读取。")
        return _query_probe_from_row(row)

    def recompute_refreshed_candidate_derivations(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
    ) -> int:
        """在调用方写事务内按最新成功刷新重算候选派生字段。"""
        if not self._connection.in_transaction:
            raise RepositoryError("刷新候选派生重算必须位于现有写事务中。")
        job = self._connection.execute(
            "SELECT original_keyword, requirement_json FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if job is None:
            raise RepositoryError("研究任务不存在。")
        stored = self._connection.execute(
            "SELECT * FROM selection_profile WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if stored is None:
            raise RepositoryError("研究任务缺少筛选档案，不能重算刷新候选。")
        request = _request_from_json(
            str(job["requirement_json"]),
            expected_original_keyword=str(job["original_keyword"]),
        )
        profile_record = _selection_profile_from_row(stored)
        product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
        timestamp = _format_time(_ensure_utc(now))
        changed_count = _recompute_existing_detail_signals(
            self._connection,
            job_id,
            profile_record.profile,
            product_context,
            profile_revision=profile_record.revision,
            profile_source=profile_record.source,
            computed_at=timestamp,
            succeeded_refresh_only=True,
        )
        changed_count += _apply_selection_profile_to_items(
            self._connection,
            job_id,
            request,
            profile_record.profile,
            product_context,
            profile_revision=profile_record.revision,
            profile_source=profile_record.source,
            succeeded_refresh_only=True,
        )
        return changed_count

    def update_selection_profile(
        self,
        job_id: str,
        profile: SelectionProfile,
        *,
        now: datetime | None = None,
    ) -> SelectionProfileRecord:
        """本地更新筛选档案并重排未采详情，不修改原请求身份。"""
        profile = _require_selection_profile(profile)
        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            job = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise RepositoryError("研究任务不存在。")
            return self._update_selection_profile_in_transaction(job, profile, timestamp=timestamp)

    def _update_selection_profile_in_transaction(
        self,
        job: sqlite3.Row,
        profile: SelectionProfile,
        *,
        timestamp: str,
        allow_terminal_exact_replay: bool = False,
    ) -> SelectionProfileRecord:
        """在仓库写事务内应用显式档案，并同步已有本地派生数据。"""
        if not self._connection.in_transaction:
            raise RepositoryError("筛选档案原子更新必须位于仓库事务中。")
        job_id = str(job["job_id"])
        state = TaskState(str(job["state"]))
        blocked_from = None if job["blocked_from_state"] is None else TaskState(str(job["blocked_from_state"]))
        effective_state = blocked_from if state in _SAFETY_MANAGED_STATES and blocked_from is not None else state
        stored = self._connection.execute(
            "SELECT * FROM selection_profile WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        same_canonical_profile = (
            stored is not None
            and str(stored["profile_hash"]) == profile.canonical_hash
            and str(stored["profile_json"]) == profile.canonical_json
        )
        if allow_terminal_exact_replay and state in _TERMINAL_STATES and stored is not None and same_canonical_profile:
            return _selection_profile_from_row(stored)
        if bool(job["cancel_requested"]) or effective_state not in {
            TaskState.QUEUED,
            TaskState.COLLECTING_SEARCH,
            TaskState.COLLECTING_DETAILS,
        }:
            raise RepositoryError("筛选档案只能在正式候选扫描前更新。")
        gate = self._connection.execute(
            "SELECT active_job_id FROM platform_gate WHERE singleton_id = 1",
        ).fetchone()
        if gate is not None and gate["active_job_id"] is not None:
            raise RepositoryError("平台操作进行中，暂不能更新筛选档案。")
        request = _request_from_json(
            str(job["requirement_json"]),
            expected_original_keyword=str(job["original_keyword"]),
        )
        product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)

        if same_canonical_profile and stored is not None and str(stored["source"]) == "refined":
            changed_count = _recompute_existing_detail_signals(
                self._connection,
                job_id,
                profile,
                product_context,
                profile_revision=int(stored["revision"]),
                profile_source="refined",
                computed_at=timestamp,
            )
            changed_count += _apply_selection_profile_to_items(
                self._connection,
                job_id,
                request,
                profile,
                product_context,
                profile_revision=int(stored["revision"]),
                profile_source="refined",
            )
            if changed_count > 0:
                self._connection.execute(
                    "UPDATE research_item SET score = NULL, rank_position = NULL WHERE job_id = ?",
                    (job_id,),
                )
                cursor = self._connection.execute(
                    """
                    UPDATE research_job
                    SET updated_at = ?, analysis_version = 0, analysis_revision = 0,
                        revision = revision + 1
                    WHERE job_id = ? AND revision = ? AND cancel_requested = 0
                    """,
                    (timestamp, job_id, int(job["revision"])),
                )
                if cursor.rowcount != 1:
                    raise RepositoryError("详情信号补算期间任务状态发生变化。")
            return _selection_profile_from_row(stored)

        next_revision = 1 if stored is None else int(stored["revision"]) + 1
        created_at = str(job["created_at"]) if stored is None else str(stored["created_at"])
        self._connection.execute(
            """
            INSERT INTO selection_profile(
                job_id, revision, profile_hash, profile_json, source,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'refined', ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                revision = excluded.revision,
                profile_hash = excluded.profile_hash,
                profile_json = excluded.profile_json,
                source = 'refined',
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                next_revision,
                profile.canonical_hash,
                profile.canonical_json,
                created_at,
                timestamp,
            ),
        )
        _recompute_existing_detail_signals(
            self._connection,
            job_id,
            profile,
            product_context,
            profile_revision=next_revision,
            profile_source="refined",
            computed_at=timestamp,
        )
        _apply_selection_profile_to_items(
            self._connection,
            job_id,
            request,
            profile,
            product_context,
            profile_revision=next_revision,
            profile_source="refined",
        )
        self._connection.execute(
            "UPDATE research_item SET score = NULL, rank_position = NULL WHERE job_id = ?",
            (job_id,),
        )
        cursor = self._connection.execute(
            """
            UPDATE research_job
            SET updated_at = ?, analysis_version = 0, analysis_revision = 0,
                revision = revision + 1
            WHERE job_id = ? AND revision = ? AND cancel_requested = 0
            """,
            (timestamp, job_id, int(job["revision"])),
        )
        if cursor.rowcount != 1:
            raise RepositoryError("筛选档案更新期间任务状态发生变化。")
        updated = self._connection.execute(
            "SELECT * FROM selection_profile WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if updated is None:
            raise RepositoryError("筛选档案更新后无法读取。")
        return _selection_profile_from_row(updated)

    def get_query_checkpoints(self, job_id: str) -> tuple[QueryCheckpoint, ...]:
        """按原始查询顺序读取全部关键词检查点。"""
        rows = self._connection.execute(
            "SELECT * FROM query_variant WHERE job_id = ? ORDER BY position",
            (job_id,),
        )
        return tuple(_query_from_row(row) for row in rows)

    def get_first_page_snapshot(self, job_id: str) -> FirstPageSnapshotRecord | None:
        """读取原始关键词第一页；页面尚未提交时返回 ``None``。"""
        page = self._connection.execute(
            """
            SELECT
                query.job_id, query.query_id, query.keyword,
                page.page_id, page.fetched_at, page.source,
                page.raw_item_count, page.platform_item_count
            FROM query_variant AS query
            JOIN search_page AS page ON page.query_id = query.query_id
            WHERE query.job_id = ?
              AND query.position = 1
              AND page.page_number = 1
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        if page is None:
            return None
        item_rows = self._connection.execute(
            """
            SELECT
                item_id, title, price_cents, original_price_cents,
                region, thumbnail_url, list_position, list_snapshot_json
            FROM item_snapshot
            WHERE job_id = ? AND query_id = ? AND page_id = ?
            ORDER BY list_position, snapshot_id
            """,
            (job_id, int(page["query_id"]), int(page["page_id"])),
        )
        items = tuple(
            ParsedSearchItem(
                item_id=str(row["item_id"]),
                title=_optional_database_text(row["title"]),
                price_cents=None if row["price_cents"] is None else int(row["price_cents"]),
                original_price_cents=(
                    None if row["original_price_cents"] is None else int(row["original_price_cents"])
                ),
                region=_optional_database_text(row["region"]),
                thumbnail_url=_optional_database_text(row["thumbnail_url"]),
                raw_position=int(row["list_position"]),
                first_position=int(row["list_position"]),
                list_snapshot=_strict_json_object(str(row["list_snapshot_json"]), label="列表快照"),
            )
            for row in item_rows
        )
        return FirstPageSnapshotRecord(
            job_id=str(page["job_id"]),
            query_id=int(page["query_id"]),
            keyword=str(page["keyword"]),
            page_id=int(page["page_id"]),
            fetched_at=_parse_time(str(page["fetched_at"])),
            source=str(page["source"]),
            raw_item_count=int(page["raw_item_count"]),
            platform_item_count=(None if page["platform_item_count"] is None else int(page["platform_item_count"])),
            items=items,
        )

    def compare_and_set_job_state(
        self,
        job_id: str,
        *,
        expected_state: TaskState,
        expected_revision: int,
        target_state: TaskState,
        now: datetime | None = None,
        resume_at: datetime | None = None,
        pause_reason: str | None = None,
        coverage_state: str | None = None,
        coverage_conclusion: str | None = None,
    ) -> JobRecord:
        """以比较并交换方式保存任务阶段，拒绝隐式解除风险暂停。"""
        if coverage_state is not None and coverage_state not in _COVERAGE_STATES:
            raise RepositoryError("任务覆盖状态无效。")
        if target_state in _SAFETY_MANAGED_STATES:
            raise RepositoryError("预算等待和平台暂停只能通过安全闸门进入。")
        current_time = _ensure_utc(now)
        with self._transaction():
            row = self._connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise RepositoryError("研究任务不存在。")
            current_state = TaskState(str(row["state"]))
            current_revision = int(row["revision"])
            if current_state != expected_state or current_revision != expected_revision:
                raise RepositoryError("研究任务状态已变化，请刷新后重试。")
            if current_state in _TERMINAL_STATES:
                raise RepositoryError("终态研究任务不能继续转换。")
            if current_state is TaskState.PAUSED_RISK and target_state is not TaskState.CANCELLED:
                raise RepositoryError("风险暂停只能通过本地诊断流程恢复。")
            if current_state is TaskState.PAUSED_LOGIN and target_state is not TaskState.CANCELLED:
                raise RepositoryError("登录暂停只能在扫码成功后通过专用流程恢复。")
            if current_state is TaskState.WAITING_BUDGET and target_state is not TaskState.CANCELLED:
                raise RepositoryError("预算等待只能在到期后通过专用流程恢复。")

            timestamp = _format_time(current_time)
            finished_at = timestamp if target_state in _TERMINAL_STATES else None
            started_at = row["started_at"]
            if started_at is None and target_state is not TaskState.QUEUED:
                started_at = timestamp
            update_cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = ?, coverage_state = COALESCE(?, coverage_state), updated_at = ?,
                    started_at = ?, finished_at = ?, resume_at = ?, pause_reason = ?,
                    blocked_from_state = NULL,
                    coverage_conclusion = COALESCE(?, coverage_conclusion), revision = revision + 1
                WHERE job_id = ? AND state = ? AND revision = ?
                """,
                (
                    target_state.value,
                    coverage_state,
                    timestamp,
                    started_at,
                    finished_at,
                    _format_optional_time(resume_at),
                    pause_reason,
                    coverage_conclusion,
                    job_id,
                    expected_state.value,
                    expected_revision,
                ),
            )
            if update_cursor.rowcount != 1:
                raise RepositoryError("研究任务状态已变化，请刷新后重试。")
            updated = self._connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone()
            return _job_from_row(updated)

    def cancel_job(self, job_id: str, *, now: datetime | None = None) -> JobRecord:
        """幂等取消本地任务，不产生平台访问。"""
        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            row = self._connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise RepositoryError("研究任务不存在。")
            state = TaskState(str(row["state"]))
            if state not in _TERMINAL_STATES:
                self._connection.execute(
                    """
                    UPDATE research_job
                    SET state = 'cancelled', cancel_requested = 1, updated_at = ?, finished_at = ?,
                        resume_at = NULL, pause_reason = NULL, blocked_from_state = NULL,
                        revision = revision + 1
                    WHERE job_id = ?
                    """,
                    (timestamp, timestamp, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE query_variant
                    SET state = 'partial', coverage_state = 'partial', stop_reason = 'cancelled',
                        started_at = COALESCE(started_at, ?), finished_at = ?, revision = revision + 1
                    WHERE job_id = ? AND state IN ('pending', 'collecting')
                    """,
                    (timestamp, timestamp, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE detail_attempt
                    SET status = 'cancelled', started_at = COALESCE(started_at, reserved_at),
                        finished_at = ?, error_code = 'cancelled_before_platform_call'
                    WHERE job_id = ? AND status IN ('reserved', 'started')
                      AND budget_event_id IN (
                          SELECT budget_event_id FROM budget_event
                          WHERE job_id = ? AND outcome = 'reserved'
                      )
                    """,
                    (timestamp, job_id, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE seller_attempt
                    SET status = 'cancelled', started_at = COALESCE(started_at, reserved_at),
                        finished_at = ?, error_code = 'cancelled_before_platform_call'
                    WHERE job_id = ? AND status IN ('reserved', 'started')
                      AND budget_event_id IN (
                          SELECT budget_event_id FROM budget_event
                          WHERE job_id = ? AND outcome = 'reserved'
                      )
                    """,
                    (timestamp, job_id, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE candidate_enrichment
                    SET seller_status = 'skipped', updated_at = ?
                    WHERE job_id = ? AND seller_requested = 1
                      AND seller_status IN ('pending', 'collecting')
                      AND item_id IN (
                          SELECT detail.item_id
                          FROM item_detail detail
                          JOIN seller_attempt attempt
                            ON attempt.job_id = detail.job_id
                           AND attempt.seller_id = detail.seller_id
                          JOIN budget_event event
                            ON event.budget_event_id = attempt.budget_event_id
                          WHERE attempt.job_id = ? AND attempt.status = 'cancelled'
                            AND attempt.error_code = 'cancelled_before_platform_call'
                            AND event.outcome = 'reserved'
                      )
                    """,
                    (timestamp, job_id, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE shortlist_refresh_attempt
                    SET status = 'cancelled', started_at = COALESCE(started_at, reserved_at),
                        finished_at = ?, error_code = 'cancelled_before_platform_call'
                    WHERE job_id = ? AND status IN ('reserved', 'started')
                      AND budget_event_id IN (
                          SELECT budget_event_id FROM budget_event
                          WHERE job_id = ? AND outcome = 'reserved'
                      )
                    """,
                    (timestamp, job_id, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE candidate_enrichment
                    SET availability_status = 'skipped', updated_at = ?
                    WHERE job_id = ? AND availability_requested = 1
                      AND availability_status IN ('pending', 'collecting')
                      AND item_id IN (
                          SELECT attempt.item_id
                          FROM shortlist_refresh_attempt attempt
                          JOIN budget_event event
                            ON event.budget_event_id = attempt.budget_event_id
                          WHERE attempt.job_id = ? AND attempt.status = 'cancelled'
                            AND attempt.error_code = 'cancelled_before_platform_call'
                            AND event.outcome = 'reserved'
                      )
                    """,
                    (timestamp, job_id, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE budget_event SET outcome = 'cancelled_without_call'
                    WHERE job_id = ? AND outcome = 'reserved'
                    """,
                    (job_id,),
                )
                self._connection.execute(
                    """
                    UPDATE platform_gate
                    SET active_operation_id = NULL, active_operation_kind = NULL,
                        active_operation_phase = NULL, active_job_id = NULL,
                        active_acquired_at = NULL, active_called_at = NULL,
                        active_worker_owner_id = NULL, active_fencing_token = NULL,
                        updated_at = ?
                    WHERE singleton_id = 1 AND active_job_id = ?
                      AND active_operation_phase = 'reserved'
                    """,
                    (timestamp, job_id),
                )
                self._connection.execute(
                    """
                    UPDATE terminal_enrichment_repair
                    SET outcome = 'cancelled', closed_at = ?
                    WHERE job_id = ? AND outcome = 'active' AND closed_at IS NULL
                    """,
                    (timestamp, job_id),
                )
            updated = self._connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone()
            return _job_from_row(updated)

    def update_query_checkpoint(
        self,
        job_id: str,
        position: int,
        *,
        expected_job_revision: int,
        expected_query_revision: int,
        state: str,
        coverage_state: str,
        page_count: int,
        raw_item_count: int,
        unique_item_count: int,
        relevant_item_count: int,
        stop_reason: StopReason | None = None,
        now: datetime | None = None,
    ) -> QueryCheckpoint:
        """原子保存单个关键词的页数、计数和停止原因。"""
        if state not in _QUERY_STATES:
            raise RepositoryError("查询检查点状态无效。")
        if coverage_state not in _COVERAGE_STATES:
            raise RepositoryError("查询覆盖状态无效。")
        counts = (page_count, raw_item_count, unique_item_count, relevant_item_count)
        if any(value < 0 for value in counts):
            raise RepositoryError("查询检查点计数不能为负数。")
        _validate_query_checkpoint_shape(
            state=state,
            coverage_state=coverage_state,
            page_count=page_count,
            raw_item_count=raw_item_count,
            unique_item_count=unique_item_count,
            relevant_item_count=relevant_item_count,
            stop_reason=stop_reason,
        )
        timestamp = _format_time(_ensure_utc(now))
        finished_at = timestamp if state in {"completed", "partial"} else None
        with self._transaction():
            current = self._connection.execute(
                "SELECT revision, page_count, state FROM query_variant WHERE job_id = ? AND position = ?",
                (job_id, position),
            ).fetchone()
            if current is None:
                raise RepositoryError("查询检查点不存在。")
            if int(current["revision"]) != expected_query_revision:
                raise RepositoryError("查询检查点已变化，请刷新后重试。")
            if str(current["state"]) in {"completed", "partial"}:
                raise RepositoryError("终态查询检查点不能再次更新。")
            persisted = self._connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM search_page WHERE query_id = q.query_id),
                    (SELECT COALESCE(sum(raw_item_count), 0) FROM search_page WHERE query_id = q.query_id),
                    (SELECT count(*) FROM query_item WHERE query_id = q.query_id),
                    (
                        SELECT count(*)
                        FROM query_item qi
                        JOIN research_item ri
                          ON ri.job_id = qi.job_id AND ri.item_id = qi.item_id
                        WHERE qi.query_id = q.query_id AND ri.relevance = 'relevant'
                    )
                FROM query_variant q
                WHERE q.job_id = ? AND q.position = ?
                """,
                (job_id, position),
            ).fetchone()
            if persisted is None or tuple(int(value) for value in persisted) != counts:
                raise RepositoryError("查询检查点累计数必须来自已持久化的搜索页面。")
            cursor = self._connection.execute(
                """
                UPDATE query_variant
                SET state = ?, coverage_state = ?, page_count = ?, raw_item_count = ?,
                    unique_item_count = ?, relevant_item_count = ?, stop_reason = ?,
                    started_at = COALESCE(started_at, ?), finished_at = ?, revision = revision + 1
                WHERE job_id = ? AND position = ? AND revision = ?
                """,
                (
                    state,
                    coverage_state,
                    page_count,
                    raw_item_count,
                    unique_item_count,
                    relevant_item_count,
                    None if stop_reason is None else stop_reason.value,
                    timestamp,
                    finished_at,
                    job_id,
                    position,
                    expected_query_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise RepositoryError("查询检查点已变化，请刷新后重试。")
            job_cursor = self._connection.execute(
                """
                UPDATE research_job
                SET updated_at = ?, revision = revision + 1
                WHERE job_id = ? AND revision = ?
                """,
                (timestamp, job_id, expected_job_revision),
            )
            if job_cursor.rowcount != 1:
                raise RepositoryError("研究任务状态已变化，请刷新后重试。")
            row = self._connection.execute(
                "SELECT * FROM query_variant WHERE job_id = ? AND position = ?",
                (job_id, position),
            ).fetchone()
            return _query_from_row(row)

    def record_observed_items(
        self,
        item_ids: Sequence[str],
        *,
        observed_at: datetime | None = None,
    ) -> int:
        """只更新本次实际观察到的商品，不推断其他商品已售出。"""
        unique_ids = tuple(dict.fromkeys(item_ids))
        if any(not item_id or len(item_id) > 128 for item_id in unique_ids):
            raise RepositoryError("商品 ID 为空或长度超过限制。")
        timestamp = _format_time(_ensure_utc(observed_at))
        with self._transaction():
            for item_id in unique_ids:
                self._connection.execute(
                    """
                    INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(item_id) DO UPDATE SET
                        first_seen_at = min(catalog_item.first_seen_at, excluded.first_seen_at),
                        last_seen_at = max(catalog_item.last_seen_at, excluded.last_seen_at)
                    """,
                    (item_id, timestamp, timestamp),
                )
        return len(unique_ids)

    def list_jobs(
        self,
        *,
        cursor: str | None = None,
        limit: int = 20,
        states: Sequence[TaskState] = (),
    ) -> Page[JobRecord]:
        """按创建时间和任务 ID 稳定倒序分页本地任务。"""
        with self._read_transaction():
            return self._list_jobs_snapshot(cursor=cursor, limit=limit, states=states)

    def _list_jobs_snapshot(
        self,
        *,
        cursor: str | None,
        limit: int,
        states: Sequence[TaskState],
    ) -> Page[JobRecord]:
        _validate_limit(limit)
        state_values = tuple(sorted({state.value for state in states}))
        scope = f"jobs:{','.join(state_values) if state_values else 'all'}"
        filter_parameters: list[object] = []
        filter_where: list[str] = []
        if state_values:
            filter_where.append(f"state IN ({','.join('?' for _ in state_values)})")
            filter_parameters.extend(state_values)
        expected_state_digest: str | None = None
        created_at = ""
        job_id = ""
        total = 0
        if cursor is not None:
            parts = _decode_cursor(cursor, scope, expected_parts=5 if state_values else 4)
            anchor_text, created_at, job_id, total_text = parts[:4]
            if state_values:
                expected_state_digest = parts[4]
            try:
                anchor = int(anchor_text)
                total = int(total_text)
            except ValueError:
                raise RepositoryError("分页游标包含无效的任务锚点。") from None
            if anchor < 0 or total < 0:
                raise RepositoryError("分页游标包含无效的任务锚点。")
        else:
            initial_where = f"WHERE {' AND '.join(filter_where)}" if filter_where else ""
            anchor = int(
                self._connection.execute(
                    f"SELECT COALESCE(max(rowid), 0) FROM research_job {initial_where}",
                    tuple(filter_parameters),
                ).fetchone()[0]
            )
            if anchor == 0:
                return Page(items=(), next_cursor=None, total=0)

        anchored_where = [*filter_where, "rowid <= ?"]
        anchored_parameters = (*filter_parameters, anchor)
        if state_values:
            state_digest = _job_state_snapshot_digest(
                self._connection,
                where=anchored_where,
                parameters=anchored_parameters,
            )
            if expected_state_digest is not None and expected_state_digest != state_digest:
                raise RepositoryError("任务列表状态快照已变化，请从第一页重新读取。")
        else:
            state_digest = None
        if cursor is None:
            total = int(
                self._connection.execute(
                    f"SELECT count(*) FROM research_job WHERE {' AND '.join(anchored_where)}",
                    anchored_parameters,
                ).fetchone()[0]
            )

        page_where = list(anchored_where)
        page_parameters: tuple[object, ...] = anchored_parameters
        if cursor is not None:
            page_where.append("(created_at < ? OR (created_at = ? AND job_id < ?))")
            page_parameters = (*page_parameters, created_at, created_at, job_id)
        rows = list(
            self._connection.execute(
                f"""
                SELECT * FROM research_job
                WHERE {" AND ".join(page_where)}
                ORDER BY created_at DESC, job_id DESC
                LIMIT ?
                """,
                (*page_parameters, limit + 1),
            )
        )
        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = None
        if has_more and visible:
            last = visible[-1]
            cursor_parts = (
                str(anchor),
                str(last["created_at"]),
                str(last["job_id"]),
                str(total),
            )
            if state_digest is not None:
                cursor_parts = (*cursor_parts, state_digest)
            next_cursor = _encode_cursor(scope, *cursor_parts)
        return Page(items=tuple(_job_from_row(row) for row in visible), next_cursor=next_cursor, total=total)

    def list_purchase_options(
        self,
        job_id: str,
        *,
        cursor: str | None = None,
        limit: int = 20,
        statuses: Sequence[PurchaseOptionStatus] = (
            PurchaseOptionStatus.COMPLETE,
            PurchaseOptionStatus.CONDITIONAL,
        ),
    ) -> Page[PurchaseOptionRecord]:
        """按当前任务修订稳定分页读取购买方案，不返回过期分析结果。"""
        _validate_limit(limit)
        status_values = tuple(sorted({status.value for status in statuses}))
        if not status_values:
            raise RepositoryError("购买方案状态过滤不能为空。")
        if len(status_values) != len(statuses):
            raise RepositoryError("购买方案状态过滤不能重复。")
        job = self.get_job(job_id)
        if job is None:
            raise RepositoryError("研究任务不存在。")
        if job.workflow_version != 2:
            raise RepositoryError("旧任务不包含 v0.2 购买方案。")
        scope = f"purchase_options:{job_id}:{','.join(status_values)}"
        placeholders = ",".join("?" for _ in status_values)
        base_parameters: tuple[object, ...] = (job_id, job.revision, *status_values)
        where_sql = f"job_id = ? AND analysis_revision = ? AND status IN ({placeholders})"
        if cursor is None:
            anchor = int(
                self._connection.execute(
                    f"SELECT COALESCE(max(rowid), 0) FROM purchase_option WHERE {where_sql}",
                    base_parameters,
                ).fetchone()[0]
            )
            offset = 0
            total = int(
                self._connection.execute(
                    f"SELECT count(*) FROM purchase_option WHERE {where_sql} AND rowid <= ?",
                    (*base_parameters, anchor),
                ).fetchone()[0]
            )
        else:
            revision_text, anchor_text, offset_text, total_text = _decode_cursor(
                cursor,
                scope,
                expected_parts=4,
            )
            try:
                revision = int(revision_text)
                anchor = int(anchor_text)
                offset = int(offset_text)
                total = int(total_text)
            except ValueError:
                raise RepositoryError("购买方案游标包含无效锚点。") from None
            if revision != job.revision:
                raise CandidateSnapshotChangedError("购买方案数据已变化，请从第一页重新读取。")
            if anchor < 0 or offset < 0 or total < 0 or offset > total:
                raise RepositoryError("购买方案游标包含无效锚点。")
        rows = tuple(
            self._connection.execute(
                f"""
                SELECT * FROM purchase_option
                WHERE {where_sql} AND rowid <= ?
                ORDER BY rank_position IS NULL, rank_position, score IS NULL, score DESC, option_id
                LIMIT ? OFFSET ?
                """,
                (*base_parameters, anchor, limit, offset),
            )
        )
        items = tuple(_purchase_option_from_row(self._connection, row) for row in rows)
        next_offset = offset + len(items)
        has_more = next_offset < total
        next_cursor = (
            _encode_cursor(scope, str(job.revision), str(anchor), str(next_offset), str(total)) if has_more else None
        )
        return Page(items=items, next_cursor=next_cursor, total=total)

    def list_candidates(
        self,
        job_id: str,
        *,
        cursor: str | None = None,
        limit: int = 50,
        relevance: str = "all",
        order_by: str = "stable",
    ) -> Page[CandidateRecord]:
        """按固定本地排序和稳定游标分页完整候选集。"""
        _validate_limit(limit)
        if relevance not in _RELEVANCE_FILTERS:
            raise RepositoryError("候选相关性过滤值无效。")
        if order_by not in _CANDIDATE_ORDERS:
            raise RepositoryError("候选排序值无效。")
        job = self.get_job(job_id)
        if job is None:
            raise RepositoryError("研究任务不存在。")
        if job.state not in _CANDIDATE_READ_STATES:
            raise RepositoryError("候选只能在列表采集冻结后分页读取。")
        if order_by != "stable":
            return self._list_ordered_candidates(
                job,
                cursor=cursor,
                limit=limit,
                relevance=relevance,
                order_by=order_by,
            )
        scope = f"candidates:{job_id}:{relevance}"
        where = ["ri.job_id = ?1"]
        parameters: list[object] = [job_id]
        if relevance != "all":
            where.append("ri.relevance = ?")
            parameters.append(relevance)
        if cursor is not None:
            revision_text, anchor_text, first_seen_at, item_id, total_text = _decode_cursor(
                cursor,
                scope,
                expected_parts=5,
            )
            try:
                revision = int(revision_text)
                anchor = int(anchor_text)
                total = int(total_text)
            except ValueError:
                raise RepositoryError("分页游标包含无效的候选锚点。") from None
            if revision != job.revision:
                raise CandidateSnapshotChangedError("候选数据已变化，请从第一页重新读取。")
            if anchor < 0 or total < 0:
                raise RepositoryError("分页游标包含无效的候选锚点。")
            where.append("ri.rowid <= ?")
            parameters.append(anchor)
            where.append("(ri.first_seen_at > ? OR (ri.first_seen_at = ? AND ri.item_id > ?))")
            parameters.extend((first_seen_at, first_seen_at, item_id))
        else:
            anchor_where = " AND ".join(where)
            anchor_parameters = tuple(parameters)
            anchor = int(
                self._connection.execute(
                    f"SELECT COALESCE(max(ri.rowid), 0) FROM research_item ri WHERE {anchor_where}",
                    anchor_parameters,
                ).fetchone()[0]
            )
            where.append("ri.rowid <= ?")
            parameters.append(anchor)
            total = int(
                self._connection.execute(
                    f"SELECT count(*) FROM research_item ri WHERE {anchor_where} AND ri.rowid <= ?",
                    (*anchor_parameters, anchor),
                ).fetchone()[0]
            )
        rows = list(
            self._connection.execute(
                f"""
                WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE},
                     {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
                SELECT
                    ri.*,
                    COALESCE(effective.effective_title, snapshot.title) AS compact_title,
                    COALESCE(effective.effective_price_cents, snapshot.price_cents) AS compact_price_cents
                FROM research_item ri
                LEFT JOIN effective_item_values effective
                  ON effective.job_id = ri.job_id AND effective.item_id = ri.item_id
                LEFT JOIN latest_item_snapshot_evidence snapshot
                  ON snapshot.job_id = ri.job_id AND snapshot.item_id = ri.item_id
                WHERE {" AND ".join(where)}
                ORDER BY ri.first_seen_at, ri.item_id
                LIMIT ?
                """,
                (*parameters, limit + 1),
            )
        )
        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = None
        if has_more and visible:
            last = visible[-1]
            next_cursor = _encode_cursor(
                scope,
                str(job.revision),
                str(anchor),
                str(last["first_seen_at"]),
                str(last["item_id"]),
                str(total),
            )
        return Page(
            items=tuple(_candidate_from_row(row) for row in visible),
            next_cursor=next_cursor,
            total=total,
        )

    def _list_ordered_candidates(
        self,
        job: JobRecord,
        *,
        cursor: str | None,
        limit: int,
        relevance: str,
        order_by: str,
    ) -> Page[CandidateRecord]:
        scope = f"candidates:{job.job_id}:{relevance}:{order_by}"
        where = ["ri.job_id = ?1"]
        base_parameters: list[object] = [job.job_id]
        if relevance != "all":
            where.append("ri.relevance = ?")
            base_parameters.append(relevance)
        if cursor is None:
            anchor = int(
                self._connection.execute(
                    f"SELECT COALESCE(max(ri.rowid), 0) FROM research_item ri WHERE {' AND '.join(where)}",
                    tuple(base_parameters),
                ).fetchone()[0]
            )
            offset = 0
            total = int(
                self._connection.execute(
                    f"SELECT count(*) FROM research_item ri WHERE {' AND '.join(where)} AND ri.rowid <= ?",
                    (*base_parameters, anchor),
                ).fetchone()[0]
            )
        else:
            revision_text, anchor_text, offset_text, total_text = _decode_cursor(
                cursor,
                scope,
                expected_parts=4,
            )
            try:
                revision = int(revision_text)
                anchor = int(anchor_text)
                offset = int(offset_text)
                total = int(total_text)
            except ValueError:
                raise RepositoryError("分页游标包含无效的候选锚点。") from None
            if revision != job.revision:
                raise CandidateSnapshotChangedError("候选数据已变化，请从第一页重新读取。")
            if anchor < 0 or offset < 0 or total < 0 or offset > total:
                raise RepositoryError("分页游标包含无效的候选锚点。")
        where.append("ri.rowid <= ?")
        parameters = (*base_parameters, anchor)
        order_sql = {
            "score_desc": ("ri.rank_position IS NULL, ri.rank_position, ri.score IS NULL, ri.score DESC, ri.item_id"),
            "price_asc": "compact_price_cents IS NULL, compact_price_cents, ri.item_id",
            "price_desc": "compact_price_cents IS NULL, compact_price_cents DESC, ri.item_id",
        }[order_by]
        rows = tuple(
            self._connection.execute(
                f"""
                WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE},
                     {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
                SELECT
                    ri.*,
                    COALESCE(effective.effective_title, snapshot.title) AS compact_title,
                    COALESCE(effective.effective_price_cents, snapshot.price_cents) AS compact_price_cents
                FROM research_item ri
                LEFT JOIN effective_item_values effective
                  ON effective.job_id = ri.job_id AND effective.item_id = ri.item_id
                LEFT JOIN latest_item_snapshot_evidence snapshot
                  ON snapshot.job_id = ri.job_id AND snapshot.item_id = ri.item_id
                WHERE {" AND ".join(where)}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                (*parameters, limit, offset),
            )
        )
        next_offset = offset + len(rows)
        has_more = next_offset < total
        next_cursor = (
            _encode_cursor(scope, str(job.revision), str(anchor), str(next_offset), str(total)) if has_more else None
        )
        return Page(
            items=tuple(_candidate_from_row(row) for row in rows),
            next_cursor=next_cursor,
            total=total,
        )

    def get_candidate_scan(self, job_id: str) -> CandidateScanRecord | None:
        """读取当前任务已经持久化的候选扫描证明。"""
        row = self._connection.execute("SELECT * FROM candidate_scan WHERE job_id = ?", (job_id,)).fetchone()
        return None if row is None else _candidate_scan_from_row(row)

    def record_candidate_scan_page(
        self,
        job_id: str,
        *,
        snapshot_revision: int,
        expected_total: int,
        cursor: str | None,
        item_ids: Sequence[str],
        next_cursor: str | None,
        has_more: bool,
        now: datetime | None = None,
    ) -> CandidateScanRecord:
        """按服务端签发的精确游标链原子记录一页完整候选扫描。"""
        ids = tuple(item_ids)
        if type(snapshot_revision) is not int or snapshot_revision < 0:
            raise RepositoryError("候选扫描快照版本无效。")
        if type(expected_total) is not int or expected_total < 0:
            raise RepositoryError("候选扫描总数无效。")
        if len(ids) > 50 or len(set(ids)) != len(ids):
            raise RepositoryError("候选扫描页面包含过多或重复候选。")
        if any(not item_id or len(item_id) > 128 for item_id in ids):
            raise RepositoryError("候选扫描页面包含无效候选 ID。")
        if cursor is not None and not 1 <= len(cursor) <= 512:
            raise RepositoryError("候选扫描请求游标无效。")
        if next_cursor is not None and not 1 <= len(next_cursor) <= 512:
            raise RepositoryError("候选扫描下一页游标无效。")
        if has_more and (not ids or next_cursor is None):
            raise RepositoryError("候选扫描非末页必须包含候选和下一页游标。")
        if not has_more and next_cursor is not None:
            raise RepositoryError("候选扫描末页不能返回下一页游标。")

        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            job = self._connection.execute(
                """
                SELECT state, revision, analysis_version, analysis_revision
                FROM research_job WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if job is None:
                raise RepositoryError("研究任务不存在。")
            job_revision = int(job["revision"])
            if job_revision != snapshot_revision:
                raise CandidateSnapshotChangedError("候选扫描快照已经变化，请从第一页重新读取。")
            if TaskState(str(job["state"])) is not TaskState.AWAITING_SHORTLIST:
                raise RepositoryError("候选扫描只能在等待短名单阶段推进。")
            if (
                int(job["analysis_version"]) != CURRENT_ANALYSIS_VERSION
                or int(job["analysis_revision"]) != job_revision
            ):
                raise RepositoryError("当前候选分析尚未完成。")

            counts = self._connection.execute(
                """
                SELECT count(*) AS total,
                       COALESCE(sum(relevance = 'relevant'), 0) AS relevant,
                       COALESCE(sum(relevance = 'uncertain'), 0) AS uncertain,
                       COALESCE(sum(relevance = 'excluded'), 0) AS excluded
                FROM research_item WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            if counts is None:
                raise RepositoryError("候选扫描无法读取分类计数。")
            actual_total = int(counts["total"])
            classified_total = int(counts["relevant"]) + int(counts["uncertain"]) + int(counts["excluded"])
            if actual_total != expected_total or classified_total != actual_total:
                raise CandidateSnapshotChangedError("候选扫描总数或分类闭包已经变化，请从第一页重新读取。")

            existing = self._connection.execute(
                "SELECT * FROM candidate_scan WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if cursor is None:
                if existing is not None and existing["shortlist_bound_at"] is not None:
                    raise RepositoryError("已绑定短名单的候选扫描不能重新开始。")
                if existing is not None:
                    self._connection.execute("DELETE FROM candidate_scan WHERE job_id = ?", (job_id,))
                self._connection.execute(
                    """
                    INSERT INTO candidate_scan(
                        job_id, snapshot_revision, expected_total, processed_unique,
                        page_count, next_cursor, complete, started_at, updated_at
                    ) VALUES (?, ?, ?, 0, 0, NULL, 0, ?, ?)
                    """,
                    (job_id, snapshot_revision, expected_total, timestamp, timestamp),
                )
                processed_before = 0
                page_count_before = 0
            else:
                if existing is None:
                    raise RepositoryError("候选扫描缺少第一页证明，请从第一页重新读取。")
                if int(existing["snapshot_revision"]) != snapshot_revision:
                    raise CandidateSnapshotChangedError("候选扫描证明不属于当前快照。")
                if bool(existing["complete"]):
                    raise RepositoryError("候选扫描已经完成，不能继续追加页面。")
                if existing["next_cursor"] is None or str(existing["next_cursor"]) != cursor:
                    raise RepositoryError("候选扫描游标不连续，不能跳页或拼接页面。")
                if int(existing["expected_total"]) != expected_total:
                    raise CandidateSnapshotChangedError("候选扫描总数已经变化，请从第一页重新读取。")
                processed_before = int(existing["processed_unique"])
                page_count_before = int(existing["page_count"])

            if processed_before + len(ids) > expected_total:
                raise RepositoryError("候选扫描处理数超过完整候选总数。")
            if ids:
                placeholders = ",".join("?" for _ in ids)
                duplicated = self._connection.execute(
                    f"""
                    SELECT item_id FROM candidate_scan_item
                    WHERE job_id = ? AND item_id IN ({placeholders}) LIMIT 1
                    """,
                    (job_id, *ids),
                ).fetchone()
                if duplicated is not None:
                    raise RepositoryError("候选扫描跨页出现重复候选。")
                self._connection.executemany(
                    """
                    INSERT INTO candidate_scan_item(job_id, item_id, ordinal, returned_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        (job_id, item_id, processed_before + offset, timestamp)
                        for offset, item_id in enumerate(ids, start=1)
                    ),
                )

            processed_after = int(
                self._connection.execute(
                    "SELECT count(*) FROM candidate_scan_item WHERE job_id = ?",
                    (job_id,),
                ).fetchone()[0]
            )
            if processed_after != processed_before + len(ids):
                raise RepositoryError("候选扫描唯一计数与实际页面不一致。")
            page_count_after = page_count_before + 1
            complete = not has_more
            if complete and processed_after != expected_total:
                raise RepositoryError("候选扫描末页未覆盖完整候选集。")
            if not complete and processed_after >= expected_total:
                raise RepositoryError("候选扫描仍声明有后续页，但已经覆盖全部候选。")

            completed_at = timestamp if complete else None
            self._connection.execute(
                """
                UPDATE candidate_scan
                SET processed_unique = ?, page_count = ?, next_cursor = ?, complete = ?,
                    updated_at = ?, completed_at = ?
                WHERE job_id = ? AND snapshot_revision = ?
                """,
                (
                    processed_after,
                    page_count_after,
                    next_cursor,
                    int(complete),
                    timestamp,
                    completed_at,
                    job_id,
                    snapshot_revision,
                ),
            )
            stored = self._connection.execute(
                "SELECT * FROM candidate_scan WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if stored is None:
                raise RepositoryError("候选扫描证明未能持久化。")
            return _candidate_scan_from_row(stored)

    def cleanup_expired_data(
        self,
        *,
        now: datetime | None = None,
        batch_size: int | None = None,
        transaction_guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> CleanupResult:
        """删除超过固定 30 天的终态任务，可限制单次级联规模。"""
        if batch_size is not None and (type(batch_size) is not int or not 1 <= batch_size <= 1000):
            raise RepositoryError("保留清理批次必须是 1 到 1000 的整数。")
        cutoff = _format_time(_ensure_utc(now) - timedelta(days=DEFAULT_SAFETY_POLICY.snapshot_retention_days))
        with self._transaction():
            if transaction_guard is not None:
                transaction_guard(self._connection)
            if batch_size is None:
                job_cursor = self._connection.execute(
                    """
                    DELETE FROM research_job
                    WHERE state IN ('completed', 'partial', 'failed', 'cancelled')
                      AND finished_at IS NOT NULL
                      AND finished_at < ?
                    """,
                    (cutoff,),
                )
                item_cursor = self._connection.execute(
                    """
                    DELETE FROM catalog_item
                    WHERE last_seen_at < ?
                      AND NOT EXISTS (SELECT 1 FROM research_item ri WHERE ri.item_id = catalog_item.item_id)
                      AND NOT EXISTS (SELECT 1 FROM item_snapshot s WHERE s.item_id = catalog_item.item_id)
                    """,
                    (cutoff,),
                )
                seller_cursor = self._connection.execute(
                    """
                    DELETE FROM seller
                    WHERE last_seen_at < ?
                      AND NOT EXISTS (SELECT 1 FROM item_detail d WHERE d.seller_id = seller.seller_id)
                      AND NOT EXISTS (SELECT 1 FROM seller_attempt a WHERE a.seller_id = seller.seller_id)
                    """,
                    (cutoff,),
                )
            else:
                job_cursor = self._connection.execute(
                    """
                    DELETE FROM research_job
                    WHERE job_id IN (
                        SELECT job_id FROM research_job
                        WHERE state IN ('completed', 'partial', 'failed', 'cancelled')
                          AND finished_at IS NOT NULL
                          AND finished_at < ?
                        ORDER BY finished_at, job_id
                        LIMIT ?
                    )
                    """,
                    (cutoff, batch_size),
                )
                item_cursor = self._connection.execute(
                    """
                    DELETE FROM catalog_item
                    WHERE item_id IN (
                        SELECT candidate.item_id FROM catalog_item AS candidate
                        WHERE candidate.last_seen_at < ?
                          AND NOT EXISTS (
                              SELECT 1 FROM research_item ri WHERE ri.item_id = candidate.item_id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM item_snapshot snapshot WHERE snapshot.item_id = candidate.item_id
                          )
                        ORDER BY candidate.last_seen_at, candidate.item_id
                        LIMIT ?
                    )
                    """,
                    (cutoff, batch_size),
                )
                seller_cursor = self._connection.execute(
                    """
                    DELETE FROM seller
                    WHERE seller_id IN (
                        SELECT candidate.seller_id FROM seller AS candidate
                        WHERE candidate.last_seen_at < ?
                          AND NOT EXISTS (
                              SELECT 1 FROM item_detail detail WHERE detail.seller_id = candidate.seller_id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM seller_attempt attempt WHERE attempt.seller_id = candidate.seller_id
                          )
                        ORDER BY candidate.last_seen_at, candidate.seller_id
                        LIMIT ?
                    )
                    """,
                    (cutoff, batch_size),
                )
            return CleanupResult(
                jobs_deleted=job_cursor.rowcount,
                catalog_items_deleted=item_cursor.rowcount,
                sellers_deleted=seller_cursor.rowcount,
            )

    @contextmanager
    def _transaction(self) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            raise RepositoryError("仓库操作不能嵌套在未完成事务中。")
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            yield
            self._connection.commit()
        except RepositoryError:
            self._connection.rollback()
            raise
        except sqlite3.Error:
            self._connection.rollback()
            raise RepositoryError("本地数据库操作失败。") from None
        except Exception:
            self._connection.rollback()
            raise

    @contextmanager
    def _read_transaction(self) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            yield
            return
        try:
            self._connection.execute("BEGIN")
            yield
            self._connection.commit()
        except RepositoryError:
            self._connection.rollback()
            raise
        except sqlite3.Error:
            self._connection.rollback()
            raise RepositoryError("本地数据库读取失败。") from None
        except BaseException:
            self._connection.rollback()
            raise


def _validate_query_checkpoint_shape(
    *,
    state: str,
    coverage_state: str,
    page_count: int,
    raw_item_count: int,
    unique_item_count: int,
    relevant_item_count: int,
    stop_reason: StopReason | None,
) -> None:
    if page_count > _MAX_QUERY_PAGE_COUNT:
        raise RepositoryError("查询页数超过 200 页安全上限。")
    if unique_item_count > raw_item_count or relevant_item_count > unique_item_count:
        raise RepositoryError("查询检查点计数关系无效。")
    if state == "pending":
        if (
            coverage_state != "not_started"
            or any((page_count, raw_item_count, unique_item_count, relevant_item_count))
            or stop_reason is not None
        ):
            raise RepositoryError("待执行查询不能包含采集计数或停止原因。")
        return
    if state == "collecting":
        if coverage_state not in {"collecting", "partial"} or stop_reason is not None:
            raise RepositoryError("采集中查询的覆盖状态或停止原因无效。")
        return
    if state == "completed":
        if coverage_state != "complete" or stop_reason is not StopReason.NATURAL_END:
            raise RepositoryError("完整查询只能由自然结束形成。")
        return
    if coverage_state != "partial" or stop_reason is None:
        raise RepositoryError("部分查询必须包含部分覆盖状态和停止原因。")


def _request_identity(request: ResearchRequest) -> tuple[str, str]:
    normalized = {
        "version": 1,
        "original_keyword": request.original_keyword,
        "alias_keyword": request.alias_keyword,
        "requirement": _normalize_text(request.requirement),
        "min_price_cents": request.min_price_cents,
        "max_price_cents": request.max_price_cents,
        "region": _normalize_optional_text(request.region),
        "condition_terms": sorted({_normalize_text(value) for value in request.condition_terms}),
        "include_terms": sorted({_normalize_text(value) for value in request.include_terms}),
        "exclude_terms": sorted({_normalize_text(value) for value in request.exclude_terms}),
    }
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest(), canonical


def _purchase_request_identity(request: ResearchRequest, goal: PurchaseGoal) -> tuple[str, str]:
    """返回同时绑定研究条件和购买目标的 v0.2 身份及兼容请求 JSON。"""
    _, requirement_json = _request_identity(request)
    identity = {
        "version": 2,
        "research_request": json.loads(requirement_json),
        "purchase_goal": json.loads(goal.canonical_json),
    }
    canonical = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest(), requirement_json


def _purchase_option_from_row(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
) -> PurchaseOptionRecord:
    payload = _strict_json_object(str(row["evidence_json"]), label="购买方案证据")
    raw_evidence = payload.get("evidence", [])
    if not isinstance(raw_evidence, list):
        raise RepositoryError("购买方案证据必须是数组。")
    evidence_values = cast(list[object], raw_evidence)
    if len(evidence_values) > 50 or any(
        not isinstance(value, str) or not value or len(value) > 500 for value in evidence_values
    ):
        raise RepositoryError("购买方案证据数量或长度无效。")
    option_id = str(row["option_id"])
    job_id = str(row["job_id"])
    item_rows = connection.execute(
        """
        SELECT item_id, quantity FROM purchase_option_item
        WHERE option_id = ? AND job_id = ?
        ORDER BY position
        """,
        (option_id, job_id),
    ).fetchall()
    if not item_rows:
        raise RepositoryError("购买方案缺少商品组成。")
    items = tuple(
        PurchaseOptionItem(item_id=str(item["item_id"]), quantity=int(item["quantity"])) for item in item_rows
    )
    rank_position = None if row["rank_position"] is None else int(row["rank_position"])
    score = None if row["score"] is None else float(row["score"])
    if score is not None and not isfinite(score):
        raise RepositoryError("购买方案评分不是有限数。")
    return PurchaseOptionRecord(
        option_id=option_id,
        job_id=job_id,
        rank_position=rank_position,
        option_kind=PurchaseOptionKind(str(row["option_kind"])),
        status=PurchaseOptionStatus(str(row["status"])),
        items=items,
        target_quantity=int(row["target_quantity"]),
        total_price_min_cents=(None if row["total_price_min_cents"] is None else int(row["total_price_min_cents"])),
        total_price_max_cents=(None if row["total_price_max_cents"] is None else int(row["total_price_max_cents"])),
        compatibility_status=CompatibilityStatus(str(row["compatibility_status"])),
        pairing_confidence=PairingConfidence(str(row["pairing_confidence"])),
        score=score,
        analysis_revision=int(row["analysis_revision"]),
        evidence=tuple(cast(list[str], evidence_values)),
        created_at=_parse_time(str(row["created_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
    )


def _initial_selection_profile(request: ResearchRequest) -> SelectionProfile:
    return SelectionProfile.from_explicit(
        min_price_cents=request.min_price_cents,
        max_price_cents=request.max_price_cents,
        condition_terms=request.condition_terms,
    )


def _device_profile_from_row(row: sqlite3.Row) -> DeviceProfileRecord:
    payload = _strict_json_object(str(row["profile_json"]), label="设备档案")
    expected_fields = {
        "version",
        "profile_id",
        "display_name",
        "device_model",
        "component_type",
        "attributes",
    }
    if set(payload) != expected_fields or payload.get("version") != 1:
        raise RepositoryError("设备档案版本或字段集合无效。")
    attributes_value = payload["attributes"]
    if not isinstance(attributes_value, list):
        raise RepositoryError("设备档案属性必须是数组。")
    raw_attributes = cast(list[object], attributes_value)
    try:
        attributes = tuple(
            HardwareAttribute(
                key=_required_string(_strict_mapping(value, "设备档案属性"), "key"),
                value=_required_scalar(_strict_mapping(value, "设备档案属性"), "value"),
                unit=_optional_string(_strict_mapping(value, "设备档案属性"), "unit"),
            )
            for value in raw_attributes
        )
        if any(set(_strict_mapping(value, "设备档案属性")) != {"key", "value", "unit"} for value in raw_attributes):
            raise RepositoryError("设备档案属性字段集合无效。")
        profile = DeviceProfile(
            profile_id=_required_string(payload, "profile_id"),
            display_name=_required_string(payload, "display_name"),
            device_model=_required_string(payload, "device_model"),
            component_type=ComponentType(_required_string(payload, "component_type")),
            attributes=attributes,
        )
    except (TypeError, ValueError):
        raise RepositoryError("设备档案字段无法通过严格校验。") from None
    if (
        profile.canonical_json != str(row["profile_json"])
        or profile.canonical_hash != str(row["profile_hash"])
        or profile.profile_id != str(row["profile_id"])
        or profile.display_name != str(row["display_name"])
        or profile.device_model != str(row["device_model"])
        or profile.component_type.value != str(row["component_type"])
    ):
        raise RepositoryError("设备档案完整性校验失败。")
    return DeviceProfileRecord(
        profile=profile,
        revision=int(row["revision"]),
        created_at=_parse_time(str(row["created_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
    )


def _purchase_goal_from_row(row: sqlite3.Row) -> PurchaseGoalRecord:
    if int(row["schema_version"]) != 1:
        raise RepositoryError("购买目标 schema 版本无效。")
    goal = _purchase_goal_from_json(str(row["goal_json"]), expected_hash=str(row["goal_hash"]))
    return PurchaseGoalRecord(
        job_id=str(row["job_id"]),
        goal_hash=str(row["goal_hash"]),
        goal=goal,
        source=str(row["source"]),
        device_profile_id=None if row["device_profile_id"] is None else str(row["device_profile_id"]),
        created_at=_parse_time(str(row["created_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
    )


def _purchase_goal_from_json(payload_json: str, *, expected_hash: str | None = None) -> PurchaseGoal:
    payload = _strict_json_object(payload_json, label="购买目标")
    expected_fields = {
        "version",
        "component_type",
        "target_quantity",
        "total_budget_min_cents",
        "total_budget_max_cents",
        "hard_constraints",
        "preferences",
        "allowed_option_kinds",
    }
    if set(payload) != expected_fields or payload.get("version") != 1:
        raise RepositoryError("购买目标版本或字段集合无效。")
    constraints_value = payload["hard_constraints"]
    preferences_value = payload["preferences"]
    option_kinds_value = payload["allowed_option_kinds"]
    if not isinstance(constraints_value, list) or not isinstance(preferences_value, list):
        raise RepositoryError("购买目标条件和偏好必须是数组。")
    if not isinstance(option_kinds_value, list):
        raise RepositoryError("购买目标方案类型必须是数组。")
    try:
        constraints = tuple(_hardware_constraint_from_json(value) for value in cast(list[object], constraints_value))
        preferences = tuple(_hardware_preference_from_json(value) for value in cast(list[object], preferences_value))
        option_kinds = tuple(
            PurchaseOptionKind(_required_text_value(value, "购买方案类型"))
            for value in cast(list[object], option_kinds_value)
        )
        goal = PurchaseGoal(
            component_type=ComponentType(_required_string(payload, "component_type")),
            target_quantity=_required_integer(payload, "target_quantity"),
            hard_constraints=constraints,
            preferences=preferences,
            total_budget_min_cents=_optional_integer(payload, "total_budget_min_cents"),
            total_budget_max_cents=_optional_integer(payload, "total_budget_max_cents"),
            allowed_option_kinds=option_kinds,
        )
    except (TypeError, ValueError):
        raise RepositoryError("购买目标字段无法通过严格校验。") from None
    if goal.canonical_json != payload_json or (expected_hash is not None and goal.canonical_hash != expected_hash):
        raise RepositoryError("购买目标完整性校验失败。")
    return goal


def _research_draft_from_row(row: sqlite3.Row) -> ResearchDraftRecord:
    goal = _purchase_goal_from_json(str(row["purchase_goal_json"]))
    if goal.component_type.value != str(row["component_type"]):
        raise RepositoryError("研究草稿部件类型与购买目标不一致。")
    return ResearchDraftRecord(
        draft_id=str(row["draft_id"]),
        request_text=str(row["request_text"]),
        explicit_keyword=None if row["explicit_keyword"] is None else str(row["explicit_keyword"]),
        component_type=ComponentType(str(row["component_type"])),
        purchase_goal=goal,
        device_profile_id=None if row["device_profile_id"] is None else str(row["device_profile_id"]),
        state=str(row["state"]),
        attempt_count=int(row["attempt_count"]),
        accepted_count=int(row["accepted_count"]),
        created_at=_parse_time(str(row["created_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
        expires_at=_parse_time(str(row["expires_at"])),
        job_id=None if row["job_id"] is None else str(row["job_id"]),
    )


def _query_probe_from_row(row: sqlite3.Row) -> QueryProbeRecord:
    snapshot = None
    if row["parsed_snapshot_json"] is not None:
        snapshot = _strict_json_object(str(row["parsed_snapshot_json"]), label="关键词预览快照")
    return QueryProbeRecord(
        probe_id=int(row["probe_id"]),
        draft_id=str(row["draft_id"]),
        attempt_number=int(row["attempt_number"]),
        keyword=str(row["keyword"]),
        status=str(row["status"]),
        content_fingerprint=(None if row["content_fingerprint"] is None else str(row["content_fingerprint"])),
        raw_item_count=int(row["raw_item_count"]),
        strong_match_count=int(row["strong_match_count"]),
        uncertain_count=int(row["uncertain_count"]),
        conflict_count=int(row["conflict_count"]),
        decision_reason=None if row["decision_reason"] is None else str(row["decision_reason"]),
        source=None if row["source"] is None else str(row["source"]),
        parsed_snapshot=snapshot,
        started_at=_parse_optional_time(row["started_at"]),
        fetched_at=_parse_optional_time(row["fetched_at"]),
        finished_at=_parse_optional_time(row["finished_at"]),
        promoted_query_id=None if row["promoted_query_id"] is None else int(row["promoted_query_id"]),
        promoted_page_id=None if row["promoted_page_id"] is None else int(row["promoted_page_id"]),
    )


def _canonical_snapshot_json(snapshot: Mapping[str, object]) -> str:
    snapshot_dict = dict(snapshot)
    try:
        payload = json.dumps(snapshot_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise RepositoryError("关键词预览快照不是有效 JSON 数据。") from None
    restored = _strict_json_object(payload, label="关键词预览快照")
    if restored != snapshot_dict:
        raise RepositoryError("关键词预览快照无法无损规范化。")
    return payload


def _hardware_constraint_from_json(value: object) -> HardwareConstraint:
    payload = _strict_mapping(value, "购买目标硬条件")
    if set(payload) != {"key", "operator", "value", "unit"}:
        raise RepositoryError("购买目标硬条件字段集合无效。")
    return HardwareConstraint(
        key=_required_string(payload, "key"),
        operator=ConstraintOperator(_required_string(payload, "operator")),
        value=_constraint_value(payload["value"]),
        unit=_optional_string(payload, "unit"),
    )


def _hardware_preference_from_json(value: object) -> HardwarePreference:
    payload = _strict_mapping(value, "购买目标偏好")
    if set(payload) != {"key", "desired_value", "strength", "max_premium_cents"}:
        raise RepositoryError("购买目标偏好字段集合无效。")
    return HardwarePreference(
        key=_required_string(payload, "key"),
        desired_value=_constraint_value(payload["desired_value"]),
        strength=PreferenceStrength(_required_string(payload, "strength")),
        max_premium_cents=_optional_integer(payload, "max_premium_cents"),
    )


def _strict_mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RepositoryError(f"{label}必须是 JSON 对象。")
    mapping = cast(dict[object, object], value)
    if not all(isinstance(key, str) for key in mapping):
        raise RepositoryError(f"{label}包含无效字段名。")
    return cast(dict[str, object], mapping)


def _required_string(payload: dict[str, object], field: str) -> str:
    value = payload[field]
    if not isinstance(value, str) or not value:
        raise RepositoryError(f"字段 {field} 必须是非空文本。")
    return value


def _required_text_value(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise RepositoryError(f"{label}必须是非空文本。")
    return value


def _optional_string(payload: dict[str, object], field: str) -> str | None:
    value = payload[field]
    if value is None:
        return None
    if not isinstance(value, str):
        raise RepositoryError(f"字段 {field} 必须是文本或 null。")
    return value


def _required_integer(payload: dict[str, object], field: str) -> int:
    value = payload[field]
    if type(value) is not int:
        raise RepositoryError(f"字段 {field} 必须是整数。")
    return value


def _optional_integer(payload: dict[str, object], field: str) -> int | None:
    value = payload[field]
    if value is None:
        return None
    if type(value) is not int:
        raise RepositoryError(f"字段 {field} 必须是整数或 null。")
    return value


def _required_scalar(payload: dict[str, object], field: str) -> str | int | float | bool:
    return _scalar_value(payload[field])


def _scalar_value(value: object) -> str | int | float | bool:
    if type(value) not in {str, int, float, bool}:
        raise RepositoryError("硬件属性值必须是文本、数字或布尔值。")
    return cast(str | int | float | bool, value)


def _constraint_value(value: object) -> str | int | float | bool | tuple[str | int | float | bool, ...]:
    if isinstance(value, list):
        return tuple(_scalar_value(item) for item in cast(list[object], value))
    return _scalar_value(value)


def _require_device_profile(value: object) -> DeviceProfile:
    if not isinstance(value, DeviceProfile):
        raise RepositoryError("设备档案类型无效。")
    return value


def _require_purchase_goal(value: object) -> PurchaseGoal:
    if not isinstance(value, PurchaseGoal):
        raise RepositoryError("购买目标类型无效。")
    return value


def _selection_profile_from_row(row: sqlite3.Row) -> SelectionProfileRecord:
    try:
        payload: object = json.loads(str(row["profile_json"]))
    except (json.JSONDecodeError, TypeError):
        raise RepositoryError("筛选档案不是有效 JSON。") from None
    if not isinstance(payload, dict):
        raise RepositoryError("筛选档案必须是 JSON 对象。")
    mapping = cast(dict[object, object], payload)
    if not all(isinstance(key, str) for key in mapping):
        raise RepositoryError("筛选档案包含无效字段名。")
    values = cast(dict[str, object], mapping)
    expected_fields = {
        "version",
        "min_price_cents",
        "max_price_cents",
        "condition_terms",
        "defect_terms",
        "accepted_credit_levels",
        "gift_terms",
    }
    if set(values) != expected_fields or values.get("version") != 1:
        raise RepositoryError("筛选档案版本或字段集合无效。")
    try:
        profile = SelectionProfile.from_explicit(
            min_price_cents=_optional_profile_integer(values, "min_price_cents"),
            max_price_cents=_optional_profile_integer(values, "max_price_cents"),
            condition_terms=_profile_text_sequence(values, "condition_terms"),
            defect_terms=_profile_text_sequence(values, "defect_terms"),
            accepted_credit_levels=tuple(
                PublicCreditLevel(value) for value in _profile_text_sequence(values, "accepted_credit_levels")
            ),
            gift_terms=_profile_text_sequence(values, "gift_terms"),
        )
    except (TypeError, ValueError):
        raise RepositoryError("筛选档案字段无法通过严格校验。") from None
    if profile.canonical_json != str(row["profile_json"]) or profile.canonical_hash != str(row["profile_hash"]):
        raise RepositoryError("筛选档案完整性校验失败。")
    return SelectionProfileRecord(
        job_id=str(row["job_id"]),
        revision=int(row["revision"]),
        profile_hash=str(row["profile_hash"]),
        profile=profile,
        source=str(row["source"]),
        created_at=_parse_time(str(row["created_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
    )


def _optional_profile_integer(payload: dict[str, object], field: str) -> int | None:
    value = payload[field]
    if value is None:
        return None
    if type(value) is not int:
        raise RepositoryError("筛选档案价格字段无效。")
    return value


def _profile_text_sequence(payload: dict[str, object], field: str) -> tuple[str, ...]:
    value = payload[field]
    if not isinstance(value, list):
        raise RepositoryError("筛选档案词组字段无效。")
    raw_values = cast(list[object], value)
    if not all(isinstance(item, str) and item for item in raw_values):
        raise RepositoryError("筛选档案词组必须全部为非空文本。")
    return tuple(cast(str, item) for item in raw_values)


def _require_selection_profile(value: object) -> SelectionProfile:
    if not isinstance(value, SelectionProfile):
        raise RepositoryError("筛选档案类型无效。")
    return value


def _apply_selection_profile_to_items(
    connection: sqlite3.Connection,
    job_id: str,
    request: ResearchRequest,
    profile: SelectionProfile,
    product_context: ProductContext,
    *,
    profile_revision: int,
    profile_source: str,
    succeeded_refresh_only: bool = False,
) -> int:
    refresh_filter = " AND effective.refresh_attempt_id IS NOT NULL" if succeeded_refresh_only else ""
    rows = tuple(
        connection.execute(
            f"""
            WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE},
                 {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT
                item.item_id, item.relevance, item.exclusion_reason, item.detail_status,
                item.detail_selected, item.detail_selection_reason, item.detail_priority,
                item.selection_evidence_json, item.detail_signals_json,
                item.score, item.rank_position, item.first_seen_at,
                snapshot.title, snapshot.price_cents, snapshot.original_price_cents,
                snapshot.region, snapshot.thumbnail_url, snapshot.list_position,
                snapshot.list_snapshot_json,
                detail.detail_id, detail.title AS detail_title,
                detail.price_cents AS detail_price_cents,
                detail.description AS detail_description,
                detail.condition_text AS detail_condition_text,
                effective.effective_title, effective.effective_price_cents,
                effective.effective_availability_status
            FROM research_item item
            LEFT JOIN latest_item_snapshot_evidence snapshot
              ON snapshot.job_id = item.job_id AND snapshot.item_id = item.item_id
            LEFT JOIN item_detail detail
              ON detail.job_id = item.job_id AND detail.item_id = item.item_id
            LEFT JOIN effective_item_values effective
              ON effective.job_id = item.job_id AND effective.item_id = item.item_id
            WHERE item.job_id = ?1{refresh_filter}
            ORDER BY item.first_seen_at, item.item_id
            """,
            (job_id,),
        )
    )
    changed_count = 0
    for row in rows:
        raw_snapshot = row["list_snapshot_json"]
        snapshot = _json_object("{}" if raw_snapshot is None else str(raw_snapshot))
        item = ParsedSearchItem(
            item_id=str(row["item_id"]),
            title=None if row["title"] is None else str(row["title"]),
            price_cents=None if row["price_cents"] is None else int(row["price_cents"]),
            original_price_cents=(None if row["original_price_cents"] is None else int(row["original_price_cents"])),
            region=None if row["region"] is None else str(row["region"]),
            thumbnail_url=None if row["thumbnail_url"] is None else str(row["thumbnail_url"]),
            raw_position=1 if row["list_position"] is None else int(row["list_position"]),
            first_position=1,
            list_snapshot=snapshot,
        )
        effective_item = ParsedSearchItem(
            item_id=item.item_id,
            title=(item.title if row["effective_title"] is None else str(row["effective_title"])),
            price_cents=(
                item.price_cents if row["effective_price_cents"] is None else int(row["effective_price_cents"])
            ),
            original_price_cents=item.original_price_cents,
            region=item.region,
            thumbnail_url=item.thumbnail_url,
            raw_position=item.raw_position,
            first_position=item.first_position,
            list_snapshot=item.list_snapshot,
        )
        list_decision = classify_search_item(
            item,
            target_model=request.original_keyword,
            exclude_terms=request.exclude_terms,
        )
        detail_decision = None
        if row["detail_id"] is not None:
            detail_decision = classify_item_detail_fields(
                title=_optional_database_text(row["effective_title"]),
                condition_text=_optional_database_text(row["detail_condition_text"]),
                description=_optional_database_text(row["detail_description"]),
                target_model=request.original_keyword,
                exclude_terms=request.exclude_terms,
            )
        classification = detail_decision or list_decision
        evaluation = evaluate_list_candidate(
            effective_item,
            classification.relevance,
            profile,
            product_context=product_context,
        )
        current_status = str(row["detail_status"])
        selected = evaluation.selected
        reason = evaluation.reason
        priority = int(evaluation.priority)
        selection_evidence: dict[str, object] = {
            "profile_hash": profile.canonical_hash,
            "profile_revision": profile_revision,
            "profile_source": profile_source,
            "classification_policy_version": POLICY_VERSION,
            "selected": selected,
            "priority": priority,
            "reason": reason,
            "evidence": list(evaluation.evidence),
            "list_classification": _classification_evidence(list_decision),
            "detail_classification": (None if detail_decision is None else _classification_evidence(detail_decision)),
        }
        if selected and current_status == "succeeded":
            hard_eligibility = evaluate_hard_eligibility(
                profile=profile,
                profile_revision=profile_revision,
                relevance=classification.relevance.value,
                detail_status=current_status,
                detail_selected=True,
                availability_status=(
                    "unknown"
                    if row["effective_availability_status"] is None
                    else str(row["effective_availability_status"])
                ),
                price_cents=(None if row["effective_price_cents"] is None else int(row["effective_price_cents"])),
                selection_evidence=selection_evidence,
                detail_signals=_json_object(str(row["detail_signals_json"])),
            )
            selection_evidence["hard_eligibility"] = {
                "eligible": hard_eligibility.eligible,
                "evidence_valid": hard_eligibility.evidence_valid,
                "reason": hard_eligibility.reason,
                "evidence": list(hard_eligibility.evidence),
            }
            if not hard_eligibility.eligible:
                selected = False
                reason = hard_eligibility.reason
                priority = int(SelectionPriority.EXCLUDED)
        if current_status in {"pending", "not_applicable"}:
            detail_status = "pending" if selected else "not_applicable"
        else:
            detail_status = current_status
        selection_evidence.update(
            {
                "selected": selected,
                "priority": priority,
                "reason": reason,
            }
        )
        serialized_evidence = json.dumps(
            selection_evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        exclusion_reason = classification.exclusion_reason if classification.relevance.value == "excluded" else None
        current_values = (
            str(row["relevance"]),
            None if row["exclusion_reason"] is None else str(row["exclusion_reason"]),
            int(row["detail_selected"]),
            str(row["detail_selection_reason"]),
            int(row["detail_priority"]),
            str(row["selection_evidence_json"]),
            current_status,
        )
        updated_values = (
            classification.relevance.value,
            exclusion_reason,
            int(selected),
            reason,
            priority,
            serialized_evidence,
            detail_status,
        )
        if current_values == updated_values:
            continue
        cursor = connection.execute(
            """
            UPDATE research_item
            SET relevance = ?, exclusion_reason = ?, detail_selected = ?,
                detail_selection_reason = ?, detail_priority = ?,
                selection_evidence_json = ?, detail_status = ?,
                score = NULL, rank_position = NULL
            WHERE job_id = ? AND item_id = ?
            """,
            (
                classification.relevance.value,
                exclusion_reason,
                int(selected),
                reason,
                priority,
                serialized_evidence,
                detail_status,
                job_id,
                str(row["item_id"]),
            ),
        )
        if cursor.rowcount != 1:
            raise RepositoryError("筛选档案重分类期间候选状态发生变化。")
        changed_count += cursor.rowcount
    return changed_count + _refresh_query_relevant_counts(connection, job_id)


def _classification_evidence(decision: ClassificationDecision) -> dict[str, object]:
    return {
        "relevance": decision.relevance.value,
        "exclusion_reason": decision.exclusion_reason,
        "evidence": list(decision.evidence),
        "policy_version": decision.policy_version,
    }


def _refresh_query_relevant_counts(connection: sqlite3.Connection, job_id: str) -> int:
    rows = tuple(
        connection.execute(
            """
            SELECT query.query_id, query.revision, query.relevant_item_count,
                   count(CASE WHEN item.relevance = 'relevant' THEN 1 END) AS final_relevant_count
            FROM query_variant query
            LEFT JOIN query_item relation
              ON relation.query_id = query.query_id AND relation.job_id = query.job_id
            LEFT JOIN research_item item
              ON item.job_id = relation.job_id AND item.item_id = relation.item_id
            WHERE query.job_id = ?
            GROUP BY query.query_id, query.revision, query.relevant_item_count
            """,
            (job_id,),
        )
    )
    changed_count = 0
    for row in rows:
        final_count = int(row["final_relevant_count"])
        if final_count == int(row["relevant_item_count"]):
            continue
        cursor = connection.execute(
            """
            UPDATE query_variant
            SET relevant_item_count = ?, revision = revision + 1
            WHERE query_id = ? AND job_id = ? AND revision = ?
            """,
            (final_count, int(row["query_id"]), job_id, int(row["revision"])),
        )
        if cursor.rowcount != 1:
            raise RepositoryError("筛选档案重分类更新关键词计数时检查点已变化。")
        changed_count += cursor.rowcount
    return changed_count


def _recompute_existing_detail_signals(
    connection: sqlite3.Connection,
    job_id: str,
    profile: SelectionProfile,
    product_context: ProductContext,
    *,
    profile_revision: int,
    profile_source: str,
    computed_at: str,
    succeeded_refresh_only: bool = False,
) -> int:
    effective_cte = f"WITH {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}" if succeeded_refresh_only else ""
    title_expression = "effective.effective_title" if succeeded_refresh_only else "detail.title"
    effective_join = (
        "JOIN effective_item_values effective ON effective.job_id = item.job_id AND effective.item_id = item.item_id"
        if succeeded_refresh_only
        else ""
    )
    refresh_filter = " AND effective.refresh_attempt_id IS NOT NULL" if succeeded_refresh_only else ""
    rows = tuple(
        connection.execute(
            f"""
            {effective_cte}
            SELECT
                item.item_id, item.detail_signals_json,
                {title_expression} AS title,
                detail.description, detail.condition_text,
                detail.detail_snapshot_json
            FROM research_item item
            JOIN item_detail detail
              ON detail.job_id = item.job_id AND detail.item_id = item.item_id
            {effective_join}
            WHERE item.job_id = ?1{refresh_filter}
            ORDER BY item.first_seen_at, item.item_id
            """,
            (job_id,),
        )
    )
    changed_count = 0
    for row in rows:
        existing = _json_object(str(row["detail_signals_json"]))
        signals = extract_detail_signals(
            _optional_database_text(row["title"]),
            _optional_database_text(row["description"]),
            _optional_database_text(row["condition_text"]),
            _detail_seller_metrics("{}" if row["detail_snapshot_json"] is None else str(row["detail_snapshot_json"])),
            profile,
            product_context=product_context,
        )
        preserved_payload: dict[str, object] | None = None
        existing_source = existing.get("calculation_source")
        existing_computed_at = existing.get("computed_at")
        if (
            existing.get("profile_hash") == profile.canonical_hash
            and existing.get("profile_revision") == profile_revision
            and existing.get("profile_source") == profile_source
            and type(existing_computed_at) is str
        ):
            if existing_source == "detail_capture":
                preserved_payload = serialize_detail_signals(
                    signals,
                    profile=profile,
                    profile_revision=profile_revision,
                    profile_source=profile_source,
                    calculation_source="detail_capture",
                    computed_at=existing_computed_at,
                )
            elif existing_source == "local_profile_recompute":
                preserved_payload = serialize_detail_signals(
                    signals,
                    profile=profile,
                    profile_revision=profile_revision,
                    profile_source=profile_source,
                    calculation_source="local_profile_recompute",
                    computed_at=existing_computed_at,
                )
        if preserved_payload == existing:
            continue
        payload = serialize_detail_signals(
            signals,
            profile=profile,
            profile_revision=profile_revision,
            profile_source=profile_source,
            calculation_source="local_profile_recompute",
            computed_at=computed_at,
        )
        cursor = connection.execute(
            """
            UPDATE research_item
            SET detail_signals_json = ?
            WHERE job_id = ? AND item_id = ?
            """,
            (
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                job_id,
                str(row["item_id"]),
            ),
        )
        if cursor.rowcount != 1:
            raise RepositoryError("详情信号本地重算失败。")
        changed_count += cursor.rowcount
    return changed_count


def _detail_seller_metrics(snapshot_json: str) -> dict[str, object] | None:
    snapshot = _json_object(snapshot_json)
    seller = snapshot.get("seller")
    if not isinstance(seller, dict):
        return None
    seller_mapping = cast(dict[object, object], seller)
    metrics = seller_mapping.get("public_metrics")
    if not isinstance(metrics, dict):
        return None
    metrics_mapping = cast(dict[object, object], metrics)
    if not all(isinstance(key, str) for key in metrics_mapping):
        return None
    return cast(dict[str, object], metrics_mapping)


def _optional_database_text(value: object) -> str | None:
    return None if value is None else str(value)


def _json_object(payload_json: str) -> dict[str, object]:
    try:
        payload: object = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    mapping = cast(dict[object, object], payload)
    if not all(isinstance(key, str) for key in mapping):
        return {}
    return cast(dict[str, object], mapping)


def _strict_json_object(payload_json: str, *, label: str) -> dict[str, object]:
    try:
        payload: object = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        raise RepositoryError(f"{label}不是有效 JSON。") from None
    if not isinstance(payload, dict):
        raise RepositoryError(f"{label}必须是 JSON 对象。")
    mapping = cast(dict[object, object], payload)
    if not all(isinstance(key, str) for key in mapping):
        raise RepositoryError(f"{label}包含无效字段名。")
    return cast(dict[str, object], mapping)


def _request_from_json(payload_json: str, *, expected_original_keyword: str) -> ResearchRequest:
    try:
        raw_payload: object = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        raise RepositoryError("研究任务条件不是有效 JSON。") from None
    if not isinstance(raw_payload, dict):
        raise RepositoryError("研究任务条件必须是 JSON 对象。")
    object_mapping = cast(dict[object, object], raw_payload)
    if not all(isinstance(key, str) for key in object_mapping):
        raise RepositoryError("研究任务条件包含无效字段名。")
    payload = cast(dict[str, object], object_mapping)
    expected_fields = {
        "version",
        "original_keyword",
        "alias_keyword",
        "requirement",
        "min_price_cents",
        "max_price_cents",
        "region",
        "condition_terms",
        "include_terms",
        "exclude_terms",
    }
    if set(payload) != expected_fields or type(payload.get("version")) is not int or payload["version"] != 1:
        raise RepositoryError("研究任务条件版本或字段集合无效。")

    original_keyword = _required_string_field(payload, "original_keyword")
    if original_keyword != expected_original_keyword:
        raise RepositoryError("研究任务原始关键词与持久条件不一致。")
    request = ResearchRequest(
        original_keyword=original_keyword,
        alias_keyword=_optional_string_field(payload, "alias_keyword"),
        requirement=_required_string_field(payload, "requirement", allow_empty=True),
        min_price_cents=_optional_integer_field(payload, "min_price_cents"),
        max_price_cents=_optional_integer_field(payload, "max_price_cents"),
        region=_optional_string_field(payload, "region"),
        condition_terms=_string_tuple_field(payload, "condition_terms"),
        include_terms=_string_tuple_field(payload, "include_terms"),
        exclude_terms=_string_tuple_field(payload, "exclude_terms"),
    )
    return request


def _required_string_field(
    payload: dict[str, object],
    field: str,
    *,
    allow_empty: bool = False,
) -> str:
    value = payload[field]
    if not isinstance(value, str) or not allow_empty and not value:
        raise RepositoryError("研究任务条件包含无效文本字段。")
    return value


def _optional_string_field(payload: dict[str, object], field: str) -> str | None:
    value = payload[field]
    if value is None:
        return None
    if not isinstance(value, str):
        raise RepositoryError("研究任务条件包含无效可选文本字段。")
    return value


def _optional_integer_field(payload: dict[str, object], field: str) -> int | None:
    value = payload[field]
    if value is None:
        return None
    if type(value) is not int:
        raise RepositoryError("研究任务条件包含无效价格字段。")
    return value


def _string_tuple_field(payload: dict[str, object], field: str) -> tuple[str, ...]:
    value = payload[field]
    if not isinstance(value, list):
        raise RepositoryError("研究任务条件包含无效词组字段。")
    raw_values = cast(list[object], value)
    if not all(isinstance(item, str) and item for item in raw_values):
        raise RepositoryError("研究任务条件词组必须全部为非空文本。")
    return tuple(cast(str, item) for item in raw_values)


def _job_from_row(row: sqlite3.Row) -> JobRecord:
    try:
        workflow_version = int(row["workflow_version"])
    except IndexError:
        workflow_version = 1
    return JobRecord(
        job_id=str(row["job_id"]),
        normalized_request_hash=str(row["normalized_request_hash"]),
        original_keyword=str(row["original_keyword"]),
        revision=int(row["revision"]),
        analysis_version=int(row["analysis_version"]),
        analysis_revision=int(row["analysis_revision"]),
        workflow_version=workflow_version,
        state=TaskState(str(row["state"])),
        coverage_state=str(row["coverage_state"]),
        cache_reused=bool(row["cache_reused"]),
        cancel_requested=bool(row["cancel_requested"]),
        created_at=_parse_time(str(row["created_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
        started_at=_parse_optional_time(row["started_at"]),
        finished_at=_parse_optional_time(row["finished_at"]),
        resume_at=_parse_optional_time(row["resume_at"]),
        pause_reason=None if row["pause_reason"] is None else str(row["pause_reason"]),
        coverage_conclusion=(None if row["coverage_conclusion"] is None else str(row["coverage_conclusion"])),
        blocked_from_state=(None if row["blocked_from_state"] is None else TaskState(str(row["blocked_from_state"]))),
    )


def _query_from_row(row: sqlite3.Row) -> QueryCheckpoint:
    stop_reason = None if row["stop_reason"] is None else StopReason(str(row["stop_reason"]))
    return QueryCheckpoint(
        query_id=int(row["query_id"]),
        job_id=str(row["job_id"]),
        revision=int(row["revision"]),
        position=int(row["position"]),
        keyword=str(row["keyword"]),
        state=str(row["state"]),
        coverage_state=str(row["coverage_state"]),
        page_count=int(row["page_count"]),
        raw_item_count=int(row["raw_item_count"]),
        unique_item_count=int(row["unique_item_count"]),
        relevant_item_count=int(row["relevant_item_count"]),
        stop_reason=stop_reason,
    )


def _candidate_from_row(row: sqlite3.Row) -> CandidateRecord:
    return CandidateRecord(
        job_id=str(row["job_id"]),
        item_id=str(row["item_id"]),
        title=None if row["compact_title"] is None else str(row["compact_title"]),
        price_cents=None if row["compact_price_cents"] is None else int(row["compact_price_cents"]),
        relevance=str(row["relevance"]),
        exclusion_reason=None if row["exclusion_reason"] is None else str(row["exclusion_reason"]),
        detail_status=str(row["detail_status"]),
        score=None if row["score"] is None else float(row["score"]),
        rank_position=None if row["rank_position"] is None else int(row["rank_position"]),
        first_seen_at=_parse_time(str(row["first_seen_at"])),
        last_seen_at=_parse_time(str(row["last_seen_at"])),
    )


def _candidate_scan_from_row(row: sqlite3.Row) -> CandidateScanRecord:
    return CandidateScanRecord(
        job_id=str(row["job_id"]),
        snapshot_revision=int(row["snapshot_revision"]),
        expected_total=int(row["expected_total"]),
        processed_unique=int(row["processed_unique"]),
        page_count=int(row["page_count"]),
        next_cursor=None if row["next_cursor"] is None else str(row["next_cursor"]),
        complete=bool(row["complete"]),
        started_at=_parse_time(str(row["started_at"])),
        updated_at=_parse_time(str(row["updated_at"])),
        completed_at=_parse_optional_time(row["completed_at"]),
        shortlist_bound_at=_parse_optional_time(row["shortlist_bound_at"]),
    )


def _encode_cursor(scope: str, *parts: str) -> str:
    payload = json.dumps({"v": 1, "scope": scope, "parts": parts}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _job_state_snapshot_digest(
    connection: sqlite3.Connection,
    *,
    where: Sequence[str],
    parameters: Sequence[object],
) -> str:
    digest = sha256()
    for row in connection.execute(
        f"SELECT job_id, state FROM research_job WHERE {' AND '.join(where)} ORDER BY job_id",
        tuple(parameters),
    ):
        payload = json.dumps(
            (str(row["job_id"]), str(row["state"])),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        digest.update(payload)
        digest.update(b"\n")
    return digest.hexdigest()


def _decode_cursor(cursor: str, expected_scope: str, *, expected_parts: int) -> tuple[str, ...]:
    if not cursor or len(cursor) > 512:
        raise RepositoryError("分页游标无效。")
    try:
        padding = "=" * (-len(cursor) % 4)
        decoded = cast(
            object,
            json.loads(base64.b64decode(cursor + padding, altchars=b"-_", validate=True)),
        )
        if not isinstance(decoded, dict):
            raise ValueError
        payload = cast(dict[object, object], decoded)
        if payload.get("v") != 1 or payload.get("scope") != expected_scope:
            raise ValueError
        raw_parts = payload.get("parts")
        if not isinstance(raw_parts, list):
            raise ValueError
        parts = cast(list[object], raw_parts)
        if len(parts) != expected_parts or not all(isinstance(part, str) for part in parts):
            raise ValueError
        return tuple(cast(str, part) for part in parts)
    except Exception:
        raise RepositoryError("分页游标无效或不属于当前查询。") from None


def _validate_limit(limit: int) -> None:
    if not 1 <= limit <= 50:
        raise RepositoryError("分页大小必须在 1 到 50 之间。")


def _validate_text(
    value: str | None,
    label: str,
    max_length: int,
    *,
    required: bool = False,
    allow_blank: bool = False,
) -> None:
    if value is None:
        if required:
            raise RepositoryError(f"{label}不能为空。")
        return
    if not allow_blank and not value.strip():
        raise RepositoryError(f"{label}不能为空。")
    if len(value) > max_length:
        raise RepositoryError(f"{label}长度超过限制。")


def _validate_terms(values: tuple[str, ...], label: str, max_items: int) -> None:
    if len(values) > max_items:
        raise RepositoryError(f"{label}数量超过限制。")
    if any(not value.strip() or len(value) > 40 for value in values):
        raise RepositoryError(f"{label}包含空值或超长内容。")


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _normalize_optional_text(value: str | None) -> str | None:
    return None if value is None else _normalize_text(value)


def _ensure_utc(value: datetime | None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise RepositoryError("时间必须包含时区。")
    return current.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _format_optional_time(value: datetime | None) -> str | None:
    return None if value is None else _format_time(_ensure_utc(value))


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _parse_optional_time(value: object) -> datetime | None:
    return None if value is None else _parse_time(str(value))
