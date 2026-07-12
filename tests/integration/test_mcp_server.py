from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image
from pydantic import JsonValue

from xianyu_shopping_assistant.analysis import ResearchAnalyzer
from xianyu_shopping_assistant.mcp_server import ContractFastMCP, create_mcp_server
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.registry import MAX_TOOL_JSON_BYTES
from xianyu_shopping_assistant.repository import (
    JobRecord,
    RepositoryError,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.safety import RiskPausedError
from xianyu_shopping_assistant.service import AssistantService
from xianyu_shopping_assistant.session import (
    LoginOpenResult,
    LoginPageError,
    LoginState,
    SessionFailureStage,
    SessionStateError,
)
from xianyu_shopping_assistant.storage import initialize_database, open_database

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = PROJECT_ROOT / "generated" / "tool_manifest.json"
NOW = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
CHINESE_CHARACTER = re.compile(r"[\u3400-\u9fff]")


def _make_clean_jpeg() -> bytes:
    output = BytesIO()
    Image.new("RGB", (1, 1), color=(255, 255, 255)).save(
        output,
        format="JPEG",
        quality=90,
        optimize=True,
    )
    return output.getvalue()


JPEG_BYTES = _make_clean_jpeg()


class FakeLoginSession:
    def __init__(self) -> None:
        self.open_calls: list[bool] = []
        self.error: Exception | None = None

    def status(self) -> LoginState:
        return LoginState.SAVED

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        self.open_calls.append(confirm)
        if self.error is not None:
            raise self.error
        return LoginOpenResult(opened=True, state=LoginState.SAVED, message="扫码登录已完成。")


class FakeEnrichmentSubmitter:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.calls: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    def submit_shortlist(
        self,
        job_id: str,
        *,
        seller_candidate_ids: Sequence[str],
        image_candidate_ids: Sequence[str] = (),
    ) -> JobRecord:
        sellers = tuple(seller_candidate_ids)
        images = tuple(image_candidate_ids)
        requested = set(sellers) | set(images)
        available = {
            str(row["item_id"])
            for row in self._connection.execute(
                "SELECT item_id FROM research_item WHERE job_id = ?",
                (job_id,),
            )
        }
        if not requested <= available:
            raise RepositoryError("短名单包含不属于当前任务的候选。")
        self.calls.append((job_id, sellers, images))
        image_set = set(images)
        for rank, candidate_id in enumerate(sellers, start=1):
            image_requested = candidate_id in image_set
            self._connection.execute(
                """
                INSERT INTO candidate_enrichment(
                    job_id, item_id, shortlist_rank, seller_requested, image_requested,
                    seller_status, image_status, requested_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, 'pending', ?, ?, ?)
                """,
                (
                    job_id,
                    candidate_id,
                    rank,
                    int(image_requested),
                    "pending" if image_requested else "not_requested",
                    _format_time(NOW),
                    _format_time(NOW),
                ),
            )
        self._connection.execute(
            """
            UPDATE candidate_scan
            SET shortlist_bound_at = ?, updated_at = ?
            WHERE job_id = ? AND complete = 1 AND shortlist_bound_at IS NULL
            """,
            (_format_time(NOW), _format_time(NOW), job_id),
        )
        self._connection.execute(
            """
            UPDATE research_job
            SET state = 'enriching', updated_at = ?, revision = revision + 1
            WHERE job_id = ? AND state = 'awaiting_shortlist'
            """,
            (_format_time(NOW), job_id),
        )
        self._connection.commit()
        job = ResearchRepository(self._connection).get_job(job_id)
        assert job is not None
        return job


@dataclass(slots=True)
class McpContext:
    connection: sqlite3.Connection
    repository: ResearchRepository
    service: AssistantService
    server: ContractFastMCP
    login: FakeLoginSession
    enrichment: FakeEnrichmentSubmitter
    exports_dir: Path
    images_dir: Path


@pytest.fixture
def mcp_context(tmp_path: Path) -> Iterator[McpContext]:
    runtime_root = tmp_path / "XianyuShoppingAssistant"
    exports_dir = runtime_root / "exports"
    images_dir = runtime_root / "images"
    exports_dir.mkdir(parents=True)
    images_dir.mkdir()
    connection = initialize_database(runtime_root / "mcp.sqlite3")
    login = FakeLoginSession()
    enrichment = FakeEnrichmentSubmitter(connection)
    service = AssistantService(
        connection,
        login,
        exports_dir=exports_dir,
        images_dir=images_dir,
        enrichment_submitter=enrichment,
        progress_poll_interval_seconds=0.01,
    )
    server = create_mcp_server(service, manifest_path=MANIFEST_PATH)
    try:
        yield McpContext(
            connection=connection,
            repository=ResearchRepository(connection),
            service=service,
            server=server,
            login=login,
            enrichment=enrichment,
            exports_dir=exports_dir,
            images_dir=images_dir,
        )
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_server_exposes_exact_manifest_allowlist_and_input_schemas(mcp_context: McpContext) -> None:
    manifest = cast(dict[str, object], json.loads(MANIFEST_PATH.read_text(encoding="utf-8")))
    manifest_tools = cast(list[dict[str, object]], manifest["tools"])
    expected_names = tuple(str(tool["name"]) for tool in manifest_tools)

    listed_tools = await mcp_context.server.list_tools()

    assert tuple(tool.name for tool in listed_tools) == expected_names
    assert mcp_context.service.registry.names == expected_names
    assert {tool.name: tool.inputSchema for tool in listed_tools} == {
        str(tool["name"]): tool["inputSchema"] for tool in manifest_tools
    }
    assert len(expected_names) == 12
    assert all(tool.inputSchema.get("additionalProperties") is False for tool in listed_tools)
    by_name = {tool.name: tool for tool in listed_tools}
    assert by_name["xianyu_cancel_research"].annotations is not None
    assert by_name["xianyu_cancel_research"].annotations.destructiveHint is True
    assert all(
        tool.annotations is not None and tool.annotations.destructiveHint is False
        for tool in listed_tools
        if tool.name != "xianyu_cancel_research"
    )
    candidate_annotations = by_name["xianyu_list_candidates"].annotations
    assert candidate_annotations is not None
    assert candidate_annotations.readOnlyHint is False
    assert candidate_annotations.idempotentHint is False


@pytest.mark.asyncio
async def test_real_stdio_handshake_keeps_stdout_protocol_clean(tmp_path: Path) -> None:
    environment = dict(os.environ)
    environment.update(
        {
            "LOCALAPPDATA": str(tmp_path / "local-app-data"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        }
    )
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "xianyu_shopping_assistant.mcp_server"],
        env=environment,
        cwd=PROJECT_ROOT,
        encoding="utf-8",
        encoding_error_handler="strict",
    )
    stderr_path = tmp_path / "mcp-stderr.log"
    with stderr_path.open("w", encoding="utf-8") as stderr:
        async with stdio_client(parameters, errlog=stderr) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = await session.list_tools()

    manifest = cast(dict[str, object], json.loads(MANIFEST_PATH.read_text(encoding="utf-8")))
    manifest_tools = cast(list[dict[str, object]], manifest["tools"])
    assert tuple(tool.name for tool in tools.tools) == tuple(str(tool["name"]) for tool in manifest_tools)
    stderr_text = stderr_path.read_text(encoding="utf-8")
    assert not re.search(r"(?i)(cookie|authorization|token|password|secret)\s*[:=]", stderr_text)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "secret"),
    (
        (
            "xianyu_start_research",
            {"original_keyword": "小米7sPRO12+256", "cookie": "cookie-secret-value"},
            "cookie-secret-value",
        ),
        (
            "xianyu_list_candidates",
            {"job_id": "0" * 32, "limit": "2"},
            None,
        ),
        (
            "xianyu_get_status",
            {"include_recent_events": 1},
            None,
        ),
        (
            "xianyu_start_research",
            {"original_keyword": "小米7sPRO12+256", "alias_keyword": "   "},
            None,
        ),
        (
            "xianyu_cancel_research",
            {"job_id": "0" * 32, "confirm": False},
            None,
        ),
    ),
)
async def test_server_rejects_extra_wrong_type_and_const_arguments_with_redacted_chinese_error(
    mcp_context: McpContext,
    tool_name: str,
    arguments: dict[str, object],
    secret: str | None,
) -> None:
    result = await mcp_context.server.call_tool(tool_name, arguments)

    payload = _error_payload(result)
    assert payload["code"] == "invalid_tool_arguments"
    assert payload["retryable"] is False
    assert CHINESE_CHARACTER.search(cast(str, payload["message"])) is not None
    rendered = json.dumps(payload, ensure_ascii=False) + "".join(
        block.text for block in result.content if isinstance(block, TextContent)
    )
    assert "Traceback" not in rendered
    assert str(PROJECT_ROOT) not in rendered
    if secret is not None:
        assert secret not in rendered


