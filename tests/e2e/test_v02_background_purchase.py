from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from mcp.types import CallToolResult
from pydantic import JsonValue

from tests.e2e.test_research_workflow import E2EHarness, PlatformCall, Scenario
from tests.integration.test_companion import (
    BlockingServer,
    FakeRuntime,
    FakeSingleton,
    SharedSingletonState,
    StaticAuthProvider,
)
from xianyu_shopping_assistant.companion import CompanionHost
from xianyu_shopping_assistant.ipc import PipeAddress
from xianyu_shopping_assistant.mcp_server import CompanionToolProxy, create_proxy_mcp_server
from xianyu_shopping_assistant.models import TaskState, ToolError
from xianyu_shopping_assistant.runtime import RuntimeActivitySnapshot
from xianyu_shopping_assistant.safety import ResponseEvidence

pytestmark = pytest.mark.e2e

FIXTURE_PATH = Path(__file__).parents[1] / "fixtures" / "research_scenarios.json"
MANIFEST_PATH = Path(__file__).parents[2] / "generated" / "tool_manifest.json"
WRONG_KEYWORD = "16X2"
CALIBRATED_KEYWORD = "DDR4 3200 16G 笔记本内存"


def _memory_goal() -> dict[str, object]:
    return {
        "component_type": "memory",
        "target_quantity": 2,
        "total_budget_max": 600,
        "hard_constraints": [
            {"key": "memory.generation", "operator": "equals", "value": "DDR4"},
            {"key": "memory.form_factor", "operator": "equals", "value": "SO-DIMM"},
            {"key": "memory.capacity_gb", "operator": "equals", "value": 16, "unit": "GB"},
            {
                "key": "memory.jedec_speed_mt_s",
                "operator": "equals",
                "value": 3200,
                "unit": "MT/s",
            },
            {"key": "memory.voltage_v", "operator": "equals", "value": 1.2, "unit": "V"},
            {"key": "memory.ecc", "operator": "equals", "value": False},
        ],
        "preferences": [
            {
                "key": "memory.device_width",
                "desired_value": "x8",
                "strength": "normal",
                "max_premium": 20,
            },
            {"key": "memory.rank", "desired_value": ["2R", "1R"], "strength": "weak"},
        ],
        "allowed_option_kinds": ["explicit_bundle", "same_listing_quantity"],
    }


def _scenario() -> Scenario:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return cast(Scenario, payload["scenarios"]["v02_memory"])


@pytest.mark.asyncio
async def test_calibrated_memory_research_reuses_first_page_and_persists_complete_options(
    tmp_path: Path,
) -> None:
    harness = E2EHarness(tmp_path, _scenario())
    goal = _memory_goal()
    try:
        rejected = await harness.invoke(
            "xianyu_preview_research",
            cast(
                dict[str, JsonValue],
                {
                    "request_text": "给华硕 FA506IV 买两根 16GB DDR4-3200 笔记本内存",
                    "keyword": WRONG_KEYWORD,
                    "explicit_keyword": WRONG_KEYWORD,
                    "purchase_goal": goal,
                },
            ),
        )
        rejected_probe = cast(dict[str, object], rejected["current_probe"])
        calibration = cast(dict[str, object], rejected["calibration"])
        draft_id = str(calibration["draft_id"])
        assert rejected_probe["status"] == "rejected"
        assert cast(int, rejected_probe["conflict_items"]) >= 6

        accepted = await harness.invoke(
            "xianyu_preview_research",
            {"draft_id": draft_id, "keyword": CALIBRATED_KEYWORD},
        )
        accepted_probe = cast(dict[str, object], accepted["current_probe"])
        assert accepted_probe["status"] == "accepted"
        assert [call.keyword for call in harness.platform.calls] == [WRONG_KEYWORD, CALIBRATED_KEYWORD]
        assert all(call.page_number == 1 for call in harness.platform.calls)

        started = await harness.invoke(
            "xianyu_start_research",
            cast(
                dict[str, JsonValue],
                {
                    "original_keyword": CALIBRATED_KEYWORD,
                    "draft_id": draft_id,
                    "purchase_goal": goal,
                },
            ),
        )
        harness.job_id = str(started["job_id"])
        await harness.drive_until(lambda job: job.state is TaskState.COLLECTING_DETAILS)

        search_calls = [call for call in harness.platform.calls if call.kind.startswith("search")]
        assert search_calls == [
            PlatformCall("search", WRONG_KEYWORD, 1, None),
            PlatformCall("search", CALIBRATED_KEYWORD, 1, None),
        ]
        assert harness.worker_connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 1

        await harness.drive_to_scored_shortlist()
        options_page = await harness.invoke(
            "xianyu_list_purchase_options",
            {
                "job_id": harness.job_id,
                "limit": 20,
                "statuses": ["complete", "conditional"],
            },
        )
        options = cast(list[dict[str, object]], options_page["items"])
        complete = [option for option in options if option["status"] == "complete"]
        conditional = [option for option in options if option["status"] == "conditional"]
        totals = {str(option["option_kind"]): option["total_price_min"] for option in complete}

        assert options_page["total"] == 3
        assert len(complete) == 2 <= 3
        assert len(conditional) == 1
        assert totals == {"explicit_bundle": 320.0, "same_listing_quantity": 310.0}
        assert conditional[0]["total_price_min"] == 240.0
        assert conditional[0]["pairing_confidence"] == "unknown"
        assert all(option["target_quantity"] == 2 for option in options)

        await harness.list_all_candidates()
        await harness.submit_ranked_shortlist(include_images=False)
        terminal = await harness.drive_to_terminal()
        report = await harness.invoke("xianyu_get_research_report", {"job_id": harness.job_id})
        v02 = cast(dict[str, object], report["v02"])
        reported_options = cast(list[dict[str, object]], v02["purchase_options"])

        assert terminal.state in {TaskState.COMPLETED, TaskState.PARTIAL}
        assert len([item for item in reported_options if item["status"] == "complete"]) == 2
        assert len(reported_options) <= 3
        navigation_counts = cast(dict[str, object], report["platform_navigation_counts"])
        assert navigation_counts["search"] == 0
        assert len([call for call in harness.platform.calls if call.kind.startswith("search")]) == 2
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_preview_risk_persists_and_blocks_every_later_platform_call(tmp_path: Path) -> None:
    harness = E2EHarness(tmp_path, _scenario())
    key = (CALIBRATED_KEYWORD, 1, None)
    capture, _evidence = harness.platform.search_pages[key]
    harness.platform.search_pages[key] = (capture, ResponseEvidence(http_status=429))
    request = cast(
        dict[str, JsonValue],
        {
            "request_text": "给华硕 FA506IV 买两根兼容内存",
            "keyword": CALIBRATED_KEYWORD,
            "purchase_goal": _memory_goal(),
        },
    )
    try:
        with pytest.raises(ToolError) as first_error:
            await harness.invoke("xianyu_preview_research", request)
        assert first_error.value.error.code == "risk_paused"
        calls_after_risk = tuple(harness.platform.calls)

        with pytest.raises(ToolError) as second_error:
            await harness.invoke("xianyu_preview_research", request)
        assert second_error.value.error.code == "risk_paused"
        assert tuple(harness.platform.calls) == calls_after_risk
        assert len(calls_after_risk) == 1
    finally:
        await harness.close()


