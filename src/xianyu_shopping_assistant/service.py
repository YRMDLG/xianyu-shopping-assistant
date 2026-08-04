from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol, cast
from urllib.parse import urlsplit

from PIL import Image, UnidentifiedImageError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from xianyu_shopping_assistant.analysis import (
    FRONTIER_CANDIDATE_LIMIT,
    AnalysisError,
    CandidateAnalysis,
    ResearchAnalyzer,
    ResearchReport,
    calculate_price_statistics,
    select_candidate_frontier,
)
from xianyu_shopping_assistant.config import ALLOWED_IMAGE_HOSTS, DEFAULT_SAFETY_POLICY
from xianyu_shopping_assistant.details import ClassificationDecision, classify_search_item
from xianyu_shopping_assistant.effective_values import JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE
from xianyu_shopping_assistant.enrichment import CandidateScanIncompleteError, EnrichmentError
from xianyu_shopping_assistant.export import DatasetExporter, ExportError, ExportFormat
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, ErrorEnvelope, TaskState, ToolError
from xianyu_shopping_assistant.purchase import (
    ComponentType,
    ConstraintOperator,
    ConstraintValue,
    DeviceProfile,
    HardwareAttribute,
    HardwareConstraint,
    HardwarePreference,
    PreferenceStrength,
    PurchaseGoal,
    PurchaseOptionKind,
    PurchaseOptionStatus,
)
from xianyu_shopping_assistant.registry import (
    MAX_TOOL_ATTACHMENT_BYTES,
    BinaryAttachment,
    RichToolResult,
    ToolHandler,
    ToolRegistry,
)
from xianyu_shopping_assistant.repository import (
    CandidateRecord,
    CandidateScanRecord,
    CandidateSnapshotChangedError,
    DeviceProfileRecord,
    JobRecord,
    Page,
    PurchaseGoalRecord,
    PurchaseOptionRecord,
    QueryCheckpoint,
    QueryProbeRecord,
    RepositoryError,
    ResearchDraftRecord,
    ResearchRepository,
    ResearchRequest,
    SelectionProfileRecord,
)
from xianyu_shopping_assistant.safety import (
    NavigationKind,
    RiskPausedError,
    SafetyError,
    SafetyRepository,
)
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.selection import (
    ListCandidateDetailRank,
    ListCandidateEvaluation,
    ProductContext,
    PublicCreditLevel,
    SelectionProfile,
    evaluate_list_candidate,
    rank_list_candidate_for_detail,
)
from xianyu_shopping_assistant.session import (
    LoginBusyError,
    LoginOpenResult,
    LoginState,
    SessionError,
    SessionStateError,
)
from xianyu_shopping_assistant.snapshot_evidence import JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE
from xianyu_shopping_assistant.text_matching import normalize_rich_title_text

_JOB_ID_PATTERN: Final = r"^[0-9a-f]{32}$"
_CANDIDATE_ID_PATTERN: Final = r"^[A-Za-z0-9_-]{1,128}$"
_CURSOR_PATTERN: Final = r"^[A-Za-z0-9_-]{1,512}$"
_CANDIDATE_ID_RE: Final = re.compile(_CANDIDATE_ID_PATTERN)
_CACHED_IMAGE_NAME_RE: Final = re.compile(r"^[0-9a-f]{64}\.jpg$")
_MAX_SQLITE_INTEGER: Final = 9_223_372_036_854_775_807
_MAX_DETAIL_IMAGE_URLS: Final = 100
_MAX_LIST_EXCERPT_LENGTH: Final = 300
_MAX_SAFE_IMAGE_URL_LENGTH: Final = 4096
_PROVISIONAL_PREVIEW_MINIMUM_DETAILS: Final = 8
_PROVISIONAL_PREVIEW_TARGET_DETAILS: Final = 10
_PROVISIONAL_PREVIEW_READY_CANDIDATES: Final = 3
_FIRST_PAGE_LIMITATIONS: Final = (
    "仅覆盖原始关键词第一页",
    "尚未核验详情中的成色与芝麻信用",
    "该快照不是购买推荐",
)
_PUBLIC_CREDIT_METRIC_KEY: Final = "public_credit_level"
_PUBLIC_CREDIT_METRIC_ALIASES: Final = (
    "zhima_level",
    "zhimaLevel",
    "seller_credit_level",
    "sellerCreditLevel",
    "credit_level",
    "creditLevel",
)
_PUBLIC_CREDIT_LEVEL_PATTERN: Final = re.compile(
    r"(?:(?:芝麻|卖家)?信用(?:等级)?[:：]?)?(极好|优秀|良好|中等|一般|较差)(?:信用)?"
)
_TERMINAL_STATES: Final = frozenset(
    {TaskState.COMPLETED.value, TaskState.PARTIAL.value, TaskState.FAILED.value, TaskState.CANCELLED.value}
)
_PROGRESS_WAITABLE_STATES: Final = frozenset(
    {
        TaskState.QUEUED,
        TaskState.COLLECTING_SEARCH,
        TaskState.COLLECTING_DETAILS,
        TaskState.WAITING_BUDGET,
        TaskState.ENRICHING,
    }
)
_RISK_EVENT_LABELS: Final = {
    "challenge": "检测到平台挑战页",
    "http_403": "目标页面返回 403",
    "http_429": "目标页面返回 429",
    "login_required": "登录态需要人工恢复",
    "business_risk": "检测到平台业务风控码",
}
_DOMAIN_ERROR_MESSAGES: Final = {
    "safety_state_unavailable": "无法读取本地安全状态，请运行诊断后重试。",
    "login_failed": "扫码登录未完成，请根据可见浏览器状态人工处理。",
    "risk_paused": "平台风险已持久暂停；请运行 doctor 并人工确认，不能自动重试。",
    "invalid_research_request": "研究条件不符合本地只读规则。",
    "research_start_failed": "研究任务无法安全创建或复用。",
    "device_profile_failed": "设备档案无法安全保存或读取。",
    "preview_unavailable": "关键词预览采集器尚未连接，请稍后重试。",
    "preview_failed": "关键词预览无法安全完成。",
    "jobs_page_invalid": "研究任务分页参数或游标无效。",
    "purchase_options_unavailable": "购买方案无法从当前本地快照安全读取。",
    "candidate_page_invalid": "候选分页参数、游标或本地快照无效。",
    "candidate_scan_incomplete": "完整候选扫描尚未形成可验证闭包。",
    "candidate_details_unavailable": "候选详情无法从当前本地分析快照安全读取。",
    "shortlist_rejected": "短名单与当前研究任务状态不一致。",
    "report_unavailable": "研究报告无法从当前本地快照安全读取。",
    "export_failed": "数据集无法写入固定导出目录。",
    "cancel_failed": "研究任务无法安全取消。",
}
_SUMMARY_EVIDENCE_KEYS: Final = frozenset(
    {
        "relevance",
        "list_title",
        "list_price_cents",
        "region",
        "title",
        "price_cents",
        "initial_detail_title",
        "initial_detail_price_cents",
        "refresh_title_applied",
        "refresh_price_applied",
        "condition_text",
        "published_at",
        "description_completeness",
        "condition_text_present",
        "interaction_metric_count",
        "published_at_present",
        "detail_image_count",
        "price_percentile",
        "price_low_outlier_threshold_cents",
        "user_requirement",
        "requirement_detail_summary",
        "preference_price_range_cents",
        "preference_price_match",
        "preference_region",
        "preference_region_match",
        "preference_condition_terms",
        "preference_condition_matches",
        "preference_include_terms",
        "preference_include_matches",
        "preference_match_ratio",
    }
)

type TaskStateValue = Literal[
    "queued",
    "collecting_search",
    "collecting_details",
    "waiting_budget",
    "awaiting_shortlist",
    "enriching",
    "completed",
    "partial",
    "paused_login",
    "paused_risk",
    "failed",
    "cancelled",
]
type EnrichmentStatusValue = Literal[
    "not_requested",
    "pending",
    "collecting",
    "succeeded",
    "failed",
    "skipped",
]
type PublicCreditLevelValue = Literal["极好", "优秀", "良好", "中等", "一般", "较差"]
type AvailabilityStatusValue = Literal["available", "unavailable", "unknown"]
type AnalysisScopeValue = Literal["final", "provisional"]
type PublicMetric = str | int | float | bool
type PriceInput = Annotated[int | float, Field(ge=0)]
type HardwareScalarInput = StrictStr | StrictInt | StrictFloat | StrictBool
type ComponentTypeValue = Literal["memory", "storage", "network_card"]
type ConstraintOperatorValue = Literal["equals", "in", "not_in", "greater_or_equal", "less_or_equal"]
type PreferenceStrengthValue = Literal["strong", "normal", "weak"]
type PurchaseOptionKindValue = Literal[
    "explicit_bundle",
    "same_listing_quantity",
    "same_seller_multiple",
    "cross_seller_match",
]
type PurchaseOptionStatusValue = Literal["complete", "conditional", "rejected"]


def _empty_task_states() -> list[TaskStateValue]:
    return []


def _empty_credit_levels() -> list[PublicCreditLevelValue]:
    return []


def _default_purchase_option_kinds() -> list[PurchaseOptionKindValue]:
    return [kind.value for kind in PurchaseOptionKind]


def _default_purchase_option_statuses() -> list[PurchaseOptionStatusValue]:
    return [PurchaseOptionStatus.COMPLETE.value, PurchaseOptionStatus.CONDITIONAL.value]


def _empty_hardware_preferences() -> list[HardwarePreferenceInput]:
    return []


class LoginSession(Protocol):
    """扫码登录服务在 MCP 层所需的最小端口。"""

    def status(self) -> LoginState: ...

    async def open_login(self, *, confirm: bool) -> LoginOpenResult: ...


class EnrichmentSubmitter(Protocol):
    """短名单本地提交端口；调用本身不访问平台。"""

    def submit_shortlist(
        self,
        job_id: str,
        *,
        seller_candidate_ids: Sequence[str],
        image_candidate_ids: Sequence[str] = (),
        availability_candidate_ids: Sequence[str] = (),
        retry_failed: bool = False,
        confirm_retry: bool = False,
    ) -> JobRecord: ...


class PreviewResearchSubmitter(Protocol):
    """关键词预览采集端口；服务层不直接持有浏览器或 worker fence。"""

    async def run_query_probe(self, draft_id: str, keyword: str) -> QueryProbeRecord: ...


class _RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class _OutputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class StatusRequest(_RequestModel):
    include_recent_events: bool = False


class ConfirmRequest(_RequestModel):
    confirm: Literal[True]


class JobRequest(_RequestModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)


class ProgressRequest(JobRequest):
    after_revision: int | None = Field(default=None, ge=0)
    wait_seconds: int | float = Field(default=0, ge=0, le=60)


class SelectionProfileInput(_RequestModel):
    min_price: PriceInput | None = None
    max_price: PriceInput | None = None
    condition_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=10,
    )
    defect_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=30,
    )
    accepted_credit_levels: list[PublicCreditLevelValue] = Field(
        default_factory=_empty_credit_levels,
        max_length=6,
    )
    gift_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=20,
    )

    @field_validator("condition_terms", "defect_terms", "gift_terms")
    @classmethod
    def require_unique_text_values(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("筛选档案中的词项不能重复")
        return values

    @field_validator("accepted_credit_levels")
    @classmethod
    def require_unique_credit_levels(
        cls,
        values: list[PublicCreditLevelValue],
    ) -> list[PublicCreditLevelValue]:
        if len(set(values)) != len(values):
            raise ValueError("筛选档案中的信用等级不能重复")
        return values

    @model_validator(mode="after")
    def require_ordered_price_range(self) -> SelectionProfileInput:
        minimum = _price_to_cents(self.min_price)
        maximum = _price_to_cents(self.max_price)
        if minimum is not None and maximum is not None and maximum < minimum:
            raise ValueError("筛选档案最高价格不能小于最低价格")
        return self


class HardwareAttributeInput(_RequestModel):
    key: str = Field(min_length=1, max_length=80)
    value: HardwareScalarInput
    unit: str | None = Field(default=None, min_length=1, max_length=20)


class HardwareConstraintInput(_RequestModel):
    key: str = Field(min_length=1, max_length=80)
    operator: ConstraintOperatorValue
    value: HardwareScalarInput | list[HardwareScalarInput]
    unit: str | None = Field(default=None, min_length=1, max_length=20)

    @field_validator("value")
    @classmethod
    def require_non_empty_constraint_values(
        cls,
        value: HardwareScalarInput | list[HardwareScalarInput],
    ) -> HardwareScalarInput | list[HardwareScalarInput]:
        if isinstance(value, list) and (not value or len(value) > 40):
            raise ValueError("硬条件值数组必须包含 1 至 40 项")
        return value


class HardwarePreferenceInput(_RequestModel):
    key: str = Field(min_length=1, max_length=80)
    desired_value: HardwareScalarInput | list[HardwareScalarInput]
    strength: PreferenceStrengthValue = "normal"
    max_premium: PriceInput | None = None

    @field_validator("desired_value")
    @classmethod
    def require_non_empty_preference_values(
        cls,
        value: HardwareScalarInput | list[HardwareScalarInput],
    ) -> HardwareScalarInput | list[HardwareScalarInput]:
        if isinstance(value, list) and (not value or len(value) > 40):
            raise ValueError("偏好值数组必须包含 1 至 40 项")
        return value


class DeviceProfileInput(_RequestModel):
    confirm: Literal[True]
    profile_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    display_name: str = Field(min_length=1, max_length=160)
    device_model: str = Field(min_length=1, max_length=160)
    component_type: ComponentTypeValue
    attributes: list[HardwareAttributeInput] = Field(min_length=1, max_length=40)

    @field_validator("attributes")
    @classmethod
    def require_unique_attribute_keys(cls, values: list[HardwareAttributeInput]) -> list[HardwareAttributeInput]:
        if len({value.key for value in values}) != len(values):
            raise ValueError("设备档案属性不能重复")
        return values


class ListDeviceProfilesRequest(_RequestModel):
    component_type: ComponentTypeValue | None = None
    limit: int = Field(default=50, ge=1, le=100)


class PurchaseGoalInput(_RequestModel):
    component_type: ComponentTypeValue
    target_quantity: int = Field(ge=1, le=8)
    total_budget_min: PriceInput | None = None
    total_budget_max: PriceInput | None = None
    hard_constraints: list[HardwareConstraintInput] = Field(min_length=1, max_length=40)
    preferences: list[HardwarePreferenceInput] = Field(default_factory=_empty_hardware_preferences, max_length=30)
    allowed_option_kinds: list[PurchaseOptionKindValue] = Field(
        default_factory=_default_purchase_option_kinds,
        min_length=1,
        max_length=4,
    )

    @field_validator("hard_constraints")
    @classmethod
    def require_unique_constraints(cls, values: list[HardwareConstraintInput]) -> list[HardwareConstraintInput]:
        identities = {(value.key, value.operator) for value in values}
        if len(identities) != len(values):
            raise ValueError("同一属性和运算符的硬条件不能重复")
        return values

    @field_validator("preferences")
    @classmethod
    def require_unique_preferences(cls, values: list[HardwarePreferenceInput]) -> list[HardwarePreferenceInput]:
        if len({value.key for value in values}) != len(values):
            raise ValueError("同一属性不能设置多个偏好")
        return values

    @field_validator("allowed_option_kinds")
    @classmethod
    def require_unique_option_kinds(cls, values: list[PurchaseOptionKindValue]) -> list[PurchaseOptionKindValue]:
        if len(set(values)) != len(values):
            raise ValueError("购买方案类型不能重复")
        return values

    @model_validator(mode="after")
    def require_ordered_budget(self) -> PurchaseGoalInput:
        if (
            self.total_budget_min is not None
            and self.total_budget_max is not None
            and Decimal(str(self.total_budget_max)) < Decimal(str(self.total_budget_min))
        ):
            raise ValueError("最高总预算不能小于最低总预算")
        return self


class PreviewResearchRequest(_RequestModel):
    draft_id: str | None = Field(default=None, pattern=_JOB_ID_PATTERN)
    request_text: str | None = Field(default=None, min_length=1, max_length=2000)
    keyword: str = Field(min_length=1, max_length=120, pattern=r"\S")
    explicit_keyword: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    device_profile_id: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$",
    )
    purchase_goal: PurchaseGoalInput | None = None

    @model_validator(mode="after")
    def require_create_or_continue_shape(self) -> PreviewResearchRequest:
        if self.draft_id is None:
            if self.request_text is None or self.purchase_goal is None:
                raise ValueError("新研究草稿必须包含自然语言需求和购买目标")
            if self.explicit_keyword is not None and self.explicit_keyword != self.keyword:
                raise ValueError("用户明确关键词必须作为第一次预览关键词")
        elif any(
            value is not None
            for value in (self.request_text, self.explicit_keyword, self.device_profile_id, self.purchase_goal)
        ):
            raise ValueError("继续研究草稿时只能提交 draft_id 和新关键词")
        return self


class ListPurchaseOptionsRequest(JobRequest):
    cursor: str | None = Field(default=None, min_length=1, max_length=512, pattern=_CURSOR_PATTERN)
    limit: int = Field(default=20, ge=1, le=20)
    statuses: list[PurchaseOptionStatusValue] = Field(
        default_factory=_default_purchase_option_statuses,
        min_length=1,
        max_length=3,
    )

    @field_validator("statuses")
    @classmethod
    def require_unique_statuses(cls, values: list[PurchaseOptionStatusValue]) -> list[PurchaseOptionStatusValue]:
        if len(set(values)) != len(values):
            raise ValueError("购买方案状态不能重复")
        return values