@pytest.mark.asyncio
async def test_status_and_confirmed_login_return_only_minimized_state(mcp_context: McpContext) -> None:
    status_result = await mcp_context.server.call_tool(
        "xianyu_get_status",
        {"include_recent_events": True},
    )
    login_result = await mcp_context.server.call_tool("xianyu_open_login", {"confirm": True})

    status = _success_payload(status_result)
    login = _success_payload(login_result)
    assert status["login_state"] == "logged_in"
    assert status["risk_paused"] is False
    assert status["active_job_count"] == 0
    assert set(cast(dict[str, object], status["budgets"])) == {
        "search_2h",
        "search_daily",
        "detail_2h",
        "detail_daily",
        "seller_2h",
    }
    assert login == {"opened": True, "login_state": "logged_in", "message": "扫码登录已完成。"}
    _assert_openapi_response("xianyu_get_status", status)
    _assert_openapi_response("xianyu_open_login", login)
    assert mcp_context.login.open_calls == [True]
    assert "cookie" not in json.dumps(status, ensure_ascii=False).lower()
    default_status = _success_payload(await mcp_context.server.call_tool("xianyu_get_status", {}))
    assert "recent_events" not in default_status
    mcp_context.login.error = LoginPageError("登录失败，Cookie=login-secret-value")
    failed_login = await mcp_context.server.call_tool("xianyu_open_login", {"confirm": True})
    failed_payload = _error_payload(failed_login)
    assert failed_payload["code"] == "login_failed"
    assert "login-secret-value" not in json.dumps(failed_payload, ensure_ascii=False)

    mcp_context.login.error = SessionStateError(
        "Cookie=storage-secret-value",
        stage=SessionFailureStage.STATE_WRITE,
    )
    failed_state_save = await mcp_context.server.call_tool("xianyu_open_login", {"confirm": True})
    failed_state_payload = _error_payload(failed_state_save)
    assert failed_state_payload["code"] == "login_failed"
    assert failed_state_payload["details"] == {
        "error_type": "SessionStateError",
        "stage": "state_write",
    }
    assert "storage-secret-value" not in json.dumps(failed_state_payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_start_progress_jobs_and_cancel_preserve_request_and_cache_identity(
    mcp_context: McpContext,
) -> None:
    request = {
        "original_keyword": "小米7sPRO12+256",
        "alias_keyword": "小米 7S Pro 12+256",
        "requirement": "优先个人自用且无维修",
        "min_price": 900.29,
        "max_price": 1600.99,
        "region": "杭州",
        "condition_terms": ["无拆修"],
        "include_terms": ["原盒"],
        "exclude_terms": ["配件", "求购", "维修", "租赁"],
    }
    first = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", request))
    job_id = cast(str, first["job_id"])

    persisted = mcp_context.repository.get_research_request(job_id)
    assert persisted.original_keyword == "小米7sPRO12+256"
    assert persisted.query_keywords == ("小米7sPRO12+256", "小米 7S Pro 12+256")
    assert persisted.min_price_cents == 90_029
    assert persisted.max_price_cents == 160_099
    assert set(persisted.exclude_terms) == {"配件", "求购", "维修", "租赁"}
    assert first["state"] == "queued"
    assert first["finished_at"] is None
    assert [query["keyword"] for query in cast(list[dict[str, object]], first["queries"])] == list(
        persisted.query_keywords
    )
    replay_request = cast(dict[str, object], first["research_request"])
    persisted_job = mcp_context.repository.get_job(job_id)
    assert persisted_job is not None
    assert set(replay_request) == set(request)
    assert replay_request["original_keyword"] == request["original_keyword"]
    assert replay_request["alias_keyword"] == request["alias_keyword"]
    assert replay_request["min_price"] == request["min_price"]
    assert replay_request["max_price"] == request["max_price"]
    assert set(cast(list[str], replay_request["exclude_terms"])) == set(cast(list[str], request["exclude_terms"]))
    assert first["request_fingerprint"] == persisted_job.normalized_request_hash
    assert first["platform_navigation_counts"] == {"search": 0, "detail": 0, "seller": 0, "total": 0}

    timestamp = _format_time(NOW)
    mcp_context.connection.executemany(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, units, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (
            ("observed-search", job_id, "search", 3, timestamp, timestamp, "completed"),
            ("reserved-search", job_id, "search", 7, timestamp, None, "reserved"),
            ("observed-detail", job_id, "detail", 2, timestamp, timestamp, "failed"),
            ("observed-seller", job_id, "seller", 5, timestamp, timestamp, "completed"),
        ),
    )
    mcp_context.connection.commit()

    repeated = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", replay_request))
    progress = _success_payload(await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": job_id}))
    _assert_openapi_response("xianyu_get_research_progress", progress)
    assert repeated["job_id"] == job_id
    assert repeated["cache_reused"] is True
    assert repeated["research_request"] == replay_request
    assert repeated["request_fingerprint"] == first["request_fingerprint"]
    assert repeated["platform_navigation_counts"] == {"search": 1, "detail": 1, "seller": 1, "total": 3}
    assert progress["job_id"] == job_id
    assert progress["revision"] == 0
    assert progress["finished_at"] is None
    assert progress["research_request"] == replay_request
    assert progress["request_fingerprint"] == first["request_fingerprint"]
    assert progress["platform_navigation_counts"] == repeated["platform_navigation_counts"]
    assert progress["counts"] == {
        "raw_items": 0,
        "unique_items": 0,
        "relevant_items": 0,
        "uncertain_items": 0,
        "excluded_items": 0,
        "details_attempted": 0,
        "details_succeeded": 0,
        "scored_items": 0,
        "sellers_attempted": 0,
        "sellers_succeeded": 0,
        "images_attempted": 0,
        "images_succeeded": 0,
    }
    other = _new_job(mcp_context, "第二个关键词")
    page_one = _success_payload(await mcp_context.server.call_tool("xianyu_list_research_jobs", {"limit": 1}))
    assert page_one["has_more"] is True
    assert isinstance(page_one["next_cursor"], str)
    page_two = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_research_jobs",
            {"limit": 1, "cursor": page_one["next_cursor"]},
        )
    )
    listed_ids = {
        cast(str, item["job_id"])
        for item in (
            *cast(list[dict[str, object]], page_one["items"]),
            *cast(list[dict[str, object]], page_two["items"]),
        )
    }
    assert listed_ids == {job_id, other.job_id}
    listed = {
        cast(str, item["job_id"]): item
        for item in (
            *cast(list[dict[str, object]], page_one["items"]),
            *cast(list[dict[str, object]], page_two["items"]),
        )
    }
    assert listed[job_id]["research_request"] == replay_request
    assert listed[job_id]["request_fingerprint"] == first["request_fingerprint"]
    assert listed[job_id]["platform_navigation_counts"] == repeated["platform_navigation_counts"]
    assert listed[job_id]["finished_at"] is None
    assert listed[other.job_id]["platform_navigation_counts"] == {
        "search": 0,
        "detail": 0,
        "seller": 0,
        "total": 0,
    }

    cancelled = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_cancel_research",
            {"job_id": job_id, "confirm": True},
        )
    )
    queued = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_research_jobs",
            {"states": ["queued"], "limit": 50},
        )
    )
    assert cancelled["state"] == "cancelled"
    assert _parse_time(cast(str, cancelled["finished_at"])) >= NOW
    assert {item["job_id"] for item in cast(list[dict[str, object]], queued["items"])} == {other.job_id}


@pytest.mark.asyncio
async def test_job_listing_reaches_items_after_the_first_fifty_without_repeating_a_cursor(
    mcp_context: McpContext,
) -> None:
    created_ids = [
        mcp_context.repository.create_or_reuse_job(
            ResearchRequest(original_keyword=f"任务分页-{index:02d}"),
            now=NOW + timedelta(seconds=index),
        ).job.job_id
        for index in range(55)
    ]

    cursor: str | None = None
    seen_cursors: set[str] = set()
    listed_ids: list[str] = []
    page_count = 0
    while True:
        arguments: dict[str, JsonValue] = {"limit": 50}
        if cursor is not None:
            arguments["cursor"] = cursor
        page = _success_payload(await mcp_context.server.call_tool("xianyu_list_research_jobs", arguments))
        page_count += 1
        listed_ids.extend(cast(str, item["job_id"]) for item in cast(list[dict[str, object]], page["items"]))
        assert all(item["finished_at"] is None for item in cast(list[dict[str, object]], page["items"]))
        if page["has_more"] is False:
            assert page["next_cursor"] is None
            break
        next_cursor = cast(str, page["next_cursor"])
        assert next_cursor
        assert next_cursor not in seen_cursors
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    assert page_count == 2
    assert len(listed_ids) == len(set(listed_ids)) == 55
    assert set(listed_ids) == set(created_ids)
    assert created_ids[0] in listed_ids[50:]


