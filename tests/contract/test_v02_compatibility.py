from __future__ import annotations

import json
from pathlib import Path

from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.service import StartResearchRequest

ROOT = Path(__file__).resolve().parents[2]

LEGACY_TOOLS = {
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

LEGACY_STATES = {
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
}

LEGACY_START_FIELDS = {
    "original_keyword",
    "alias_keyword",
    "requirement",
    "min_price",
    "max_price",
    "region",
    "condition_terms",
    "include_terms",
    "exclude_terms",
    "selection_profile",
}


def _manifest_tools() -> set[str]:
    payload = json.loads((ROOT / "generated" / "tool_manifest.json").read_text(encoding="utf-8"))
    return {str(tool["name"]) for tool in payload["tools"]}


def test_v02_keeps_all_v01_tools() -> None:
    assert LEGACY_TOOLS <= _manifest_tools()


def test_v02_keeps_all_v01_task_states() -> None:
    assert {state.value for state in TaskState} == LEGACY_STATES


def test_v02_keeps_legacy_start_request_shape() -> None:
    assert LEGACY_START_FIELDS <= set(StartResearchRequest.model_fields)
    request = StartResearchRequest(original_keyword="三星 16GB DDR4 3200MHz")
    assert request.original_keyword == "三星 16GB DDR4 3200MHz"
    assert request.alias_keyword is None


def test_v02_baseline_document_records_the_source_commit_and_test_count() -> None:
    baseline = (ROOT / "docs" / "V02_BASELINE.md").read_text(encoding="utf-8")
    assert "0ada59a" in baseline
    assert "1259" in baseline
    assert "schema v11" in baseline