class StartResearchRequest(_RequestModel):
    original_keyword: str = Field(min_length=1, max_length=120)
    alias_keyword: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    requirement: str = Field(default="", max_length=1000)
    min_price: PriceInput | None = None
    max_price: PriceInput | None = None
    region: str | None = Field(default=None, max_length=80, pattern=r"\S")
    condition_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=10,
    )
    include_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=20,
    )
    exclude_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list,
        max_length=30,
    )
    selection_profile: SelectionProfileInput | None = None
    draft_id: str | None = Field(default=None, pattern=_JOB_ID_PATTERN)
    purchase_goal: PurchaseGoalInput | None = None

    @field_validator("condition_terms", "include_terms", "exclude_terms")
    @classmethod
    def require_unique_terms(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("词组不能重复")
        return values

    @model_validator(mode="after")
    def require_price_order(self) -> StartResearchRequest:
        if (
            self.min_price is not None
            and self.max_price is not None
            and Decimal(str(self.max_price)) < Decimal(str(self.min_price))
        ):
            raise ValueError("最高价格不能小于最低价格")
        if (self.draft_id is None) != (self.purchase_goal is None):
            raise ValueError("v0.2 正式任务必须同时提供 draft_id 和 purchase_goal")
        return self


class ListJobsRequest(_RequestModel):
    cursor: str | None = Field(default=None, min_length=1, max_length=512, pattern=_CURSOR_PATTERN)
    limit: int = Field(default=20, ge=1, le=50)
    states: list[TaskStateValue] = Field(default_factory=_empty_task_states, max_length=12)

    @field_validator("states")
    @classmethod
    def require_unique_states(cls, values: list[TaskStateValue]) -> list[TaskStateValue]:
        if len(set(values)) != len(values):
            raise ValueError("任务状态不能重复")
        return values


class ListCandidatesRequest(JobRequest):
    cursor: str | None = Field(default=None, min_length=1, max_length=512, pattern=_CURSOR_PATTERN)
    limit: int = Field(default=50, ge=1, le=50)
    relevance: Literal["all", "relevant", "uncertain", "excluded"] = "all"
    order_by: Literal["stable", "score_desc", "price_asc", "price_desc", "frontier"] = "stable"
    projection: Literal["summary", "scan"] = "summary"
    analysis_scope: AnalysisScopeValue = "final"

    @model_validator(mode="after")
    def validate_frontier_projection(self) -> ListCandidatesRequest:
        if self.analysis_scope == "provisional" and (
            self.cursor is not None
            or self.limit > FRONTIER_CANDIDATE_LIMIT
            or self.relevance == "excluded"
            or self.order_by != "frontier"
            or self.projection != "summary"
        ):
            raise ValueError(
                "暂定候选要求 cursor=null、limit 不超过 20、relevance 不能为 excluded、"
                "order_by=frontier 且 projection=summary"
            )
        if self.order_by == "frontier" and (
            self.cursor is not None or self.limit > FRONTIER_CANDIDATE_LIMIT or self.relevance == "excluded"
        ):
            raise ValueError("调查前沿要求 cursor=null、limit 不超过 20 且 relevance 不能为 excluded")
        if self.projection == "scan" and (self.limit != 50 or self.relevance != "all" or self.order_by != "stable"):
            raise ValueError("完整扫描要求 limit=50、relevance=all 且 order_by=stable")
        return self


class EnrichCandidatesRequest(JobRequest):
    seller_candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] = Field(
        min_length=0,
        max_length=20,
    )
    image_candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] | None = Field(
        default=None,
        min_length=0,
        max_length=10,
    )
    availability_candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] | None = Field(
        default=None,
        min_length=0,
        max_length=10,
    )
    retry_failed: bool = False
    confirm_retry: bool = False

    @field_validator("seller_candidate_ids", "image_candidate_ids", "availability_candidate_ids")
    @classmethod
    def require_unique_candidate_ids(cls, values: list[str] | None) -> list[str] | None:
        if values is not None and len(set(values)) != len(values):
            raise ValueError("候选 ID 不能重复")
        return values

    @model_validator(mode="after")
    def require_evidence_candidates_in_seller_shortlist(self) -> EnrichCandidatesRequest:
        if self.retry_failed != self.confirm_retry:
            raise ValueError("终态修复必须同时明确请求并确认")
        seller_ids = set(self.seller_candidate_ids)
        if not set(self.image_candidate_ids or ()).issubset(seller_ids):
            raise ValueError("图片候选必须是卖家候选的子集")
        if not set(self.availability_candidate_ids or ()).issubset(seller_ids):
            raise ValueError("在售刷新候选必须是卖家候选的子集")
        return self


class CandidateIdsRequest(JobRequest):
    candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] = Field(
        min_length=1,
        max_length=10,
    )
    analysis_scope: AnalysisScopeValue = "final"
    snapshot_revision: int = Field(ge=0)

    @field_validator("candidate_ids")
    @classmethod
    def require_unique_candidate_ids(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("候选 ID 不能重复")
        return values


class CandidateImagesRequest(JobRequest):
    candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] = Field(
        min_length=1,
        max_length=10,
    )
    max_images_per_candidate: int = Field(default=5, ge=1, le=5)

    @field_validator("candidate_ids")
    @classmethod
    def require_unique_candidate_ids(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("候选 ID 不能重复")
        return values


class ReportRequest(JobRequest):
    include_top_candidates: bool = True


class ExportRequest(JobRequest):
    format: Literal["jsonl", "csv"]
    include_excluded: bool = True


class CancelRequest(JobRequest):
    confirm: Literal[True]


class BudgetWindowOutput(_OutputModel):
    used: int = Field(ge=0)
    limit: int = Field(ge=0)
    resets_at: datetime | None


class StatusOutput(_OutputModel):
    login_state: Literal["unknown", "logged_out", "login_required", "logged_in"]
    risk_paused: bool
    risk_reason: str | None = None
    cache_ttl_seconds: int = Field(ge=0)
    budgets: dict[str, BudgetWindowOutput]
    active_job_count: int = Field(ge=0)
    recent_events: list[str] | None = Field(default=None, max_length=20)


class LoginOutput(_OutputModel):
    opened: bool
    login_state: Literal["login_required", "waiting_scan", "logged_in"]
    message: str


class QueryProgressOutput(_OutputModel):
    keyword: str
    position: int = Field(ge=1, le=2)
    pages: int = Field(ge=0)
    raw_items: int = Field(ge=0)
    unique_items: int = Field(ge=0)
    relevant_items: int = Field(ge=0)
    stop_reason: str | None
    coverage: Literal["not_started", "collecting", "complete", "partial"]


class ResearchCountsOutput(_OutputModel):
    raw_items: int = Field(ge=0)
    unique_items: int = Field(ge=0)
    relevant_items: int = Field(ge=0)
    uncertain_items: int = Field(ge=0)
    excluded_items: int = Field(ge=0)
    details_attempted: int = Field(ge=0)
    details_succeeded: int = Field(ge=0)
    scored_items: int = Field(ge=0)
    sellers_attempted: int = Field(ge=0)
    sellers_succeeded: int = Field(ge=0)
    images_attempted: int = Field(ge=0)
    images_succeeded: int = Field(ge=0)


class CandidateEnrichmentOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    rank: int = Field(ge=1, le=20)
    seller_requested: bool
    image_requested: bool
    seller_status: EnrichmentStatusValue
    image_status: EnrichmentStatusValue
    availability_requested: bool
    availability_status: EnrichmentStatusValue


class ResearchRequestOutput(_OutputModel):
    original_keyword: str = Field(min_length=1, max_length=120)
    alias_keyword: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    requirement: str = Field(max_length=1000)
    min_price: float | int | None = Field(default=None, ge=0)
    max_price: float | int | None = Field(default=None, ge=0)
    region: str | None = Field(default=None, max_length=80, pattern=r"\S")
    condition_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(max_length=10)
    include_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(max_length=20)
    exclude_terms: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(max_length=30)


class HardwareAttributeOutput(_OutputModel):
    key: str = Field(min_length=1, max_length=80)
    value: JsonValue
    unit: str | None = Field(default=None, max_length=20)


class DeviceProfileOutput(_OutputModel):
    profile_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    revision: int = Field(ge=1)
    profile_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    display_name: str = Field(min_length=1, max_length=160)
    device_model: str = Field(min_length=1, max_length=160)
    component_type: ComponentTypeValue
    attributes: list[HardwareAttributeOutput] = Field(min_length=1, max_length=40)
    created_at: datetime
    updated_at: datetime


class DeviceProfilePageOutput(_OutputModel):
    items: list[DeviceProfileOutput] = Field(max_length=100)
    total: int = Field(ge=0)
    truncated: bool


class HardwareConstraintOutput(_OutputModel):
    key: str = Field(min_length=1, max_length=80)
    operator: ConstraintOperatorValue
    value: JsonValue
    unit: str | None = Field(default=None, max_length=20)


class HardwarePreferenceOutput(_OutputModel):
    key: str = Field(min_length=1, max_length=80)
    desired_value: JsonValue
    strength: PreferenceStrengthValue
    max_premium: float | int | None = Field(default=None, ge=0)


class PurchaseGoalDefinitionOutput(_OutputModel):
    component_type: ComponentTypeValue
    target_quantity: int = Field(ge=1, le=8)
    total_budget_min: float | int | None = Field(default=None, ge=0)
    total_budget_max: float | int | None = Field(default=None, ge=0)
    hard_constraints: list[HardwareConstraintOutput] = Field(min_length=1, max_length=40)
    preferences: list[HardwarePreferenceOutput] = Field(max_length=30)
    allowed_option_kinds: list[PurchaseOptionKindValue] = Field(min_length=1, max_length=4)


class PurchaseGoalOutput(_OutputModel):
    goal_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: Literal["explicit", "draft"]
    device_profile_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    created_at: datetime
    updated_at: datetime
    goal: PurchaseGoalDefinitionOutput


class QueryProbeOutput(_OutputModel):
    probe_id: int = Field(ge=1)
    attempt_number: int = Field(ge=1, le=3)
    keyword: str = Field(min_length=1, max_length=120)
    status: Literal[
        "pending",
        "collecting",
        "accepted",
        "rejected",
        "partial",
        "paused_login",
        "paused_risk",
        "failed",
    ]
    raw_items: int = Field(ge=0)
    strong_matches: int = Field(ge=0)
    uncertain_items: int = Field(ge=0)
    conflict_items: int = Field(ge=0)
    decision_reason: str | None = Field(default=None, max_length=160)
    source: Literal["network_response", "dom_fallback"] | None = None
    started_at: datetime | None = None
    fetched_at: datetime | None = None
    finished_at: datetime | None = None


class ResearchCalibrationOutput(_OutputModel):
    draft_id: str = Field(pattern=_JOB_ID_PATTERN)
    state: Literal["draft", "calibrating", "ready", "needs_user_input", "started", "expired"]
    request_text: str = Field(min_length=1, max_length=2000)
    explicit_keyword: str | None = Field(default=None, min_length=1, max_length=120)
    attempt_count: int = Field(ge=0, le=3)
    accepted_count: int = Field(ge=0, le=2)
    remaining_attempts: int = Field(ge=0, le=3)
    remaining_keyword_slots: int = Field(ge=0, le=2)
    probes: list[QueryProbeOutput] = Field(max_length=3)
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    job_id: str | None = Field(default=None, pattern=_JOB_ID_PATTERN)


class PreviewResearchOutput(_OutputModel):
    calibration: ResearchCalibrationOutput
    current_probe: QueryProbeOutput
    purchase_goal: PurchaseGoalDefinitionOutput
    device_profile_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")


class CompanionStatusOutput(_OutputModel):
    mode: Literal["embedded", "companion"]
    state: Literal["running", "starting", "unavailable", "stopping"]
    connected: bool


class PurchaseOptionProgressOutput(_OutputModel):
    analysis_revision: int = Field(ge=0)
    total: int = Field(ge=0)
    complete: int = Field(ge=0)
    conditional: int = Field(ge=0)
    rejected: int = Field(ge=0)
    ready: bool


class V02ResearchProgressOutput(_OutputModel):
    workflow_version: Literal[2]
    purchase_goal: PurchaseGoalOutput
    calibration: ResearchCalibrationOutput | None = None
    companion: CompanionStatusOutput
    next_effective_check_at: datetime | None = None
    purchase_options: PurchaseOptionProgressOutput


class SelectionProfileDefinitionOutput(_OutputModel):
    min_price: float | int | None = Field(default=None, ge=0)
    max_price: float | int | None = Field(default=None, ge=0)
    condition_terms: list[str] = Field(max_length=10)
    defect_terms: list[str] = Field(max_length=30)
    accepted_credit_levels: list[PublicCreditLevelValue] = Field(max_length=6)
    gift_terms: list[str] = Field(max_length=20)


class SelectionProfileOutput(_OutputModel):
    revision: int = Field(ge=1)
    profile_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: Literal["initial", "migrated", "refined"]
    created_at: datetime
    updated_at: datetime
    profile: SelectionProfileDefinitionOutput


class PlatformNavigationCountsOutput(_OutputModel):
    search: int = Field(ge=0)
    detail: int = Field(ge=0)
    seller: int = Field(ge=0)
    total: int = Field(ge=0)


class CandidateScanProofOutput(_OutputModel):
    snapshot_revision: int = Field(ge=0)
    expected_total: int = Field(ge=0)
    processed_unique: int = Field(ge=0)
    page_count: int = Field(ge=0)
    next_cursor: str | None = None
    complete: bool
    started_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    shortlist_bound_at: datetime | None = None


class FirstPagePriceStatisticsOutput(_OutputModel):
    sample_size: int = Field(ge=0)
    minimum: float | None = Field(default=None, ge=0)
    q1: float | None = Field(default=None, ge=0)
    median: float | None = Field(default=None, ge=0)
    q3: float | None = Field(default=None, ge=0)
    maximum: float | None = Field(default=None, ge=0)
    low_outlier_threshold: float | None


class FirstPageCandidateOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    title: str = Field(min_length=1, max_length=1000)
    price: float | int = Field(ge=0)
    original_price: float | int | None = Field(default=None, ge=0)
    region: str | None = Field(default=None, max_length=200)
    thumbnail_url: str | None = Field(default=None, max_length=_MAX_SAFE_IMAGE_URL_LENGTH)
    list_excerpt: str | None = Field(default=None, max_length=_MAX_LIST_EXCERPT_LENGTH)
    relevance: Literal["relevant", "uncertain"]
    selection_reason: str = Field(min_length=1, max_length=80)
    selection_priority: int = Field(ge=0, le=1000)
    price_band_match: bool | None = None
    near_new_terms: list[str] = Field(max_length=20)
    included_gift_terms: list[str] = Field(max_length=20)
    information_completeness: int = Field(ge=0, le=6)


class FirstPageSnapshotOutput(_OutputModel):
    ready: bool
    keyword: str = Field(min_length=1, max_length=120)
    captured_at: datetime | None = None
    source: Literal["network_response", "dom_fallback"] | None = None
    coverage: Literal["first_page_only"]
    raw_items: int = Field(ge=0)
    parsed_items: int = Field(ge=0)
    retained_items: int = Field(ge=0)
    excluded_items: int = Field(ge=0)
    price_statistics: FirstPagePriceStatisticsOutput
    top_items: list[FirstPageCandidateOutput] = Field(max_length=10)
    limitations: list[str] = Field(min_length=3, max_length=3)


class ProvisionalPreviewOutput(_OutputModel):
    """详情长尾完成前可读取的本地暂定分析进度。"""

    ready: bool
    minimum_details: int = Field(ge=1)
    target_details: int = Field(ge=1)
    preference_ready_candidates: int = Field(ge=0)
    attempted_details: int = Field(ge=0)
    successful_details: int = Field(ge=0)
    remaining_details: int = Field(ge=0)


class ResearchProgressOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    state: TaskStateValue
    revision: int = Field(ge=0)
    cache_reused: bool
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
    resume_at: datetime | None = None
    pause_reason: str | None = None
    coverage_conclusion: str | None = None
    research_request: ResearchRequestOutput
    selection_profile: SelectionProfileOutput
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    platform_navigation_counts: PlatformNavigationCountsOutput
    queries: list[QueryProgressOutput] = Field(min_length=1, max_length=2)
    counts: ResearchCountsOutput
    shortlist: list[CandidateEnrichmentOutput] = Field(max_length=20)
    candidate_scan: CandidateScanProofOutput | None = None
    first_page_snapshot: FirstPageSnapshotOutput
    provisional_preview: ProvisionalPreviewOutput
    v02: V02ResearchProgressOutput | None = Field(default=None, exclude_if=lambda value: value is None)


class ResearchJobPageOutput(_OutputModel):
    items: list[ResearchProgressOutput] = Field(max_length=50)
    next_cursor: str | None
    has_more: bool


class EvidenceOutput(_OutputModel):
    value: JsonValue
    source: Literal["list", "detail", "seller", "derived"]


class TextSignalOutput(_OutputModel):
    term: str = Field(min_length=1, max_length=40)
    evidence: str = Field(min_length=1, max_length=200)


class GiftClaimOutput(_OutputModel):
    term: str = Field(min_length=1, max_length=40)
    disposition: Literal["included", "add_on", "separate", "uncertain"]
    evidence: str = Field(min_length=1, max_length=200)


class CandidateSelectionOutput(_OutputModel):
    detail_selected: bool
    reason: str = Field(min_length=1, max_length=80)
    priority: int = Field(ge=0, le=1000)
    profile_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    profile_revision: int | None = Field(default=None, ge=1)
    profile_source: str | None = Field(default=None, max_length=40)
    evidence: list[str] = Field(max_length=10)


class DetailSignalsOutput(_OutputModel):
    profile_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    profile_revision: int | None = Field(default=None, ge=1)
    profile_source: str | None = Field(default=None, max_length=40)
    calculation_source: str | None = Field(default=None, max_length=80)
    computed_at: datetime | None = None
    near_new_flags: list[TextSignalOutput] = Field(max_length=20)
    condition_flags: list[TextSignalOutput] = Field(max_length=10)
    defect_flags: list[TextSignalOutput] = Field(max_length=30)
    accessory_defect_flags: list[TextSignalOutput] = Field(max_length=30)
    uncertain_defect_flags: list[TextSignalOutput] = Field(max_length=30)
    credit_level: PublicCreditLevelValue | None = None
    credit_accepted: bool | None = None
    credit_evidence: str | None = Field(default=None, max_length=200)
    credit_conflict: bool
    gift_claims: list[GiftClaimOutput] = Field(max_length=20)


class AvailabilityEvidenceOutput(_OutputModel):
    initial_title: str | None = Field(default=None, max_length=1000)
    initial_price: float | int | None = Field(default=None, ge=0)
    initial_status: AvailabilityStatusValue | None = None
    initial_checked_at: datetime | None = None
    refresh_status: EnrichmentStatusValue
    status: AvailabilityStatusValue | None = None
    checked_at: datetime | None = None
    refreshed_price: float | int | None = Field(default=None, ge=0)
    refreshed_title: str | None = Field(default=None, max_length=1000)


class ScoreComponentOutput(_OutputModel):
    name: str
    value: float
    raw_value: float
    evidence_keys: list[str]
    reason: str


class CandidateSummaryOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    item_id: str
    title: str | None = Field(max_length=1000)
    price: float | int | None = Field(default=None, ge=0)
    item_url: str | None = None
    thumbnail_url: str | None = None
    list_excerpt: str | None = Field(default=None, max_length=_MAX_LIST_EXCERPT_LENGTH)
    region: str | None = Field(default=None, max_length=200)
    condition: str | None = Field(default=None, max_length=500)
    relevance: Literal["relevant", "uncertain", "excluded"]
    exclusion_reason: str | None = None
    detail_status: Literal["pending", "succeeded", "failed", "not_applicable"]
    score: float | None
    rank_position: int | None = Field(default=None, ge=1)
    first_seen_at: datetime
    last_seen_at: datetime
    price_percentile: float | None = Field(default=None, ge=0, le=1)
    description_completeness: float | None = Field(default=None, ge=0, le=1)
    preference_match_ratio: float | None = Field(default=None, ge=0, le=1)
    seller_signal: str | None = Field(default=None, max_length=1000)
    score_components: list[ScoreComponentOutput] | None = None
    risk_labels: list[str]
    evidence: dict[str, EvidenceOutput] | None = None
    selection: CandidateSelectionOutput
    detail_signals: DetailSignalsOutput
    detail_image_count: int = Field(ge=0)
    availability: AvailabilityEvidenceOutput


class CandidatePageOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    snapshot_revision: int = Field(ge=0)
    analysis_scope: AnalysisScopeValue
    projection: Literal["summary", "scan"]
    items: list[CandidateSummaryOutput] = Field(max_length=50)
    next_cursor: str | None
    has_more: bool
    total: int = Field(ge=0)
    scan_proof: CandidateScanProofOutput | None = None


class PublicMetricSourceOutput(_OutputModel):
    value: PublicMetric
    source: Literal["detail", "seller"]
    source_key: str = Field(min_length=1, max_length=100)
    collected_at: datetime


class PublicMetricEvidenceOutput(_OutputModel):
    effective_value: PublicMetric | None
    sources: list[PublicMetricSourceOutput] = Field(min_length=1, max_length=12)
    conflict: bool


class SellerSnapshotOutput(_OutputModel):
    seller_id: str
    display_name: str | None = Field(default=None, max_length=200)
    collected_at: datetime
    public_metrics: dict[str, PublicMetric]
    public_metric_evidence: dict[str, PublicMetricEvidenceOutput]


class ImageEvidenceOutput(_OutputModel):
    image_id: str
    position: int = Field(ge=1)
    status: Literal["metadata_only", "cached", "rejected", "failed"]
    mime_type: Literal["image/jpeg", "image/png", "image/webp"] | None = None
    byte_size: int | None = Field(default=None, ge=0, le=DEFAULT_SAFETY_POLICY.max_image_bytes)
    width: int | None = Field(default=None, ge=1, le=DEFAULT_SAFETY_POLICY.max_image_edge_pixels)
    height: int | None = Field(default=None, ge=1, le=DEFAULT_SAFETY_POLICY.max_image_edge_pixels)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rejection_reason: str | None = None


class CandidateDetailOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    item_id: str
    title: str = Field(max_length=1000)
    price: float | int = Field(ge=0)
    original_price: float | int | None = Field(default=None, ge=0)
    description: str = Field(max_length=20_000)
    condition: str | None = Field(default=None, max_length=500)
    published_at: str | None = Field(default=None, max_length=200)
    collected_at: datetime
    interaction_metrics: dict[str, int]
    public_comments: list[str] = Field(max_length=10)
    seller: SellerSnapshotOutput | None = None
    image_count: int = Field(ge=0)
    images: list[ImageEvidenceOutput] = Field(max_length=5)
    image_urls: list[str] = Field(max_length=_MAX_DETAIL_IMAGE_URLS)
    image_urls_truncated: bool
    availability: AvailabilityEvidenceOutput
    summary: CandidateSummaryOutput


class CandidateDetailsOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    snapshot_revision: int = Field(ge=0)
    analysis_scope: AnalysisScopeValue
    items: list[CandidateDetailOutput] = Field(max_length=10)
    missing_candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] = Field(max_length=10)


class CandidateImageGroupOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    images: list[ImageEvidenceOutput] = Field(max_length=5)


class CandidateImagesOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    candidates: list[CandidateImageGroupOutput] = Field(max_length=10)
    missing_candidate_ids: list[Annotated[str, Field(pattern=_CANDIDATE_ID_PATTERN)]] = Field(max_length=10)


class PriceStatisticsOutput(_OutputModel):
    sample_size: int = Field(ge=0)
    minimum: float | None = Field(default=None, ge=0)
    q1: float | None = Field(default=None, ge=0)
    median: float | None = Field(default=None, ge=0)
    q3: float | None = Field(default=None, ge=0)
    maximum: float | None = Field(default=None, ge=0)
    low_outlier_threshold: float | None


class PriceBasisOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    offer_kind: Literal[
        "explicit_bundle",
        "single_unit",
        "multi_quantity",
        "variant_starting_price",
        "random_fulfillment",
        "unknown",
    ]
    included_quantity_min: int | None = Field(default=None, ge=1, le=100)
    included_quantity_max: int | None = Field(default=None, ge=1, le=100)
    available_quantity: int | None = Field(default=None, ge=0, le=10_000)
    unit_price: float | int | None = Field(default=None, ge=0)
    shipping: float | int | None = Field(default=None, ge=0)
    add_on: float | int | None = Field(default=None, ge=0)
    total_price_min: float | int | None = Field(default=None, ge=0)
    total_price_max: float | int | None = Field(default=None, ge=0)
    price_confidence: Literal["explicit", "derived", "uncertain"]
    seller_id: str | None = Field(default=None, max_length=160)
    part_number: str | None = Field(default=None, max_length=160)
    evidence: list[str] = Field(max_length=20)


class QuantityEvidenceOutput(_OutputModel):
    option_id: str = Field(min_length=32, max_length=32)
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    purchase_quantity: int = Field(ge=1, le=8)
    included_quantity_min: int | None = Field(default=None, ge=1, le=100)
    included_quantity_max: int | None = Field(default=None, ge=1, le=100)
    available_quantity: int | None = Field(default=None, ge=0, le=10_000)
    contribution_min: int | None = Field(default=None, ge=1, le=800)
    contribution_max: int | None = Field(default=None, ge=1, le=800)


class CompatibilityMatrixEntryOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    attribute_key: str = Field(min_length=1, max_length=80)
    value: JsonValue
    source: Literal["list", "detail", "seller", "image", "user"]
    confidence: Literal["explicit", "inferred", "unknown"]
    conflict: bool
    evidence_text: str = Field(min_length=1, max_length=500)
    collected_at: datetime


class PurchaseOptionItemOutput(_OutputModel):
    candidate_id: str = Field(pattern=_CANDIDATE_ID_PATTERN)
    quantity: int = Field(ge=1, le=8)


class PurchaseOptionOutput(_OutputModel):
    option_id: str = Field(min_length=32, max_length=32)
    rank_position: int | None = Field(default=None, ge=1)
    option_kind: PurchaseOptionKindValue
    status: PurchaseOptionStatusValue
    items: list[PurchaseOptionItemOutput] = Field(min_length=1, max_length=8)
    target_quantity: int = Field(ge=1, le=8)
    total_price_min: float | int | None = Field(default=None, ge=0)
    total_price_max: float | int | None = Field(default=None, ge=0)
    compatibility_status: Literal["pass", "unknown", "fail"]
    pairing_confidence: Literal["exact", "likely", "unknown"]
    score: float | None = None
    analysis_revision: int = Field(ge=0)
    evidence: list[str] = Field(max_length=50)


class PurchaseOptionPageOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    snapshot_revision: int = Field(ge=0)
    items: list[PurchaseOptionOutput] = Field(max_length=20)
    price_basis: list[PriceBasisOutput] = Field(max_length=160)
    quantity_evidence: list[QuantityEvidenceOutput] = Field(max_length=160)
    compatibility_matrix: list[CompatibilityMatrixEntryOutput] = Field(max_length=6400)
    next_cursor: str | None = None
    has_more: bool
    total: int = Field(ge=0)


class V02ResearchReportOutput(_OutputModel):
    purchase_goal: PurchaseGoalOutput
    calibration: ResearchCalibrationOutput | None = None
    option_progress: PurchaseOptionProgressOutput
    price_basis: list[PriceBasisOutput] = Field(max_length=160)
    quantity_evidence: list[QuantityEvidenceOutput] = Field(max_length=160)
    compatibility_matrix: list[CompatibilityMatrixEntryOutput] = Field(max_length=6400)
    purchase_options: list[PurchaseOptionOutput] = Field(max_length=20)
    purchase_options_truncated: bool


class ResearchReportOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    state: TaskStateValue
    analysis_version: int = Field(ge=1)
    collected_from: datetime
    collected_to: datetime
    finished_at: datetime
    cache_reused: bool
    coverage_conclusion: str
    research_request: ResearchRequestOutput
    selection_profile: SelectionProfileOutput
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    platform_navigation_counts: PlatformNavigationCountsOutput
    candidate_scan: CandidateScanProofOutput | None = None
    queries: list[QueryProgressOutput] = Field(min_length=1, max_length=2)
    counts: ResearchCountsOutput
    detail_success_rate: float | None = Field(default=None, ge=0, le=1)
    seller_success_rate: float | None = Field(default=None, ge=0, le=1)
    image_success_rate: float | None = Field(default=None, ge=0, le=1)
    price_statistics: PriceStatisticsOutput
    top_candidates: list[CandidateSummaryOutput] = Field(max_length=20)
    warnings: list[str]
    v02: V02ResearchReportOutput | None = Field(default=None, exclude_if=lambda value: value is None)


class ExportOutput(_OutputModel):
    job_id: str = Field(pattern=_JOB_ID_PATTERN)
    format: Literal["jsonl", "csv"]
    record_count: int = Field(ge=0)
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class _VerifiedImage:
    metadata: ImageEvidenceOutput
    attachment: BinaryAttachment


