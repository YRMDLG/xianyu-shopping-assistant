from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Final, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, field_validator

_CHINESE_CHARACTER = re.compile(r"[\u3400-\u9fff]")
CURRENT_ANALYSIS_VERSION: Final = 2
_JSON_OBJECT_ADAPTER = TypeAdapter(
    dict[str, JsonValue],
    config=ConfigDict(strict=True, allow_inf_nan=False),
)


class StrictModel(BaseModel):
    """禁止隐式类型转换、额外字段和实例修改的公共模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class TaskState(StrEnum):
    """研究任务在持久工作流中的固定状态。"""

    QUEUED = "queued"
    COLLECTING_SEARCH = "collecting_search"
    COLLECTING_DETAILS = "collecting_details"
    WAITING_BUDGET = "waiting_budget"
    AWAITING_SHORTLIST = "awaiting_shortlist"
    ENRICHING = "enriching"
    COMPLETED = "completed"
    PARTIAL = "partial"
    PAUSED_LOGIN = "paused_login"
    PAUSED_RISK = "paused_risk"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StopReason(StrEnum):
    """查询停止时用于判断覆盖完整性的固定原因。"""

    NATURAL_END = "natural_end"
    DUPLICATE_PAGE = "duplicate_page"
    TWO_PAGES_WITHOUT_NEW_ITEMS = "two_pages_without_new_items"
    PAGE_CAP = "page_cap"
    BUDGET_WAIT = "budget_wait"
    CANCELLED = "cancelled"
    LOGIN_REQUIRED = "login_required"
    RISK_DETECTED = "risk_detected"
    FETCH_ERROR = "fetch_error"
    PARSE_ERROR = "parse_error"


class ErrorEnvelope(StrictModel):
    """MCP 工具统一返回的脱敏错误结构。"""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    retryable: bool
    details: dict[str, JsonValue]

    @field_validator("message")
    @classmethod
    def require_chinese_message(cls, value: str) -> str:
        """拒绝没有中文说明的用户可见错误。"""
        if _CHINESE_CHARACTER.search(value) is None:
            raise ValueError("错误消息必须包含中文")
        return value

    def to_payload(self) -> dict[str, JsonValue]:
        """转换为可直接写入 MCP 响应的 JSON 对象。"""
        return cast(dict[str, JsonValue], self.model_dump(mode="json"))


class ToolError(Exception):
    """携带统一错误结构的内部工具异常。"""

    def __init__(self, error: ErrorEnvelope) -> None:
        super().__init__(error.message)
        self.error = error

    def to_payload(self) -> dict[str, JsonValue]:
        """返回异常对应的 MCP 错误对象。"""
        return self.error.to_payload()


def validate_json_object(payload: Mapping[str, object]) -> dict[str, JsonValue]:
    """验证处理器结果只包含 JSON 可序列化值。"""
    return _JSON_OBJECT_ADAPTER.validate_python(dict(payload), strict=True)
