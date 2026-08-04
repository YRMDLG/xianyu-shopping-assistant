from __future__ import annotations

import json
import math
import re
import traceback
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pydantic import JsonValue, ValidationError

import xianyu_shopping_assistant.mcp_server as mcp_server_module
from xianyu_shopping_assistant.models import ErrorEnvelope, StopReason, TaskState, ToolError
from xianyu_shopping_assistant.registry import CONTRACT_TOOL_NAMES, ToolHandler, ToolRegistry

ROOT = Path(__file__).resolve().parents[2]
CHINESE_CHARACTER = re.compile(r"[\u3400-\u9fff]")


async def echo_handler(arguments: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    """返回收到的只读参数，供 Registry 测试使用。"""
    return {"arguments": dict(arguments)}


def contract_handlers(handler: ToolHandler = echo_handler) -> dict[str, ToolHandler]:
    """创建与契约完全一致的处理器映射。"""
    return dict.fromkeys(CONTRACT_TOOL_NAMES, handler)


def test_public_enums_and_registry_match_generated_contract() -> None:
    manifest = json.loads((ROOT / "generated" / "tool_manifest.json").read_text(encoding="utf-8"))
    generated_names = tuple(tool["name"] for tool in manifest["tools"])

    assert generated_names == CONTRACT_TOOL_NAMES
    assert [state.value for state in TaskState] == [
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
    assert {reason.value for reason in StopReason} == {
        "natural_end",
        "duplicate_page",
        "two_pages_without_new_items",
        "page_cap",
        "budget_wait",
        "cancelled",
        "login_required",
        "risk_detected",
        "fetch_error",
        "parse_error",
    }


def test_mcp_read_only_annotations_exclude_local_analysis_rebuilds() -> None:
    manifest = cast(
        dict[str, object],
        json.loads((ROOT / "generated" / "tool_manifest.json").read_text(encoding="utf-8")),
    )
    manifest_tools = cast(Any, mcp_server_module)._manifest_tools(
        manifest,
        ToolRegistry(contract_handlers()),
    )
    annotations = {tool.name: tool.annotations for tool in manifest_tools}

    read_only_tools = {
        name for name, annotation in annotations.items() if annotation is not None and annotation.readOnlyHint is True
    }
    assert read_only_tools == {
        "xianyu_get_status",
        "xianyu_list_device_profiles",
        "xianyu_get_research_progress",
        "xianyu_list_research_jobs",
        "xianyu_list_purchase_options",
        "xianyu_get_candidate_images",
    }

    preview_annotations = annotations["xianyu_preview_research"]
    profile_annotations = annotations["xianyu_upsert_device_profile"]
    assert preview_annotations is not None
    assert profile_annotations is not None
    assert preview_annotations.openWorldHint is True
    assert preview_annotations.readOnlyHint is False
    assert preview_annotations.idempotentHint is False
    assert profile_annotations.openWorldHint is False
    assert profile_annotations.readOnlyHint is False
    assert profile_annotations.idempotentHint is True
    # 这两个读取工具只可能在本地重算旧分析，不访问平台，但重算会写 SQLite。
    details_annotations = annotations["xianyu_get_candidate_details"]
    report_annotations = annotations["xianyu_get_research_report"]
    assert details_annotations is not None
    assert report_annotations is not None
    assert details_annotations.readOnlyHint is False
    assert report_annotations.readOnlyHint is False


def test_error_envelope_is_strict_complete_and_chinese() -> None:
    error = ErrorEnvelope(
        code="login_required",
        message="需要用户重新扫码登录。",
        retryable=False,
        details={"raw_text": " 保留原始空格 "},
    )

    assert error.to_payload() == {
        "code": "login_required",
        "message": "需要用户重新扫码登录。",
        "retryable": False,
        "details": {"raw_text": " 保留原始空格 "},
    }
    assert ToolError(error).to_payload() == error.to_payload()
    assert CHINESE_CHARACTER.search(str(ToolError(error)))

    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate(
            {"code": "login_required", "message": "login required", "retryable": False, "details": {}}
        )
    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate({"code": "login_required", "message": "需要登录", "retryable": False})
    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate(
            {"code": "login_required", "message": "需要登录", "retryable": "false", "details": {}}
        )
    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate(
            {"code": "login_required", "message": "需要登录", "retryable": False, "details": {}, "extra": 1}
        )
    for non_finite in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValidationError):
            ErrorEnvelope(
                code="invalid_number",
                message="数值必须是有限值。",
                retryable=False,
                details={"value": non_finite},
            )


def test_error_model_shape_matches_openapi_contract() -> None:
    spec = yaml.safe_load((ROOT / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    contract_schema = spec["components"]["schemas"]["ErrorEnvelope"]
    model_schema = ErrorEnvelope.model_json_schema()

    assert model_schema["additionalProperties"] == contract_schema["additionalProperties"]
    assert model_schema["required"] == contract_schema["required"]
    assert set(model_schema["properties"]) == set(contract_schema["properties"])
    assert model_schema["properties"]["code"]["minLength"] == contract_schema["properties"]["code"]["minLength"]
    assert model_schema["properties"]["message"]["minLength"] == contract_schema["properties"]["message"]["minLength"]


def test_registry_accepts_only_complete_explicit_contract() -> None:
    handlers = contract_handlers()
    registry = ToolRegistry(handlers)
    handlers["xianyu_get_status"] = cast(ToolHandler, None)

    assert registry.names == CONTRACT_TOOL_NAMES
    assert tuple(registry.handlers) == CONTRACT_TOOL_NAMES
    assert registry.resolve("xianyu_get_status") is echo_handler
    handlers = contract_handlers()
    readonly_handlers = cast(dict[str, ToolHandler], registry.handlers)
    with pytest.raises(TypeError):
        readonly_handlers["xianyu_publish_item"] = echo_handler

    missing = dict(handlers)
    missing.pop("xianyu_get_status")
    with pytest.raises(ToolError) as missing_error:
        ToolRegistry(missing)
    assert missing_error.value.error.code == "registry_contract_mismatch"
    assert missing_error.value.error.details["missing"] == ["xianyu_get_status"]

    unexpected = {**handlers, "xianyu_publish_item": echo_handler}
    with pytest.raises(ToolError) as unexpected_error:
        ToolRegistry(unexpected)
    assert unexpected_error.value.error.code == "registry_contract_mismatch"
    assert unexpected_error.value.error.details["unexpected"] == ["xianyu_publish_item"]

    invalid = cast(dict[str, ToolHandler], {**handlers, "xianyu_get_status": None})
    with pytest.raises(ToolError) as invalid_error:
        ToolRegistry(invalid)
    assert invalid_error.value.error.details["invalid"] == ["xianyu_get_status"]


@pytest.mark.asyncio
async def test_registry_invokes_handlers_with_read_only_arguments() -> None:
    mutation_was_blocked = False
    nested_copy_was_isolated = False

    async def mutation_handler(arguments: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        nonlocal mutation_was_blocked, nested_copy_was_isolated
        mutable_view = cast(dict[str, JsonValue], arguments)
        try:
            mutable_view["changed"] = True
        except TypeError:
            mutation_was_blocked = True
        nested = cast(dict[str, JsonValue], arguments["nested"])
        values = cast(list[JsonValue], nested["values"])
        values.append(2)
        nested_copy_was_isolated = values == [1, 2]
        return {"ok": True}

    registry = ToolRegistry(contract_handlers(mutation_handler))
    original_arguments: dict[str, JsonValue] = {"nested": {"values": [1]}}
    result = await registry.invoke("xianyu_get_status", original_arguments)

    assert result == {"ok": True}
    assert mutation_was_blocked is True
    assert nested_copy_was_isolated is True
    assert original_arguments == {"nested": {"values": [1]}}


@pytest.mark.asyncio
async def test_registry_normalizes_unknown_execution_and_result_errors() -> None:
    registry = ToolRegistry(contract_handlers())
    with pytest.raises(ToolError) as unknown_error:
        await registry.invoke("xianyu_publish_item", {})
    assert unknown_error.value.error.code == "tool_not_allowed"
    assert unknown_error.value.error.retryable is False
    assert unknown_error.value.error.details == {"allowed": False}

    async def failing_handler(arguments: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        del arguments
        raise RuntimeError("这段内部异常内容不应泄露")

    failing_registry = ToolRegistry(contract_handlers(failing_handler))
    with pytest.raises(ToolError) as execution_error:
        await failing_registry.invoke("xianyu_get_status", {})
    assert execution_error.value.error.code == "tool_execution_failed"
    assert "不应泄露" not in execution_error.value.error.message
    assert execution_error.value.error.details["error_type"] == "RuntimeError"
    formatted_error = "".join(traceback.format_exception(execution_error.value))
    assert "这段内部异常内容不应泄露" not in formatted_error

    async def invalid_handler(arguments: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        del arguments
        return cast(Any, {"invalid": object()})

    invalid_registry = ToolRegistry(contract_handlers(invalid_handler))
    with pytest.raises(ToolError) as result_error:
        await invalid_registry.invoke("xianyu_get_status", {})
    assert result_error.value.error.code == "invalid_tool_result"

    nan_arguments = cast(dict[str, JsonValue], {"value": math.nan})
    with pytest.raises(ToolError) as argument_error:
        await registry.invoke("xianyu_get_status", nan_arguments)
    assert argument_error.value.error.code == "invalid_tool_arguments"

    async def non_finite_handler(arguments: Mapping[str, JsonValue]) -> object:
        del arguments
        return {"value": math.inf}

    non_finite_registry = ToolRegistry(contract_handlers(non_finite_handler))
    with pytest.raises(ToolError) as non_finite_error:
        await non_finite_registry.invoke("xianyu_get_status", {})
    assert non_finite_error.value.error.code == "invalid_tool_result"

    class BrokenMapping(Mapping[str, JsonValue]):
        def __getitem__(self, key: str) -> JsonValue:
            raise KeyError(key)

        def __iter__(self) -> Iterator[str]:
            raise RuntimeError("复制参数时失败")

        def __len__(self) -> int:
            return 1

    with pytest.raises(ToolError) as broken_arguments_error:
        await registry.invoke("xianyu_get_status", BrokenMapping())
    assert broken_arguments_error.value.error.code == "invalid_tool_arguments"

    for error in (
        unknown_error.value,
        execution_error.value,
        result_error.value,
        argument_error.value,
        non_finite_error.value,
        broken_arguments_error.value,
    ):
        assert set(error.to_payload()) == {"code", "message", "retryable", "details"}
        assert CHINESE_CHARACTER.search(error.error.message)