@pytest.mark.asyncio
async def test_progress_long_poll_without_after_revision_waits_for_first_snapshot_change(
    mcp_context: McpContext,
) -> None:
    created = mcp_context.repository.create_or_reuse_job(
        ResearchRequest(original_keyword="有界等待测试"),
        now=NOW,
    ).job
    waiting = asyncio.create_task(
        mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": created.job_id, "wait_seconds": 1.0},
        )
    )
    await asyncio.sleep(0.03)
    assert not waiting.done()

    mcp_context.connection.execute(
        """
        UPDATE research_job
        SET state = 'collecting_search', updated_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (_format_time(NOW + timedelta(seconds=1)), created.job_id),
    )
    mcp_context.connection.commit()

    payload = _success_payload(await asyncio.wait_for(waiting, timeout=0.5))
    assert payload["state"] == "collecting_search"
    assert payload["revision"] == created.revision + 1


@pytest.mark.asyncio
async def test_progress_waits_for_stale_awaiting_shortlist_analysis_revision(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "等待本地分析")
    _set_job_state(mcp_context.connection, job.job_id, TaskState.AWAITING_SHORTLIST)
    stale = mcp_context.repository.get_job(job.job_id)
    assert stale is not None and stale.analysis_revision != stale.revision
    waiting = asyncio.create_task(
        mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id, "after_revision": stale.revision, "wait_seconds": 1.0},
        )
    )
    await asyncio.sleep(0.03)
    assert not waiting.done()

    mcp_context.connection.execute(
        "UPDATE research_job SET updated_at = ?, revision = revision + 1 WHERE job_id = ?",
        (_format_time(NOW + timedelta(seconds=1)), job.job_id),
    )
    mcp_context.connection.commit()

    payload = _success_payload(await asyncio.wait_for(waiting, timeout=0.5))
    assert payload["revision"] == stale.revision + 1


@pytest.mark.asyncio
async def test_progress_returns_current_awaiting_shortlist_without_waiting(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "分析已就绪")
    _seed_candidate(
        mcp_context,
        job,
        "ready-analysis-item",
        title="分析已就绪候选",
        price_cents=100_000,
        score=None,
    )
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    mcp_context.connection.execute(
        "UPDATE research_job SET state = 'awaiting_shortlist', finished_at = NULL WHERE job_id = ?",
        (job.job_id,),
    )
    mcp_context.connection.commit()
    ready = mcp_context.repository.get_job(job.job_id)
    assert ready is not None
    assert ready.analysis_version == CURRENT_ANALYSIS_VERSION
    assert ready.analysis_revision == ready.revision

    payload = _success_payload(
        await asyncio.wait_for(
            mcp_context.server.call_tool(
                "xianyu_get_research_progress",
                {"job_id": job.job_id, "after_revision": ready.revision, "wait_seconds": 1.0},
            ),
            timeout=0.5,
        )
    )

    assert payload["state"] == "awaiting_shortlist"
    assert payload["revision"] == ready.revision


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("get", "start", "enrich", "cancel"))
async def test_single_job_progress_outputs_use_one_cross_connection_snapshot(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    job: JobRecord | None = None
    if operation != "start":
        job = _new_job(mcp_context, f"进度快照-{operation}")
    if operation == "enrich":
        assert job is not None
        _seed_candidate(
            mcp_context,
            job,
            "snapshot-item",
            title="快照候选",
            price_cents=100_000,
            score=None,
        )
        _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=1)
        await _scan_all_candidates(mcp_context, job.job_id)

    database_path = Path(str(mcp_context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    writer = open_database(database_path)
    service = cast(Any, mcp_context.service)
    original_progress = service._progress
    snapshot_revision: int | None = None
    raw_items_before_commit: int | None = None
    shortlist_before_commit: tuple[tuple[str, str, str], ...] | None = None

    def commit_after_job_read(snapshot_job: JobRecord) -> object:
        nonlocal raw_items_before_commit, shortlist_before_commit, snapshot_revision
        snapshot_revision = snapshot_job.revision
        raw_items_before_commit = int(
            writer.execute(
                "SELECT COALESCE(sum(raw_item_count), 0) FROM query_variant WHERE job_id = ?",
                (snapshot_job.job_id,),
            ).fetchone()[0]
        )
        shortlist_before_commit = tuple(
            (
                str(row["item_id"]),
                str(row["seller_status"]),
                str(row["image_status"]),
            )
            for row in writer.execute(
                """
                SELECT item_id, seller_status, image_status
                FROM candidate_enrichment
                WHERE job_id = ? ORDER BY shortlist_rank
                """,
                (snapshot_job.job_id,),
            )
        )
        writer.execute(
            """
            UPDATE candidate_enrichment
            SET seller_status = 'succeeded', image_status = CASE
                    WHEN image_requested = 1 THEN 'succeeded' ELSE image_status
                END
            WHERE job_id = ?
            """,
            (snapshot_job.job_id,),
        )
        writer.execute(
            """
            UPDATE query_variant
            SET raw_item_count = raw_item_count + 7, revision = revision + 1
            WHERE job_id = ?
            """,
            (snapshot_job.job_id,),
        )
        writer.execute(
            "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
            (snapshot_job.job_id,),
        )
        writer.commit()
        return original_progress(snapshot_job)

    monkeypatch.setattr(service, "_progress", commit_after_job_read)
    try:
        if operation == "get":
            assert job is not None
            result = await mcp_context.server.call_tool(
                "xianyu_get_research_progress",
                {"job_id": job.job_id},
            )
        elif operation == "start":
            result = await mcp_context.server.call_tool(
                "xianyu_start_research",
                {"original_keyword": "新建任务进度快照"},
            )
        elif operation == "enrich":
            assert job is not None
            result = await mcp_context.server.call_tool(
                "xianyu_enrich_candidates",
                {"job_id": job.job_id, "seller_candidate_ids": ["snapshot-item"]},
            )
        else:
            assert job is not None
            result = await mcp_context.server.call_tool(
                "xianyu_cancel_research",
                {"job_id": job.job_id, "confirm": True},
            )
        payload = _success_payload(result)
        current_revision = int(
            writer.execute(
                "SELECT revision FROM research_job WHERE job_id = ?",
                (payload["job_id"],),
            ).fetchone()[0]
        )
    finally:
        writer.close()

    assert snapshot_revision is not None
    assert raw_items_before_commit is not None
    assert shortlist_before_commit is not None
    assert payload["revision"] == snapshot_revision
    assert current_revision == snapshot_revision + 1
    assert cast(dict[str, object], payload["counts"])["raw_items"] == raw_items_before_commit
    queries = cast(list[dict[str, object]], payload["queries"])
    assert queries[0]["raw_items"] == raw_items_before_commit
    shortlist = cast(list[dict[str, object]], payload["shortlist"])
    assert [(item["candidate_id"], item["seller_status"], item["image_status"]) for item in shortlist] == list(
        shortlist_before_commit
    )


@pytest.mark.asyncio
async def test_job_list_and_each_progress_use_one_cross_connection_snapshot(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _new_job(mcp_context, "任务列表进度快照")
    database_path = Path(str(mcp_context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    writer = open_database(database_path)
    service = cast(Any, mcp_context.service)
    original_progress = service._progress
    snapshot_revision: int | None = None

    def commit_after_page_read(snapshot_job: JobRecord) -> object:
        nonlocal snapshot_revision
        snapshot_revision = snapshot_job.revision
        writer.execute(
            "UPDATE query_variant SET raw_item_count = 9, revision = revision + 1 WHERE job_id = ?",
            (snapshot_job.job_id,),
        )
        writer.execute(
            "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
            (snapshot_job.job_id,),
        )
        writer.commit()
        return original_progress(snapshot_job)

    monkeypatch.setattr(service, "_progress", commit_after_page_read)
    try:
        payload = _success_payload(
            await mcp_context.server.call_tool(
                "xianyu_list_research_jobs",
                {"limit": 50},
            )
        )
    finally:
        writer.close()

    item = cast(list[dict[str, object]], payload["items"])[0]
    assert item["job_id"] == job.job_id
    assert item["revision"] == snapshot_revision
    assert cast(dict[str, object], item["counts"])["raw_items"] == 0
    assert cast(list[dict[str, object]], item["queries"])[0]["raw_items"] == 0


@pytest.mark.asyncio
async def test_progress_long_poll_times_out_without_busy_retry_or_revision_change(
    mcp_context: McpContext,
) -> None:
    created = mcp_context.repository.create_or_reuse_job(
        ResearchRequest(original_keyword="等待超时测试"),
        now=NOW,
    ).job

    payload = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": created.job_id, "after_revision": created.revision, "wait_seconds": 0.05},
        )
    )

    assert payload["state"] == "queued"
    assert payload["revision"] == created.revision


@pytest.mark.asyncio
async def test_progress_long_poll_is_released_immediately_during_service_shutdown(
    mcp_context: McpContext,
) -> None:
    created = mcp_context.repository.create_or_reuse_job(
        ResearchRequest(original_keyword="关闭等待测试"),
        now=NOW,
    ).job
    waiting = asyncio.create_task(
        mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": created.job_id, "after_revision": created.revision, "wait_seconds": 60},
        )
    )
    await asyncio.sleep(0.03)
    assert not waiting.done()

    shutting_down = asyncio.create_task(mcp_context.service.begin_shutdown())
    payload = _success_payload(await asyncio.wait_for(waiting, timeout=0.5))
    await asyncio.wait_for(shutting_down, timeout=0.5)

    assert payload["revision"] == created.revision


@pytest.mark.asyncio
async def test_open_login_preserves_persisted_risk_pause_as_explicit_non_retryable_error(
    mcp_context: McpContext,
) -> None:
    mcp_context.login.error = RiskPausedError("Cookie=不得泄露的内部风险上下文")

    result = await mcp_context.server.call_tool("xianyu_open_login", {"confirm": True})
    payload = _error_payload(result)

    assert payload["code"] == "risk_paused"
    assert payload["retryable"] is False
    assert "不得泄露的内部风险上下文" not in json.dumps(payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_candidate_pages_keep_order_cursor_scope_and_yuan_mapping(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _new_job(mcp_context, "候选分页")
    _seed_candidate(mcp_context, job, "item-low", title="低价", price_cents=90_000, score=10.0, minute=1)
    _seed_candidate(mcp_context, job, "item-mid", title="高分", price_cents=100_000, score=90.0, minute=2)
    _seed_candidate(mcp_context, job, "item-high", title="高价", price_cents=120_000, score=50.0, minute=3)
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=3)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    expected_by_score = [
        str(row["item_id"])
        for row in mcp_context.connection.execute(
            "SELECT item_id FROM research_item WHERE job_id = ? ORDER BY rank_position",
            (job.job_id,),
        )
    ]
    service = cast(Any, mcp_context.service)
    original_ranked = service._analyzer.get_ranked_candidates
    analysis_reads = 0

    def count_ranked_reads(job_id: str) -> object:
        nonlocal analysis_reads
        analysis_reads += 1
        return original_ranked(job_id)

    monkeypatch.setattr(service._analyzer, "get_ranked_candidates", count_ranked_reads)

    first = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 2, "order_by": "price_asc"},
        )
    )
    second = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {
                "job_id": job.job_id,
                "limit": 2,
                "order_by": "price_asc",
                "cursor": first["next_cursor"],
            },
        )
    )
    by_score = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 3, "order_by": "score_desc"},
        )
    )
    progress = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )

    assert first["total"] == 3
    assert first["has_more"] is True
    assert [item["candidate_id"] for item in cast(list[dict[str, object]], first["items"])] == [
        "item-low",
        "item-mid",
    ]
    assert [item["candidate_id"] for item in cast(list[dict[str, object]], second["items"])] == ["item-high"]
    assert [item["candidate_id"] for item in cast(list[dict[str, object]], by_score["items"])] == expected_by_score
    assert cast(dict[str, object], progress["counts"])["scored_items"] == 3
    first_item = cast(list[dict[str, object]], first["items"])[0]
    assert first_item["price"] == 900
    assert isinstance(first_item["score"], float)
    assert first_item["title"] == "低价"
    assert isinstance(first_item["score_components"], list)
    assert isinstance(first_item["evidence"], dict)
    assert _parse_time(cast(str, first_item["first_seen_at"])) == NOW + timedelta(minutes=1)
    assert first["snapshot_revision"] == second["snapshot_revision"] == by_score["snapshot_revision"]
    assert first["projection"] == second["projection"] == by_score["projection"] == "summary"
    assert analysis_reads == 1
    _assert_openapi_response("xianyu_list_candidates", first)


@pytest.mark.asyncio
async def test_all_candidate_projections_require_current_analysis(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "分析中的候选")
    _seed_candidate(
        mcp_context,
        job,
        "pending-analysis-item",
        title="尚未评分候选",
        price_cents=100_000,
        score=None,
    )
    _set_job_state(mcp_context.connection, job.job_id, TaskState.COLLECTING_DETAILS)

    stable_result = await mcp_context.server.call_tool(
        "xianyu_list_candidates",
        {"job_id": job.job_id, "limit": 1, "order_by": "stable"},
    )
    frontier_result = await mcp_context.server.call_tool(
        "xianyu_list_candidates",
        {"job_id": job.job_id, "limit": 1, "order_by": "frontier"},
    )

    for result in (stable_result, frontier_result):
        error = _error_payload(result)
        assert error["code"] == "analysis_not_ready"
        assert error["retryable"] is True
        assert cast(dict[str, object], error["details"])["state"] == "collecting_details"


@pytest.mark.asyncio
@pytest.mark.parametrize("order_by", ["stable", "price_asc"])
async def test_old_candidate_cursor_maps_to_retryable_snapshot_change_before_analysis_gate(
    mcp_context: McpContext,
    order_by: str,
) -> None:
    job = _new_job(mcp_context, f"旧候选游标-{order_by}")
    _seed_candidate(mcp_context, job, f"{order_by}-a", title="候选 A", price_cents=90_000, score=None, minute=1)
    _seed_candidate(mcp_context, job, f"{order_by}-b", title="候选 B", price_cents=100_000, score=None, minute=2)
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=2)
    first = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 1, "order_by": order_by},
        )
    )
    assert isinstance(first["next_cursor"], str)
    mcp_context.connection.execute(
        "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
        (job.job_id,),
    )
    mcp_context.connection.commit()

    result = await mcp_context.server.call_tool(
        "xianyu_list_candidates",
        {
            "job_id": job.job_id,
            "limit": 1,
            "order_by": order_by,
            "cursor": first["next_cursor"],
        },
    )

    error = _error_payload(result)
    assert error["code"] == "candidate_snapshot_changed"
    assert error["retryable"] is True


@pytest.mark.asyncio
async def test_frontier_uses_complete_snapshot_and_promotes_structured_match_beyond_rank_twenty(
    mcp_context: McpContext,
) -> None:
    request = ResearchRequest(
        original_keyword="结构化前沿",
        requirement="卖家是否适合长期交易需人工核实",
        min_price_cents=90_000,
        max_price_cents=120_000,
        region="杭州",
        condition_terms=("95 新",),
        include_terms=("原盒",),
    )
    job = mcp_context.repository.create_or_reuse_job(request, now=NOW).job
    query_id = mcp_context.repository.get_query_checkpoints(job.job_id)[0].query_id
    page = mcp_context.connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, platform_item_count, source,
            parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 24, 24, 24, 'network_response', '{}', ?)
        """,
        (query_id, hashlib.sha256(b"frontier-page").hexdigest(), _format_time(NOW)),
    )
    assert page.lastrowid is not None
    page_id = int(page.lastrowid)

    def add_snapshot(item_id: str, *, position: int, region: str, price_cents: int = 110_000) -> None:
        mcp_context.connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, region, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
            """,
            (
                job.job_id,
                query_id,
                page_id,
                item_id,
                _format_time(NOW),
                position,
                item_id,
                price_cents,
                region,
                hashlib.sha256(f"snapshot:{item_id}".encode()).hexdigest(),
            ),
        )

    rich_description = "个人自用，屏幕外观完好，功能正常，无拆无修，购买凭证和配件齐全，可当面验机。"
    for index in range(21):
        item_id = f"general-high-{index:02d}"
        _seed_candidate(
            mcp_context,
            job,
            item_id,
            title=f"普通高分候选 {index:02d}",
            price_cents=110_000,
            score=None,
            minute=index,
            description=rich_description,
        )
        add_snapshot(item_id, position=index + 1, region="上海")

    _seed_candidate(
        mcp_context,
        job,
        "frontier-match",
        title="结构化条件全匹配",
        price_cents=110_000,
        score=None,
        minute=22,
        description="原盒。",
    )
    add_snapshot("frontier-match", position=22, region="杭州")

    _seed_candidate(
        mcp_context,
        job,
        "frontier-excluded",
        title="排除项",
        price_cents=5_000,
        score=None,
        minute=23,
        with_detail=False,
    )
    add_snapshot("frontier-excluded", position=23, region="杭州", price_cents=5_000)
    mcp_context.connection.execute(
        """
        UPDATE research_item
        SET relevance = 'excluded', detail_status = 'not_applicable', exclusion_reason = 'accessory'
        WHERE job_id = ? AND item_id = 'frontier-excluded'
        """,
        (job.job_id,),
    )

    _seed_candidate(
        mcp_context,
        job,
        "frontier-detail-failed",
        title="详情失败项",
        price_cents=110_000,
        score=None,
        minute=24,
        with_detail=False,
    )
    add_snapshot("frontier-detail-failed", position=24, region="杭州")
    mcp_context.connection.execute(
        """
        UPDATE research_item SET relevance = 'uncertain', detail_status = 'failed'
        WHERE job_id = ? AND item_id = 'frontier-detail-failed'
        """,
        (job.job_id,),
    )
    failed_budget = mcp_context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'detail', ?, ?, 'failed', ?)
        """,
        ("frontier-detail-failed", job.job_id, _format_time(NOW), _format_time(NOW), job.revision),
    )
    assert failed_budget.lastrowid is not None
    mcp_context.connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, 'frontier-detail-failed', ?, 1, 'permanent_failure', ?, ?, ?, 'detail_fetch_failed')
        """,
        (
            job.job_id,
            int(failed_budget.lastrowid),
            _format_time(NOW),
            _format_time(NOW),
            _format_time(NOW),
        ),
    )
    mcp_context.connection.commit()
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=24)
    mcp_context.connection.execute(
        "UPDATE query_variant SET relevant_item_count = 22 WHERE job_id = ?",
        (job.job_id,),
    )
    mcp_context.connection.commit()
    report = ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    assert "frontier-match" not in {candidate.item_id for candidate in report.top_candidates}

    full = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 20, "relevance": "all", "order_by": "frontier"},
        )
    )
    items = cast(list[dict[str, object]], full["items"])
    by_id = {str(item["candidate_id"]): item for item in items}

    assert full["total"] == 24
    assert full["has_more"] is True
    assert full["next_cursor"] is None
    assert len(items) == len(by_id) == 20
    assert all(item["detail_status"] == "succeeded" for item in items)
    assert all(item["relevance"] in {"relevant", "uncertain"} for item in items)
    assert items[0]["candidate_id"] == "frontier-match"
    assert cast(int, by_id["frontier-match"]["rank_position"]) > 20
    match_evidence = cast(dict[str, dict[str, object]], by_id["frontier-match"]["evidence"])
    assert match_evidence["preference_price_match"]["value"] is True
    assert match_evidence["preference_region_match"]["value"] is True
    assert match_evidence["preference_condition_matches"]["value"] == ["95 新"]
    assert match_evidence["preference_include_matches"]["value"] == ["原盒"]
    assert match_evidence["preference_match_ratio"]["value"] == 1.0

    limited = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 7, "relevance": "all", "order_by": "frontier"},
        )
    )
    assert len(cast(list[object], limited["items"])) == 7
    assert limited["total"] == 24
    assert limited["next_cursor"] is None
    assert [item["candidate_id"] for item in cast(list[dict[str, object]], limited["items"])] == [
        item["candidate_id"] for item in items[:7]
    ]
    _assert_openapi_response("xianyu_list_candidates", full)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"order_by": "frontier", "cursor": "abc"},
        {"order_by": "frontier", "limit": 21},
        {"order_by": "frontier", "relevance": "excluded"},
    ],
)
async def test_frontier_rejects_pagination_oversize_and_excluded_filter_as_validation_errors(
    mcp_context: McpContext,
    arguments: dict[str, object],
) -> None:
    job = _new_job(mcp_context, "前沿参数校验")

    result = await mcp_context.server.call_tool(
        "xianyu_list_candidates",
        {"job_id": job.job_id, **arguments},
    )

    error = _error_payload(result)
    assert error["code"] == "invalid_tool_arguments"
    assert error["retryable"] is False


@pytest.mark.asyncio
async def test_terminal_candidate_pagination_checks_analysis_once_per_revision(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _new_job(mcp_context, "终态多页分析缓存")
    for index in range(3):
        _seed_candidate(
            mcp_context,
            job,
            f"terminal-item-{index}",
            title=f"终态候选 {index}",
            price_cents=100_000 + index * 10_000,
            score=None,
            minute=index,
        )
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=3)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    service = cast(Any, mcp_context.service)
    original_report = service._analyzer.get_report
    original_ranked = service._analyzer.get_ranked_candidates
    report_reads = 0
    ranked_reads = 0

    def count_report_reads(job_id: str) -> object:
        nonlocal report_reads
        report_reads += 1
        return original_report(job_id)

    def count_ranked_reads(job_id: str) -> object:
        nonlocal ranked_reads
        ranked_reads += 1
        return original_ranked(job_id)

    monkeypatch.setattr(service._analyzer, "get_report", count_report_reads)
    monkeypatch.setattr(service._analyzer, "get_ranked_candidates", count_ranked_reads)

    cursor: object = None
    seen: list[str] = []
    while True:
        arguments: dict[str, object] = {"job_id": job.job_id, "limit": 1, "order_by": "stable"}
        if cursor is not None:
            arguments["cursor"] = cursor
        page = _success_payload(await mcp_context.server.call_tool("xianyu_list_candidates", arguments))
        seen.extend(str(item["candidate_id"]) for item in cast(list[dict[str, object]], page["items"]))
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]

    assert len(seen) == 3
    assert len(set(seen)) == 3
    assert report_reads == 0
    assert ranked_reads == 1


@pytest.mark.asyncio
async def test_candidate_page_rejects_cross_connection_revision_change(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _new_job(mcp_context, "并发候选快照")
    _seed_candidate(mcp_context, job, "race-item", title="旧标题", price_cents=100_000, score=None)
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    database_path = Path(str(mcp_context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    writer = open_database(database_path)
    service = cast(Any, mcp_context.service)
    original_display = service._candidate_display
    changed = False

    def commit_during_page(job_id: str, item_ids: Sequence[str]) -> object:
        nonlocal changed
        if not changed:
            changed = True
            writer.execute(
                "UPDATE item_detail SET title = '新标题' WHERE job_id = ? AND item_id = 'race-item'",
                (job.job_id,),
            )
            writer.execute(
                "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
                (job.job_id,),
            )
            writer.commit()
        return original_display(job_id, item_ids)

    monkeypatch.setattr(service, "_candidate_display", commit_during_page)
    try:
        result = await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 1},
        )
    finally:
        writer.close()

    error = _error_payload(result)
    assert error["code"] == "candidate_snapshot_changed"
    assert error["retryable"] is True


@pytest.mark.asyncio
async def test_frontier_rejects_cross_connection_revision_change(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _new_job(mcp_context, "并发前沿快照")
    _seed_candidate(mcp_context, job, "frontier-race", title="前沿旧标题", price_cents=100_000, score=None)
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    database_path = Path(str(mcp_context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    writer = open_database(database_path)
    service = cast(Any, mcp_context.service)
    original_display = service._candidate_display
    changed = False

    def commit_during_frontier(job_id: str, item_ids: Sequence[str]) -> object:
        nonlocal changed
        if not changed:
            changed = True
            writer.execute(
                "UPDATE item_detail SET title = '前沿新标题' WHERE job_id = ? AND item_id = 'frontier-race'",
                (job.job_id,),
            )
            writer.execute(
                "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
                (job.job_id,),
            )
            writer.commit()
        return original_display(job_id, item_ids)

    monkeypatch.setattr(service, "_candidate_display", commit_during_frontier)
    try:
        result = await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 1, "order_by": "frontier"},
        )
    finally:
        writer.close()

    error = _error_payload(result)
    assert error["code"] == "candidate_snapshot_changed"
    assert error["retryable"] is True


@pytest.mark.asyncio
async def test_scan_reads_all_fifty_five_candidates_and_keeps_late_best_for_enrichment(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "完整扫描防首屏偏置")
    for index in range(55):
        item_id = "best-late" if index == 50 else f"ordinary-{index:02d}"
        _seed_candidate(
            mcp_context,
            job,
            item_id,
            title="后页最佳候选" if item_id == "best-late" else f"普通候选 {index:02d}",
            price_cents=100_000,
            score=None,
            minute=index,
            description=(
                "个人自用，功能正常，外观完好，无拆无修，原盒配件发票齐全，支持当面验机。"
                if item_id == "best-late"
                else "公开商品详情"
            ),
        )
    awaiting = _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=55)

    cursor: object = None
    seen_cursors: set[str] = set()
    seen_ids: set[str] = set()
    rolling: list[dict[str, object]] = []
    snapshot_revision: object = None
    total: object = None
    pages = 0
    while True:
        page = _success_payload(
            await mcp_context.server.call_tool(
                "xianyu_list_candidates",
                {
                    "job_id": job.job_id,
                    "cursor": cursor,
                    "limit": 50,
                    "relevance": "all",
                    "order_by": "stable",
                    "projection": "scan",
                },
            )
        )
        pages += 1
        if snapshot_revision is None:
            snapshot_revision = page["snapshot_revision"]
            total = page["total"]
        assert page["job_id"] == job.job_id
        assert page["snapshot_revision"] == snapshot_revision == awaiting.revision
        assert page["total"] == total == 55
        assert page["projection"] == "scan"
        page_items = cast(list[dict[str, object]], page["items"])
        page_ids = {str(item["candidate_id"]) for item in page_items}
        assert len(page_ids) == len(page_items)
        assert seen_ids.isdisjoint(page_ids)
        seen_ids.update(page_ids)
        assert all(
            heavy not in item
            for item in page_items
            for heavy in ("item_url", "seller_signal", "score_components", "evidence")
        )
        rolling.extend(
            item
            for item in page_items
            if item["relevance"] in {"relevant", "uncertain"} and item["detail_status"] == "succeeded"
        )
        rolling.sort(key=lambda item: _required_number(item.get("score"), "候选评分"), reverse=True)
        del rolling[20:]
        assert len(rolling) <= 20

        proof = cast(dict[str, object], page["scan_proof"])
        assert proof["snapshot_revision"] == snapshot_revision
        assert proof["expected_total"] == 55
        assert proof["processed_unique"] == len(seen_ids)
        assert proof["page_count"] == pages
        if page["has_more"]:
            assert page_items
            next_cursor = page["next_cursor"]
            assert isinstance(next_cursor, str) and next_cursor and next_cursor not in seen_cursors
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            assert "best-late" not in seen_ids
        else:
            assert page["next_cursor"] is None
            assert proof["next_cursor"] is None
            assert proof["complete"] is True
            break

    assert pages == 2
    assert len(seen_ids) == 55
    assert "best-late" in seen_ids
    assert "best-late" in {str(item["candidate_id"]) for item in rolling}
    progress = _success_payload(
        await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": job.job_id})
    )
    counts = cast(dict[str, object], progress["counts"])
    assert counts["unique_items"] == 55
    assert (
        sum(
            _required_int(counts.get(key), f"候选计数 {key}")
            for key in ("relevant_items", "uncertain_items", "excluded_items")
        )
        == 55
    )
    persisted_proof = cast(dict[str, object], progress["candidate_scan"])
    assert persisted_proof["complete"] is True
    assert persisted_proof["processed_unique"] == persisted_proof["expected_total"] == 55

    shortlist_ids = [str(item["candidate_id"]) for item in rolling[:3]]
    assert "best-late" in shortlist_ids
    enriched = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_enrich_candidates",
            {
                "job_id": job.job_id,
                "seller_candidate_ids": shortlist_ids,
                "image_candidate_ids": ["best-late"],
            },
        )
    )
    assert enriched["state"] == "enriching"
    assert "best-late" in {str(item["candidate_id"]) for item in cast(list[dict[str, object]], enriched["shortlist"])}
    assert cast(dict[str, object], enriched["candidate_scan"])["shortlist_bound_at"] is not None


@pytest.mark.asyncio
async def test_enrich_candidates_submits_only_current_job_shortlist(mcp_context: McpContext) -> None:
    job = _new_job(mcp_context, "短名单")
    _seed_candidate(mcp_context, job, "item-a", title="候选 A", price_cents=100_000, score=80.0)
    _seed_candidate(mcp_context, job, "item-b", title="候选 B", price_cents=110_000, score=70.0)
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=2)
    scanned = await _scan_all_candidates(mcp_context, job.job_id)
    assert {str(item["candidate_id"]) for item in scanned} == {"item-a", "item-b"}

    result = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_enrich_candidates",
            {
                "job_id": job.job_id,
                "seller_candidate_ids": ["item-a", "item-b"],
                "image_candidate_ids": ["item-a"],
            },
        )
    )

    assert result["job_id"] == job.job_id
    assert result["state"] == "enriching"
    assert cast(dict[str, object], result["candidate_scan"])["shortlist_bound_at"] is not None
    assert result["shortlist"] == [
        {
            "candidate_id": "item-a",
            "rank": 1,
            "seller_requested": True,
            "image_requested": True,
            "seller_status": "pending",
            "image_status": "pending",
        },
        {
            "candidate_id": "item-b",
            "rank": 2,
            "seller_requested": True,
            "image_requested": False,
            "seller_status": "pending",
            "image_status": "not_requested",
        },
    ]
    assert mcp_context.enrichment.calls == [(job.job_id, ("item-a", "item-b"), ("item-a",))]

    mcp_context.connection.execute(
        """
        UPDATE candidate_enrichment
        SET seller_status = 'succeeded', image_status = CASE
                WHEN image_requested = 1 THEN 'failed' ELSE image_status
            END,
            updated_at = ?
        WHERE job_id = ?
        """,
        (_format_time(NOW + timedelta(minutes=1)), job.job_id),
    )
    mcp_context.connection.execute(
        """
        UPDATE research_job
        SET state = 'partial', updated_at = ?, finished_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (
            _format_time(NOW + timedelta(minutes=1)),
            _format_time(NOW + timedelta(minutes=1)),
            job.job_id,
        ),
    )
    mcp_context.connection.commit()
    resumed = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )
    assert [item["candidate_id"] for item in cast(list[dict[str, object]], resumed["shortlist"])] == [
        "item-a",
        "item-b",
    ]
    assert cast(list[dict[str, object]], resumed["shortlist"])[0]["image_status"] == "failed"

    other = _new_job(mcp_context, "另一个短名单")
    _set_job_state(mcp_context.connection, other.job_id, TaskState.AWAITING_SHORTLIST)
    rejected = await mcp_context.server.call_tool(
        "xianyu_enrich_candidates",
        {
            "job_id": other.job_id,
            "seller_candidate_ids": ["item-a"],
        },
    )
    rejected_error = _error_payload(rejected)
    assert rejected_error["code"] == "candidate_scan_incomplete"
    assert rejected_error["retryable"] is True
    assert len(mcp_context.enrichment.calls) == 1