class AssistantService:
    """把严格 MCP 输入映射到现有本地仓库、分析和安全组件。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        login_session: LoginSession,
        *,
        exports_dir: Path,
        images_dir: Path,
        enrichment_submitter: EnrichmentSubmitter | None = None,
        preview_submitter: PreviewResearchSubmitter | None = None,
        progress_poll_interval_seconds: float = 1.0,
    ) -> None:
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise ValueError("MCP 服务数据库连接必须启用外键约束。")
        self._connection = connection
        self._login_session = login_session
        self._jobs = ResearchRepository(connection)
        self._safety = SafetyRepository(connection)
        self._analyzer = ResearchAnalyzer(connection)
        self._exporter = DatasetExporter(connection, exports_dir)
        self._enrichment_submitter = enrichment_submitter
        self._preview_submitter = preview_submitter
        self._configured_images_root = images_dir
        self._images_root = _validate_images_root(images_dir)
        if not 0 < progress_poll_interval_seconds <= 60:
            raise ValueError("进度轮询间隔必须在 0 到 60 秒之间。")
        self._progress_poll_interval_seconds = float(progress_poll_interval_seconds)
        self._operation_lock = asyncio.Lock()
        self._admission_lock = asyncio.Lock()
        self._shutdown_event = asyncio.Event()
        self._accepting = True
        self._active_tool_calls = 0
        self._idle_event = asyncio.Event()
        self._idle_event.set()
        self._analysis_cache: dict[str, tuple[int, dict[str, CandidateAnalysis], bool]] = {}
        self._registry = ToolRegistry(self.build_handlers())

    @property
    def registry(self) -> ToolRegistry:
        """返回已经绑定完整显式白名单的工具 Registry。"""
        return self._registry

    def build_handlers(self) -> Mapping[str, ToolHandler]:
        """显式构造 16 个受限工具处理器，不扫描模块或上游命令。"""
        handlers: dict[str, ToolHandler] = {
            "xianyu_get_status": self._handle_get_status,
            "xianyu_open_login": self._handle_open_login,
            "xianyu_upsert_device_profile": self._handle_upsert_device_profile,
            "xianyu_list_device_profiles": self._handle_list_device_profiles,
            "xianyu_preview_research": self._handle_preview_research,
            "xianyu_start_research": self._handle_start_research,
            "xianyu_get_research_progress": self._handle_get_research_progress,
            "xianyu_list_research_jobs": self._handle_list_research_jobs,
            "xianyu_list_candidates": self._handle_list_candidates,
            "xianyu_list_purchase_options": self._handle_list_purchase_options,
            "xianyu_enrich_candidates": self._handle_enrich_candidates,
            "xianyu_get_candidate_details": self._handle_get_candidate_details,
            "xianyu_get_candidate_images": self._handle_get_candidate_images,
            "xianyu_get_research_report": self._handle_get_research_report,
            "xianyu_export_dataset": self._handle_export_dataset,
            "xianyu_cancel_research": self._handle_cancel_research,
        }
        return {name: self._with_admission(handler) for name, handler in handlers.items()}

    def close(self) -> None:
        """关闭本服务拥有的 SQLite 连接。"""
        self._connection.close()

    async def begin_shutdown(self) -> None:
        """原子停止接单并等待已经获准的工具调用全部完成。"""
        async with self._admission_lock:
            self._accepting = False
            self._shutdown_event.set()
            idle = self._active_tool_calls == 0
        if not idle:
            await self._idle_event.wait()

    def _with_admission(self, handler: ToolHandler) -> ToolHandler:
        async def admitted(arguments: Mapping[str, JsonValue]) -> object:
            async with self._admission_lock:
                if not self._accepting:
                    raise _tool_error(
                        "runtime_stopping",
                        "闲鱼选品助手正在安全关闭，已拒绝新的工具调用。",
                        retryable=True,
                        details={},
                    )
                self._active_tool_calls += 1
                self._idle_event.clear()
            try:
                return await handler(arguments)
            finally:
                async with self._admission_lock:
                    self._active_tool_calls -= 1
                    if self._active_tool_calls == 0:
                        self._idle_event.set()

        return admitted

    async def _handle_get_status(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(StatusRequest, arguments, "xianyu_get_status")
        async with self._operation_lock:
            try:
                return _model_payload(self._status(request.include_recent_events))
            except (SafetyError, SessionError) as error:
                raise _domain_error("safety_state_unavailable", error, retryable=False) from None

    async def _handle_open_login(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ConfirmRequest, arguments, "xianyu_open_login")
        async with self._operation_lock:
            try:
                result = await self._login_session.open_login(confirm=request.confirm)
            except RiskPausedError as error:
                raise _domain_error("risk_paused", error, retryable=False) from None
            except SafetyError as error:
                raise _domain_error("safety_state_unavailable", error, retryable=False) from None
            except SessionError as error:
                raise _domain_error(
                    "login_failed",
                    error,
                    retryable=isinstance(error, LoginBusyError),
                ) from None
        return _model_payload(
            LoginOutput(
                opened=result.opened,
                login_state="logged_in" if result.state is LoginState.SAVED else "login_required",
                message=result.message,
            )
        )

    async def _handle_upsert_device_profile(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(DeviceProfileInput, arguments, "xianyu_upsert_device_profile")
        async with self._operation_lock:
            try:
                record = self._jobs.upsert_device_profile(_device_profile_from_input(request))
                return _model_payload(_device_profile_output(record))
            except (RepositoryError, TypeError, ValueError) as error:
                raise _domain_error("device_profile_failed", error, retryable=False) from None

    async def _handle_list_device_profiles(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ListDeviceProfilesRequest, arguments, "xianyu_list_device_profiles")
        async with self._operation_lock:
            try:
                records = self._jobs.list_device_profiles(
                    component_type=(None if request.component_type is None else ComponentType(request.component_type))
                )
                visible = records[: request.limit]
                return _model_payload(
                    DeviceProfilePageOutput(
                        items=[_device_profile_output(record) for record in visible],
                        total=len(records),
                        truncated=len(visible) < len(records),
                    )
                )
            except (RepositoryError, TypeError, ValueError) as error:
                raise _domain_error("device_profile_failed", error, retryable=False) from None

    async def _handle_preview_research(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(PreviewResearchRequest, arguments, "xianyu_preview_research")
        if self._preview_submitter is None:
            raise _tool_error(
                "preview_unavailable",
                _DOMAIN_ERROR_MESSAGES["preview_unavailable"],
                retryable=True,
                details={},
            )
        async with self._operation_lock:
            try:
                if request.draft_id is None:
                    if request.request_text is None or request.purchase_goal is None:
                        raise RepositoryError("新研究草稿缺少自然语言需求或购买目标。")
                    draft = self._jobs.create_research_draft(
                        request.request_text,
                        _purchase_goal_from_input(request.purchase_goal),
                        explicit_keyword=request.explicit_keyword,
                        device_profile_id=request.device_profile_id,
                    )
                else:
                    draft = self._jobs.get_research_draft(request.draft_id)
                    if draft is None:
                        raise RepositoryError("研究草稿不存在。")
                probe = await self._preview_submitter.run_query_probe(draft.draft_id, request.keyword)
                current = self._jobs.get_research_draft(draft.draft_id)
                if current is None:
                    raise RepositoryError("关键词预览完成后研究草稿不存在。")
                return _model_payload(
                    PreviewResearchOutput(
                        calibration=self._research_calibration(current),
                        current_probe=_query_probe_output(probe),
                        purchase_goal=_purchase_goal_definition_output(current.purchase_goal),
                        device_profile_id=current.device_profile_id,
                    )
                )
            except RiskPausedError as error:
                raise _domain_error("risk_paused", error, retryable=False) from None
            except (RepositoryError, SafetyError, SessionError, TypeError, ValueError) as error:
                raise _domain_error("preview_failed", error, retryable=False) from None

    async def _handle_start_research(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(StartResearchRequest, arguments, "xianyu_start_research")
        try:
            research_request = ResearchRequest(
                original_keyword=request.original_keyword,
                alias_keyword=request.alias_keyword,
                requirement=request.requirement,
                min_price_cents=_price_to_cents(request.min_price),
                max_price_cents=_price_to_cents(request.max_price),
                region=request.region,
                condition_terms=tuple(request.condition_terms),
                include_terms=tuple(request.include_terms),
                exclude_terms=tuple(request.exclude_terms),
            )
            selection_profile = (
                None
                if request.selection_profile is None
                else SelectionProfile.from_explicit(
                    min_price_cents=_price_to_cents(request.selection_profile.min_price),
                    max_price_cents=_price_to_cents(request.selection_profile.max_price),
                    condition_terms=tuple(request.selection_profile.condition_terms),
                    defect_terms=tuple(request.selection_profile.defect_terms),
                    accepted_credit_levels=tuple(
                        PublicCreditLevel(level) for level in request.selection_profile.accepted_credit_levels
                    ),
                    gift_terms=tuple(request.selection_profile.gift_terms),
                )
            )
            purchase_goal = None if request.purchase_goal is None else _purchase_goal_from_input(request.purchase_goal)
        except (RepositoryError, TypeError, ValueError) as error:
            raise _domain_error("invalid_research_request", error, retryable=False) from None
        async with self._operation_lock:
            try:
                if request.draft_id is None:
                    created = self._jobs.create_or_reuse_job(
                        research_request,
                        selection_profile=selection_profile,
                    )
                else:
                    if purchase_goal is None:
                        raise RepositoryError("v0.2 正式任务缺少购买目标。")
                    created = self._jobs.create_or_reuse_purchase_job(
                        research_request,
                        purchase_goal,
                        draft_id=request.draft_id,
                        selection_profile=selection_profile,
                    )
                current = self._ensure_terminal_analysis_current(created.job)
                _, progress = self._progress_snapshot(current.job_id)
                return _model_payload(progress)
            except (AnalysisError, RepositoryError) as error:
                raise _domain_error("research_start_failed", error, retryable=False) from None

    async def _handle_get_research_progress(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ProgressRequest, arguments, "xianyu_get_research_progress")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(request.wait_seconds)
        baseline_revision = request.after_revision
        while True:
            async with self._operation_lock:
                job, progress_output = self._progress_snapshot(request.job_id)
                progress = _model_payload(progress_output)
                progress_waitable = self._progress_waitable(job)
            revision_changed = baseline_revision is not None and job.revision != baseline_revision
            if baseline_revision is None:
                baseline_revision = job.revision
            if revision_changed or request.wait_seconds == 0 or not progress_waitable or self._shutdown_event.is_set():
                return progress
            remaining = deadline - loop.time()
            if remaining <= 0:
                return progress
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=min(self._progress_poll_interval_seconds, remaining),
                )
            except TimeoutError:
                continue

    async def _handle_list_research_jobs(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ListJobsRequest, arguments, "xianyu_list_research_jobs")
        async with self._operation_lock:
            try:
                with _read_snapshot(self._connection):
                    page = self._jobs.list_jobs(
                        cursor=request.cursor,
                        limit=request.limit,
                        states=tuple(TaskState(state) for state in request.states),
                    )
                    output = ResearchJobPageOutput(
                        items=[self._progress(job) for job in page.items],
                        next_cursor=page.next_cursor,
                        has_more=page.has_more,
                    )
                    return _model_payload(output)
            except RepositoryError as error:
                raise _domain_error("jobs_page_invalid", error, retryable=False) from None

    async def _handle_list_purchase_options(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ListPurchaseOptionsRequest, arguments, "xianyu_list_purchase_options")
        async with self._operation_lock:
            try:
                with _read_snapshot(self._connection):
                    job = self._require_job(request.job_id)
                    page = self._jobs.list_purchase_options(
                        request.job_id,
                        cursor=request.cursor,
                        limit=request.limit,
                        statuses=tuple(PurchaseOptionStatus(status) for status in request.statuses),
                    )
                    output = self._purchase_option_page(job, page)
                    snapshot_revision = job.revision
                current = self._jobs.get_job(request.job_id)
                if current is None or current.revision != snapshot_revision:
                    raise _tool_error(
                        "purchase_options_snapshot_changed",
                        "购买方案在读取期间发生变化，请从第一页重新读取。",
                        retryable=True,
                        details={"job_id": request.job_id},
                    )
                return _model_payload(output)
            except CandidateSnapshotChangedError:
                raise _tool_error(
                    "purchase_options_snapshot_changed",
                    "购买方案数据已变化，请从第一页重新读取。",
                    retryable=True,
                    details={"job_id": request.job_id},
                ) from None
            except (RepositoryError, ValidationError) as error:
                raise _domain_error("purchase_options_unavailable", error, retryable=False) from None

    async def _handle_list_candidates(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ListCandidatesRequest, arguments, "xianyu_list_candidates")
        async with self._operation_lock:
            try:
                if request.analysis_scope == "final":
                    self._ensure_terminal_analysis_current(self._require_job(request.job_id))
                with _read_snapshot(self._connection):
                    snapshot_job = self._require_job(request.job_id)
                    if request.analysis_scope == "provisional":
                        self._require_provisional_preview(snapshot_job)
                        ranked = self._provisional_ranked_candidates(snapshot_job)
                        output = self._frontier_candidate_page(
                            request,
                            ranked,
                            analysis_scope="provisional",
                            total_override=len(ranked),
                        )
                    elif request.order_by == "frontier":
                        ranked = self._current_ranked_candidates(snapshot_job)
                        output = self._frontier_candidate_page(request, ranked, analysis_scope="final")
                    else:
                        page = self._jobs.list_candidates(
                            request.job_id,
                            cursor=request.cursor,
                            limit=request.limit,
                            relevance=request.relevance,
                            order_by=request.order_by,
                        )
                        ranked = self._current_ranked_candidates(snapshot_job)
                        display = self._candidate_display(request.job_id, tuple(item.item_id for item in page.items))
                        output = CandidatePageOutput(
                            job_id=request.job_id,
                            snapshot_revision=snapshot_job.revision,
                            analysis_scope="final",
                            projection=request.projection,
                            items=[
                                self._candidate_summary(
                                    item,
                                    display,
                                    ranked,
                                    include_analysis_details=request.projection == "summary",
                                )
                                for item in page.items
                            ],
                            next_cursor=page.next_cursor,
                            has_more=page.has_more,
                            total=page.total,
                        )
                current_job = self._require_job(request.job_id)
                if current_job.revision != snapshot_job.revision:
                    raise CandidateSnapshotChangedError("候选数据在分页读取期间发生变化，请从第一页重试。")
                if request.analysis_scope == "final" and request.projection == "scan":
                    proof = self._jobs.record_candidate_scan_page(
                        request.job_id,
                        snapshot_revision=snapshot_job.revision,
                        expected_total=output.total,
                        cursor=request.cursor,
                        item_ids=tuple(item.candidate_id for item in output.items),
                        next_cursor=output.next_cursor,
                        has_more=output.has_more,
                    )
                    output = output.model_copy(update={"scan_proof": _candidate_scan_output(proof)})
                return _model_payload(output)
            except CandidateSnapshotChangedError as error:
                raise _tool_error(
                    "candidate_snapshot_changed",
                    str(error),
                    retryable=True,
                    details={"job_id": request.job_id},
                ) from None
            except (RepositoryError, AnalysisError) as error:
                raise _domain_error("candidate_page_invalid", error, retryable=False) from None

    async def _handle_enrich_candidates(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(EnrichCandidatesRequest, arguments, "xianyu_enrich_candidates")
        if self._enrichment_submitter is None:
            raise _tool_error(
                "enrichment_unavailable",
                "当前运行时尚未装配短名单补证据组件。",
                retryable=False,
                details={},
            )
        async with self._operation_lock:
            try:
                if request.retry_failed:
                    self._ensure_terminal_analysis_current(self._require_job(request.job_id))
                proof = self._jobs.get_candidate_scan(request.job_id)
                if proof is None or not proof.complete or proof.processed_unique != proof.expected_total:
                    raise CandidateScanIncompleteError("完整候选扫描尚未完成，不能提交短名单。")
                job = self._enrichment_submitter.submit_shortlist(
                    request.job_id,
                    seller_candidate_ids=tuple(request.seller_candidate_ids),
                    image_candidate_ids=tuple(request.image_candidate_ids or ()),
                    availability_candidate_ids=tuple(request.availability_candidate_ids or ()),
                    retry_failed=request.retry_failed,
                    confirm_retry=request.confirm_retry,
                )
                _, progress = self._progress_snapshot(job.job_id)
                return _model_payload(progress)
            except CandidateScanIncompleteError as error:
                raise _domain_error("candidate_scan_incomplete", error, retryable=True) from None
            except (AnalysisError, EnrichmentError, RepositoryError) as error:
                raise _domain_error("shortlist_rejected", error, retryable=False) from None

    async def _handle_get_candidate_details(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(CandidateIdsRequest, arguments, "xianyu_get_candidate_details")
        async with self._operation_lock:
            try:
                if request.analysis_scope == "final":
                    self._ensure_terminal_analysis_current(self._require_job(request.job_id))
                with _read_snapshot(self._connection):
                    snapshot_job = self._require_job(request.job_id)
                    if request.snapshot_revision != snapshot_job.revision:
                        raise CandidateSnapshotChangedError("候选详情请求不属于当前快照，请重新读取候选列表。")
                    if request.analysis_scope == "provisional":
                        self._require_provisional_preview(snapshot_job)
                        current = self._provisional_ranked_candidates(snapshot_job)
                        frontier = select_candidate_frontier(
                            tuple(current.values()),
                            limit=FRONTIER_CANDIDATE_LIMIT,
                        )
                        ranked = {candidate.item_id: candidate for candidate in frontier}
                    else:
                        ranked = self._current_ranked_candidates(snapshot_job)
                    output = self._candidate_details(
                        request.job_id,
                        request.candidate_ids,
                        ranked,
                        snapshot_revision=snapshot_job.revision,
                        analysis_scope=request.analysis_scope,
                    )
                current_job = self._require_job(request.job_id)
                if current_job.revision != snapshot_job.revision:
                    raise CandidateSnapshotChangedError("候选详情在读取期间发生变化，请重新读取暂定候选。")
                return _model_payload(output)
            except CandidateSnapshotChangedError as error:
                raise _tool_error(
                    "candidate_snapshot_changed",
                    str(error),
                    retryable=True,
                    details={"job_id": request.job_id},
                ) from None
            except (AnalysisError, RepositoryError) as error:
                raise _domain_error("candidate_details_unavailable", error, retryable=False) from None

    async def _handle_get_candidate_images(self, arguments: Mapping[str, JsonValue]) -> RichToolResult:
        request = _parse_request(CandidateImagesRequest, arguments, "xianyu_get_candidate_images")
        async with self._operation_lock:
            self._require_job(request.job_id)
            output, attachments = self._candidate_images(
                request.job_id,
                request.candidate_ids,
                request.max_images_per_candidate,
            )
            return RichToolResult(payload=_model_payload(output), attachments=attachments)

    async def _handle_get_research_report(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ReportRequest, arguments, "xianyu_get_research_report")
        async with self._operation_lock:
            try:
                self._ensure_terminal_analysis_current(self._require_job(request.job_id))
                with _read_snapshot(self._connection):
                    job = self._require_job(request.job_id)
                    report = self._analyzer.get_report(request.job_id)
                    if report is None:
                        raise _tool_error(
                            "report_not_ready",
                            "研究报告尚未完成，请根据任务进度稍后再读取。",
                            retryable=True,
                            details={"job_id": request.job_id},
                        )
                    snapshot_revision = job.revision
                    output = _model_payload(
                        self._report(report, job=job, include_top_candidates=request.include_top_candidates)
                    )
                current = self._jobs.get_job(request.job_id)
                if current is None or current.revision != snapshot_revision:
                    raise _tool_error(
                        "report_snapshot_changed",
                        "研究报告在读取期间发生变化，请重新读取。",
                        retryable=True,
                        details={"job_id": request.job_id},
                    )
                return output
            except (AnalysisError, RepositoryError, ValidationError) as error:
                raise _domain_error("report_unavailable", error, retryable=False) from None

    async def _handle_export_dataset(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(ExportRequest, arguments, "xianyu_export_dataset")
        async with self._operation_lock:
            try:
                self._ensure_terminal_analysis_current(self._require_job(request.job_id))
                result = self._exporter.export(
                    request.job_id,
                    ExportFormat(request.format),
                    include_excluded=request.include_excluded,
                )
                return _model_payload(
                    ExportOutput(
                        job_id=result.job_id,
                        format=result.format.value,
                        record_count=result.record_count,
                        path=str(result.path),
                        sha256=result.sha256,
                    )
                )
            except (AnalysisError, ExportError) as error:
                raise _domain_error("export_failed", error, retryable=False) from None

    async def _handle_cancel_research(self, arguments: Mapping[str, JsonValue]) -> Mapping[str, object]:
        request = _parse_request(CancelRequest, arguments, "xianyu_cancel_research")
        async with self._operation_lock:
            try:
                job = self._jobs.cancel_job(request.job_id)
                _, progress = self._progress_snapshot(job.job_id)
                return _model_payload(progress)
            except RepositoryError as error:
                raise _domain_error("cancel_failed", error, retryable=False) from None

    def _status(self, include_recent_events: bool) -> StatusOutput:
        now = datetime.now(UTC)
        pause = self._safety.get_pause_snapshot()
        if pause.login_paused:
            login_state: Literal["unknown", "logged_out", "login_required", "logged_in"] = "login_required"
        else:
            local_login = self._login_session.status()
            login_state = "logged_in" if local_login is LoginState.SAVED else "logged_out"

        search = self._safety.get_budget_snapshot(NavigationKind.SEARCH, now=now)
        detail = self._safety.get_budget_snapshot(NavigationKind.DETAIL, now=now)
        seller = self._safety.get_budget_snapshot(NavigationKind.SELLER, now=now)
        budgets = {
            "search_2h": self._budget_window(
                NavigationKind.SEARCH,
                used=search.used_two_hours,
                limit=DEFAULT_SAFETY_POLICY.search.two_hour_limit,
                window=timedelta(hours=2),
                now=now,
            ),
            "search_daily": self._budget_window(
                NavigationKind.SEARCH,
                used=search.used_rolling_day,
                limit=cast(int, DEFAULT_SAFETY_POLICY.search.daily_limit),
                window=timedelta(days=1),
                now=now,
            ),
            "detail_2h": self._budget_window(
                NavigationKind.DETAIL,
                used=detail.used_two_hours,
                limit=DEFAULT_SAFETY_POLICY.detail.two_hour_limit,
                window=timedelta(hours=2),
                now=now,
            ),
            "detail_daily": self._budget_window(
                NavigationKind.DETAIL,
                used=detail.used_rolling_day,
                limit=cast(int, DEFAULT_SAFETY_POLICY.detail.daily_limit),
                window=timedelta(days=1),
                now=now,
            ),
            "seller_2h": self._budget_window(
                NavigationKind.SELLER,
                used=seller.used_two_hours,
                limit=DEFAULT_SAFETY_POLICY.seller.two_hour_limit,
                window=timedelta(hours=2),
                now=now,
            ),
        }
        active_job_count = int(
            self._connection.execute(
                f"SELECT count(*) FROM research_job WHERE state NOT IN ({','.join('?' for _ in _TERMINAL_STATES)})",
                tuple(sorted(_TERMINAL_STATES)),
            ).fetchone()[0]
        )
        recent_events = self._recent_events() if include_recent_events else None
        risk_paused = pause.risk_paused or pause.process_failed_closed
        risk_reason = pause.risk_reason
        if pause.process_failed_closed:
            risk_reason = "local_safety_storage_failure"
        output = StatusOutput(
            login_state=login_state,
            risk_paused=risk_paused,
            risk_reason=risk_reason,
            cache_ttl_seconds=DEFAULT_SAFETY_POLICY.cache_ttl_seconds,
            budgets=budgets,
            active_job_count=active_job_count,
        )
        if recent_events is not None:
            return output.model_copy(update={"recent_events": recent_events})
        return output

    def _budget_window(
        self,
        kind: NavigationKind,
        *,
        used: int,
        limit: int,
        window: timedelta,
        now: datetime,
    ) -> BudgetWindowOutput:
        resets_at = None
        if used >= limit:
            cutoff = (now - window).isoformat(timespec="milliseconds")
            rows = tuple(
                self._connection.execute(
                    """
                    SELECT units, COALESCE(platform_called_at, reserved_at) AS budget_at
                    FROM budget_event
                    WHERE navigation_kind = ? AND outcome != 'cancelled_without_call'
                      AND COALESCE(platform_called_at, reserved_at) > ?
                    ORDER BY budget_at, budget_event_id
                    """,
                    (kind.value, cutoff),
                )
            )
            units_to_release = used - limit + 1
            released = 0
            for row in rows:
                released += int(row["units"])
                if released >= units_to_release:
                    resets_at = _parse_time(str(row["budget_at"])) + window
                    break
            if resets_at is None:
                raise SafetyError("滚动预算记录无法计算恢复时间。")
        return BudgetWindowOutput(used=used, limit=limit, resets_at=resets_at)

    def _recent_events(self) -> list[str]:
        rows = self._connection.execute(
            "SELECT event_kind, detected_at FROM risk_event ORDER BY detected_at DESC, risk_event_id DESC LIMIT 20"
        )
        return [
            f"{str(row['detected_at'])}：{_RISK_EVENT_LABELS.get(str(row['event_kind']), '检测到安全事件')}"
            for row in rows
        ]

    def _require_job(self, job_id: str) -> JobRecord:
        job = self._jobs.get_job(job_id)
        if job is None:
            raise _tool_error(
                "research_not_found",
                "研究任务不存在或已经过期清理。",
                retryable=False,
                details={"job_id": job_id},
            )
        return job

    def _ensure_terminal_analysis_current(self, job: JobRecord) -> JobRecord:
        if job.state not in {TaskState.COMPLETED, TaskState.PARTIAL}:
            return job
        if (
            job.finished_at is not None
            and job.analysis_version == CURRENT_ANALYSIS_VERSION
            and job.analysis_revision == job.revision
        ):
            return job
        return self._analyzer.ensure_scored(job.job_id)

    def _progress_waitable(self, job: JobRecord) -> bool:
        if job.state in _PROGRESS_WAITABLE_STATES:
            return True
        if job.state is not TaskState.AWAITING_SHORTLIST:
            return False
        if job.analysis_version != CURRENT_ANALYSIS_VERSION or job.analysis_revision != job.revision:
            return True
        self._ranked_candidates(job.job_id, job.revision)
        cached = self._analysis_cache.get(job.job_id)
        return cached is None or cached[0] != job.revision or not cached[2]

    def _progress_snapshot(self, job_id: str) -> tuple[JobRecord, ResearchProgressOutput]:
        with _read_snapshot(self._connection):
            job = self._require_job(job_id)
            progress = self._progress(job)
        return job, progress

    def _progress(self, job: JobRecord) -> ResearchProgressOutput:
        queries = self._jobs.get_query_checkpoints(job.job_id)
        if not queries:
            raise RepositoryError("研究任务缺少查询变体。")
        return ResearchProgressOutput(
            job_id=job.job_id,
            state=job.state.value,
            revision=job.revision,
            cache_reused=job.cache_reused,
            created_at=job.created_at,
            updated_at=job.updated_at,
            finished_at=job.finished_at,
            resume_at=job.resume_at,
            pause_reason=job.pause_reason,
            coverage_conclusion=job.coverage_conclusion,
            research_request=self._research_request(job),
            selection_profile=self._selection_profile(job.job_id),
            request_fingerprint=job.normalized_request_hash,
            platform_navigation_counts=self._platform_navigation_counts(job.job_id),
            queries=[_query_progress(query) for query in queries],
            counts=self._counts(job.job_id),
            shortlist=self._shortlist(job.job_id),
            candidate_scan=_optional_candidate_scan_output(self._jobs.get_candidate_scan(job.job_id)),
            first_page_snapshot=self._first_page_snapshot(job),
            provisional_preview=self._provisional_preview(job),
            v02=self._v02_progress(job),
        )

    def _research_request(self, job: JobRecord) -> ResearchRequestOutput:
        request = self._jobs.get_research_request(job.job_id)
        return ResearchRequestOutput(
            original_keyword=request.original_keyword,
            alias_keyword=request.alias_keyword,
            requirement=request.requirement,
            min_price=None if request.min_price_cents is None else _cents_to_yuan(request.min_price_cents),
            max_price=None if request.max_price_cents is None else _cents_to_yuan(request.max_price_cents),
            region=request.region,
            condition_terms=list(request.condition_terms),
            include_terms=list(request.include_terms),
            exclude_terms=list(request.exclude_terms),
        )

    def _selection_profile(self, job_id: str) -> SelectionProfileOutput:
        record = self._jobs.get_selection_profile(job_id)
        if record is None:
            raise RepositoryError("研究任务缺少独立筛选档案。")
        return _selection_profile_output(record)

    def _research_calibration(self, draft: ResearchDraftRecord) -> ResearchCalibrationOutput:
        probes = self._jobs.list_query_probes(draft.draft_id)
        return ResearchCalibrationOutput(
            draft_id=draft.draft_id,
            state=cast(
                Literal["draft", "calibrating", "ready", "needs_user_input", "started", "expired"],
                draft.state,
            ),
            request_text=draft.request_text,
            explicit_keyword=draft.explicit_keyword,
            attempt_count=draft.attempt_count,
            accepted_count=draft.accepted_count,
            remaining_attempts=max(0, 3 - draft.attempt_count),
            remaining_keyword_slots=max(0, 2 - draft.accepted_count),
            probes=[_query_probe_output(probe) for probe in probes],
            created_at=draft.created_at,
            updated_at=draft.updated_at,
            expires_at=draft.expires_at,
            job_id=draft.job_id,
        )

    def _v02_progress(self, job: JobRecord) -> V02ResearchProgressOutput | None:
        if job.workflow_version != 2:
            return None
        goal = self._jobs.get_purchase_goal(job.job_id)
        draft = self._jobs.get_research_draft_for_job(job.job_id)
        return V02ResearchProgressOutput(
            workflow_version=2,
            purchase_goal=_purchase_goal_output(goal),
            calibration=None if draft is None else self._research_calibration(draft),
            companion=CompanionStatusOutput(mode="embedded", state="running", connected=True),
            next_effective_check_at=_next_effective_check_at(job),
            purchase_options=self._purchase_option_progress(job),
        )

    def _purchase_option_progress(self, job: JobRecord) -> PurchaseOptionProgressOutput:
        row = self._connection.execute(
            """
            SELECT count(*) AS total,
                   sum(status = 'complete') AS complete_count,
                   sum(status = 'conditional') AS conditional_count,
                   sum(status = 'rejected') AS rejected_count
            FROM purchase_option
            WHERE job_id = ? AND analysis_revision = ?
            """,
            (job.job_id, job.revision),
        ).fetchone()
        if row is None:
            raise RepositoryError("购买方案进度读取失败。")
        total = int(row["total"] or 0)
        complete = int(row["complete_count"] or 0)
        conditional = int(row["conditional_count"] or 0)
        rejected = int(row["rejected_count"] or 0)
        if complete + conditional + rejected != total:
            raise RepositoryError("购买方案状态计数不满足闭包约束。")
        return PurchaseOptionProgressOutput(
            analysis_revision=job.revision,
            total=total,
            complete=complete,
            conditional=conditional,
            rejected=rejected,
            ready=total > 0,
        )

    def _platform_navigation_counts(self, job_id: str) -> PlatformNavigationCountsOutput:
        row = self._connection.execute(
            """
            SELECT sum(navigation_kind = 'search') AS search_count,
                   sum(navigation_kind = 'detail') AS detail_count,
                   sum(navigation_kind = 'seller') AS seller_count,
                   count(*) AS total_count
            FROM budget_event
            WHERE job_id = ? AND platform_called_at IS NOT NULL
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("研究任务平台导航计数读取失败。")
        search = int(row["search_count"] or 0)
        detail = int(row["detail_count"] or 0)
        seller = int(row["seller_count"] or 0)
        total = int(row["total_count"] or 0)
        if search + detail + seller != total:
            raise RepositoryError("研究任务平台导航计数不满足闭包约束。")
        return PlatformNavigationCountsOutput(search=search, detail=detail, seller=seller, total=total)

    def _shortlist(self, job_id: str) -> list[CandidateEnrichmentOutput]:
        rows = tuple(
            self._connection.execute(
                """
                SELECT item_id, shortlist_rank, seller_requested, image_requested,
                       seller_status, image_status, availability_requested, availability_status
                FROM candidate_enrichment
                WHERE job_id = ?
                ORDER BY shortlist_rank
                LIMIT 21
                """,
                (job_id,),
            )
        )
        if len(rows) > 20:
            raise RepositoryError("研究任务的持久短名单超过安全上限。")
        return [
            CandidateEnrichmentOutput(
                candidate_id=str(row["item_id"]),
                rank=int(row["shortlist_rank"]),
                seller_requested=bool(row["seller_requested"]),
                image_requested=bool(row["image_requested"]),
                seller_status=cast(EnrichmentStatusValue, str(row["seller_status"])),
                image_status=cast(EnrichmentStatusValue, str(row["image_status"])),
                availability_requested=bool(row["availability_requested"]),
                availability_status=cast(EnrichmentStatusValue, str(row["availability_status"])),
            )
            for row in rows
        ]

    def _counts(self, job_id: str) -> ResearchCountsOutput:
        raw_items = int(
            self._connection.execute(
                "SELECT COALESCE(sum(raw_item_count), 0) FROM query_variant WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0]
        )
        item_counts = self._connection.execute(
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
        detail_counts = self._connection.execute(
            """
            SELECT count(DISTINCT item_id) AS attempted,
                   count(DISTINCT CASE WHEN status = 'succeeded' THEN item_id END) AS succeeded
            FROM detail_attempt WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        seller_counts = self._connection.execute(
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
        image_counts = self._connection.execute(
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
            raise RepositoryError("研究任务计数读取失败。")
        return ResearchCountsOutput(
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

    def _ranked_candidates(
        self,
        job_id: str,
        revision: int,
        *,
        require_current: bool = False,
    ) -> dict[str, CandidateAnalysis]:
        cached = self._analysis_cache.get(job_id)
        if cached is not None and cached[0] == revision:
            if require_current and not cached[2]:
                raise self._analysis_not_ready(job_id)
            return cached[1]
        candidates = self._analyzer.get_ranked_candidates(job_id)
        analysis_ready = candidates is not None
        result = {} if candidates is None else {candidate.item_id: candidate for candidate in candidates}
        self._analysis_cache[job_id] = (revision, result, analysis_ready)
        if len(self._analysis_cache) > 2:
            oldest_other_job_id = next(key for key in self._analysis_cache if key != job_id)
            self._analysis_cache.pop(oldest_other_job_id, None)
        if require_current and not analysis_ready:
            raise self._analysis_not_ready(job_id)
        return result

    def _current_ranked_candidates(self, job: JobRecord) -> dict[str, CandidateAnalysis]:
        ready_states = {TaskState.AWAITING_SHORTLIST, TaskState.COMPLETED, TaskState.PARTIAL}
        terminal_without_report = job.state in {TaskState.COMPLETED, TaskState.PARTIAL} and job.finished_at is None
        if (
            job.state not in ready_states
            or terminal_without_report
            or job.analysis_version != CURRENT_ANALYSIS_VERSION
            or job.analysis_revision != job.revision
        ):
            raise self._analysis_not_ready(job.job_id, job=job)
        return self._ranked_candidates(job.job_id, job.revision, require_current=True)

    def _first_page_snapshot(self, job: JobRecord) -> FirstPageSnapshotOutput:
        request = self._jobs.get_research_request(job.job_id)
        record = self._jobs.get_first_page_snapshot(job.job_id)
        if record is None:
            empty_statistics = calculate_price_statistics(())
            return FirstPageSnapshotOutput(
                ready=False,
                keyword=request.original_keyword,
                captured_at=None,
                source=None,
                coverage="first_page_only",
                raw_items=0,
                parsed_items=0,
                retained_items=0,
                excluded_items=0,
                price_statistics=FirstPagePriceStatisticsOutput(
                    sample_size=empty_statistics.sample_size,
                    minimum=empty_statistics.minimum,
                    q1=empty_statistics.q1,
                    median=empty_statistics.median,
                    q3=empty_statistics.q3,
                    maximum=empty_statistics.maximum,
                    low_outlier_threshold=empty_statistics.low_outlier_threshold,
                ),
                top_items=[],
                limitations=list(_FIRST_PAGE_LIMITATIONS),
            )

        profile_record = self._jobs.get_selection_profile(job.job_id)
        if profile_record is None:
            raise RepositoryError("研究任务缺少独立筛选档案。")
        product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
        retained: list[
            tuple[
                tuple[int, int, int, int, int, int, str],
                ParsedSearchItem,
                ClassificationDecision,
                ListCandidateEvaluation,
                ListCandidateDetailRank,
            ]
        ] = []
        for item in record.items:
            classification = classify_search_item(
                item,
                target_model=request.original_keyword,
                exclude_terms=request.exclude_terms,
            )
            evaluation = evaluate_list_candidate(
                item,
                classification.relevance,
                profile_record.profile,
                product_context=product_context,
            )
            if not evaluation.selected:
                continue
            detail_rank = rank_list_candidate_for_detail(
                item,
                preferred_min_price_cents=request.min_price_cents,
                preferred_max_price_cents=request.max_price_cents,
                gift_terms=profile_record.profile.gift_terms,
            )
            sort_key = (
                int(evaluation.priority),
                *detail_rank.sort_key,
                item.raw_position,
                item.item_id,
            )
            retained.append((sort_key, item, classification, evaluation, detail_rank))
        retained.sort(key=lambda entry: entry[0])

        prices = [
            item.price_cents for _, item, _, _, _ in retained if item.price_cents is not None and item.price_cents > 0
        ]
        statistics = calculate_price_statistics(prices)
        top_items: list[FirstPageCandidateOutput] = []
        for _, item, classification, evaluation, detail_rank in retained[:10]:
            if item.title is None or item.price_cents is None:
                raise RepositoryError("首屏商品缺少已持久化的标题或价格。")
            top_items.append(
                FirstPageCandidateOutput(
                    candidate_id=item.item_id,
                    title=_bounded_text(item.title, 1000),
                    price=_cents_to_yuan(item.price_cents),
                    original_price=(
                        None if item.original_price_cents is None else _cents_to_yuan(item.original_price_cents)
                    ),
                    region=(None if item.region is None else _bounded_text(item.region, 200)),
                    thumbnail_url=(
                        item.thumbnail_url
                        if item.thumbnail_url is not None and _is_safe_image_url(item.thumbnail_url)
                        else None
                    ),
                    list_excerpt=_list_excerpt_from_payload(item.list_snapshot),
                    relevance=cast(Literal["relevant", "uncertain"], classification.relevance.value),
                    selection_reason=evaluation.reason,
                    selection_priority=int(evaluation.priority),
                    price_band_match=detail_rank.price_band_match,
                    near_new_terms=[signal.term for signal in detail_rank.near_new_evidence],
                    included_gift_terms=list(detail_rank.included_gift_terms),
                    information_completeness=detail_rank.information_completeness,
                )
            )
        return FirstPageSnapshotOutput(
            ready=True,
            keyword=record.keyword,
            captured_at=record.fetched_at,
            source=cast(Literal["network_response", "dom_fallback"], record.source),
            coverage="first_page_only",
            raw_items=record.raw_item_count,
            parsed_items=len(record.items),
            retained_items=len(retained),
            excluded_items=len(record.items) - len(retained),
            price_statistics=FirstPagePriceStatisticsOutput(
                sample_size=statistics.sample_size,
                minimum=statistics.minimum,
                q1=statistics.q1,
                median=statistics.median,
                q3=statistics.q3,
                maximum=statistics.maximum,
                low_outlier_threshold=statistics.low_outlier_threshold,
            ),
            top_items=top_items,
            limitations=list(_FIRST_PAGE_LIMITATIONS),
        )

    def _provisional_preview(self, job: JobRecord) -> ProvisionalPreviewOutput:
        row = self._connection.execute(
            """
            SELECT
                (SELECT count(DISTINCT attempt.item_id)
                   FROM detail_attempt attempt
                  WHERE attempt.job_id = ?1
                    AND attempt.status IN ('succeeded', 'permanent_failure')) AS attempted,
                (SELECT count(DISTINCT detail.item_id)
                   FROM item_detail detail
                   JOIN detail_attempt attempt ON attempt.attempt_id = detail.attempt_id
                  WHERE detail.job_id = ?1 AND attempt.status = 'succeeded') AS succeeded,
                sum(CASE WHEN relevance IN ('relevant', 'uncertain')
                              AND detail_selected = 1
                              AND detail_status = 'pending'
                         THEN 1 ELSE 0 END) AS remaining
            FROM research_item
            WHERE job_id = ?1
            """,
            (job.job_id,),
        ).fetchone()
        if row is None:
            raise RepositoryError("暂定分析进度读取失败。")
        attempted = int(row["attempted"] or 0)
        succeeded = int(row["succeeded"] or 0)
        remaining = int(row["remaining"] or 0)
        preference_ready = self._analyzer.count_provisional_preference_ready(job.job_id) if succeeded else 0
        active_detail_state = job.state is TaskState.COLLECTING_DETAILS or (
            job.state is TaskState.WAITING_BUDGET and job.blocked_from_state is TaskState.COLLECTING_DETAILS
        )
        ready = bool(
            active_detail_state
            and succeeded > 0
            and attempted >= _PROVISIONAL_PREVIEW_MINIMUM_DETAILS
            and (
                preference_ready >= _PROVISIONAL_PREVIEW_READY_CANDIDATES
                or attempted >= _PROVISIONAL_PREVIEW_TARGET_DETAILS
            )
        )
        return ProvisionalPreviewOutput(
            ready=ready,
            minimum_details=_PROVISIONAL_PREVIEW_MINIMUM_DETAILS,
            target_details=_PROVISIONAL_PREVIEW_TARGET_DETAILS,
            preference_ready_candidates=preference_ready,
            attempted_details=attempted,
            successful_details=succeeded,
            remaining_details=remaining,
        )

    def _require_provisional_preview(self, job: JobRecord) -> ProvisionalPreviewOutput:
        preview = self._provisional_preview(job)
        if preview.ready:
            return preview
        raise _tool_error(
            "provisional_analysis_not_ready",
            "高潜详情样本尚未达到暂定分析门槛，请根据任务进度继续等待。",
            retryable=True,
            details={
                "job_id": job.job_id,
                "state": job.state.value,
                "minimum_details": preview.minimum_details,
                "target_details": preview.target_details,
                "preference_ready_candidates": preview.preference_ready_candidates,
                "attempted_details": preview.attempted_details,
                "successful_details": preview.successful_details,
                "remaining_details": preview.remaining_details,
            },
        )

    def _provisional_ranked_candidates(self, job: JobRecord) -> dict[str, CandidateAnalysis]:
        candidates = self._analyzer.get_provisional_candidates(job.job_id)
        return {candidate.item_id: candidate for candidate in candidates}

    def _analysis_not_ready(self, job_id: str, *, job: JobRecord | None = None) -> ToolError:
        snapshot = self._jobs.get_job(job_id) if job is None else job
        details: dict[str, JsonValue] = {"job_id": job_id}
        if snapshot is not None:
            details.update(
                {
                    "state": snapshot.state.value,
                    "revision": snapshot.revision,
                    "analysis_version": snapshot.analysis_version,
                    "analysis_revision": snapshot.analysis_revision,
                }
            )
        return _tool_error(
            "analysis_not_ready",
            "本地候选分析尚未形成当前版本的完整快照，请根据任务进度稍后重试。",
            retryable=True,
            details=details,
        )

    def _candidate_display(self, job_id: str, item_ids: Sequence[str]) -> dict[str, sqlite3.Row]:
        if not item_ids:
            return {}
        placeholders = ",".join("?" for _ in item_ids)
        rows = self._connection.execute(
            f"""
            WITH {JOB_SCOPED_ITEM_SNAPSHOT_EVIDENCE_CTE},
                 {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT ri.*,
                   COALESCE(effective.effective_title, snapshot.title) AS compact_title,
                   COALESCE(effective.effective_price_cents, snapshot.price_cents) AS compact_price_cents,
                   detail.condition_text AS compact_condition,
                   effective.initial_title,
                   effective.initial_price_cents,
                   effective.initial_checked_at AS detail_collected_at,
                   effective.initial_availability_status AS detail_availability_status,
                   snapshot.region AS compact_region,
                   snapshot.thumbnail_url AS compact_thumbnail_url,
                   snapshot.list_snapshot_json AS compact_list_snapshot_json,
                   enrichment.availability_status AS refresh_status,
                   effective.refreshed_availability_status,
                   effective.refresh_checked_at,
                   effective.refreshed_price_cents,
                   effective.refreshed_title,
                   (SELECT count(*) FROM item_image image
                    WHERE image.job_id = ri.job_id AND image.item_id = ri.item_id) AS detail_image_count
            FROM research_item ri
            LEFT JOIN item_detail detail
              ON detail.job_id = ri.job_id AND detail.item_id = ri.item_id
            LEFT JOIN effective_item_values effective
              ON effective.job_id = ri.job_id AND effective.item_id = ri.item_id
            LEFT JOIN latest_item_snapshot_evidence snapshot
              ON snapshot.job_id = ri.job_id AND snapshot.item_id = ri.item_id
            LEFT JOIN candidate_enrichment enrichment
              ON enrichment.job_id = ri.job_id AND enrichment.item_id = ri.item_id
            WHERE ri.job_id = ?1 AND ri.item_id IN ({placeholders})
            """,
            (job_id, *item_ids),
        )
        return {str(row["item_id"]): row for row in rows}

    def _candidate_summary(
        self,
        record: CandidateRecord,
        display: Mapping[str, sqlite3.Row],
        ranked: Mapping[str, CandidateAnalysis],
        *,
        include_analysis_details: bool = True,
    ) -> CandidateSummaryOutput:
        row = display.get(record.item_id)
        analysis = ranked.get(record.item_id)
        region = None if row is None or row["compact_region"] is None else str(row["compact_region"])
        condition = None if row is None or row["compact_condition"] is None else str(row["compact_condition"])
        return _candidate_summary_output(
            item_id=record.item_id,
            title=record.title,
            price_cents=record.price_cents,
            relevance=record.relevance,
            exclusion_reason=record.exclusion_reason,
            detail_status=record.detail_status,
            score=record.score,
            rank_position=record.rank_position,
            first_seen_at=record.first_seen_at,
            last_seen_at=record.last_seen_at,
            region=region,
            condition=condition,
            analysis=analysis,
            include_analysis_details=include_analysis_details,
            context_row=row,
        )

    def _frontier_candidate_page(
        self,
        request: ListCandidatesRequest,
        ranked: Mapping[str, CandidateAnalysis],
        *,
        analysis_scope: AnalysisScopeValue,
        total_override: int | None = None,
    ) -> CandidatePageOutput:
        """从最终或暂定评分快照返回不可翻页的有界多样前沿。"""
        eligible = tuple(
            candidate
            for candidate in ranked.values()
            if request.relevance == "all" or _analysis_relevance(candidate) == request.relevance
        )
        if total_override is None:
            total = self._jobs.list_candidates(
                request.job_id,
                limit=1,
                relevance=request.relevance,
                order_by="stable",
            ).total
        else:
            total = len(eligible)
        frontier = select_candidate_frontier(eligible, limit=request.limit)
        display = self._candidate_display(request.job_id, tuple(candidate.item_id for candidate in frontier))
        records: list[CandidateRecord] = []
        for candidate in frontier:
            row = display.get(candidate.item_id)
            if row is None:
                raise RepositoryError("调查前沿候选未能从同一快照读取。")
            records.append(
                CandidateRecord(
                    job_id=request.job_id,
                    item_id=candidate.item_id,
                    title=None if row["compact_title"] is None else str(row["compact_title"]),
                    price_cents=None if row["compact_price_cents"] is None else int(row["compact_price_cents"]),
                    relevance=str(row["relevance"]),
                    exclusion_reason=None if row["exclusion_reason"] is None else str(row["exclusion_reason"]),
                    detail_status=str(row["detail_status"]),
                    score=candidate.score,
                    rank_position=candidate.rank_position,
                    first_seen_at=_parse_time(str(row["first_seen_at"])),
                    last_seen_at=_parse_time(str(row["last_seen_at"])),
                )
            )
        return CandidatePageOutput(
            job_id=request.job_id,
            snapshot_revision=self._require_job(request.job_id).revision,
            analysis_scope=analysis_scope,
            projection=request.projection,
            items=[self._candidate_summary(record, display, ranked) for record in records],
            next_cursor=None,
            has_more=total > len(records),
            total=total,
        )

    def _candidate_details(
        self,
        job_id: str,
        candidate_ids: Sequence[str],
        ranked: Mapping[str, CandidateAnalysis],
        *,
        snapshot_revision: int,
        analysis_scope: AnalysisScopeValue,
    ) -> CandidateDetailsOutput:
        placeholders = ",".join("?" for _ in candidate_ids)
        rows = self._connection.execute(
            f"""
            WITH {JOB_SCOPED_EFFECTIVE_ITEM_VALUES_CTE}
            SELECT detail.*,
                   effective.effective_title,
                   effective.effective_price_cents,
                   profile.display_name AS profile_display_name,
                   profile.public_metrics_json AS profile_metrics_json,
                   profile.collected_at AS profile_collected_at,
                   enrichment.availability_status AS refresh_status,
                   effective.refreshed_availability_status,
                   effective.refresh_checked_at,
                   effective.refreshed_price_cents,
                   effective.refreshed_title
            FROM research_item item
            JOIN item_detail detail
              ON detail.job_id = item.job_id AND detail.item_id = item.item_id
            JOIN detail_attempt attempt
              ON attempt.attempt_id = detail.attempt_id AND attempt.status = 'succeeded'
            JOIN effective_item_values effective
              ON effective.job_id = detail.job_id AND effective.item_id = detail.item_id
            LEFT JOIN seller_snapshot profile
              ON profile.job_id = detail.job_id AND profile.seller_id = detail.seller_id
            LEFT JOIN candidate_enrichment enrichment
              ON enrichment.job_id = detail.job_id AND enrichment.item_id = detail.item_id
            WHERE item.job_id = ?1 AND item.item_id IN ({placeholders})
              AND item.detail_status = 'succeeded'
            """,
            (job_id, *candidate_ids),
        )
        by_id = {str(row["item_id"]): row for row in rows}
        display = self._candidate_display(job_id, tuple(by_id))
        items: list[CandidateDetailOutput] = []
        missing: list[str] = []
        for candidate_id in candidate_ids:
            row = by_id.get(candidate_id)
            analysis = ranked.get(candidate_id)
            if row is None or analysis is None:
                missing.append(candidate_id)
                continue
            display_row = display.get(candidate_id)
            if display_row is None:
                raise RepositoryError("候选详情与当前分析快照关联不一致。")
            image_rows = tuple(
                self._connection.execute(
                    "SELECT * FROM item_image WHERE job_id = ? AND item_id = ? ORDER BY position LIMIT 5",
                    (job_id, candidate_id),
                )
            )
            image_count = int(
                self._connection.execute(
                    "SELECT count(*) FROM item_image WHERE job_id = ? AND item_id = ?",
                    (job_id, candidate_id),
                ).fetchone()[0]
            )
            source_rows = tuple(
                self._connection.execute(
                    """
                    SELECT source_url FROM item_image
                    WHERE job_id = ? AND item_id = ?
                    ORDER BY position LIMIT ?
                    """,
                    (job_id, candidate_id, _MAX_DETAIL_IMAGE_URLS + 1),
                )
            )
            safe_image_urls = [
                str(image["source_url"]) for image in source_rows if _is_safe_image_url(str(image["source_url"]))
            ]
            items.append(
                CandidateDetailOutput(
                    candidate_id=candidate_id,
                    item_id=candidate_id,
                    title=_bounded_text(analysis.title, 1000),
                    price=_cents_to_yuan(analysis.price_cents),
                    original_price=(
                        None
                        if row["original_price_cents"] is None
                        else _cents_to_yuan(int(row["original_price_cents"]))
                    ),
                    description=_bounded_text(str(row["description"]), 20_000),
                    condition=(
                        None if row["condition_text"] is None else _bounded_text(str(row["condition_text"]), 500)
                    ),
                    published_at=(
                        None if row["published_at"] is None else _bounded_text(str(row["published_at"]), 200)
                    ),
                    collected_at=_parse_time(str(row["collected_at"])),
                    interaction_metrics=_nonnegative_integer_map(row["interaction_metrics_json"]),
                    public_comments=_public_comments(row["public_comments_json"]),
                    seller=_seller_snapshot(row),
                    image_count=image_count,
                    images=[_image_evidence(image) for image in image_rows],
                    image_urls=safe_image_urls[:_MAX_DETAIL_IMAGE_URLS],
                    image_urls_truncated=image_count > len(safe_image_urls[:_MAX_DETAIL_IMAGE_URLS]),
                    availability=_candidate_availability(display_row),
                    summary=_candidate_summary_output(
                        item_id=candidate_id,
                        title=analysis.title,
                        price_cents=analysis.price_cents,
                        relevance=str(display_row["relevance"]),
                        exclusion_reason=(
                            None if display_row["exclusion_reason"] is None else str(display_row["exclusion_reason"])
                        ),
                        detail_status=str(display_row["detail_status"]),
                        score=analysis.score,
                        rank_position=analysis.rank_position,
                        first_seen_at=_parse_time(str(display_row["first_seen_at"])),
                        last_seen_at=_parse_time(str(display_row["last_seen_at"])),
                        region=analysis.region,
                        condition=analysis.condition_text,
                        analysis=analysis,
                        context_row=display_row,
                    ),
                )
            )
        return CandidateDetailsOutput(
            job_id=job_id,
            snapshot_revision=snapshot_revision,
            analysis_scope=analysis_scope,
            items=items,
            missing_candidate_ids=missing,
        )

    def _candidate_images(
        self,
        job_id: str,
        candidate_ids: Sequence[str],
        maximum: int,
    ) -> tuple[CandidateImagesOutput, tuple[BinaryAttachment, ...]]:
        placeholders = ",".join("?" for _ in candidate_ids)
        eligible = {
            str(row["item_id"])
            for row in self._connection.execute(
                f"""
                SELECT item_id FROM candidate_enrichment
                WHERE job_id = ? AND image_requested = 1 AND item_id IN ({placeholders})
                """,
                (job_id, *candidate_ids),
            )
        }
        groups: list[CandidateImageGroupOutput] = []
        missing: list[str] = []
        attachments: list[BinaryAttachment] = []
        attachment_bytes = 0
        for candidate_id in candidate_ids:
            if candidate_id not in eligible:
                missing.append(candidate_id)
                continue
            rows = tuple(
                self._connection.execute(
                    """
                    SELECT * FROM item_image
                    WHERE job_id = ? AND item_id = ? AND status = 'cached' AND position <= ?
                    ORDER BY position LIMIT ?
                    """,
                    (job_id, candidate_id, maximum, maximum),
                )
            )
            verified: list[_VerifiedImage] = []
            for row in rows:
                image = self._read_cached_image(row, candidate_id=candidate_id)
                attachment_bytes += len(image.attachment.data)
                if attachment_bytes > MAX_TOOL_ATTACHMENT_BYTES:
                    raise _tool_error(
                        "image_response_too_large",
                        "本次图片证据超过 25 MiB 总上限，请减少候选或每项图片数。",
                        retryable=False,
                        details={},
                    )
                verified.append(image)
            groups.append(
                CandidateImageGroupOutput(
                    candidate_id=candidate_id,
                    images=[image.metadata for image in verified],
                )
            )
            attachments.extend(image.attachment for image in verified)
        return (
            CandidateImagesOutput(job_id=job_id, candidates=groups, missing_candidate_ids=missing),
            tuple(attachments),
        )

    def _read_cached_image(self, row: sqlite3.Row, *, candidate_id: str) -> _VerifiedImage:
        cached_name = row["cached_name"]
        if not isinstance(cached_name, str) or _CACHED_IMAGE_NAME_RE.fullmatch(cached_name) is None:
            raise _cached_image_error(candidate_id, row["image_id"])
        _assert_images_root_current(self._configured_images_root, self._images_root)
        path = self._images_root / cached_name
        if path.is_symlink() or _is_reparse_point(path):
            raise _cached_image_error(candidate_id, row["image_id"])
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            raise _cached_image_error(candidate_id, row["image_id"]) from None
        if not resolved.is_relative_to(self._images_root) or resolved != path:
            raise _cached_image_error(candidate_id, row["image_id"])
        try:
            with resolved.open("rb") as stream:
                before = os.fstat(stream.fileno())
                data = stream.read(DEFAULT_SAFETY_POLICY.max_image_bytes + 1)
                after = os.fstat(stream.fileno())
        except OSError:
            raise _cached_image_error(candidate_id, row["image_id"]) from None
        try:
            resolved_after = path.resolve(strict=True)
        except OSError:
            raise _cached_image_error(candidate_id, row["image_id"]) from None
        if (
            _file_identity(before) != _file_identity(after)
            or path.is_symlink()
            or _is_reparse_point(path)
            or resolved_after != resolved
            or not 0 < len(data) <= DEFAULT_SAFETY_POLICY.max_image_bytes
        ):
            raise _cached_image_error(candidate_id, row["image_id"])
        digest = sha256(data).hexdigest()
        try:
            with Image.open(BytesIO(data)) as image:
                image_format = image.format
                width, height = image.size
                image.verify()
        except (OSError, UnidentifiedImageError, ValueError):
            raise _cached_image_error(candidate_id, row["image_id"]) from None
        mime_type = Image.MIME.get(image_format or "")
        if mime_type not in {"image/jpeg", "image/png", "image/webp"}:
            raise _cached_image_error(candidate_id, row["image_id"])
        expected = (
            row["mime_type"],
            row["byte_size"],
            row["width"],
            row["height"],
            row["sha256"],
        )
        actual = (mime_type, len(data), width, height, digest)
        if expected != actual or width > 1600 or height > 1600:
            raise _cached_image_error(candidate_id, row["image_id"])
        metadata = _image_evidence(row)
        return _VerifiedImage(
            metadata=metadata,
            attachment=BinaryAttachment(
                mime_type=cast(Literal["image/jpeg", "image/png", "image/webp"], mime_type), data=data
            ),
        )

    def _purchase_option_page(
        self,
        job: JobRecord,
        page: Page[PurchaseOptionRecord],
    ) -> PurchaseOptionPageOutput:
        if any(record.job_id != job.job_id or record.analysis_revision != job.revision for record in page.items):
            raise RepositoryError("购买方案与当前研究任务快照不一致。")
        candidate_ids = tuple(dict.fromkeys(item.item_id for record in page.items for item in record.items))
        offers = self._price_basis(job.job_id, candidate_ids)
        offer_by_id = {offer.candidate_id: offer for offer in offers}
        if set(offer_by_id) != set(candidate_ids):
            raise RepositoryError("购买方案缺少规范报价证据。")
        quantity_evidence: list[QuantityEvidenceOutput] = []
        for record in page.items:
            for item in record.items:
                offer = offer_by_id[item.item_id]
                quantity_evidence.append(
                    QuantityEvidenceOutput(
                        option_id=record.option_id,
                        candidate_id=item.item_id,
                        purchase_quantity=item.quantity,
                        included_quantity_min=offer.included_quantity_min,
                        included_quantity_max=offer.included_quantity_max,
                        available_quantity=offer.available_quantity,
                        contribution_min=(
                            None if offer.included_quantity_min is None else offer.included_quantity_min * item.quantity
                        ),
                        contribution_max=(
                            None if offer.included_quantity_max is None else offer.included_quantity_max * item.quantity
                        ),
                    )
                )
        compatibility = self._compatibility_matrix(job.job_id, candidate_ids)
        return PurchaseOptionPageOutput(
            job_id=job.job_id,
            snapshot_revision=job.revision,
            items=[_purchase_option_output(record) for record in page.items],
            price_basis=list(offers),
            quantity_evidence=quantity_evidence,
            compatibility_matrix=list(compatibility),
            next_cursor=page.next_cursor,
            has_more=page.has_more,
            total=page.total,
        )

    def _price_basis(self, job_id: str, candidate_ids: Sequence[str]) -> tuple[PriceBasisOutput, ...]:
        if not candidate_ids:
            return ()
        placeholders = ",".join("?" for _ in candidate_ids)
        rows = self._connection.execute(
            f"""
            SELECT * FROM normalized_offer
            WHERE job_id = ? AND item_id IN ({placeholders})
            ORDER BY item_id
            """,
            (job_id, *candidate_ids),
        ).fetchall()
        return tuple(
            PriceBasisOutput(
                candidate_id=str(row["item_id"]),
                offer_kind=cast(
                    Literal[
                        "explicit_bundle",
                        "single_unit",
                        "multi_quantity",
                        "variant_starting_price",
                        "random_fulfillment",
                        "unknown",
                    ],
                    str(row["offer_kind"]),
                ),
                included_quantity_min=(
                    None if row["included_quantity_min"] is None else int(row["included_quantity_min"])
                ),
                included_quantity_max=(
                    None if row["included_quantity_max"] is None else int(row["included_quantity_max"])
                ),
                available_quantity=None if row["available_quantity"] is None else int(row["available_quantity"]),
                unit_price=None if row["unit_price_cents"] is None else _cents_to_yuan(int(row["unit_price_cents"])),
                shipping=None if row["shipping_cents"] is None else _cents_to_yuan(int(row["shipping_cents"])),
                add_on=None if row["add_on_cents"] is None else _cents_to_yuan(int(row["add_on_cents"])),
                total_price_min=(
                    None if row["total_price_min_cents"] is None else _cents_to_yuan(int(row["total_price_min_cents"]))
                ),
                total_price_max=(
                    None if row["total_price_max_cents"] is None else _cents_to_yuan(int(row["total_price_max_cents"]))
                ),
                price_confidence=cast(
                    Literal["explicit", "derived", "uncertain"],
                    str(row["price_confidence"]),
                ),
                seller_id=None if row["seller_id"] is None else _bounded_text(str(row["seller_id"]), 160),
                part_number=(None if row["part_number"] is None else _bounded_text(str(row["part_number"]), 160)),
                evidence=_bounded_string_list(
                    _json_object(row["evidence_json"]).get("evidence"),
                    maximum_count=20,
                    maximum_length=200,
                ),
            )
            for row in rows
        )

    def _compatibility_matrix(
        self,
        job_id: str,
        candidate_ids: Sequence[str],
    ) -> tuple[CompatibilityMatrixEntryOutput, ...]:
        if not candidate_ids:
            return ()
        placeholders = ",".join("?" for _ in candidate_ids)
        rows = self._connection.execute(
            f"""
            SELECT * FROM compatibility_evidence
            WHERE job_id = ? AND item_id IN ({placeholders})
            ORDER BY item_id, attribute_key, collected_at, evidence_id
            """,
            (job_id, *candidate_ids),
        ).fetchall()
        if len(rows) > 6400:
            raise RepositoryError("购买方案兼容证据超过单页安全上限。")
        return tuple(
            CompatibilityMatrixEntryOutput(
                candidate_id=str(row["item_id"]),
                attribute_key=str(row["attribute_key"]),
                value=_strict_json_value(row["value_json"]),
                source=cast(Literal["list", "detail", "seller", "image", "user"], str(row["source"])),
                confidence=cast(Literal["explicit", "inferred", "unknown"], str(row["confidence"])),
                conflict=bool(row["conflict"]),
                evidence_text=str(row["evidence_text"]),
                collected_at=_parse_time(str(row["collected_at"])),
            )
            for row in rows
        )

    def _v02_report(self, job: JobRecord) -> V02ResearchReportOutput | None:
        if job.workflow_version != 2:
            return None
        goal = self._jobs.get_purchase_goal(job.job_id)
        draft = self._jobs.get_research_draft_for_job(job.job_id)
        page = self._jobs.list_purchase_options(
            job.job_id,
            limit=20,
            statuses=(PurchaseOptionStatus.COMPLETE, PurchaseOptionStatus.CONDITIONAL),
        )
        evidence_page = self._purchase_option_page(job, page)
        return V02ResearchReportOutput(
            purchase_goal=_purchase_goal_output(goal),
            calibration=None if draft is None else self._research_calibration(draft),
            option_progress=self._purchase_option_progress(job),
            price_basis=evidence_page.price_basis,
            quantity_evidence=evidence_page.quantity_evidence,
            compatibility_matrix=evidence_page.compatibility_matrix,
            purchase_options=evidence_page.items,
            purchase_options_truncated=evidence_page.has_more,
        )

    def _report(
        self,
        report: ResearchReport,
        *,
        job: JobRecord,
        include_top_candidates: bool,
    ) -> ResearchReportOutput:
        if (
            job.job_id != report.job_id
            or job.state is not report.state
            or job.analysis_version != report.analysis_version
            or job.analysis_revision != job.revision
            or job.finished_at is None
        ):
            raise AnalysisError("市场报告与当前研究任务快照不一致。")
        top = report.top_candidates if include_top_candidates else ()
        display = self._candidate_display(report.job_id, tuple(candidate.item_id for candidate in top))
        summaries: list[CandidateSummaryOutput] = []
        for candidate in top:
            row = display.get(candidate.item_id)
            if row is None:
                raise AnalysisError("报告候选与研究任务关联不一致。")
            summaries.append(
                _candidate_summary_output(
                    item_id=candidate.item_id,
                    title=candidate.title,
                    price_cents=candidate.price_cents,
                    relevance=str(row["relevance"]),
                    exclusion_reason=None if row["exclusion_reason"] is None else str(row["exclusion_reason"]),
                    detail_status=str(row["detail_status"]),
                    score=candidate.score,
                    rank_position=candidate.rank_position,
                    first_seen_at=_parse_time(str(row["first_seen_at"])),
                    last_seen_at=_parse_time(str(row["last_seen_at"])),
                    region=candidate.region,
                    condition=candidate.condition_text,
                    analysis=candidate,
                    context_row=row,
                )
            )
        return ResearchReportOutput(
            job_id=report.job_id,
            state=report.state.value,
            analysis_version=report.analysis_version,
            collected_from=report.collected_from,
            collected_to=report.collected_to,
            finished_at=job.finished_at,
            cache_reused=report.cache_reused,
            coverage_conclusion=report.coverage_conclusion,
            research_request=self._research_request(job),
            selection_profile=self._selection_profile(job.job_id),
            request_fingerprint=job.normalized_request_hash,
            platform_navigation_counts=self._platform_navigation_counts(job.job_id),
            candidate_scan=_optional_candidate_scan_output(self._jobs.get_candidate_scan(job.job_id)),
            queries=[
                QueryProgressOutput(
                    keyword=query.keyword,
                    position=query.position,
                    pages=query.pages,
                    raw_items=query.raw_items,
                    unique_items=query.unique_items,
                    relevant_items=query.relevant_items,
                    stop_reason=query.stop_reason,
                    coverage=cast(Literal["not_started", "collecting", "complete", "partial"], query.coverage),
                )
                for query in report.queries
            ],
            counts=ResearchCountsOutput(
                raw_items=report.counts.raw_items,
                unique_items=report.counts.unique_items,
                relevant_items=report.counts.relevant_items,
                uncertain_items=report.counts.uncertain_items,
                excluded_items=report.counts.excluded_items,
                details_attempted=report.counts.details_attempted,
                details_succeeded=report.counts.details_succeeded,
                scored_items=report.counts.scored_items,
                sellers_attempted=report.counts.sellers_attempted,
                sellers_succeeded=report.counts.sellers_succeeded,
                images_attempted=report.counts.images_attempted,
                images_succeeded=report.counts.images_succeeded,
            ),
            detail_success_rate=report.detail_success_rate,
            seller_success_rate=report.seller_success_rate,
            image_success_rate=report.image_success_rate,
            price_statistics=PriceStatisticsOutput(
                sample_size=report.price_statistics.sample_size,
                minimum=report.price_statistics.minimum,
                q1=report.price_statistics.q1,
                median=report.price_statistics.median,
                q3=report.price_statistics.q3,
                maximum=report.price_statistics.maximum,
                low_outlier_threshold=report.price_statistics.low_outlier_threshold,
            ),
            top_candidates=summaries,
            warnings=list(report.warnings),
            v02=self._v02_report(job),
        )


def _parse_request[T: _RequestModel](
    model: type[T],
    arguments: Mapping[str, JsonValue],
    tool_name: str,
) -> T:
    try:
        return model.model_validate(dict(arguments), strict=True)
    except (ValidationError, TypeError, ValueError):
        raise _tool_error(
            "invalid_tool_arguments",
            "工具参数不符合只读契约。",
            retryable=False,
            details={"tool_name": tool_name},
        ) from None


def _model_payload(model: _OutputModel) -> dict[str, JsonValue]:
    return cast(dict[str, JsonValue], model.model_dump(mode="json", exclude_unset=True))


def _tool_error(
    code: str,
    message: str,
    *,
    retryable: bool,
    details: dict[str, JsonValue],
) -> ToolError:
    return ToolError(ErrorEnvelope(code=code, message=message, retryable=retryable, details=details))


def _domain_error(code: str, error: Exception, *, retryable: bool) -> ToolError:
    message = _DOMAIN_ERROR_MESSAGES.get(code, "本地组件拒绝了当前操作，内部异常内容已隐藏。")
    details: dict[str, JsonValue] = {"error_type": type(error).__name__}
    if isinstance(error, SessionStateError):
        details["stage"] = error.stage.value
    return _tool_error(code, message, retryable=retryable, details=details)


def _price_to_cents(value: PriceInput | None) -> int | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        cents = amount * 100
    except (InvalidOperation, ValueError):
        raise _tool_error(
            "invalid_price",
            "价格必须是最多保留两位小数的有限人民币金额。",
            retryable=False,
            details={},
        ) from None
    if not amount.is_finite() or cents != cents.to_integral_value() or not 0 <= cents <= _MAX_SQLITE_INTEGER:
        raise _tool_error(
            "invalid_price",
            "价格必须是最多保留两位小数的有限人民币金额。",
            retryable=False,
            details={},
        )
    return int(cents)


def _cents_to_yuan(cents: int) -> int | float:
    return cents // 100 if cents % 100 == 0 else cents / 100


def _constraint_value_from_input(
    value: HardwareScalarInput | list[HardwareScalarInput],
) -> ConstraintValue:
    if isinstance(value, list):
        return tuple(value)
    return value


def _device_profile_from_input(request: DeviceProfileInput) -> DeviceProfile:
    return DeviceProfile(
        profile_id=request.profile_id,
        display_name=request.display_name,
        device_model=request.device_model,
        component_type=ComponentType(request.component_type),
        attributes=tuple(
            HardwareAttribute(
                key=attribute.key,
                value=attribute.value,
                unit=attribute.unit,
            )
            for attribute in request.attributes
        ),
    )


def _purchase_goal_from_input(request: PurchaseGoalInput) -> PurchaseGoal:
    return PurchaseGoal(
        component_type=ComponentType(request.component_type),
        target_quantity=request.target_quantity,
        hard_constraints=tuple(
            HardwareConstraint(
                key=constraint.key,
                operator=ConstraintOperator(constraint.operator),
                value=_constraint_value_from_input(constraint.value),
                unit=constraint.unit,
            )
            for constraint in request.hard_constraints
        ),
        preferences=tuple(
            HardwarePreference(
                key=preference.key,
                desired_value=_constraint_value_from_input(preference.desired_value),
                strength=PreferenceStrength(preference.strength),
                max_premium_cents=_price_to_cents(preference.max_premium),
            )
            for preference in request.preferences
        ),
        total_budget_min_cents=_price_to_cents(request.total_budget_min),
        total_budget_max_cents=_price_to_cents(request.total_budget_max),
        allowed_option_kinds=tuple(PurchaseOptionKind(kind) for kind in request.allowed_option_kinds),
    )


def _device_profile_output(record: DeviceProfileRecord) -> DeviceProfileOutput:
    profile = record.profile
    return DeviceProfileOutput(
        profile_id=profile.profile_id,
        revision=record.revision,
        profile_hash=profile.canonical_hash,
        display_name=profile.display_name,
        device_model=profile.device_model,
        component_type=profile.component_type.value,
        attributes=[
            HardwareAttributeOutput(key=attribute.key, value=_json_value(attribute.value), unit=attribute.unit)
            for attribute in profile.attributes
        ],
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _purchase_goal_definition_output(goal: PurchaseGoal) -> PurchaseGoalDefinitionOutput:
    return PurchaseGoalDefinitionOutput(
        component_type=goal.component_type.value,
        target_quantity=goal.target_quantity,
        total_budget_min=(None if goal.total_budget_min_cents is None else _cents_to_yuan(goal.total_budget_min_cents)),
        total_budget_max=(None if goal.total_budget_max_cents is None else _cents_to_yuan(goal.total_budget_max_cents)),
        hard_constraints=[
            HardwareConstraintOutput(
                key=constraint.key,
                operator=constraint.operator.value,
                value=_json_value(constraint.value),
                unit=constraint.unit,
            )
            for constraint in goal.hard_constraints
        ],
        preferences=[
            HardwarePreferenceOutput(
                key=preference.key,
                desired_value=_json_value(preference.desired_value),
                strength=preference.strength.value,
                max_premium=(
                    None if preference.max_premium_cents is None else _cents_to_yuan(preference.max_premium_cents)
                ),
            )
            for preference in goal.preferences
        ],
        allowed_option_kinds=[kind.value for kind in goal.allowed_option_kinds],
    )


def _purchase_goal_output(record: PurchaseGoalRecord) -> PurchaseGoalOutput:
    if not isinstance(record.goal, PurchaseGoal) or record.source not in {"explicit", "draft"}:
        raise RepositoryError("v0.2 购买目标记录类型无效。")
    return PurchaseGoalOutput(
        goal_hash=record.goal_hash,
        source=cast(Literal["explicit", "draft"], record.source),
        device_profile_id=record.device_profile_id,
        created_at=record.created_at,
        updated_at=record.updated_at,
        goal=_purchase_goal_definition_output(record.goal),
    )


def _query_probe_output(probe: QueryProbeRecord) -> QueryProbeOutput:
    return QueryProbeOutput(
        probe_id=probe.probe_id,
        attempt_number=probe.attempt_number,
        keyword=probe.keyword,
        status=cast(
            Literal[
                "pending",
                "collecting",
                "accepted",
                "rejected",
                "partial",
                "paused_login",
                "paused_risk",
                "failed",
            ],
            probe.status,
        ),
        raw_items=probe.raw_item_count,
        strong_matches=probe.strong_match_count,
        uncertain_items=probe.uncertain_count,
        conflict_items=probe.conflict_count,
        decision_reason=probe.decision_reason,
        source=cast(Literal["network_response", "dom_fallback"] | None, probe.source),
        started_at=probe.started_at,
        fetched_at=probe.fetched_at,
        finished_at=probe.finished_at,
    )


def _purchase_option_output(record: PurchaseOptionRecord) -> PurchaseOptionOutput:
    return PurchaseOptionOutput(
        option_id=record.option_id,
        rank_position=record.rank_position,
        option_kind=record.option_kind.value,
        status=record.status.value,
        items=[PurchaseOptionItemOutput(candidate_id=item.item_id, quantity=item.quantity) for item in record.items],
        target_quantity=record.target_quantity,
        total_price_min=(
            None if record.total_price_min_cents is None else _cents_to_yuan(record.total_price_min_cents)
        ),
        total_price_max=(
            None if record.total_price_max_cents is None else _cents_to_yuan(record.total_price_max_cents)
        ),
        compatibility_status=record.compatibility_status.value,
        pairing_confidence=record.pairing_confidence.value,
        score=record.score,
        analysis_revision=record.analysis_revision,
        evidence=list(record.evidence),
    )


def _next_effective_check_at(job: JobRecord) -> datetime | None:
    if job.state is TaskState.WAITING_BUDGET:
        return job.resume_at
    if job.state in {TaskState.QUEUED, TaskState.COLLECTING_SEARCH, TaskState.COLLECTING_DETAILS, TaskState.ENRICHING}:
        return job.updated_at + timedelta(minutes=10)
    if job.state is TaskState.AWAITING_SHORTLIST:
        return job.updated_at
    return None


def _bounded_text(value: str, maximum: int) -> str:
    return value if len(value) <= maximum else value[:maximum]


def _selection_profile_output(record: SelectionProfileRecord) -> SelectionProfileOutput:
    profile = record.profile
    return SelectionProfileOutput(
        revision=record.revision,
        profile_hash=record.profile_hash,
        source=cast(Literal["initial", "migrated", "refined"], record.source),
        created_at=record.created_at,
        updated_at=record.updated_at,
        profile=SelectionProfileDefinitionOutput(
            min_price=(None if profile.min_price_cents is None else _cents_to_yuan(profile.min_price_cents)),
            max_price=(None if profile.max_price_cents is None else _cents_to_yuan(profile.max_price_cents)),
            condition_terms=list(profile.condition_terms),
            defect_terms=list(profile.defect_terms),
            accepted_credit_levels=[level.value for level in profile.accepted_credit_levels],
            gift_terms=list(profile.gift_terms),
        ),
    )


def _candidate_scan_output(scan: CandidateScanRecord) -> CandidateScanProofOutput:
    return CandidateScanProofOutput(
        snapshot_revision=scan.snapshot_revision,
        expected_total=scan.expected_total,
        processed_unique=scan.processed_unique,
        page_count=scan.page_count,
        next_cursor=scan.next_cursor,
        complete=scan.complete,
        started_at=scan.started_at,
        updated_at=scan.updated_at,
        completed_at=scan.completed_at,
        shortlist_bound_at=scan.shortlist_bound_at,
    )


def _optional_candidate_scan_output(scan: CandidateScanRecord | None) -> CandidateScanProofOutput | None:
    return None if scan is None else _candidate_scan_output(scan)


def _query_progress(query: QueryCheckpoint) -> QueryProgressOutput:
    return QueryProgressOutput(
        keyword=query.keyword,
        position=query.position,
        pages=query.page_count,
        raw_items=query.raw_item_count,
        unique_items=query.unique_item_count,
        relevant_items=query.relevant_item_count,
        stop_reason=None if query.stop_reason is None else query.stop_reason.value,
        coverage=cast(Literal["not_started", "collecting", "complete", "partial"], query.coverage_state),
    )


def _candidate_summary_output(
    *,
    item_id: str,
    title: str | None,
    price_cents: int | None,
    relevance: str,
    exclusion_reason: str | None,
    detail_status: str,
    score: float | None,
    rank_position: int | None,
    first_seen_at: datetime,
    last_seen_at: datetime,
    region: str | None,
    condition: str | None,
    analysis: CandidateAnalysis | None,
    include_analysis_details: bool = True,
    context_row: sqlite3.Row | None = None,
) -> CandidateSummaryOutput:
    if _CANDIDATE_ID_RE.fullmatch(item_id) is None:
        raise RepositoryError("候选 ID 不符合 MCP 安全契约。")
    evidence = None
    components = None
    if analysis is not None and include_analysis_details:
        evidence = {
            key: EvidenceOutput(value=_summary_evidence_value(key, value.value), source=value.source.value)
            for key, value in analysis.evidence.items()
            if key in _SUMMARY_EVIDENCE_KEYS
        }
        components = [
            ScoreComponentOutput(
                name=component.name,
                value=component.value,
                raw_value=component.raw_value,
                evidence_keys=list(component.evidence_keys),
                reason=component.reason,
            )
            for component in analysis.score_components
        ]
    region_value = analysis.region if analysis is not None else region
    condition_value = analysis.condition_text if analysis is not None else condition
    context_title = _row_value(context_row, "compact_title")
    context_price = _row_value(context_row, "compact_price_cents")
    effective_title = (
        analysis.title
        if analysis is not None
        else str(context_title)
        if isinstance(context_title, str) and context_title
        else title
    )
    effective_price_cents = (
        analysis.price_cents
        if analysis is not None
        else int(context_price)
        if type(context_price) is int and context_price >= 0
        else price_cents
    )
    output = CandidateSummaryOutput(
        candidate_id=item_id,
        item_id=item_id,
        title=None if effective_title is None else _bounded_text(effective_title, 1000),
        price=None if effective_price_cents is None else _cents_to_yuan(effective_price_cents),
        region=None if region_value is None else _bounded_text(region_value, 200),
        condition=None if condition_value is None else _bounded_text(condition_value, 500),
        relevance=cast(Literal["relevant", "uncertain", "excluded"], relevance),
        exclusion_reason=exclusion_reason,
        detail_status=cast(Literal["pending", "succeeded", "failed", "not_applicable"], detail_status),
        score=analysis.score if analysis is not None else score,
        rank_position=analysis.rank_position if analysis is not None else rank_position,
        first_seen_at=first_seen_at,
        last_seen_at=last_seen_at,
        thumbnail_url=_candidate_thumbnail(context_row),
        list_excerpt=_candidate_list_excerpt(context_row),
        price_percentile=None if analysis is None else analysis.price_percentile,
        description_completeness=None if analysis is None else analysis.description_completeness,
        preference_match_ratio=None if analysis is None else analysis.preference_match_ratio,
        risk_labels=[] if analysis is None else list(analysis.risk_labels),
        selection=_candidate_selection(context_row, relevance=relevance, detail_status=detail_status),
        detail_signals=_candidate_detail_signals(context_row),
        detail_image_count=_candidate_detail_image_count(context_row),
        availability=_candidate_availability(context_row),
    )
    if include_analysis_details:
        return output.model_copy(
            update={
                "item_url": f"https://www.goofish.com/item?id={item_id}",
                "seller_signal": (
                    None
                    if analysis is None or analysis.seller_signal is None
                    else _bounded_text(analysis.seller_signal, 1000)
                ),
                "score_components": components,
                "evidence": evidence,
            }
        )
    return output


def _candidate_selection(
    row: sqlite3.Row | None,
    *,
    relevance: str,
    detail_status: str,
) -> CandidateSelectionOutput:
    payload = _json_object(_row_value(row, "selection_evidence_json"))
    raw_evidence = payload.get("evidence")
    evidence = _bounded_string_list(raw_evidence, maximum_count=10, maximum_length=200)
    raw_hash = payload.get("profile_hash")
    profile_hash = raw_hash if isinstance(raw_hash, str) and re.fullmatch(r"[0-9a-f]{64}", raw_hash) else None
    raw_revision = payload.get("profile_revision")
    profile_revision = raw_revision if type(raw_revision) is int and raw_revision >= 1 else None
    raw_source = payload.get("profile_source")
    profile_source = _bounded_text(raw_source, 40) if isinstance(raw_source, str) and raw_source else None
    selected_value = _row_value(row, "detail_selected")
    selected = (
        bool(selected_value)
        if selected_value is not None
        else relevance != "excluded" and detail_status != "not_applicable"
    )
    reason_value = _row_value(row, "detail_selection_reason")
    reason = (
        _bounded_text(str(reason_value), 80) if reason_value is not None and str(reason_value) else "legacy_unfiltered"
    )
    priority_value = _row_value(row, "detail_priority")
    priority = int(priority_value) if type(priority_value) is int and 0 <= priority_value <= 1000 else 100
    return CandidateSelectionOutput(
        detail_selected=selected,
        reason=reason,
        priority=priority,
        profile_hash=profile_hash,
        profile_revision=profile_revision,
        profile_source=profile_source,
        evidence=evidence,
    )


def _candidate_detail_signals(row: sqlite3.Row | None) -> DetailSignalsOutput:
    payload = _json_object(_row_value(row, "detail_signals_json"))
    raw_hash = payload.get("profile_hash")
    profile_hash = raw_hash if isinstance(raw_hash, str) and re.fullmatch(r"[0-9a-f]{64}", raw_hash) else None
    raw_revision = payload.get("profile_revision")
    profile_revision = raw_revision if type(raw_revision) is int and raw_revision >= 1 else None
    raw_source = payload.get("profile_source")
    profile_source = _optional_bounded_text(raw_source, 40)
    calculation_source = _optional_bounded_text(payload.get("calculation_source"), 80)
    computed_at = _optional_parsed_time(payload.get("computed_at"))
    credit_level_value = payload.get("credit_level")
    credit_level = (
        cast(PublicCreditLevelValue, credit_level_value)
        if credit_level_value in {level.value for level in PublicCreditLevel}
        else None
    )
    credit_accepted_value = payload.get("credit_accepted")
    credit_accepted = credit_accepted_value if isinstance(credit_accepted_value, bool) else None
    credit_evidence = _optional_bounded_text(payload.get("credit_evidence"), 200)
    return DetailSignalsOutput(
        profile_hash=profile_hash,
        profile_revision=profile_revision,
        profile_source=profile_source,
        calculation_source=calculation_source,
        computed_at=computed_at,
        near_new_flags=_text_signal_outputs(payload.get("near_new_flags"), maximum=20),
        condition_flags=_text_signal_outputs(payload.get("condition_flags"), maximum=10),
        defect_flags=_text_signal_outputs(payload.get("defect_flags"), maximum=30),
        accessory_defect_flags=_text_signal_outputs(payload.get("accessory_defect_flags"), maximum=30),
        uncertain_defect_flags=_text_signal_outputs(payload.get("uncertain_defect_flags"), maximum=30),
        credit_level=credit_level,
        credit_accepted=credit_accepted,
        credit_evidence=credit_evidence,
        credit_conflict=payload.get("credit_conflict") is True,
        gift_claims=_gift_claim_outputs(payload.get("gift_claims")),
    )


def _candidate_thumbnail(row: sqlite3.Row | None) -> str | None:
    value = _row_value(row, "compact_thumbnail_url")
    return value if isinstance(value, str) and _is_safe_image_url(value) else None


def _candidate_list_excerpt(row: sqlite3.Row | None) -> str | None:
    payload = _json_object(_row_value(row, "compact_list_snapshot_json"))
    return _list_excerpt_from_payload(payload)


def _list_excerpt_from_payload(payload: Mapping[str, object]) -> str | None:
    container_paths = (
        ("data", "item", "main", "exContent"),
        ("item", "main", "exContent"),
        (),
    )
    for path in container_paths:
        raw_container = _mapping_path(payload, path)
        if not isinstance(raw_container, dict):
            continue
        container = cast(dict[object, object], raw_container)
        for key in ("subtitle", "desc", "description"):
            value = container.get(key)
            if not isinstance(value, str):
                continue
            normalized = " ".join(value.split())
            if normalized:
                return _bounded_text(normalized, _MAX_LIST_EXCERPT_LENGTH)
        for key in ("richTitle", "rich_title"):
            normalized = normalize_rich_title_text(
                container.get(key),
                maximum_length=_MAX_LIST_EXCERPT_LENGTH,
            )
            if normalized is not None:
                return normalized
    return None


def _candidate_detail_image_count(row: sqlite3.Row | None) -> int:
    value = _row_value(row, "detail_image_count")
    return int(value) if type(value) is int and value >= 0 else 0


def _candidate_availability(row: sqlite3.Row | None) -> AvailabilityEvidenceOutput:
    initial_title_value = _row_value(row, "initial_title")
    initial_price_value = _row_value(row, "initial_price_cents")
    initial_status = _availability_status(_row_value(row, "detail_availability_status"))
    initial_checked_at = _optional_parsed_time(_row_value(row, "detail_collected_at"))
    refresh_value = _row_value(row, "refresh_status")
    refresh_status = (
        cast(EnrichmentStatusValue, refresh_value)
        if refresh_value in {"not_requested", "pending", "collecting", "succeeded", "failed", "skipped"}
        else "not_requested"
    )
    refreshed_status = _availability_status(_row_value(row, "refreshed_availability_status"))
    refreshed_checked_at = _optional_parsed_time(_row_value(row, "refresh_checked_at"))
    status = refreshed_status if refreshed_status is not None else initial_status
    checked_at = refreshed_checked_at if refreshed_checked_at is not None else initial_checked_at
    refreshed_price_value = _row_value(row, "refreshed_price_cents")
    refreshed_title_value = _row_value(row, "refreshed_title")
    return AvailabilityEvidenceOutput(
        initial_title=(
            _bounded_text(initial_title_value, 1000)
            if isinstance(initial_title_value, str) and initial_title_value
            else None
        ),
        initial_price=(
            _cents_to_yuan(int(initial_price_value))
            if type(initial_price_value) is int and initial_price_value >= 0
            else None
        ),
        initial_status=initial_status,
        initial_checked_at=initial_checked_at,
        refresh_status=refresh_status,
        status=status,
        checked_at=checked_at,
        refreshed_price=(
            _cents_to_yuan(int(refreshed_price_value))
            if type(refreshed_price_value) is int and refreshed_price_value >= 0
            else None
        ),
        refreshed_title=(
            _bounded_text(refreshed_title_value, 1000)
            if isinstance(refreshed_title_value, str) and refreshed_title_value
            else None
        ),
    )


def _analysis_relevance(candidate: CandidateAnalysis) -> str:
    evidence = candidate.evidence.get("relevance")
    value = None if evidence is None else evidence.value
    if value not in {"relevant", "uncertain"}:
        raise RepositoryError("评分候选缺少有效相关性证据。")
    return str(value)


def _seller_snapshot(row: sqlite3.Row) -> SellerSnapshotOutput | None:
    seller_id = row["seller_id"]
    if seller_id is None:
        return None
    detail_snapshot = _json_object(row["detail_snapshot_json"])
    detail_seller = detail_snapshot.get("seller")
    detail_seller_mapping = cast(dict[str, object], detail_seller) if isinstance(detail_seller, dict) else {}
    detail_collected_at = _parse_time(str(row["collected_at"]))
    detail_metrics = _public_metrics(detail_seller_mapping.get("public_metrics"))
    if row["profile_collected_at"] is not None:
        display_name = (
            None if row["profile_display_name"] is None else _bounded_text(str(row["profile_display_name"]), 200)
        )
        profile_collected_at = _parse_time(str(row["profile_collected_at"]))
        profile_metrics = _public_metrics(row["profile_metrics_json"])
        collected_at = profile_collected_at
    else:
        raw_name = detail_seller_mapping.get("display_name")
        display_name = _bounded_text(raw_name, 200) if isinstance(raw_name, str) else None
        profile_collected_at = None
        profile_metrics = {}
        collected_at = detail_collected_at
    metrics, metric_evidence = _merge_public_metrics(
        detail_metrics=detail_metrics,
        detail_collected_at=detail_collected_at,
        profile_metrics=profile_metrics,
        profile_collected_at=profile_collected_at,
    )
    return SellerSnapshotOutput(
        seller_id=str(seller_id),
        display_name=display_name,
        collected_at=collected_at,
        public_metrics=metrics,
        public_metric_evidence=metric_evidence,
    )


def _merge_public_metrics(
    *,
    detail_metrics: Mapping[str, PublicMetric],
    detail_collected_at: datetime,
    profile_metrics: Mapping[str, PublicMetric],
    profile_collected_at: datetime | None,
) -> tuple[dict[str, PublicMetric], dict[str, PublicMetricEvidenceOutput]]:
    effective_metrics: dict[str, PublicMetric] = {}
    evidence: dict[str, PublicMetricEvidenceOutput] = {}
    credit_sources: list[PublicMetricSourceOutput] = []
    credit_levels: list[PublicCreditLevelValue | None] = []
    consumed_credit_keys: set[str] = set()
    for metrics, source, collected_at in (
        (detail_metrics, "detail", detail_collected_at),
        (profile_metrics, "seller", profile_collected_at),
    ):
        if collected_at is None:
            continue
        for key in _PUBLIC_CREDIT_METRIC_ALIASES:
            value = metrics.get(key)
            if value is None:
                continue
            consumed_credit_keys.add(key)
            credit_levels.append(_normalize_public_credit_level(value))
            credit_sources.append(
                PublicMetricSourceOutput(
                    value=value,
                    source=cast(Literal["detail", "seller"], source),
                    source_key=key,
                    collected_at=collected_at,
                )
            )

    ordinary_keys = (detail_metrics.keys() | profile_metrics.keys()) - consumed_credit_keys
    for key in sorted(ordinary_keys):
        sources: list[PublicMetricSourceOutput] = []
        detail_value = detail_metrics.get(key)
        if detail_value is not None:
            sources.append(
                PublicMetricSourceOutput(
                    value=detail_value,
                    source="detail",
                    source_key=key,
                    collected_at=detail_collected_at,
                )
            )
        profile_value = profile_metrics.get(key)
        if profile_value is not None and profile_collected_at is not None:
            sources.append(
                PublicMetricSourceOutput(
                    value=profile_value,
                    source="seller",
                    source_key=key,
                    collected_at=profile_collected_at,
                )
            )
        conflict = len(sources) == 2 and not _public_metric_values_equal(sources[0].value, sources[1].value)
        effective_value = None if conflict else sources[0].value
        if not conflict:
            effective_metrics[key] = sources[0].value
        evidence[key] = PublicMetricEvidenceOutput(
            effective_value=effective_value,
            sources=sources,
            conflict=conflict,
        )
    if credit_sources:
        credit_conflict = any(level is None for level in credit_levels) or len(set(credit_levels)) > 1
        effective_credit = None if credit_conflict else credit_levels[0]
        if effective_credit is not None:
            effective_metrics[_PUBLIC_CREDIT_METRIC_KEY] = effective_credit
        evidence[_PUBLIC_CREDIT_METRIC_KEY] = PublicMetricEvidenceOutput(
            effective_value=effective_credit,
            sources=credit_sources,
            conflict=credit_conflict,
        )
    return effective_metrics, evidence


def _public_metric_values_equal(left: PublicMetric, right: PublicMetric) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return left == right


def _normalize_public_credit_level(value: object) -> PublicCreditLevelValue | None:
    if not isinstance(value, str):
        return None
    compact = "".join(unicodedata.normalize("NFKC", value).strip().split())
    match = _PUBLIC_CREDIT_LEVEL_PATTERN.fullmatch(compact)
    if match is None:
        return None
    return PublicCreditLevel(match.group(1)).value


def _image_evidence(row: sqlite3.Row) -> ImageEvidenceOutput:
    return ImageEvidenceOutput(
        image_id=str(row["image_id"]),
        position=int(row["position"]),
        status=cast(Literal["metadata_only", "cached", "rejected", "failed"], str(row["status"])),
        mime_type=(
            None
            if row["mime_type"] is None
            else cast(Literal["image/jpeg", "image/png", "image/webp"], str(row["mime_type"]))
        ),
        byte_size=None if row["byte_size"] is None else int(row["byte_size"]),
        width=None if row["width"] is None else int(row["width"]),
        height=None if row["height"] is None else int(row["height"]),
        sha256=None if row["sha256"] is None else str(row["sha256"]),
        rejection_reason=None if row["rejection_reason"] is None else str(row["rejection_reason"]),
    )


def _nonnegative_integer_map(value: object) -> dict[str, int]:
    parsed = _json_object(value)
    return {key: raw_value for key, raw_value in parsed.items() if type(raw_value) is int and raw_value >= 0}


def _public_metrics(value: object) -> dict[str, PublicMetric]:
    parsed = _json_object(value) if not isinstance(value, dict) else cast(dict[str, object], value)
    result: dict[str, PublicMetric] = {}
    for key, raw_value in parsed.items():
        if not key or len(key) > 100:
            continue
        if isinstance(raw_value, str):
            result[key] = raw_value[:200]
        elif type(raw_value) in {int, float, bool} and (
            not isinstance(raw_value, float) or raw_value == raw_value and abs(raw_value) != float("inf")
        ):
            result[key] = cast(PublicMetric, raw_value)
    return result


def _json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    try:
        parsed = cast(object, json.loads(str(value)))
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    unknown_mapping = cast(dict[object, object], parsed)
    if any(not isinstance(key, str) for key in unknown_mapping):
        return {}
    return cast(dict[str, object], unknown_mapping)


def _row_value(row: sqlite3.Row | None, key: str) -> object | None:
    if row is None:
        return None
    try:
        return cast(object | None, row[key])
    except IndexError:
        return None


def _optional_bounded_text(value: object, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return None if not normalized else _bounded_text(normalized, maximum)


def _optional_parsed_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _parse_time(value)
    except (TypeError, ValueError):
        return None


def _bounded_string_list(value: object, *, maximum_count: int, maximum_length: int) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in cast(list[object], value):
        text = _optional_bounded_text(item, maximum_length)
        if text is not None and text not in result:
            result.append(text)
        if len(result) == maximum_count:
            break
    return result


def _public_comments(value: object) -> list[str]:
    try:
        parsed: object = json.loads(str(value))
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    return _bounded_string_list(parsed, maximum_count=10, maximum_length=300)


def _text_signal_outputs(value: object, *, maximum: int) -> list[TextSignalOutput]:
    if not isinstance(value, list):
        return []
    outputs: list[TextSignalOutput] = []
    for item in cast(list[object], value):
        if not isinstance(item, dict):
            continue
        mapping = cast(dict[object, object], item)
        term = _optional_bounded_text(mapping.get("term"), 40)
        evidence = _optional_bounded_text(mapping.get("evidence"), 200)
        if term is not None and evidence is not None:
            outputs.append(TextSignalOutput(term=term, evidence=evidence))
        if len(outputs) == maximum:
            break
    return outputs


def _gift_claim_outputs(value: object) -> list[GiftClaimOutput]:
    if not isinstance(value, list):
        return []
    outputs: list[GiftClaimOutput] = []
    allowed = {"included", "add_on", "separate", "uncertain"}
    for item in cast(list[object], value):
        if not isinstance(item, dict):
            continue
        mapping = cast(dict[object, object], item)
        term = _optional_bounded_text(mapping.get("term"), 40)
        evidence = _optional_bounded_text(mapping.get("evidence"), 200)
        disposition = mapping.get("disposition")
        if term is not None and evidence is not None and disposition in allowed:
            outputs.append(
                GiftClaimOutput(
                    term=term,
                    disposition=cast(Literal["included", "add_on", "separate", "uncertain"], disposition),
                    evidence=evidence,
                )
            )
        if len(outputs) == 20:
            break
    return outputs


def _mapping_path(root: Mapping[str, object], path: Sequence[str]) -> object | None:
    current: object = root
    for key in path:
        current = _mapping_value(current, key)
        if current is None:
            return None
    return current


def _mapping_value(value: object, key: str) -> object | None:
    if not isinstance(value, dict):
        return None
    mapping = cast(dict[object, object], value)
    return mapping.get(key)


def _availability_status(value: object) -> AvailabilityStatusValue | None:
    if value not in {"available", "unavailable", "unknown"}:
        return None
    return cast(AvailabilityStatusValue, value)


def _is_safe_image_url(value: str) -> bool:
    if not 1 <= len(value) <= _MAX_SAFE_IMAGE_URL_LENGTH:
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme == "https"
        and parsed.hostname in ALLOWED_IMAGE_HOSTS
        and parsed.username is None
        and parsed.password is None
        and port in {None, 443}
        and parsed.path not in {"", "/"}
        and not parsed.fragment
    )


def _json_value(value: object) -> JsonValue:
    try:
        return cast(JsonValue, json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False)))
    except (TypeError, ValueError, OverflowError):
        raise AnalysisError("候选证据包含无法安全返回的值。") from None


def _strict_json_value(value: object) -> JsonValue:
    try:
        parsed: object = json.loads(str(value))
    except (json.JSONDecodeError, TypeError, ValueError):
        raise RepositoryError("兼容证据包含无效 JSON。") from None
    return _json_value(parsed)


def _summary_evidence_value(key: str, value: object) -> JsonValue:
    if isinstance(value, str):
        maximum = {
            "title": 1000,
            "list_title": 1000,
            "region": 200,
            "condition_text": 500,
            "published_at": 200,
            "user_requirement": 1000,
            "requirement_detail_summary": 1000,
            "preference_region": 200,
        }.get(key)
        if maximum is not None:
            value = _bounded_text(value, maximum)
    return _json_value(value)


def _validate_images_root(images_dir: Path) -> Path:
    if not images_dir.is_absolute():
        raise ValueError("图片缓存目录必须是绝对路径。")
    images_dir.mkdir(parents=True, exist_ok=True)
    if images_dir.is_symlink() or _is_reparse_point(images_dir):
        raise ValueError("图片缓存目录不能是符号链接或重解析点。")
    return images_dir.resolve(strict=True)


def _assert_images_root_current(configured: Path, expected: Path) -> None:
    if configured.is_symlink() or _is_reparse_point(configured):
        raise ToolError(
            ErrorEnvelope(
                code="cached_image_invalid",
                message="图片缓存目录完整性校验失败。",
                retryable=False,
                details={},
            )
        )
    try:
        current = configured.resolve(strict=True)
    except OSError:
        raise _tool_error(
            "cached_image_invalid",
            "图片缓存目录完整性校验失败。",
            retryable=False,
            details={},
        ) from None
    if current != expected:
        raise _tool_error(
            "cached_image_invalid",
            "图片缓存目录完整性校验失败。",
            retryable=False,
            details={},
        )


def _cached_image_error(candidate_id: str, image_id: object) -> ToolError:
    return _tool_error(
        "cached_image_invalid",
        "净化图片缓存未通过完整性校验，已拒绝返回。",
        retryable=False,
        details={"candidate_id": candidate_id, "image_id": str(image_id)},
    )


def _is_reparse_point(path: Path) -> bool:
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & 0x400)


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


@contextmanager
def _read_snapshot(connection: sqlite3.Connection) -> Generator[None, None, None]:
    if connection.in_transaction:
        raise RepositoryError("候选读取不能嵌套本地数据库事务。")
    try:
        connection.execute("BEGIN")
        yield
        connection.commit()
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise
