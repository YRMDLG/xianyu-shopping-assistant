from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import Final, cast

from pydantic import JsonValue

from xianyu_shopping_assistant.models import ErrorEnvelope, ToolError, validate_json_object

type ToolHandler = Callable[[Mapping[str, JsonValue]], Awaitable[object]]

CONTRACT_TOOL_NAMES: Final[tuple[str, ...]] = (
    "xianyu_get_status",
    "xianyu_open_login",
    "xianyu_start_research",
    "xianyu_get_research_progress",
    "xianyu_list_research_jobs",
    "xianyu_list_candidates",
    "xianyu_enrich_candidates",
    "xianyu_get_candidate_details",
    "xianyu_get_candidate_images",
    "xianyu_get_research_report",
    "xianyu_export_dataset",
    "xianyu_cancel_research",
)
_CONTRACT_TOOL_NAME_SET = frozenset(CONTRACT_TOOL_NAMES)


class ToolRegistry:
    """保存契约明确允许的完整工具处理器集合。"""

    def __init__(self, handlers: Mapping[str, ToolHandler]) -> None:
        copied_handlers = dict(handlers)
        supplied_names = set(copied_handlers)
        missing = sorted(_CONTRACT_TOOL_NAME_SET - supplied_names)
        unexpected = sorted(supplied_names - _CONTRACT_TOOL_NAME_SET)
        invalid = sorted(name for name, handler in copied_handlers.items() if not callable(handler))
        if missing or unexpected or invalid:
            mismatch_details: dict[str, JsonValue] = {
                "missing": cast(JsonValue, missing),
                "unexpected": cast(JsonValue, unexpected),
                "invalid": cast(JsonValue, invalid),
            }
            raise ToolError(
                ErrorEnvelope(
                    code="registry_contract_mismatch",
                    message="工具处理器与只读契约不一致。",
                    retryable=False,
                    details=mismatch_details,
                )
            )

        ordered_handlers = {name: copied_handlers[name] for name in CONTRACT_TOOL_NAMES}
        self._handlers: Mapping[str, ToolHandler] = MappingProxyType(ordered_handlers)

    @property
    def names(self) -> tuple[str, ...]:
        """按契约顺序返回全部工具名。"""
        return CONTRACT_TOOL_NAMES

    @property
    def handlers(self) -> Mapping[str, ToolHandler]:
        """返回不可修改的处理器映射。"""
        return self._handlers

    def resolve(self, name: str) -> ToolHandler:
        """解析白名单中的处理器，拒绝其他名称。"""
        handler = self._handlers.get(name)
        if handler is None:
            raise ToolError(
                ErrorEnvelope(
                    code="tool_not_allowed",
                    message="请求的工具不在只读契约白名单中。",
                    retryable=False,
                    details={"allowed": False},
                )
            )
        return handler

    async def invoke(self, name: str, arguments: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """使用隔离参数副本调用处理器并规范化失败结果。"""
        handler = self.resolve(name)
        try:
            copied_arguments = validate_json_object(arguments)
        except Exception:
            raise ToolError(
                ErrorEnvelope(
                    code="invalid_tool_arguments",
                    message="工具参数包含无法序列化的数据。",
                    retryable=False,
                    details={"tool_name": name},
                )
            ) from None
        protected_arguments = MappingProxyType(copied_arguments)
        try:
            result = await handler(protected_arguments)
        except ToolError:
            raise
        except Exception as error:
            raise ToolError(
                ErrorEnvelope(
                    code="tool_execution_failed",
                    message="工具执行失败，内部异常内容已被隐藏。",
                    retryable=False,
                    details={"tool_name": name, "error_type": type(error).__name__},
                )
            ) from None

        if not isinstance(result, Mapping):
            raise ToolError(
                ErrorEnvelope(
                    code="invalid_tool_result",
                    message="工具处理器返回了无效的数据结构。",
                    retryable=False,
                    details={"tool_name": name},
                )
            )
        unknown_mapping = cast(Mapping[object, object], result)
        if any(not isinstance(key, str) for key in unknown_mapping):
            raise ToolError(
                ErrorEnvelope(
                    code="invalid_tool_result",
                    message="工具处理器返回了无效的字段名称。",
                    retryable=False,
                    details={"tool_name": name},
                )
            )
        try:
            return validate_json_object(cast(Mapping[str, object], unknown_mapping))
        except Exception:
            raise ToolError(
                ErrorEnvelope(
                    code="invalid_tool_result",
                    message="工具处理器返回了无法序列化的数据。",
                    retryable=False,
                    details={"tool_name": name},
                )
            ) from None