@pytest.mark.asyncio
async def test_candidate_details_are_strictly_isolated_by_job(mcp_context: McpContext) -> None:
    first_job = _new_job(mcp_context, "详情任务一")
    second_job = _new_job(mcp_context, "详情任务二")
    _seed_candidate(
        mcp_context,
        first_job,
        "shared-item",
        title="任务一商品",
        price_cents=123_456,
        score=88.0,
        description="任务一私有详情证据",
    )
    _seed_candidate(
        mcp_context,
        second_job,
        "shared-item",
        title="不会生成详情",
        price_cents=1,
        score=None,
        with_detail=False,
    )
    _seed_candidate(
        mcp_context,
        first_job,
        "long-item",
        title="长描述商品",
        price_cents=100_000,
        score=None,
        description="长" * 25_000,
    )
    _set_job_state(mcp_context.connection, first_job.job_id, TaskState.COLLECTING_DETAILS)
    _set_job_state(mcp_context.connection, second_job.job_id, TaskState.COLLECTING_DETAILS)

    unavailable = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {"job_id": first_job.job_id, "candidate_ids": ["shared-item"]},
    )
    unavailable_error = _error_payload(unavailable)
    assert unavailable_error["code"] == "analysis_not_ready"
    assert unavailable_error["retryable"] is True

    _finish_job_for_analysis(mcp_context, first_job.job_id, item_count=2)
    ResearchAnalyzer(mcp_context.connection).finalize(first_job.job_id, now=NOW + timedelta(hours=1))
    _finish_job_for_analysis(mcp_context, second_job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(second_job.job_id, now=NOW + timedelta(hours=1))

    first = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {"job_id": first_job.job_id, "candidate_ids": ["shared-item", "long-item", "missing-item"]},
        )
    )
    second = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {"job_id": second_job.job_id, "candidate_ids": ["shared-item"]},
        )
    )

    first_detail = cast(list[dict[str, object]], first["items"])[0]
    assert first_detail["candidate_id"] == "shared-item"
    assert first_detail["price"] == 1234.56
    assert first_detail["description"] == "任务一私有详情证据"
    assert first_detail["interaction_metrics"] == {"view_count": 12, "want_count": 3}
    summary = cast(dict[str, object], first_detail["summary"])
    assert summary["item_url"] == "https://www.goofish.com/item?id=shared-item"
    assert summary["price_percentile"] == 1.0
    assert summary["score"] is not None
    assert summary["rank_position"] is not None
    assert cast(list[object], summary["score_components"])
    assert isinstance(summary["risk_labels"], list)
    evidence = cast(dict[str, dict[str, object]], summary["evidence"])
    assert evidence["title"]["value"] == "任务一商品"
    assert evidence["price_percentile"]["value"] == 1.0
    long_detail = cast(list[dict[str, object]], first["items"])[1]
    assert len(cast(str, long_detail["description"])) == 20_000
    assert first["missing_candidate_ids"] == ["missing-item"]
    assert second["items"] == []
    assert second["missing_candidate_ids"] == ["shared-item"]
    assert "任务一私有详情证据" not in json.dumps(second, ensure_ascii=False)
    assert "source_url" not in json.dumps(first, ensure_ascii=False)
    _assert_openapi_response("xianyu_get_candidate_details", first)


