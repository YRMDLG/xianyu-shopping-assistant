from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import yaml
from jsonschema import Draft202012Validator
from pydantic import JsonValue

ROOT = Path(__file__).resolve().parents[2]
OPENAPI_PATH = ROOT / "contracts" / "openapi.yaml"
MANIFEST_PATH = ROOT / "generated" / "tool_manifest.json"
MANIFEST_GENERATOR_PATH = ROOT / "scripts" / "generate_tool_manifest.py"
GIT_ATTRIBUTES_PATH = ROOT / ".gitattributes"
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"

EXPECTED_TOOLS = {
    "xianyu_get_status",
    "xianyu_open_login",
    "xianyu_upsert_device_profile",
    "xianyu_list_device_profiles",
    "xianyu_preview_research",
    "xianyu_start_research",
    "xianyu_get_research_progress",
    "xianyu_list_research_jobs",
    "xianyu_list_candidates",
    "xianyu_list_purchase_options",
    "xianyu_enrich_candidates",
    "xianyu_get_candidate_details",
    "xianyu_get_candidate_images",
    "xianyu_get_research_report",
    "xianyu_export_dataset",
    "xianyu_cancel_research",
}
EXPECTED_STATES = [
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
EXPECTED_STOP_REASONS = {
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
FORBIDDEN_INPUT_FRAGMENT = re.compile(
    r"(?:^|_)(?:url|uri|path|file|cookie|token|authorization|password|secret|proxy|header|user_agent|risk_resume)(?:_|$)"
)
FORBIDDEN_SAFETY_OVERRIDE = {
    "delay",
    "force",
    "max_pages",
    "page_interval",
    "resume_risk",
    "risk_override",
}


def _load_yaml() -> dict[str, Any]:
    payload: object = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    mapping = cast(dict[object, object], payload)
    assert all(isinstance(key, str) for key in mapping)
    return cast(dict[str, Any], mapping)


def _load_manifest() -> dict[str, Any]:
    payload: object = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    mapping = cast(dict[object, object], payload)
    assert all(isinstance(key, str) for key in mapping)
    return cast(dict[str, Any], mapping)


def _operations(spec: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for path, path_item in spec["paths"].items():
        for method, operation in path_item.items():
            if method in {"get", "post", "put", "patch", "delete"}:
                yield path, method, operation


def _request_schema(operation: dict[str, Any]) -> dict[str, Any]:
    request_body = operation["requestBody"]
    assert request_body["required"] is True
    return request_body["content"]["application/json"]["schema"]


def _assert_concrete_schema(node: object) -> None:
    if isinstance(node, dict):
        mapping = cast(dict[object, object], node)
        assert "$ref" not in node, "输入 schema 不能包含生成器无法解析的 $ref"
        for value in mapping.values():
            _assert_concrete_schema(value)
    elif isinstance(node, list):
        for value in cast(list[object], node):
            _assert_concrete_schema(value)


def _refs(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        mapping = cast(dict[object, object], node)
        ref = mapping.get("$ref")
        if isinstance(ref, str):
            yield ref
        for value in mapping.values():
            yield from _refs(value)
    elif isinstance(node, list):
        for value in cast(list[object], node):
            yield from _refs(value)


def _resolve_local_ref(spec: dict[str, Any], ref: str) -> Any:
    assert ref.startswith("#/"), f"只允许契约内引用：{ref}"
    current: Any = spec
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        current = current[part]
    return current


def test_contract_declares_exact_read_only_tool_whitelist() -> None:
    spec = _load_yaml()
    operations = list(_operations(spec))

    assert spec["openapi"] == "3.1.0"
    assert spec["info"]["version"] == "0.2.0"
    assert len(operations) == 16
    assert {operation["operationId"] for _, _, operation in operations} == EXPECTED_TOOLS
    assert all(method == "post" for _, method, _ in operations)
    assert all(len(operation["summary"].strip()) >= 10 for _, _, operation in operations)


def test_request_schemas_are_strict_and_generator_compatible() -> None:
    spec = _load_yaml()

    for _, _, operation in _operations(spec):
        schema = _request_schema(operation)
        properties = schema["properties"]
        required = schema.get("required", [])

        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert properties
        assert set(required) <= set(properties)
        _assert_concrete_schema(schema)

        for name, definition in properties.items():
            assert "type" in definition, f"{operation['operationId']}.{name} 缺少明确类型"
            assert not FORBIDDEN_INPUT_FRAGMENT.search(name.lower()), f"禁止的输入字段：{name}"
            assert name not in FORBIDDEN_SAFETY_OVERRIDE


def test_collection_limits_and_original_keyword_are_locked() -> None:
    spec = _load_yaml()
    by_name = {operation["operationId"]: operation for _, _, operation in _operations(spec)}

    start = _request_schema(by_name["xianyu_start_research"])
    assert start["required"] == ["original_keyword"]
    assert list(start["properties"])[0] == "original_keyword"
    assert start["properties"]["original_keyword"]["example"] == "小米pad7S Pro 12+256"
    assert {"original_keyword", "alias_keyword"} <= set(start["properties"])
    assert {"draft_id", "purchase_goal"} <= set(start["properties"])
    assert not {"keyword_3", "keywords"} & set(start["properties"])
    selection_profile = start["properties"]["selection_profile"]
    assert selection_profile["type"] == ["object", "null"]
    assert selection_profile["additionalProperties"] is False
    assert set(selection_profile["properties"]) == {
        "min_price",
        "max_price",
        "condition_terms",
        "defect_terms",
        "accepted_credit_levels",
        "gift_terms",
    }
    assert selection_profile["properties"]["condition_terms"]["maxItems"] == 10
    assert selection_profile["properties"]["defect_terms"]["maxItems"] == 30
    assert selection_profile["properties"]["accepted_credit_levels"]["items"]["enum"] == [
        "极好",
        "优秀",
        "良好",
        "中等",
        "一般",
        "较差",
    ]
    assert selection_profile["properties"]["gift_terms"]["maxItems"] == 20

    upsert_profile = _request_schema(by_name["xianyu_upsert_device_profile"])
    assert upsert_profile["required"] == [
        "confirm",
        "profile_id",
        "display_name",
        "device_model",
        "component_type",
        "attributes",
    ]
    assert upsert_profile["properties"]["confirm"]["const"] is True
    assert upsert_profile["properties"]["attributes"]["maxItems"] == 40

    profiles = _request_schema(by_name["xianyu_list_device_profiles"])
    assert profiles["properties"]["limit"]["maximum"] == 100

    preview = _request_schema(by_name["xianyu_preview_research"])
    assert preview["required"] == ["keyword"]
    assert preview["properties"]["keyword"]["maxLength"] == 120
    assert preview["properties"]["purchase_goal"]["additionalProperties"] is False
    assert len(preview["oneOf"]) == 2

    purchase_options = _request_schema(by_name["xianyu_list_purchase_options"])
    assert purchase_options["required"] == ["job_id"]
    assert purchase_options["properties"]["limit"]["maximum"] == 20
    assert purchase_options["properties"]["statuses"]["items"]["enum"] == [
        "complete",
        "conditional",
        "rejected",
    ]

    jobs = _request_schema(by_name["xianyu_list_research_jobs"])
    candidates = _request_schema(by_name["xianyu_list_candidates"])
    progress = _request_schema(by_name["xianyu_get_research_progress"])
    assert jobs["properties"]["limit"]["maximum"] == 50
    assert candidates["properties"]["limit"]["maximum"] == 50
    assert candidates["properties"]["order_by"]["enum"] == [
        "stable",
        "score_desc",
        "price_asc",
        "price_desc",
        "frontier",
    ]
    assert "analysis_not_ready" in candidates["properties"]["order_by"]["description"]
    assert "完整扫描" in candidates["properties"]["order_by"]["description"]
    assert candidates["properties"]["projection"]["enum"] == ["summary", "scan"]
    assert candidates["properties"]["projection"]["default"] == "summary"
    assert "评分明细" in candidates["properties"]["projection"]["description"]
    assert "持久记录" in candidates["properties"]["projection"]["description"]
    assert "scan" in candidates["properties"]["cursor"]["description"]
    assert "scan" in candidates["properties"]["limit"]["description"]
    assert "scan" in candidates["properties"]["relevance"]["description"]
    assert "frontier" in candidates["properties"]["cursor"]["description"]
    assert "frontier" in candidates["properties"]["limit"]["description"]
    assert "frontier" in candidates["properties"]["relevance"]["description"]
    assert progress["required"] == ["job_id"]
    assert progress["properties"]["after_revision"] == {
        "type": ["integer", "null"],
        "minimum": 0,
        "default": None,
        "description": progress["properties"]["after_revision"]["description"],
    }
    assert progress["properties"]["wait_seconds"]["type"] == "number"
    assert progress["properties"]["wait_seconds"]["minimum"] == 0
    assert progress["properties"]["wait_seconds"]["maximum"] == 60
    assert progress["properties"]["wait_seconds"]["default"] == 0

    enrich = _request_schema(by_name["xianyu_enrich_candidates"])
    assert enrich["required"] == ["job_id", "seller_candidate_ids"]
    assert enrich["properties"]["seller_candidate_ids"]["minItems"] == 0
    assert enrich["properties"]["seller_candidate_ids"]["maxItems"] == 20
    assert enrich["properties"]["image_candidate_ids"]["minItems"] == 0
    assert enrich["properties"]["image_candidate_ids"]["maxItems"] == 10
    assert enrich["properties"]["availability_candidate_ids"]["minItems"] == 0
    assert enrich["properties"]["availability_candidate_ids"]["maxItems"] == 10
    assert "seller_candidate_ids" in enrich["properties"]["availability_candidate_ids"]["description"]
    enrich_summary = by_name["xianyu_enrich_candidates"]["summary"]
    assert all(fragment in enrich_summary for fragment in ("完整候选扫描证明", "终态兼容修复", "双重确认"))

    details = _request_schema(by_name["xianyu_get_candidate_details"])
    images = _request_schema(by_name["xianyu_get_candidate_images"])
    details_summary = by_name["xianyu_get_candidate_details"]["summary"]
    assert all(
        fragment in details_summary for fragment in ("awaiting_shortlist", "completed", "partial", "analysis_not_ready")
    )
    assert set(details["required"]) == {"job_id", "snapshot_revision", "candidate_ids"}
    assert details["properties"]["snapshot_revision"] == {
        "type": "integer",
        "minimum": 0,
        "description": details["properties"]["snapshot_revision"]["description"],
    }
    assert details["properties"]["candidate_ids"]["maxItems"] == 10
    assert images["properties"]["candidate_ids"]["maxItems"] == 10
    assert images["properties"]["max_images_per_candidate"]["maximum"] == 5

    export = _request_schema(by_name["xianyu_export_dataset"])
    assert export["properties"]["format"]["enum"] == ["jsonl", "csv"]
    assert "path" not in export["properties"]
    export_operation = by_name["xianyu_export_dataset"]
    assert all(
        fragment in export_operation["description"]
        for fragment in ("schema v5", "initial_title", "initial_price_cents", "失败刷新")
    )
    assert "schema v5" in export_operation["responses"]["200"]["description"]

    for tool_name in ("xianyu_open_login", "xianyu_cancel_research"):
        confirm = _request_schema(by_name[tool_name])["properties"]["confirm"]
        assert confirm == {
            "type": "boolean",
            "const": True,
            "description": confirm["description"],
        }


def test_enrichment_retry_requires_paired_confirmation_in_openapi_and_manifest() -> None:
    spec = _load_yaml()
    by_name = {operation["operationId"]: operation for _, _, operation in _operations(spec)}
    source_schema = _request_schema(by_name["xianyu_enrich_candidates"])
    manifest_tools = {tool["name"]: tool for tool in _load_manifest()["tools"]}
    generated_schema = manifest_tools["xianyu_enrich_candidates"]["inputSchema"]

    description = by_name["xianyu_enrich_candidates"]["description"]
    assert all(fragment in description for fragment in ("同时省略", "同时显式为 true", "单边 true", "schema 层被拒绝"))
    for name in ("retry_failed", "confirm_retry"):
        assert source_schema["properties"][name]["default"] is False
        assert "单边 true 会被拒绝" in source_schema["properties"][name]["description"]

    base: dict[str, JsonValue] = {"job_id": "a" * 32, "seller_candidate_ids": []}
    accepted: list[dict[str, JsonValue]] = [
        base,
        {**base, "retry_failed": False},
        {**base, "confirm_retry": False},
        {**base, "retry_failed": False, "confirm_retry": False},
        {**base, "retry_failed": True, "confirm_retry": True},
    ]
    rejected: list[dict[str, JsonValue]] = [
        {**base, "retry_failed": True},
        {**base, "confirm_retry": True},
        {**base, "retry_failed": True, "confirm_retry": False},
        {**base, "retry_failed": False, "confirm_retry": True},
    ]
    for schema in (source_schema, generated_schema):
        Draft202012Validator.check_schema(schema)
        validator = cast(Any, Draft202012Validator(schema))
        assert all(validator.is_valid(payload) for payload in accepted)
        assert all(not validator.is_valid(payload) for payload in rejected)


def test_v02_draft_and_purchase_goal_shapes_are_bounded() -> None:
    spec = _load_yaml()
    by_name = {operation["operationId"]: operation for _, _, operation in _operations(spec)}
    preview = _request_schema(by_name["xianyu_preview_research"])
    start = _request_schema(by_name["xianyu_start_research"])
    goal: dict[str, JsonValue] = {
        "component_type": "memory",
        "target_quantity": 2,
        "hard_constraints": [
            {"key": "memory.generation", "operator": "equals", "value": "DDR4"},
        ],
    }
    draft_id = "a" * 32

    preview_validator = cast(Any, Draft202012Validator(preview))
    assert preview_validator.is_valid(
        {
            "request_text": "给笔记本购买两条内存",
            "keyword": "DDR4 3200 16G 笔记本内存",
            "purchase_goal": goal,
        }
    )
    assert preview_validator.is_valid({"draft_id": draft_id, "keyword": "三星 DDR4 3200 16G 笔记本"})
    assert not preview_validator.is_valid({"keyword": "DDR4 3200"})
    assert not preview_validator.is_valid(
        {"draft_id": draft_id, "keyword": "DDR4 3200", "request_text": "不能覆盖草稿需求"}
    )

    start_validator = cast(Any, Draft202012Validator(start))
    assert start_validator.is_valid({"original_keyword": "DDR4 3200 16G 笔记本内存"})
    assert start_validator.is_valid(
        {"original_keyword": "DDR4 3200 16G 笔记本内存", "draft_id": draft_id, "purchase_goal": goal}
    )
    assert not start_validator.is_valid({"original_keyword": "DDR4 3200", "draft_id": draft_id})
    assert not start_validator.is_valid({"original_keyword": "DDR4 3200", "purchase_goal": goal})


def test_provisional_analysis_scope_is_bounded_and_self_identifying() -> None:
    spec = _load_yaml()
    by_name = {operation["operationId"]: operation for _, _, operation in _operations(spec)}
    schemas = spec["components"]["schemas"]

    candidates = _request_schema(by_name["xianyu_list_candidates"])
    details = _request_schema(by_name["xianyu_get_candidate_details"])
    expected_scope = {
        "type": "string",
        "enum": ["final", "provisional"],
        "default": "final",
    }
    for request in (candidates, details):
        scope = request["properties"]["analysis_scope"]
        assert {key: scope[key] for key in expected_scope} == expected_scope
        assert all(term in scope["description"] for term in ("final", "provisional"))
        assert all(
            term in scope["description"]
            for term in ("详情采集", "详情预算等待", "provisional_preview.ready=true", "平台导航")
        )

    provisional_rule = candidates["allOf"]
    assert len(provisional_rule) == 1
    condition = provisional_rule[0]
    assert condition["if"] == {
        "properties": {"analysis_scope": {"const": "provisional"}},
        "required": ["analysis_scope"],
    }
    provisional_properties = condition["then"]["properties"]
    assert provisional_properties == {
        "cursor": {"type": "null"},
        "limit": {"maximum": 20},
        "relevance": {"enum": ["all", "relevant", "uncertain"]},
        "order_by": {"const": "frontier"},
        "projection": {"const": "summary"},
    }
    assert details["properties"]["candidate_ids"]["maxItems"] == 10
    assert details["properties"]["snapshot_revision"] == {
        "type": "integer",
        "minimum": 0,
        "description": details["properties"]["snapshot_revision"]["description"],
    }
    assert "snapshot_revision" in details["required"]
    assert "allOf" not in details
    assert all(term in details["properties"]["snapshot_revision"]["description"] for term in ("final", "provisional"))
    assert all(term in by_name["xianyu_get_candidate_details"]["summary"] for term in ("缓存", "provisional", "final"))

    candidate_page = schemas["CandidatePage"]
    detail_result = schemas["CandidateDetailsResult"]
    for response in (candidate_page, detail_result):
        assert "analysis_scope" in response["required"]
        assert response["properties"]["analysis_scope"] == {
            "type": "string",
            "enum": ["final", "provisional"],
            "description": response["properties"]["analysis_scope"]["description"],
        }
    assert "snapshot_revision" in detail_result["required"]
    assert detail_result["properties"]["snapshot_revision"] == {
        "type": "integer",
        "minimum": 0,
        "description": detail_result["properties"]["snapshot_revision"]["description"],
    }
    assert all(
        term in detail_result["properties"]["snapshot_revision"]["description"] for term in ("final", "provisional")
    )
    assert detail_result["properties"]["items"]["maxItems"] == 10
    assert detail_result["properties"]["missing_candidate_ids"]["maxItems"] == 10

    progress = schemas["ResearchProgress"]
    preview = schemas["ProvisionalPreview"]
    assert "provisional_preview" in progress["required"]
    assert progress["properties"]["provisional_preview"]["$ref"] == ("#/components/schemas/ProvisionalPreview")
    assert preview["type"] == "object"
    assert preview["additionalProperties"] is False
    assert preview["required"] == [
        "ready",
        "minimum_details",
        "target_details",
        "preference_ready_candidates",
        "attempted_details",
        "successful_details",
        "remaining_details",
    ]
    assert preview["properties"]["ready"]["type"] == "boolean"
    for field in ("preference_ready_candidates", "attempted_details", "successful_details", "remaining_details"):
        assert preview["properties"][field]["type"] == "integer"
        assert preview["properties"][field]["minimum"] == 0
    assert preview["properties"]["minimum_details"]["type"] == "integer"
    assert preview["properties"]["minimum_details"]["minimum"] == 8
    assert preview["properties"]["minimum_details"]["maximum"] == 8
    assert preview["properties"]["target_details"] == {
        "type": "integer",
        "minimum": 10,
        "maximum": 10,
        "description": preview["properties"]["target_details"]["description"],
    }
    preview_text = " ".join(
        [preview["description"], *(definition["description"] for definition in preview["properties"].values())]
    )
    assert all(
        term in preview_text
        for term in (
            "collecting_details",
            "waiting_budget",
            "详情预算",
            "至少 8",
            "3 个",
            "达到 10",
            "至少 1 个成功",
        )
    )


def test_first_page_snapshot_schema_matches_progress_output_contract() -> None:
    spec = _load_yaml()
    schemas = spec["components"]["schemas"]
    progress = schemas["ResearchProgress"]
    snapshot = schemas["FirstPageSnapshot"]
    candidate = schemas["FirstPageCandidate"]

    assert "first_page_snapshot" in progress["required"]
    assert progress["properties"]["first_page_snapshot"] == {
        "$ref": "#/components/schemas/FirstPageSnapshot",
        "description": progress["properties"]["first_page_snapshot"]["description"],
    }
    assert snapshot["type"] == "object"
    assert snapshot["additionalProperties"] is False
    assert set(snapshot["required"]) == {
        "ready",
        "keyword",
        "captured_at",
        "source",
        "coverage",
        "raw_items",
        "parsed_items",
        "retained_items",
        "excluded_items",
        "price_statistics",
        "top_items",
        "limitations",
    }
    assert snapshot["properties"]["coverage"] == {"type": "string", "const": "first_page_only"}
    assert snapshot["properties"]["price_statistics"] == {"$ref": "#/components/schemas/PriceStatistics"}
    assert snapshot["properties"]["top_items"] == {
        "type": "array",
        "maxItems": 10,
        "items": {"$ref": "#/components/schemas/FirstPageCandidate"},
    }
    assert snapshot["properties"]["limitations"]["minItems"] == 3
    assert snapshot["properties"]["limitations"]["maxItems"] == 3
    snapshot_text = " ".join(
        [snapshot["description"], *(value.get("description", "") for value in snapshot["properties"].values())]
    )
    assert all(term in snapshot_text for term in ("原始关键词", "第一页", "零额外平台访问", "不是购买推荐"))

    assert candidate["type"] == "object"
    assert candidate["additionalProperties"] is False
    assert set(candidate["required"]) == {
        "candidate_id",
        "title",
        "price",
        "original_price",
        "region",
        "thumbnail_url",
        "list_excerpt",
        "relevance",
        "selection_reason",
        "selection_priority",
        "price_band_match",
        "near_new_terms",
        "included_gift_terms",
        "information_completeness",
    }
    assert candidate["properties"]["candidate_id"] == {"$ref": "#/components/schemas/CandidateId"}
    assert candidate["properties"]["relevance"]["enum"] == ["relevant", "uncertain"]
    assert candidate["properties"]["near_new_terms"]["maxItems"] == 20
    assert candidate["properties"]["included_gift_terms"]["maxItems"] == 20
    assert candidate["properties"]["information_completeness"]["maximum"] == 6


def test_task_states_and_error_envelope_are_stable() -> None:
    spec = _load_yaml()
    schemas = spec["components"]["schemas"]
    error = schemas["ErrorEnvelope"]

    assert schemas["TaskState"]["enum"] == EXPECTED_STATES
    assert set(schemas["StopReason"]["enum"]) == EXPECTED_STOP_REASONS
    assert "relevant_items" in schemas["QueryProgress"]["required"]
    assert "revision" in schemas["ResearchProgress"]["required"]
    assert "shortlist" in schemas["ResearchProgress"]["required"]
    assert "finished_at" in schemas["ResearchProgress"]["required"]
    assert schemas["ResearchProgress"]["properties"]["finished_at"] == {
        "type": ["string", "null"],
        "format": "date-time",
        "description": schemas["ResearchProgress"]["properties"]["finished_at"]["description"],
    }
    assert {
        "research_request",
        "selection_profile",
        "request_fingerprint",
        "platform_navigation_counts",
    } <= set(schemas["ResearchProgress"]["required"])
    assert schemas["ResearchProgress"]["properties"]["revision"] == {"type": "integer", "minimum": 0}
    assert schemas["ResearchProgress"]["properties"]["shortlist"] == {
        "type": "array",
        "maxItems": 20,
        "description": schemas["ResearchProgress"]["properties"]["shortlist"]["description"],
        "items": {"$ref": "#/components/schemas/CandidateEnrichment"},
    }
    enrichment = schemas["CandidateEnrichment"]
    assert enrichment["required"] == [
        "candidate_id",
        "rank",
        "seller_requested",
        "image_requested",
        "seller_status",
        "image_status",
        "availability_requested",
        "availability_status",
    ]
    assert enrichment["properties"]["rank"] == {"type": "integer", "minimum": 1, "maximum": 20}
    assert schemas["EnrichmentStatus"]["enum"] == [
        "not_requested",
        "pending",
        "collecting",
        "succeeded",
        "failed",
        "skipped",
    ]
    assert error["additionalProperties"] is False
    assert error["required"] == ["code", "message", "retryable", "details"]
    assert error["properties"]["message"]["description"].startswith("不含秘密信息的中文")

    for _, _, operation in _operations(spec):
        responses = operation["responses"]
        assert {"200", "202"} & set(responses)
        assert responses["default"] == {"$ref": "#/components/responses/ToolError"}


def test_all_contract_references_resolve_locally() -> None:
    spec = _load_yaml()
    refs = list(_refs(spec))

    assert refs
    for ref in refs:
        assert _resolve_local_ref(spec, ref) is not None

    images = spec["components"]["schemas"]["CandidateImagesResult"]
    assert "missing_candidate_ids" in images["required"]


def test_response_schemas_preserve_real_nullable_and_transparent_analysis_fields() -> None:
    schemas = _load_yaml()["components"]["schemas"]
    candidate = schemas["CandidateSummary"]
    candidate_page = schemas["CandidatePage"]
    report = schemas["ResearchReport"]
    counts = schemas["ResearchCounts"]
    scan = schemas["CandidateScanProof"]
    progress_output = schemas["ResearchProgress"]
    detail_signals = schemas["DetailSignals"]

    assert candidate["properties"]["title"]["type"] == ["string", "null"]
    assert candidate["properties"]["price"]["type"] == ["number", "null"]
    assert candidate["properties"]["score"]["type"] == ["number", "null"]
    assert candidate["properties"]["seller_signal"]["type"] == ["string", "null"]
    assert candidate["properties"]["preference_match_ratio"]["type"] == ["number", "null"]
    assert candidate["properties"]["score_components"]["type"] == ["array", "null"]
    assert candidate["properties"]["evidence"]["type"] == ["object", "null"]
    assert {
        "rank_position",
        "first_seen_at",
        "last_seen_at",
        "thumbnail_url",
        "list_excerpt",
        "selection",
        "detail_signals",
        "detail_image_count",
        "availability",
    } <= set(candidate["required"])
    assert {"defect_flags", "accessory_defect_flags", "uncertain_defect_flags"} <= set(detail_signals["required"])
    assert detail_signals["properties"]["accessory_defect_flags"]["maxItems"] == 30
    assert detail_signals["properties"]["uncertain_defect_flags"]["maxItems"] == 30
    assert {"scored_items", "images_attempted", "images_succeeded"} <= set(counts["required"])
    assert {"analysis_version", "image_success_rate"} <= set(report["required"])
    assert "finished_at" in report["required"]
    assert report["properties"]["finished_at"] == {
        "type": "string",
        "format": "date-time",
        "description": report["properties"]["finished_at"]["description"],
    }
    assert {
        "research_request",
        "selection_profile",
        "request_fingerprint",
        "platform_navigation_counts",
        "candidate_scan",
    } <= set(report["required"])
    assert "candidate_scan" in progress_output["required"]
    assert report["properties"]["detail_success_rate"]["type"] == ["number", "null"]
    assert report["properties"]["seller_success_rate"]["type"] == ["number", "null"]
    assert report["properties"]["image_success_rate"]["type"] == ["number", "null"]
    assert schemas["CandidateDetail"]["properties"]["images"]["maxItems"] == 5
    assert schemas["CandidateDetail"]["properties"]["public_comments"]["maxItems"] == 10
    assert schemas["CandidateDetail"]["properties"]["image_urls"]["maxItems"] == 100
    assert {
        "public_comments",
        "image_urls",
        "image_urls_truncated",
        "availability",
    } <= set(schemas["CandidateDetail"]["required"])
    assert "summary" in schemas["CandidateDetail"]["required"]
    assert schemas["CandidateDetail"]["properties"]["summary"]["$ref"] == ("#/components/schemas/CandidateSummary")
    assert "format" not in schemas["CandidateDetail"]["properties"]["published_at"]
    assert "frontier" in candidate_page["properties"]["next_cursor"]["description"]
    assert "frontier" in candidate_page["properties"]["has_more"]["description"]
    assert {"snapshot_revision", "projection"} <= set(candidate_page["required"])
    assert candidate_page["properties"]["projection"]["enum"] == ["summary", "scan"]
    assert candidate_page["properties"]["scan_proof"]["$ref"] == "#/components/schemas/CandidateScanProof"
    assert set(scan["required"]) == {
        "snapshot_revision",
        "expected_total",
        "processed_unique",
        "page_count",
        "next_cursor",
        "complete",
        "started_at",
        "updated_at",
        "completed_at",
        "shortlist_bound_at",
    }
    assert "实际签发页面" in scan["description"]
    scan_cursor_description = scan["properties"]["next_cursor"]["description"]
    assert all(term in scan_cursor_description for term in ("同一轮", "跨 Codex 新任务", "cursor=null"))
    assert "排除项" in candidate_page["properties"]["total"]["description"]
    assert "详情失败项" in candidate_page["properties"]["total"]["description"]

    availability = schemas["AvailabilityEvidence"]
    assert {"initial_status", "initial_checked_at"} <= set(availability["required"])
    assert availability["properties"]["initial_status"]["enum"] == [
        "available",
        "unavailable",
        "unknown",
        None,
    ]
    seller = schemas["SellerSnapshot"]
    assert "public_metric_evidence" in seller["required"]
    assert seller["properties"]["public_metric_evidence"]["additionalProperties"]["$ref"] == (
        "#/components/schemas/PublicMetricEvidence"
    )
    metric_source = schemas["PublicMetricSource"]
    assert "source_key" in metric_source["required"]
    assert metric_source["properties"]["source_key"]["maxLength"] == 100
    assert schemas["PublicMetricEvidence"]["properties"]["sources"]["maxItems"] == 12
    assert progress_output["properties"]["v02"]["oneOf"][0]["$ref"] == (
        "#/components/schemas/V02ResearchProgress"
    )
    assert report["properties"]["v02"]["oneOf"][0]["$ref"] == "#/components/schemas/V02ResearchReport"
    for schema_name in (
        "DeviceProfile",
        "PreviewResearch",
        "V02ResearchProgress",
        "PurchaseOptionPage",
        "V02ResearchReport",
    ):
        assert schemas[schema_name]["type"] == "object"
        assert schemas[schema_name]["additionalProperties"] is False
    option_page = schemas["PurchaseOptionPage"]
    assert option_page["properties"]["price_basis"]["maxItems"] == 160
    assert option_page["properties"]["quantity_evidence"]["maxItems"] == 160
    assert option_page["properties"]["compatibility_matrix"]["maxItems"] == 6400


def test_research_observability_responses_are_replayable_and_count_platform_navigation() -> None:
    schemas = _load_yaml()["components"]["schemas"]
    request = schemas["ResearchRequest"]
    navigation_counts = schemas["PlatformNavigationCounts"]
    expected_request_fields = {
        "original_keyword",
        "alias_keyword",
        "requirement",
        "min_price",
        "max_price",
        "region",
        "condition_terms",
        "include_terms",
        "exclude_terms",
    }

    assert request["type"] == "object"
    assert request["additionalProperties"] is False
    assert set(request["required"]) == expected_request_fields
    assert set(request["properties"]) == expected_request_fields
    assert request["properties"]["alias_keyword"]["type"] == ["string", "null"]
    assert request["properties"]["min_price"]["type"] == ["number", "null"]
    assert request["properties"]["max_price"]["type"] == ["number", "null"]
    assert request["properties"]["region"]["type"] == ["string", "null"]

    assert navigation_counts["type"] == "object"
    assert navigation_counts["additionalProperties"] is False
    assert navigation_counts["required"] == ["search", "detail", "seller", "total"]
    assert set(navigation_counts["properties"]) == {"search", "detail", "seller", "total"}
    assert all(
        definition
        == {
            "type": "integer",
            "minimum": 0,
            "description": definition["description"],
        }
        for definition in navigation_counts["properties"].values()
    )

    for response_name in ("ResearchProgress", "ResearchReport"):
        response = schemas[response_name]
        assert response["properties"]["research_request"]["$ref"] == ("#/components/schemas/ResearchRequest")
        assert response["properties"]["selection_profile"]["$ref"] == ("#/components/schemas/SelectionProfile")
        assert response["properties"]["request_fingerprint"] == {
            "type": "string",
            "pattern": "^[0-9a-f]{64}$",
            "description": response["properties"]["request_fingerprint"]["description"],
        }
        assert response["properties"]["platform_navigation_counts"]["$ref"] == (
            "#/components/schemas/PlatformNavigationCounts"
        )


def test_generated_manifest_matches_openapi_without_validator_warnings() -> None:
    spec = _load_yaml()
    manifest = _load_manifest()
    operations = {operation["operationId"]: (path, method, operation) for path, method, operation in _operations(spec)}
    tools = manifest["tools"]

    assert manifest["server"] == "xianyu-shopping-assistant"
    assert len(tools) == 16
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS

    for tool in tools:
        path, method, operation = operations[tool["name"]]
        source_schema = _request_schema(operation)
        generated_schema = tool["inputSchema"]

        assert tool["description"] == operation["summary"]
        assert tool["x-openapi"] == {"path": path, "method": method}
        assert generated_schema["type"] == "object"
        assert generated_schema["additionalProperties"] is False
        assert generated_schema["properties"] == source_schema["properties"]
        assert generated_schema["required"] == sorted(set(source_schema.get("required", [])))
        assert generated_schema.get("allOf") == source_schema.get("allOf")
        assert generated_schema["properties"]
        assert len(tool["description"].strip()) >= 10
        _assert_concrete_schema(generated_schema)


def test_generated_manifest_is_reproducible_from_openapi() -> None:
    result = subprocess.run(
        [sys.executable, str(MANIFEST_GENERATOR_PATH), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_generated_manifest_keeps_lf_and_ci_uses_utf8() -> None:
    manifest_bytes = MANIFEST_PATH.read_bytes()
    attributes = {
        line.strip()
        for line in GIT_ATTRIBUTES_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    workflow = CI_WORKFLOW_PATH.read_text(encoding="utf-8")

    assert manifest_bytes.endswith(b"\n")
    assert b"\r\n" not in manifest_bytes
    assert "generated/tool_manifest.json text eol=lf" in attributes
    assert 'PYTHONUTF8: "1"' in workflow
    assert 'PYTHONIOENCODING: "utf-8"' in workflow
    assert "--basetemp .test-tmp -p no:cacheprovider" in workflow