class _HostCaller:
    def __init__(self, host: object) -> None:
        self._host = host

    async def call(self, method: str, params: Mapping[str, object]) -> dict[str, JsonValue]:
        response = await asyncio.to_thread(
            cast(Any, self._host)._handle_request,
            method,
            params,
        )
        return cast(dict[str, JsonValue], response)


def _memory_activity() -> RuntimeActivitySnapshot:
    return RuntimeActivitySnapshot(
        nonterminal_jobs=1,
        waiting_budget_jobs=0,
        waiting_search_jobs=0,
        next_resume_at=None,
        platform_operation_active=False,
    )


def _companion_host(runtime: FakeRuntime) -> CompanionHost:
    def server_factory(_address: PipeAddress, _token: bytes) -> BlockingServer:
        return BlockingServer()

    return CompanionHost(
        runtime_factory=lambda: runtime,
        auth_provider=StaticAuthProvider(),
        singleton=FakeSingleton(SharedSingletonState()),
        server_factory=server_factory,
        address=PipeAddress.for_current_user("v02-e2e-companion"),
        idle_timeout_seconds=1,
        monitor_interval_seconds=0.005,
    )


@pytest.mark.asyncio
async def test_companion_survives_sequential_stdio_proxy_lifetimes() -> None:
    runtime = FakeRuntime(_memory_activity())
    host = _companion_host(runtime)
    host_task = asyncio.create_task(host.run())
    await asyncio.wait_for(runtime.started.wait(), timeout=1)
    try:
        first_proxy = create_proxy_mcp_server(CompanionToolProxy(_HostCaller(host)), manifest_path=MANIFEST_PATH)
        first_result = await first_proxy.call_tool("xianyu_get_status", {})
        assert _structured(first_result) == {"status": "ok"}

        del first_proxy
        await asyncio.sleep(0)
        assert host_task.done() is False
        assert runtime.stop_calls == 0

        second_proxy = create_proxy_mcp_server(CompanionToolProxy(_HostCaller(host)), manifest_path=MANIFEST_PATH)
        second_result = await second_proxy.call_tool("xianyu_get_status", {})
        assert _structured(second_result) == {"status": "ok"}
        assert runtime.start_calls == 1
    finally:
        await host.request_shutdown()
        await asyncio.wait_for(host_task, timeout=1)
    assert runtime.stop_calls == 1


def _structured(result: CallToolResult) -> dict[str, object]:
    assert result.isError is False
    assert isinstance(result.structuredContent, dict)
    return cast(dict[str, object], result.structuredContent)