@pytest.mark.asyncio
async def test_terminal_shortlist_details_restore_complete_summary_after_service_restart(
    mcp_context: McpContext,
) -> None:
    request = ResearchRequest(
        original_keyword="跨任务恢复",
        requirement="优先原盒且无拆修",
        min_price_cents=90_000,
        max_price_cents=120_000,
        region="杭州",
        condition_terms=("无拆修",),
        include_terms=("原盒",),
    )
    job = mcp_context.repository.create_or_reuse_job(request, now=NOW).job
    _seed_candidate(
        mcp_context,
        job,
        "resumable-item",
        title="个人自用原盒整机",
        price_cents=100_000,
        score=None,
        description="个人自用，原盒齐全，无拆修。",
    )
    mcp_context.connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, requested_at, updated_at
        ) VALUES (?, 'resumable-item', 1, 1, 0, 'skipped', 'not_requested', ?, ?)
        """,
        (job.job_id, _format_time(NOW), _format_time(NOW)),
    )
    mcp_context.connection.commit()
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    database_path = Path(str(mcp_context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    restarted_connection = open_database(database_path)
    restarted_service = AssistantService(
        restarted_connection,
        FakeLoginSession(),
        exports_dir=mcp_context.exports_dir,
        images_dir=mcp_context.images_dir,
        enrichment_submitter=FakeEnrichmentSubmitter(restarted_connection),
    )
    restarted_server = create_mcp_server(restarted_service, manifest_path=MANIFEST_PATH)
    try:
        progress = _success_payload(
            await restarted_server.call_tool("xianyu_get_research_progress", {"job_id": job.job_id})
        )
        details = _success_payload(
            await restarted_server.call_tool(
                "xianyu_get_candidate_details",
                {"job_id": job.job_id, "candidate_ids": ["resumable-item"]},
            )
        )
        report = _success_payload(
            await restarted_server.call_tool(
                "xianyu_get_research_report",
                {"job_id": job.job_id, "include_top_candidates": True},
            )
        )
    finally:
        restarted_service.close()

    assert progress["state"] == "completed"
    assert cast(list[dict[str, object]], progress["shortlist"])[0]["candidate_id"] == "resumable-item"
    detail_summary = cast(dict[str, object], cast(list[dict[str, object]], details["items"])[0]["summary"])
    report_summary = cast(list[dict[str, object]], report["top_candidates"])[0]
    assert detail_summary == report_summary
    assert detail_summary["item_url"] == "https://www.goofish.com/item?id=resumable-item"
    assert detail_summary["price_percentile"] is not None
    assert cast(list[object], detail_summary["score_components"])
    assert isinstance(detail_summary["risk_labels"], list)
    assert cast(dict[str, object], detail_summary["evidence"])
    _assert_openapi_response("xianyu_get_candidate_details", details)


@pytest.mark.asyncio
async def test_candidate_detail_batch_limit_keeps_maximum_text_below_registry_budget(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "详情响应预算")
    candidate_ids = [f"bounded-detail-{index}" for index in range(10)]
    for candidate_id in candidate_ids:
        _seed_candidate(
            mcp_context,
            job,
            candidate_id,
            title="😀" * 1000,
            price_cents=100_000,
            score=None,
            description="😀" * 20_000,
        )
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=len(candidate_ids))
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    result = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {"job_id": job.job_id, "candidate_ids": candidate_ids},
    )
    payload = _success_payload(result)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(cast(list[object], payload["items"])) == 10
    assert len(encoded) <= MAX_TOOL_JSON_BYTES

    rejected = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {"job_id": job.job_id, "candidate_ids": [f"candidate-{index}" for index in range(11)]},
    )
    assert _error_payload(rejected)["code"] == "invalid_tool_arguments"


@pytest.mark.asyncio
async def test_candidate_images_return_verified_cached_bytes_without_platform_or_path_leak(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "图片证据")
    detail_id = _seed_candidate(
        mcp_context,
        job,
        "image-item",
        title="带图候选",
        price_cents=100_000,
        score=90.0,
    )
    assert detail_id is not None
    cached_path = _seed_cached_image(mcp_context, job.job_id, "image-item", detail_id)
    _set_job_state(mcp_context.connection, job.job_id, TaskState.AWAITING_SHORTLIST)
    before = cached_path.stat()

    result = await mcp_context.server.call_tool(
        "xianyu_get_candidate_images",
        {
            "job_id": job.job_id,
            "candidate_ids": ["image-item", "missing-item"],
            "max_images_per_candidate": 1,
        },
    )

    payload = _success_payload(result)
    images = [block for block in result.content if isinstance(block, ImageContent)]
    assert len(images) == 1
    assert images[0].mimeType == "image/jpeg"
    assert base64.b64decode(images[0].data, validate=True) == JPEG_BYTES
    assert payload["missing_candidate_ids"] == ["missing-item"]
    group = cast(list[dict[str, object]], payload["candidates"])[0]
    metadata = cast(list[dict[str, object]], group["images"])[0]
    assert metadata["sha256"] == hashlib.sha256(JPEG_BYTES).hexdigest()
    assert metadata["status"] == "cached"
    assert cached_path.stat() == before
    assert mcp_context.enrichment.calls == []
    rendered = json.dumps(payload, ensure_ascii=False)
    assert "cached_name" not in rendered
    assert "source_url" not in rendered
    assert str(mcp_context.images_dir) not in rendered
    _assert_openapi_response("xianyu_get_candidate_images", payload)


@pytest.mark.asyncio
async def test_report_and_export_map_complete_local_snapshot(mcp_context: McpContext) -> None:
    job = _new_job(mcp_context, "市场报告")
    _seed_candidate(mcp_context, job, "report-a", title="报告 A", price_cents=100_000, score=None, minute=1)
    _seed_candidate(mcp_context, job, "report-b", title="报告 B", price_cents=120_000, score=None, minute=2)
    _seed_candidate(mcp_context, job, "report-c", title="报告 C", price_cents=140_000, score=None, minute=3)
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=3)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    report = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_report",
            {"job_id": job.job_id, "include_top_candidates": True},
        )
    )
    export = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_export_dataset",
            {"job_id": job.job_id, "format": "jsonl", "include_excluded": True},
        )
    )

    assert report["job_id"] == job.job_id
    assert report["state"] == "completed"
    assert report["analysis_version"] == CURRENT_ANALYSIS_VERSION == 3
    assert report["research_request"] == {
        "original_keyword": "市场报告",
        "alias_keyword": None,
        "requirement": "",
        "min_price": None,
        "max_price": None,
        "region": None,
        "condition_terms": [],
        "include_terms": [],
        "exclude_terms": [],
    }
    persisted_job = mcp_context.repository.get_job(job.job_id)
    assert persisted_job is not None
    assert persisted_job.finished_at is not None
    assert _parse_time(cast(str, report["finished_at"])) == persisted_job.finished_at
    assert report["request_fingerprint"] == persisted_job.normalized_request_hash
    assert report["platform_navigation_counts"] == {"search": 0, "detail": 3, "seller": 0, "total": 3}
    assert report["detail_success_rate"] == 1.0
    assert report["seller_success_rate"] is None
    assert report["image_success_rate"] is None
    assert cast(dict[str, object], report["counts"])["scored_items"] == 3
    assert len(cast(list[dict[str, object]], report["top_candidates"])) == 3
    assert cast(dict[str, object], report["price_statistics"])["median"] == 1200

    export_path = Path(cast(str, export["path"]))
    assert export["job_id"] == job.job_id
    assert export["format"] == "jsonl"
    assert export["record_count"] == 3
    assert export_path.is_absolute()
    assert export_path.resolve().is_relative_to(mcp_context.exports_dir.resolve())
    assert export_path.is_file()
    assert export["sha256"] == hashlib.sha256(export_path.read_bytes()).hexdigest()
    exported = [json.loads(line) for line in export_path.read_text(encoding="utf-8").splitlines()]
    assert exported[0]["record_type"] == "research_metadata"
    assert sum(record["record_type"] == "candidate" for record in exported) == 3
    _assert_openapi_response("xianyu_get_research_report", report)
    _assert_openapi_response("xianyu_export_dataset", export)


@pytest.mark.asyncio
async def test_report_read_rebuilds_stale_terminal_analysis_locally(mcp_context: McpContext) -> None:
    job = _new_job(mcp_context, "旧评分报告")
    _seed_candidate(mcp_context, job, "stale-report", title="旧评分候选", price_cents=100_000, score=None)
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    before = mcp_context.repository.get_job(job.job_id)
    assert before is not None and before.finished_at is not None
    mcp_context.connection.execute(
        "UPDATE research_job SET analysis_version = ? WHERE job_id = ?",
        (CURRENT_ANALYSIS_VERSION - 1, job.job_id),
    )
    mcp_context.connection.commit()

    page = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 50, "order_by": "stable"},
        )
    )
    report = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_report",
            {"job_id": job.job_id, "include_top_candidates": True},
        )
    )

    after = mcp_context.repository.get_job(job.job_id)
    assert after is not None
    stale_candidate = cast(list[dict[str, object]], page["items"])[0]
    assert stale_candidate["evidence"] is not None
    assert report["analysis_version"] == CURRENT_ANALYSIS_VERSION
    assert after.analysis_version == CURRENT_ANALYSIS_VERSION
    assert after.revision == before.revision + 1
    assert after.finished_at == before.finished_at


@pytest.mark.asyncio
async def test_candidate_summary_exposes_request_matching_evidence_before_shortlisting(
    mcp_context: McpContext,
) -> None:
    job = mcp_context.repository.create_or_reuse_job(
        ResearchRequest(
            original_keyword="需求证据",
            requirement="必须是自用整机并提供原盒",
            min_price_cents=90_000,
            max_price_cents=110_000,
            condition_terms=("95 新",),
            include_terms=("原盒",),
        ),
        now=NOW,
    ).job
    _seed_candidate(
        mcp_context,
        job,
        "matched-candidate",
        title="自用整机带原盒",
        price_cents=100_000,
        score=None,
        description="个人自用整机，95 新，原盒齐全。",
    )
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    page = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 50, "order_by": "stable"},
        )
    )

    candidate = cast(list[dict[str, object]], page["items"])[0]
    evidence = cast(dict[str, dict[str, object]], candidate["evidence"])
    assert evidence["user_requirement"]["value"] == "必须是自用整机并提供原盒"
    assert "个人自用整机" in cast(str, evidence["requirement_detail_summary"]["value"])
    assert evidence["preference_price_match"]["value"] is True
    assert evidence["preference_condition_matches"]["value"] == ["95 新"]
    assert evidence["preference_include_matches"]["value"] == ["原盒"]
    assert evidence["preference_match_ratio"]["value"] == 1.0


def _new_job(context: McpContext, keyword: str) -> JobRecord:
    return context.repository.create_or_reuse_job(
        ResearchRequest(original_keyword=keyword),
        now=NOW,
    ).job


def _seed_candidate(
    context: McpContext,
    job: JobRecord,
    item_id: str,
    *,
    title: str,
    price_cents: int,
    score: float | None,
    minute: int = 0,
    description: str = "公开商品详情",
    with_detail: bool = True,
) -> int | None:
    observed_at = NOW + timedelta(minutes=minute)
    timestamp = _format_time(observed_at)
    query_id = context.repository.get_query_checkpoints(job.job_id)[0].query_id
    context.connection.execute(
        """
        INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at)
        VALUES (?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET last_seen_at = excluded.last_seen_at
        """,
        (item_id, timestamp, timestamp),
    )
    context.connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            score, rank_position, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', ?, ?, NULL, ?, ?)
        """,
        (
            job.job_id,
            item_id,
            query_id,
            "succeeded" if with_detail else "pending",
            score,
            timestamp,
            timestamp,
        ),
    )
    if not with_detail:
        context.connection.commit()
        return None

    budget = context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'detail', ?, ?, 'completed', ?)
        """,
        (f"detail-{job.job_id}-{item_id}", job.job_id, timestamp, timestamp, job.revision),
    )
    assert budget.lastrowid is not None
    attempt = context.connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job.job_id, item_id, int(budget.lastrowid), timestamp, timestamp, timestamp),
    )
    assert attempt.lastrowid is not None
    detail = context.connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, collected_at, title, price_cents,
            original_price_cents, description, condition_text, published_at,
            interaction_metrics_json, detail_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '95 新', ?, ?, '{}')
        """,
        (
            job.job_id,
            item_id,
            int(attempt.lastrowid),
            timestamp,
            title,
            price_cents,
            price_cents + 10_000,
            description,
            _format_time(observed_at - timedelta(days=1)),
            json.dumps({"view_count": 12, "want_count": 3}, ensure_ascii=False, sort_keys=True),
        ),
    )
    assert detail.lastrowid is not None
    context.connection.commit()
    return int(detail.lastrowid)


