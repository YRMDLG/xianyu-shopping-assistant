from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parents[2]
OPENAPI_PATH = ROOT / "contracts" / "openapi.yaml"
MANIFEST_PATH = ROOT / "generated" / "tool_manifest.json"
MANIFEST_GENERATOR_PATH = ROOT / "scripts" / "generate_tool_manifest.py"

EXPECTED_TOOLS = {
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
    r"(?:url|uri|path|file|cookie|token|authorization|password|secret|proxy|header|user_agent|risk_resume)"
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
    assert len(operations) == 12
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
    assert start["properties"]["original_keyword"]["example"] == "小米7sPRO12+256"
    assert {"original_keyword", "alias_keyword"} <= set(start["properties"])
    assert not {"keyword_3", "keywords"} & set(start["properties"])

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
    assert enrich["properties"]["seller_candidate_ids"]["minItems"] == 1
    assert enrich["properties"]["seller_candidate_ids"]["maxItems"] == 20
    assert enrich["properties"]["image_candidate_ids"]["minItems"] == 1
    assert enrich["properties"]["image_candidate_ids"]["maxItems"] == 10
    assert "完整候选扫描证明" in by_name["xianyu_enrich_candidates"]["summary"]

    details = _request_schema(by_name["xianyu_get_candidate_details"])
    images = _request_schema(by_name["xianyu_get_candidate_images"])
    details_summary = by_name["xianyu_get_candidate_details"]["summary"]
    assert all(
        fragment in details_summary for fragment in ("awaiting_shortlist", "completed", "partial", "analysis_not_ready")
    )
    assert details["properties"]["candidate_ids"]["maxItems"] == 10
    assert images["properties"]["candidate_ids"]["maxItems"] == 10
    assert images["properties"]["max_images_per_candidate"]["maximum"] == 5

    export = _request_schema(by_name["xianyu_export_dataset"])
    assert export["properties"]["format"]["enum"] == ["jsonl", "csv"]
    assert "path" not in export["properties"]

    for tool_name in ("xianyu_open_login", "xianyu_cancel_research"):
        confirm = _request_schema(by_name[tool_name])["properties"]["confirm"]
        assert confirm == {
            "type": "boolean",
            "const": True,
            "description": confirm["description"],
        }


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

    assert candidate["properties"]["title"]["type"] == ["string", "null"]
    assert candidate["properties"]["price"]["type"] == ["number", "null"]
    assert candidate["properties"]["score"]["type"] == ["number", "null"]
    assert candidate["properties"]["seller_signal"]["type"] == ["string", "null"]
    assert candidate["properties"]["preference_match_ratio"]["type"] == ["number", "null"]
    assert {"rank_position", "first_seen_at", "last_seen_at"} <= set(candidate["required"])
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
        "request_fingerprint",
        "platform_navigation_counts",
        "candidate_scan",
    } <= set(report["required"])
    assert "candidate_scan" in progress_output["required"]
    assert report["properties"]["detail_success_rate"]["type"] == ["number", "null"]
    assert report["properties"]["seller_success_rate"]["type"] == ["number", "null"]
    assert report["properties"]["image_success_rate"]["type"] == ["number", "null"]
    assert schemas["CandidateDetail"]["properties"]["images"]["maxItems"] == 5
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
    assert len(tools) == 12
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