def _seed_cached_image(
    context: McpContext,
    job_id: str,
    item_id: str,
    detail_id: int,
) -> Path:
    digest = hashlib.sha256(JPEG_BYTES).hexdigest()
    cached_name = f"{digest}.jpg"
    cached_path = context.images_dir / cached_name
    cached_path.write_bytes(JPEG_BYTES)
    context.connection.execute(
        """
        INSERT INTO item_image(
            detail_id, job_id, item_id, position, source_url, source_host,
            status, mime_type, byte_size, width, height, sha256, cached_name, collected_at
        ) VALUES (?, ?, ?, 1, ?, 'gw.alicdn.com', 'cached', 'image/jpeg', ?, 1, 1, ?, ?, ?)
        """,
        (
            detail_id,
            job_id,
            item_id,
            f"https://gw.alicdn.com/{item_id}.jpg",
            len(JPEG_BYTES),
            digest,
            cached_name,
            _format_time(NOW),
        ),
    )
    context.connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, requested_at, updated_at
        ) VALUES (?, ?, 1, 1, 1, 'skipped', 'succeeded', ?, ?)
        """,
        (job_id, item_id, _format_time(NOW), _format_time(NOW)),
    )
    context.connection.commit()
    return cached_path


def _set_job_state(connection: sqlite3.Connection, job_id: str, state: TaskState) -> None:
    coverage = "collecting" if state is TaskState.COLLECTING_DETAILS else "complete"
    connection.execute(
        """
        UPDATE research_job
        SET state = ?, coverage_state = ?, started_at = COALESCE(started_at, ?),
            updated_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (state.value, coverage, _format_time(NOW), _format_time(NOW), job_id),
    )
    connection.commit()


def _finish_job_for_analysis(context: McpContext, job_id: str, *, item_count: int) -> None:
    context.connection.execute(
        """
        UPDATE query_variant
        SET state = 'completed', coverage_state = 'complete', page_count = 0,
            raw_item_count = ?, unique_item_count = ?, relevant_item_count = ?,
            stop_reason = 'natural_end', started_at = ?, finished_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (item_count, item_count, item_count, _format_time(NOW), _format_time(NOW), job_id),
    )
    context.connection.execute(
        """
        UPDATE research_job
        SET state = 'completed', coverage_state = 'complete', started_at = ?,
            updated_at = ?, finished_at = ?, coverage_conclusion = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (
            _format_time(NOW),
            _format_time(NOW),
            _format_time(NOW),
            "原始关键词自然结束，详情采集完整。",
            job_id,
        ),
    )
    context.connection.commit()


def _prepare_awaiting_analysis(context: McpContext, job_id: str, *, item_count: int) -> JobRecord:
    _finish_job_for_analysis(context, job_id, item_count=item_count)
    ResearchAnalyzer(context.connection).finalize(job_id, now=NOW + timedelta(hours=1))
    context.connection.execute(
        """
        UPDATE research_job
        SET state = 'awaiting_shortlist', finished_at = NULL
        WHERE job_id = ?
        """,
        (job_id,),
    )
    context.connection.commit()
    job = context.repository.get_job(job_id)
    assert job is not None
    assert job.state is TaskState.AWAITING_SHORTLIST
    assert job.analysis_revision == job.revision
    return job


async def _scan_all_candidates(context: McpContext, job_id: str) -> list[dict[str, object]]:
    cursor: object = None
    items: list[dict[str, object]] = []
    while True:
        arguments: dict[str, object] = {
            "job_id": job_id,
            "cursor": cursor,
            "limit": 50,
            "relevance": "all",
            "order_by": "stable",
            "projection": "scan",
        }
        page = _success_payload(await context.server.call_tool("xianyu_list_candidates", arguments))
        items.extend(cast(list[dict[str, object]], page["items"]))
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = page["next_cursor"]
        assert isinstance(cursor, str) and cursor
    return items


def _success_payload(result: CallToolResult) -> dict[str, object]:
    assert isinstance(result, CallToolResult)
    assert result.isError is False
    assert isinstance(result.structuredContent, dict)
    payload = cast(dict[str, object], result.structuredContent)
    text_blocks = [block for block in result.content if isinstance(block, TextContent)]
    assert text_blocks
    assert json.loads(text_blocks[0].text) == payload
    return payload


def _error_payload(result: CallToolResult) -> dict[str, object]:
    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert isinstance(result.structuredContent, dict)
    payload = cast(dict[str, object], result.structuredContent)
    assert set(payload) == {"code", "message", "retryable", "details"}
    assert isinstance(payload["details"], dict)
    text_blocks = [block for block in result.content if isinstance(block, TextContent)]
    assert len(text_blocks) == 1
    assert json.loads(text_blocks[0].text) == payload
    return payload


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _required_int(value: object, label: str) -> int:
    assert type(value) is int, f"{label} 必须是整数"
    return value


def _required_number(value: object, label: str) -> float:
    assert isinstance(value, (int, float)) and not isinstance(value, bool), f"{label} 必须是数字"
    return float(value)


def _assert_openapi_response(tool_name: str, payload: dict[str, object]) -> None:
    spec = cast(
        dict[str, Any],
        yaml.safe_load((PROJECT_ROOT / "contracts" / "openapi.yaml").read_text(encoding="utf-8")),
    )
    operations: list[dict[str, Any]] = []
    paths = cast(dict[str, dict[str, object]], spec["paths"])
    for path_item in paths.values():
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            typed_operation = cast(dict[str, object], operation)
            if typed_operation.get("operationId") == tool_name:
                operations.append(cast(dict[str, Any], typed_operation))
    assert len(operations) == 1
    responses = cast(dict[str, Any], operations[0]["responses"])
    success_key = "202" if "202" in responses else "200"
    response_schema = responses[success_key]["content"]["application/json"]["schema"]
    validation_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "components": spec["components"],
        "allOf": [response_schema],
    }
    validator = cast(Any, Draft202012Validator(validation_schema))
    iter_errors = validator.iter_errors
    errors = sorted(iter_errors(cast(JsonValue, payload)), key=lambda error: list(error.path))
    assert not errors, "；".join(error.message for error in errors)
