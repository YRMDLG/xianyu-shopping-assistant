from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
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

from xianyu_shopping_assistant import storage
from xianyu_shopping_assistant.analysis import ResearchAnalyzer
from xianyu_shopping_assistant.companion import CompanionAuthStore
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.details import POLICY_VERSION
from xianyu_shopping_assistant.doctor import diagnose_database
from xianyu_shopping_assistant.ipc import NamedPipeClient, PipeAddress
from xianyu_shopping_assistant.logging import redact_text
from xianyu_shopping_assistant.mcp_server import (
    CompanionToolProxy,
    ContractFastMCP,
    create_mcp_server,
    create_proxy_mcp_server,
)
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState, ToolError
from xianyu_shopping_assistant.registry import MAX_TOOL_JSON_BYTES
from xianyu_shopping_assistant.repository import (
    JobRecord,
    RepositoryError,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.safety import RiskPausedError
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.selection import (
    ProductContext,
    SelectionProfile,
    evaluate_list_candidate,
    extract_detail_signals,
    serialize_detail_signals,
)
from xianyu_shopping_assistant.service import AssistantService
from xianyu_shopping_assistant.session import (
    LoginOpenResult,
    LoginPageError,
    LoginState,
    SessionFailureStage,
    SessionStateError,
    WindowsDpapiProtector,
)
from xianyu_shopping_assistant.storage import apply_migrations, initialize_database, open_database

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = PROJECT_ROOT / "generated" / "tool_manifest.json"
PLUGIN_ROOT = PROJECT_ROOT / "plugin" / "xianyu-shopping-assistant"
PLUGIN_MCP_PATH = PLUGIN_ROOT / ".mcp.json"
NOW = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
CHINESE_CHARACTER = re.compile(r"[\u3400-\u9fff]")


class ScriptedCompanionCaller:
    def __init__(self, response: Mapping[str, object]) -> None:
        self.response = response
        self.calls: list[tuple[str, Mapping[str, object]]] = []

    async def call(self, method: str, params: Mapping[str, object]) -> dict[str, JsonValue]:
        self.calls.append((method, params))
        return cast(dict[str, JsonValue], self.response)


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
        self.availability_calls: list[tuple[str, tuple[str, ...]]] = []
        self.retry_calls: list[tuple[bool, bool]] = []

    def submit_shortlist(
        self,
        job_id: str,
        *,
        seller_candidate_ids: Sequence[str],
        image_candidate_ids: Sequence[str] = (),
        availability_candidate_ids: Sequence[str] = (),
        retry_failed: bool = False,
        confirm_retry: bool = False,
    ) -> JobRecord:
        sellers = tuple(seller_candidate_ids)
        images = tuple(image_candidate_ids)
        availability = tuple(availability_candidate_ids)
        requested = set(sellers) | set(images) | set(availability)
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
        self.availability_calls.append((job_id, availability))
        self.retry_calls.append((retry_failed, confirm_retry))
        if retry_failed:
            job = ResearchRepository(self._connection).get_job(job_id)
            if job is None:
                raise RepositoryError("终态修复任务不存在。")
            return job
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
        if availability:
            placeholders = ",".join("?" for _ in availability)
            self._connection.execute(
                f"""
                UPDATE candidate_enrichment
                SET availability_requested = 1, availability_status = 'pending'
                WHERE job_id = ? AND item_id IN ({placeholders})
                """,
                (job_id, *availability),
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
    assert len(expected_names) == 16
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
async def test_v02_handlers_are_published_through_the_explicit_contract(
    mcp_context: McpContext,
) -> None:
    expected = {
        "xianyu_upsert_device_profile",
        "xianyu_list_device_profiles",
        "xianyu_preview_research",
        "xianyu_list_purchase_options",
    }

    assert expected <= set(mcp_context.service.registry.names)
    listed = {tool.name for tool in await mcp_context.server.list_tools()}
    assert expected <= listed

    rejected = _error_payload(await mcp_context.server.call_tool("xianyu_preview_research", {}))
    assert rejected["code"] == "invalid_tool_arguments"


@pytest.mark.asyncio
async def test_stdio_proxy_rebuilds_json_images_and_tool_errors() -> None:
    caller = ScriptedCompanionCaller(
        {
            "tool_ok": True,
            "result_kind": "json",
            "payload": {
                "status": "ok",
                "v02": {
                    "companion": {
                        "mode": "embedded",
                        "state": "running",
                        "connected": True,
                    }
                },
            },
            "attachments": [],
        }
    )
    server = create_proxy_mcp_server(CompanionToolProxy(caller), manifest_path=MANIFEST_PATH)

    json_result = await server.call_tool("xianyu_get_status", {})
    assert _success_payload(json_result) == {
        "status": "ok",
        "v02": {
            "companion": {
                "mode": "companion",
                "state": "running",
                "connected": True,
            }
        },
    }
    assert cast(dict[str, object], caller.response["payload"])["v02"] == {
        "companion": {
            "mode": "embedded",
            "state": "running",
            "connected": True,
        }
    }
    assert caller.calls[0] == ("tool_call", {"name": "xianyu_get_status", "arguments": {}})

    caller.response = {
        "tool_ok": True,
        "result_kind": "rich",
        "payload": {"item_id": "123"},
        "attachments": [{"mime_type": "image/jpeg", "data": base64.b64encode(JPEG_BYTES).decode("ascii")}],
    }
    image_result = await server.call_tool(
        "xianyu_get_candidate_images",
        {"job_id": "0" * 32, "item_id": "123", "image_indexes": [0]},
    )
    assert image_result.isError is False
    assert any(
        isinstance(content, ImageContent) and base64.b64decode(content.data) == JPEG_BYTES
        for content in image_result.content
    )

    caller.response = {
        "tool_ok": False,
        "error": {
            "code": "risk_paused",
            "message": "检测到平台风险，已暂停。",
            "retryable": False,
            "details": {},
        },
    }
    failed = await server.call_tool("xianyu_get_status", {})
    assert _error_payload(failed)["code"] == "risk_paused"

    with pytest.raises(ToolError):
        await CompanionToolProxy(caller).invoke("not_allowed", {})


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="companion Named Pipe 与 WMI 仅支持 Windows")
async def test_stdio_proxy_disconnect_keeps_companion_worker_for_second_client(tmp_path: Path) -> None:
    local_app_data = (tmp_path / "local-app-data").resolve()
    local_app_data.mkdir()
    config = load_config({"LOCALAPPDATA": str(local_app_data)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    resume_at = datetime.now(UTC) + timedelta(hours=1)
    created = (
        ResearchRepository(connection)
        .create_or_reuse_job(
            ResearchRequest(original_keyword="companion stdio 断开测试"),
            now=datetime.now(UTC),
        )
        .job
    )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'waiting_budget', blocked_from_state = 'collecting_search',
            resume_at = ?, pause_reason = '达到固定安全等待窗口', revision = revision + 1
        WHERE job_id = ?
        """,
        (_format_time(resume_at), created.job_id),
    )
    connection.commit()
    connection.close()

    environment = dict(os.environ)
    environment.update(
        {
            "LOCALAPPDATA": str(local_app_data),
            "PYTHONPATH": str((PROJECT_ROOT / "src").resolve()),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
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
    auth_store = CompanionAuthStore(config.paths.companion_auth_path, WindowsDpapiProtector())
    token: bytes | None = None
    stderr_path = tmp_path / "stdio-proxy-stderr.log"
    try:
        with stderr_path.open("w", encoding="utf-8") as stderr:
            async with stdio_client(parameters, errlog=stderr) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    first = await session.call_tool("xianyu_list_research_jobs", {"limit": 10})
                    assert created.job_id in json.dumps(_success_payload(first), ensure_ascii=False)

        token = auth_store.load()
        assert token is not None
        client = NamedPipeClient(PipeAddress.for_current_user(), token, timeout_seconds=2)
        assert (await asyncio.to_thread(client.call, "ping", {}))["status"] == "running"
        observer = open_database(config.paths.database_path)
        try:
            lease = observer.execute(
                "SELECT owner_id, expires_at FROM worker_lease WHERE lease_name = 'platform'"
            ).fetchone()
            assert lease is not None and str(lease["owner_id"])
            assert datetime.fromisoformat(str(lease["expires_at"]).replace("Z", "+00:00")) > datetime.now(UTC)
        finally:
            observer.close()

        with stderr_path.open("a", encoding="utf-8") as stderr:
            async with stdio_client(parameters, errlog=stderr) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    second = await session.call_tool("xianyu_list_research_jobs", {"limit": 10})
                    assert created.job_id in json.dumps(_success_payload(second), ensure_ascii=False)
    finally:
        if token is None:
            token = auth_store.load()
        if token is not None:
            stop_client = NamedPipeClient(PipeAddress.for_current_user(), token, timeout_seconds=2)
            with suppress(Exception):
                await asyncio.to_thread(stop_client.call, "stop", {"confirm": True})


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="插件 PowerShell 启动链仅支持 Windows")
async def test_real_stdio_handshake_keeps_stdout_protocol_clean(tmp_path: Path) -> None:
    local_app_data = tmp_path / "local-app-data"
    runtime_venv = local_app_data / "XianyuShoppingAssistant" / "venv"
    created = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(runtime_venv)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    runtime_site_packages = runtime_venv / "Lib" / "site-packages"
    parent_site_roots = tuple(
        dict.fromkeys(
            (
                Path(sysconfig.get_path("purelib")).resolve(),
                Path(sysconfig.get_path("platlib")).resolve(),
            )
        )
    )
    parent_dependency_paths = tuple(
        str(resolved)
        for entry in sys.path
        if entry
        for resolved in (Path(entry).resolve(),)
        if resolved.is_dir() and any(resolved == root or resolved.is_relative_to(root) for root in parent_site_roots)
    )
    test_environment_paths = tuple(
        dict.fromkeys(
            (
                str((PROJECT_ROOT / "src").resolve()),
                *parent_dependency_paths,
            )
        )
    )
    runtime_site_packages.joinpath("xianyu-test-environment.pth").write_text(
        "\n".join((*test_environment_paths, "import pywin32_bootstrap", "")),
        encoding="utf-8",
    )
    runtime_python = runtime_venv / "Scripts" / "python.exe"
    dependency_probe = subprocess.run(
        [
            str(runtime_python),
            "-c",
            (
                "from mcp.os.win32 import utilities; "
                "assert utilities.pywintypes is not None; "
                "assert utilities.win32api is not None; "
                "assert utilities.win32job is not None; "
                "import xianyu_shopping_assistant.mcp_server"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert dependency_probe.returncode == 0, dependency_probe.stdout + dependency_probe.stderr
    mcp_config = cast(dict[str, object], json.loads(PLUGIN_MCP_PATH.read_text(encoding="utf-8")))
    servers = cast(dict[str, object], mcp_config["mcpServers"])
    launcher = cast(dict[str, object], servers["xianyu-shopping-assistant"])
    command = cast(str, launcher["command"])
    arguments = cast(list[str], launcher["args"])
    working_directory = (PLUGIN_ROOT / cast(str, launcher["cwd"])).resolve()
    assert shutil.which(command) is not None
    assert working_directory == PLUGIN_ROOT.resolve()
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.update(
        {
            "LOCALAPPDATA": str(local_app_data),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    parameters = StdioServerParameters(
        command=command,
        args=arguments,
        env=environment,
        cwd=working_directory,
        encoding="utf-8",
        encoding_error_handler="strict",
    )
    stderr_path = tmp_path / "mcp-stderr.log"
    try:
        with stderr_path.open("w", encoding="utf-8") as stderr:
            async with stdio_client(parameters, errlog=stderr) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    status = await session.call_tool("xianyu_get_status", {})
    except BaseException as error:
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
        error.add_note(f"MCP 子进程 stderr（已脱敏）：\n{redact_text(stderr_text) or '【空】'}")
        raise

    manifest = cast(dict[str, object], json.loads(MANIFEST_PATH.read_text(encoding="utf-8")))
    manifest_tools = cast(list[dict[str, object]], manifest["tools"])
    assert tuple(tool.name for tool in tools.tools) == tuple(str(tool["name"]) for tool in manifest_tools)
    status_payload = _success_payload(status)
    assert status_payload["login_state"] == "logged_out"
    assert status_payload["risk_paused"] is False
    assert status_payload["active_job_count"] == 0
    stderr_text = stderr_path.read_text(encoding="utf-8")
    assert not re.search(r"(?i)(cookie|authorization|token|password|secret)\s*[:=]", stderr_text)
    database_path = local_app_data / "XianyuShoppingAssistant" / "data" / "research.sqlite3"
    wal_path = database_path.with_name(f"{database_path.name}-wal")
    runtime_config = load_config({"LOCALAPPDATA": str(local_app_data)})
    auth_store = CompanionAuthStore(runtime_config.paths.companion_auth_path, WindowsDpapiProtector())
    token = auth_store.load()
    assert token is not None
    stop_client = NamedPipeClient(PipeAddress.for_current_user(), token, timeout_seconds=2)
    assert (await asyncio.to_thread(stop_client.call, "stop", {"confirm": True}))["stopping"] is True
    for _attempt in range(100):
        if not wal_path.exists() or wal_path.stat().st_size == 0:
            break
        await asyncio.sleep(0.02)
    assert not wal_path.exists() or wal_path.stat().st_size == 0
    assert diagnose_database(database_path).active_operation is False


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
async def test_v9_migrated_terminal_job_and_new_job_can_share_list_jobs_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = tmp_path / "XianyuShoppingAssistant"
    exports_dir = runtime_root / "exports"
    images_dir = runtime_root / "images"
    exports_dir.mkdir(parents=True)
    images_dir.mkdir()
    connection = open_database(runtime_root / "research.sqlite3")
    migrations = cast(tuple[storage.Migration, ...], cast(Any, storage)._MIGRATIONS)
    try:
        with monkeypatch.context() as migration_context:
            migration_context.setattr(storage, "_MIGRATIONS", migrations[:9])
            migration_context.setattr(storage, "LATEST_SCHEMA_VERSION", 9)
            apply_migrations(connection)
        repository = ResearchRepository(connection)
        legacy = repository.create_or_reuse_job(
            ResearchRequest(
                original_keyword="旧终态任务",
                min_price_cents=200_000,
                max_price_cents=250_000,
                condition_terms=("近乎全新",),
            ),
            now=NOW,
        ).job
        connection.execute("DELETE FROM selection_profile WHERE job_id = ?", (legacy.job_id,))
        connection.execute(
            """
            UPDATE query_variant
            SET state = 'completed', coverage_state = 'complete', stop_reason = 'natural_end',
                started_at = ?, finished_at = ?
            WHERE job_id = ?
            """,
            (_format_time(NOW), _format_time(NOW), legacy.job_id),
        )
        connection.execute(
            """
            UPDATE research_job
            SET state = 'completed', coverage_state = 'complete',
                started_at = ?, finished_at = ?, revision = 7
            WHERE job_id = ?
            """,
            (_format_time(NOW), _format_time(NOW), legacy.job_id),
        )
        connection.commit()

        apply_migrations(connection)
        repository = ResearchRepository(connection)
        fresh = repository.create_or_reuse_job(
            ResearchRequest(original_keyword="迁移后的新任务"), now=NOW + timedelta(seconds=1)
        ).job
        login = FakeLoginSession()
        service = AssistantService(
            connection,
            login,
            exports_dir=exports_dir,
            images_dir=images_dir,
            enrichment_submitter=FakeEnrichmentSubmitter(connection),
            progress_poll_interval_seconds=0.01,
        )
        server = create_mcp_server(service, manifest_path=MANIFEST_PATH)

        page = _success_payload(await server.call_tool("xianyu_list_research_jobs", {"limit": 50}))

        items = {str(item["job_id"]): item for item in cast(list[dict[str, object]], page["items"])}
        assert set(items) == {legacy.job_id, fresh.job_id}
        assert cast(dict[str, object], items[legacy.job_id]["selection_profile"])["source"] == "migrated"
        assert cast(dict[str, object], items[fresh.job_id]["selection_profile"])["source"] == "initial"
        assert items[legacy.job_id]["state"] == "completed"
        assert items[legacy.job_id]["revision"] == 7
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_start_research_updates_independent_selection_profile_without_changing_fingerprint_or_navigation(
    mcp_context: McpContext,
) -> None:
    base_request = {
        "original_keyword": "小米pad7S Pro 12+256",
        "alias_keyword": "小米 Pad 7S Pro 12+256",
        "exclude_terms": ["配件", "求购", "维修", "租赁"],
    }
    with_profile = {
        **base_request,
        "selection_profile": {
            "min_price": 2000,
            "max_price": 2500,
            "condition_terms": ["95 新", "近乎全新"],
            "defect_terms": ["磕碰", "掉漆", "明显划痕"],
            "accepted_credit_levels": ["良好", "优秀", "极好"],
            "gift_terms": ["键盘", "触控笔", "保护壳"],
        },
    }

    first = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", with_profile))
    repeated = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", base_request))

    assert repeated["job_id"] == first["job_id"]
    assert repeated["request_fingerprint"] == first["request_fingerprint"]
    assert repeated["cache_reused"] is True
    assert repeated["platform_navigation_counts"] == {"search": 0, "detail": 0, "seller": 0, "total": 0}
    assert "selection_profile" not in cast(dict[str, object], repeated["research_request"])
    selection_profile = cast(dict[str, object], repeated["selection_profile"])
    assert selection_profile["revision"] == 1
    assert selection_profile["source"] == "refined"
    assert isinstance(selection_profile["profile_hash"], str)
    assert len(selection_profile["profile_hash"]) == 64
    assert selection_profile["profile"] == {
        "min_price": 2000,
        "max_price": 2500,
        "condition_terms": ["95 新", "近乎全新"],
        "defect_terms": ["掉漆", "明显划痕", "磕碰"],
        "accepted_credit_levels": ["优秀", "极好", "良好"],
        "gift_terms": ["保护壳", "触控笔", "键盘"],
    }


@pytest.mark.asyncio
async def test_start_research_exact_terminal_profile_replay_preserves_terminal_snapshot(
    mcp_context: McpContext,
) -> None:
    request = {
        "original_keyword": "终态 MCP 精确档案",
        "selection_profile": {
            "min_price": 2000,
            "max_price": 2500,
            "condition_terms": ["95 新", "近乎全新"],
            "defect_terms": ["磕碰", "掉漆"],
            "accepted_credit_levels": ["良好", "优秀", "极好"],
            "gift_terms": ["原装键盘", "触控笔"],
        },
    }
    first = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", request))
    job_id = cast(str, first["job_id"])
    created = mcp_context.repository.get_job(job_id)
    assert created is not None
    finished_at = datetime.now(UTC)
    terminal = mcp_context.repository.compare_and_set_job_state(
        job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=finished_at,
    )
    ResearchAnalyzer(mcp_context.connection).finalize(job_id, now=finished_at + timedelta(seconds=1))
    terminal = mcp_context.repository.get_job(job_id)
    assert terminal is not None
    profile_before = mcp_context.repository.get_selection_profile(job_id)
    identity_before = tuple(
        mcp_context.connection.execute(
            """
            SELECT revision, updated_at, finished_at, normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
    )

    replayed = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", request))

    after = mcp_context.repository.get_job(job_id)
    assert after is not None
    assert replayed["job_id"] == job_id
    assert replayed["state"] == "completed"
    assert replayed["cache_reused"] is True
    assert replayed["revision"] == terminal.revision
    assert _parse_time(cast(str, replayed["finished_at"])) == terminal.finished_at
    assert replayed["request_fingerprint"] == first["request_fingerprint"]
    assert replayed["platform_navigation_counts"] == {"search": 0, "detail": 0, "seller": 0, "total": 0}
    assert mcp_context.repository.get_selection_profile(job_id) == profile_before
    assert (
        tuple(
            mcp_context.connection.execute(
                """
            SELECT revision, updated_at, finished_at, normalized_request_hash, requirement_json
            FROM research_job WHERE job_id = ?
            """,
                (job_id,),
            ).fetchone()
        )
        == identity_before
    )

    changed_request = {
        **request,
        "selection_profile": {
            **cast(dict[str, object], request["selection_profile"]),
            "min_price": 2100,
        },
    }
    rejected = _error_payload(await mcp_context.server.call_tool("xianyu_start_research", changed_request))
    assert rejected["code"] == "research_start_failed"
    assert mcp_context.repository.get_job(job_id) == after
    assert mcp_context.repository.get_selection_profile(job_id) == profile_before


@pytest.mark.asyncio
async def test_start_research_rebuilds_stale_terminal_analysis_without_navigation(
    mcp_context: McpContext,
) -> None:
    request = {"original_keyword": "终态旧分析版本本地升级"}
    first = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", request))
    job_id = cast(str, first["job_id"])
    created = mcp_context.repository.get_job(job_id)
    assert created is not None
    finished_at = datetime.now(UTC)
    mcp_context.repository.compare_and_set_job_state(
        job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COMPLETED,
        now=finished_at,
    )
    ResearchAnalyzer(mcp_context.connection).finalize(job_id, now=finished_at + timedelta(seconds=1))
    current = mcp_context.repository.get_job(job_id)
    assert current is not None
    assert current.analysis_version == CURRENT_ANALYSIS_VERSION
    assert current.analysis_revision == current.revision
    navigation_before = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job_id,),
        ).fetchone()[0]
    )
    mcp_context.connection.execute(
        "UPDATE research_job SET analysis_version = ? WHERE job_id = ?",
        (CURRENT_ANALYSIS_VERSION - 1, job_id),
    )
    mcp_context.connection.commit()

    replayed = _success_payload(await mcp_context.server.call_tool("xianyu_start_research", request))

    rebuilt = mcp_context.repository.get_job(job_id)
    assert rebuilt is not None
    assert replayed["job_id"] == job_id
    assert replayed["cache_reused"] is True
    assert replayed["state"] == "completed"
    assert replayed["revision"] == current.revision + 1
    assert _parse_time(cast(str, replayed["finished_at"])) == current.finished_at
    assert rebuilt.analysis_version == CURRENT_ANALYSIS_VERSION
    assert rebuilt.analysis_revision == rebuilt.revision
    assert rebuilt.finished_at == current.finished_at
    assert ResearchAnalyzer(mcp_context.connection).get_report(job_id) is not None
    assert (
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job_id,),
        ).fetchone()[0]
        == navigation_before
    )
    assert (
        mcp_context.connection.execute("SELECT count(*) FROM research_job WHERE job_id = ?", (job_id,)).fetchone()[0]
        == 1
    )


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
async def test_provisional_preview_requires_eight_terminal_details(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "暂定预览门槛")
    for index in range(7):
        _seed_candidate(
            mcp_context,
            job,
            f"preview-threshold-{index:02d}",
            title=f"暂定候选 {index:02d}",
            price_cents=200_000 + index * 100,
            score=None,
            minute=index,
        )
    _set_job_state(mcp_context.connection, job.job_id, TaskState.COLLECTING_DETAILS)

    before = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )
    preview = cast(dict[str, object], before["provisional_preview"])
    assert preview == {
        "ready": False,
        "minimum_details": 8,
        "target_details": 10,
        "preference_ready_candidates": 7,
        "attempted_details": 7,
        "successful_details": 7,
        "remaining_details": 0,
    }
    result = await mcp_context.server.call_tool(
        "xianyu_list_candidates",
        {
            "job_id": job.job_id,
            "limit": 20,
            "relevance": "all",
            "order_by": "frontier",
            "projection": "summary",
            "analysis_scope": "provisional",
        },
    )
    error = _error_payload(result)
    assert error["code"] == "provisional_analysis_not_ready"
    assert error["retryable"] is True
    assert cast(dict[str, object], error["details"])["attempted_details"] == 7


@pytest.mark.asyncio
async def test_provisional_frontier_and_details_are_read_only_while_long_tail_continues(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "暂定预览只读")
    for index in range(8):
        _seed_candidate(
            mcp_context,
            job,
            f"preview-ready-{index:02d}",
            title=f"95 新暂定候选 {index:02d}",
            price_cents=200_000 + index * 100,
            score=None,
            minute=index,
            description="个人自用，95 新，无磕碰，功能正常。",
        )
    _seed_candidate(
        mcp_context,
        job,
        "preview-pending-tail",
        title="仍待采集的长尾候选",
        price_cents=220_000,
        score=None,
        minute=21,
        with_detail=False,
    )
    _set_job_state(mcp_context.connection, job.job_id, TaskState.COLLECTING_DETAILS)
    before_job = mcp_context.connection.execute(
        "SELECT state, revision, analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    assert before_job is not None
    before_navigation = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job.job_id,),
        ).fetchone()[0]
    )

    progress = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )
    assert progress["provisional_preview"] == {
        "ready": True,
        "minimum_details": 8,
        "target_details": 10,
        "preference_ready_candidates": 8,
        "attempted_details": 8,
        "successful_details": 8,
        "remaining_details": 1,
    }
    page = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {
                "job_id": job.job_id,
                "cursor": None,
                "limit": 20,
                "relevance": "all",
                "order_by": "frontier",
                "projection": "summary",
                "analysis_scope": "provisional",
            },
        )
    )
    items = cast(list[dict[str, object]], page["items"])
    assert page["analysis_scope"] == "provisional"
    assert page["projection"] == "summary"
    assert page["total"] == 8
    assert page["next_cursor"] is None
    assert len(items) == 8
    assert all(isinstance(item["score"], float) for item in items)
    assert all(isinstance(item["rank_position"], int) for item in items)
    assert "preview-pending-tail" not in {str(item["candidate_id"]) for item in items}

    selected_ids = [str(item["candidate_id"]) for item in items[:2]]
    details = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": job.job_id,
                "candidate_ids": selected_ids,
                "analysis_scope": "provisional",
                "snapshot_revision": page["snapshot_revision"],
            },
        )
    )
    assert details["analysis_scope"] == "provisional"
    assert details["snapshot_revision"] == page["snapshot_revision"]
    assert [item["candidate_id"] for item in cast(list[dict[str, object]], details["items"])] == selected_ids
    assert details["missing_candidate_ids"] == []

    after_job = mcp_context.connection.execute(
        "SELECT state, revision, analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    after_navigation = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job.job_id,),
        ).fetchone()[0]
    )
    persisted = tuple(
        mcp_context.connection.execute(
            "SELECT score, rank_position FROM research_item WHERE job_id = ? ORDER BY item_id",
            (job.job_id,),
        )
    )
    assert after_job is not None
    assert tuple(after_job) == tuple(before_job)
    assert str(after_job["state"]) == "collecting_details"
    assert after_navigation == before_navigation
    assert all(row["score"] is None and row["rank_position"] is None for row in persisted)
    assert mcp_context.repository.get_candidate_scan(job.job_id) is None
    assert (
        int(
            mcp_context.connection.execute(
                "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
                (job.job_id,),
            ).fetchone()[0]
        )
        == 0
    )
    _assert_openapi_response("xianyu_list_candidates", page)
    _assert_openapi_response("xianyu_get_candidate_details", details)


@pytest.mark.asyncio
async def test_provisional_preview_opens_at_ten_attempts_without_preference_ready_candidates(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "暂定预览十次兜底")
    mcp_context.repository.update_selection_profile(
        job.job_id,
        SelectionProfile.from_explicit(condition_terms=("未拆封",)),
        now=NOW,
    )
    for index in range(10):
        _seed_candidate(
            mcp_context,
            job,
            f"preview-fallback-{index:02d}",
            title=f"普通成色候选 {index:02d}",
            price_cents=210_000 + index * 100,
            score=None,
            minute=index,
            description="个人自用，功能正常。",
        )
    _set_job_state(mcp_context.connection, job.job_id, TaskState.COLLECTING_DETAILS)

    preview = cast(
        dict[str, object],
        _success_payload(
            await mcp_context.server.call_tool(
                "xianyu_get_research_progress",
                {"job_id": job.job_id},
            )
        )["provisional_preview"],
    )

    assert preview == {
        "ready": True,
        "minimum_details": 8,
        "target_details": 10,
        "preference_ready_candidates": 0,
        "attempted_details": 10,
        "successful_details": 10,
        "remaining_details": 0,
    }


@pytest.mark.asyncio
async def test_provisional_preview_counts_terminal_attempts_after_hard_disqualification(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "暂定尝试计数不缩水")
    for index in range(10):
        _seed_candidate(
            mcp_context,
            job,
            f"preview-disqualified-{index:02d}",
            title=f"详情已终结候选 {index:02d}",
            price_cents=210_000 + index * 100,
            score=None,
            minute=index,
        )
    for index in range(8):
        item_id = f"preview-disqualified-{index:02d}"
        evidence_row = mcp_context.connection.execute(
            "SELECT selection_evidence_json FROM research_item WHERE job_id = ? AND item_id = ?",
            (job.job_id, item_id),
        ).fetchone()
        assert evidence_row is not None
        evidence = json.loads(str(evidence_row["selection_evidence_json"]))
        evidence.update({"selected": False, "reason": "item_defect", "priority": 100})
        mcp_context.connection.execute(
            """
            UPDATE research_item
            SET detail_selected = 0, detail_selection_reason = 'item_defect',
                detail_priority = 100, selection_evidence_json = ?
            WHERE job_id = ? AND item_id = ?
            """,
            (json.dumps(evidence, ensure_ascii=False, sort_keys=True), job.job_id, item_id),
        )
    mcp_context.connection.commit()
    _set_job_state(mcp_context.connection, job.job_id, TaskState.COLLECTING_DETAILS)

    preview = cast(
        dict[str, object],
        _success_payload(
            await mcp_context.server.call_tool(
                "xianyu_get_research_progress",
                {"job_id": job.job_id},
            )
        )["provisional_preview"],
    )

    assert preview["attempted_details"] == 10
    assert preview["successful_details"] == 10
    assert preview["preference_ready_candidates"] == 2
    assert preview["ready"] is True


@pytest.mark.asyncio
async def test_non_detail_budget_wait_does_not_reopen_provisional_preview(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "补证据预算等待")
    for index in range(10):
        _seed_candidate(
            mcp_context,
            job,
            f"preview-enrichment-wait-{index:02d}",
            title=f"补证据候选 {index:02d}",
            price_cents=220_000 + index * 100,
            score=None,
            minute=index,
        )
    timestamp = _format_time(NOW)
    mcp_context.connection.execute(
        """
        UPDATE research_job
        SET state = 'waiting_budget', blocked_from_state = 'enriching',
            resume_at = ?, updated_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (_format_time(NOW + timedelta(hours=1)), timestamp, job.job_id),
    )
    mcp_context.connection.commit()

    preview = cast(
        dict[str, object],
        _success_payload(
            await mcp_context.server.call_tool(
                "xianyu_get_research_progress",
                {"job_id": job.job_id},
            )
        )["provisional_preview"],
    )

    assert preview["attempted_details"] == 10
    assert preview["ready"] is False


@pytest.mark.asyncio
async def test_candidate_details_require_current_snapshot_revision_for_both_scopes(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "暂定详情快照绑定")
    for index in range(8):
        _seed_candidate(
            mcp_context,
            job,
            f"preview-snapshot-{index:02d}",
            title=f"暂定快照候选 {index:02d}",
            price_cents=220_000 + index * 100,
            score=None,
            minute=index,
        )
    _set_job_state(mcp_context.connection, job.job_id, TaskState.COLLECTING_DETAILS)
    page = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {
                "job_id": job.job_id,
                "cursor": None,
                "limit": 20,
                "relevance": "all",
                "order_by": "frontier",
                "projection": "summary",
                "analysis_scope": "provisional",
            },
        )
    )
    candidate_id = str(cast(list[dict[str, object]], page["items"])[0]["candidate_id"])

    for analysis_scope in ("final", "provisional"):
        missing_revision = await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": job.job_id,
                "candidate_ids": [candidate_id],
                "analysis_scope": analysis_scope,
            },
        )
        null_revision = await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": job.job_id,
                "candidate_ids": [candidate_id],
                "analysis_scope": analysis_scope,
                "snapshot_revision": None,
            },
        )
        assert _error_payload(missing_revision)["code"] == "invalid_tool_arguments"
        assert _error_payload(null_revision)["code"] == "invalid_tool_arguments"

    mcp_context.connection.execute(
        "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
        (job.job_id,),
    )
    mcp_context.connection.commit()
    changed = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {
            "job_id": job.job_id,
            "candidate_ids": [candidate_id],
            "analysis_scope": "provisional",
            "snapshot_revision": page["snapshot_revision"],
        },
    )

    error = _error_payload(changed)
    assert error["code"] == "candidate_snapshot_changed"
    assert error["retryable"] is True

    final_job = _new_job(mcp_context, "正式详情快照绑定")
    _seed_candidate(
        mcp_context,
        final_job,
        "final-snapshot-item",
        title="正式快照候选",
        price_cents=230_000,
        score=None,
    )
    _finish_job_for_analysis(mcp_context, final_job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(final_job.job_id, now=NOW + timedelta(hours=1))
    final_page = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": final_job.job_id, "limit": 50, "order_by": "stable"},
        )
    )
    mcp_context.connection.execute(
        "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
        (final_job.job_id,),
    )
    mcp_context.connection.commit()

    changed_final = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {
            "job_id": final_job.job_id,
            "candidate_ids": ["final-snapshot-item"],
            "analysis_scope": "final",
            "snapshot_revision": final_page["snapshot_revision"],
        },
    )

    final_error = _error_payload(changed_final)
    assert final_error["code"] == "candidate_snapshot_changed"
    assert final_error["retryable"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"order_by": "stable"},
        {"order_by": "frontier", "cursor": "abc"},
        {"order_by": "frontier", "limit": 21},
        {"order_by": "frontier", "relevance": "excluded"},
        {"order_by": "frontier", "projection": "scan"},
    ],
)
async def test_provisional_candidates_reject_unstable_or_paginated_shapes(
    mcp_context: McpContext,
    arguments: dict[str, object],
) -> None:
    job = _new_job(mcp_context, "暂定参数约束")
    result = await mcp_context.server.call_tool(
        "xianyu_list_candidates",
        {"job_id": job.job_id, "analysis_scope": "provisional", **arguments},
    )
    error = _error_payload(result)
    assert error["code"] == "invalid_tool_arguments"
    assert error["retryable"] is False


@pytest.mark.asyncio
async def test_progress_reports_unready_first_page_snapshot_before_capture(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "首屏尚未采集")

    progress = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )

    assert progress["first_page_snapshot"] == {
        "ready": False,
        "keyword": "首屏尚未采集",
        "captured_at": None,
        "source": None,
        "coverage": "first_page_only",
        "raw_items": 0,
        "parsed_items": 0,
        "retained_items": 0,
        "excluded_items": 0,
        "price_statistics": {
            "sample_size": 0,
            "minimum": None,
            "q1": None,
            "median": None,
            "q3": None,
            "maximum": None,
            "low_outlier_threshold": None,
        },
        "top_items": [],
        "limitations": [
            "仅覆盖原始关键词第一页",
            "尚未核验详情中的成色与芝麻信用",
            "该快照不是购买推荐",
        ],
    }


@pytest.mark.asyncio
async def test_progress_first_page_snapshot_is_filtered_stable_and_read_only(
    mcp_context: McpContext,
) -> None:
    request = ResearchRequest(
        original_keyword="小米 Pad 7S Pro 12+256",
        alias_keyword="小米平板 7S Pro 12+256",
        min_price_cents=200_000,
        max_price_cents=250_000,
        exclude_terms=("求购", "维修", "租赁"),
    )
    profile = SelectionProfile.from_explicit(
        max_price_cents=250_000,
        condition_terms=("近乎全新", "99 新"),
        defect_terms=("磕碰", "划痕"),
        gift_terms=("键盘", "触控笔", "保护壳"),
    )
    job = mcp_context.repository.create_or_reuse_job(
        request,
        selection_profile=profile,
        now=NOW,
    ).job
    first_page_items: list[tuple[str, str, int, str | None, str | None, dict[str, object]]] = [
        (
            "first-best",
            "小米 Pad 7S Pro 12+256 99 新",
            220_000,
            "杭州",
            "https://gw.alicdn.com/first-best.jpg",
            {"description": "个人自用，99 新，无磕碰，送键盘和保护壳。"},
        )
    ]
    first_page_items.extend(
        (
            f"first-plain-{index:02d}",
            f"小米 Pad 7S Pro 12+256 个人闲置 {index:02d}",
            200_000 + index * 1_000,
            "上海",
            "https://example.com/unsafe.jpg" if index == 0 else None,
            {"description": "个人闲置，功能正常。"},
        )
        for index in range(10)
    )
    first_page_items.extend(
        (
            (
                "first-accessory",
                "小米 Pad 7S Pro 保护壳单卖",
                10_000,
                "北京",
                None,
                {"description": "仅保护壳。"},
            ),
            (
                "first-over-budget",
                "小米 Pad 7S Pro 12+256 近乎全新",
                260_000,
                "广州",
                None,
                {"description": "近乎全新。"},
            ),
            (
                "first-defect",
                "小米 Pad 7S Pro 12+256 屏幕划痕",
                230_000,
                "深圳",
                None,
                {"description": "屏幕有明显划痕。"},
            ),
        )
    )
    for item_id, title, price_cents, _, _, _ in first_page_items:
        _seed_candidate(
            mcp_context,
            job,
            item_id,
            title=title,
            price_cents=price_cents,
            score=None,
            with_detail=False,
        )
    _seed_search_snapshot_page(
        mcp_context,
        job,
        query_position=1,
        page_number=1,
        raw_item_count=15,
        items=first_page_items,
    )

    ignored_items = (
        (
            "ignored-page-two",
            "小米 Pad 7S Pro 12+256 全新未拆",
            210_000,
            "杭州",
            "https://gw.alicdn.com/page-two.jpg",
            {"description": "第二页不应进入首屏快照。"},
        ),
        (
            "ignored-alias-page-one",
            "小米平板 7S Pro 12+256 全新未拆",
            205_000,
            "杭州",
            "https://gw.alicdn.com/alias.jpg",
            {"description": "别名第一页不应进入原词首屏快照。"},
        ),
    )
    for item_id, title, price_cents, _, _, _ in ignored_items:
        _seed_candidate(
            mcp_context,
            job,
            item_id,
            title=title,
            price_cents=price_cents,
            score=None,
            with_detail=False,
        )
    _seed_search_snapshot_page(
        mcp_context,
        job,
        query_position=1,
        page_number=2,
        raw_item_count=1,
        items=(ignored_items[0],),
    )
    _seed_search_snapshot_page(
        mcp_context,
        job,
        query_position=2,
        page_number=1,
        raw_item_count=1,
        items=(ignored_items[1],),
    )

    before_job = tuple(
        mcp_context.connection.execute(
            "SELECT revision, updated_at, analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()
        or ()
    )
    before_items = tuple(
        tuple(row)
        for row in mcp_context.connection.execute(
            """
            SELECT item_id, relevance, detail_selected, detail_status, score, rank_position
            FROM research_item WHERE job_id = ? ORDER BY item_id
            """,
            (job.job_id,),
        )
    )
    before_navigation = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job.job_id,),
        ).fetchone()[0]
    )

    first_progress = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )
    second_progress = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_progress",
            {"job_id": job.job_id},
        )
    )
    snapshot = cast(dict[str, object], first_progress["first_page_snapshot"])
    top_items = cast(list[dict[str, object]], snapshot["top_items"])

    assert snapshot == second_progress["first_page_snapshot"]
    assert snapshot["ready"] is True
    assert snapshot["keyword"] == request.original_keyword
    assert snapshot["source"] == "network_response"
    assert snapshot["coverage"] == "first_page_only"
    assert snapshot["raw_items"] == 15
    assert snapshot["parsed_items"] == 14
    assert snapshot["retained_items"] == 11
    assert snapshot["excluded_items"] == 3
    assert cast(dict[str, object], snapshot["price_statistics"])["sample_size"] == 11
    assert len(top_items) == 10
    assert top_items[0]["candidate_id"] == "first-best"
    assert top_items[0]["thumbnail_url"] == "https://gw.alicdn.com/first-best.jpg"
    assert top_items[0]["near_new_terms"] == ["99 新"]
    assert top_items[0]["included_gift_terms"] == ["保护壳", "键盘"]
    returned_ids = {str(item["candidate_id"]) for item in top_items}
    assert {
        "first-accessory",
        "first-over-budget",
        "first-defect",
        "ignored-page-two",
        "ignored-alias-page-one",
    }.isdisjoint(returned_ids)
    assert all(
        item["thumbnail_url"] is None or str(item["thumbnail_url"]).startswith("https://gw.alicdn.com/")
        for item in top_items
    )

    after_job = tuple(
        mcp_context.connection.execute(
            "SELECT revision, updated_at, analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()
        or ()
    )
    after_items = tuple(
        tuple(row)
        for row in mcp_context.connection.execute(
            """
            SELECT item_id, relevance, detail_selected, detail_status, score, rank_position
            FROM research_item WHERE job_id = ? ORDER BY item_id
            """,
            (job.job_id,),
        )
    )
    after_navigation = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job.job_id,),
        ).fetchone()[0]
    )
    assert after_job == before_job
    assert after_items == before_items
    assert after_navigation == before_navigation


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
            "availability_requested": False,
            "availability_status": "not_requested",
        },
        {
            "candidate_id": "item-b",
            "rank": 2,
            "seller_requested": True,
            "image_requested": False,
            "seller_status": "pending",
            "image_status": "not_requested",
            "availability_requested": False,
            "availability_status": "not_requested",
        },
    ]
    assert mcp_context.enrichment.calls == [(job.job_id, ("item-a", "item-b"), ("item-a",))]
    assert mcp_context.enrichment.retry_calls == [(False, False)]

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
@pytest.mark.parametrize(
    ("retry_failed", "confirm_retry"),
    [(True, False), (False, True)],
    ids=("request-only", "confirmation-only"),
)
async def test_enrich_candidates_rejects_single_terminal_retry_confirmation(
    mcp_context: McpContext,
    retry_failed: bool,
    confirm_retry: bool,
) -> None:
    job = _new_job(mcp_context, "单边终态修复确认")

    rejected = await mcp_context.server.call_tool(
        "xianyu_enrich_candidates",
        {
            "job_id": job.job_id,
            "seller_candidate_ids": [],
            "retry_failed": retry_failed,
            "confirm_retry": confirm_retry,
        },
    )

    assert _error_payload(rejected)["code"] == "invalid_tool_arguments"
    assert mcp_context.enrichment.calls == []
    assert mcp_context.enrichment.retry_calls == []


@pytest.mark.asyncio
async def test_enrich_candidates_passes_double_terminal_retry_confirmation_to_submitter(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "双确认终态修复透传")
    _seed_candidate(mcp_context, job, "repair-item", title="待修复候选", price_cents=220_000, score=80.0)
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=1)
    await _scan_all_candidates(mcp_context, job.job_id)
    shortlist = {
        "job_id": job.job_id,
        "seller_candidate_ids": ["repair-item"],
        "image_candidate_ids": ["repair-item"],
        "availability_candidate_ids": ["repair-item"],
    }
    _success_payload(await mcp_context.server.call_tool("xianyu_enrich_candidates", shortlist))
    terminal_at = NOW + timedelta(minutes=1)
    mcp_context.connection.execute(
        """
        UPDATE candidate_enrichment
        SET seller_status = 'succeeded', image_status = 'failed',
            availability_status = 'failed', updated_at = ?
        WHERE job_id = ?
        """,
        (_format_time(terminal_at), job.job_id),
    )
    mcp_context.connection.execute(
        """
        UPDATE research_job
        SET state = 'partial', updated_at = ?, finished_at = ?,
            analysis_version = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (
            _format_time(terminal_at),
            _format_time(terminal_at),
            CURRENT_ANALYSIS_VERSION - 1,
            job.job_id,
        ),
    )
    mcp_context.connection.commit()

    repaired = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_enrich_candidates",
            {**shortlist, "retry_failed": True, "confirm_retry": True},
        )
    )

    assert repaired["state"] == "partial"
    assert mcp_context.enrichment.calls == [
        (job.job_id, ("repair-item",), ("repair-item",)),
        (job.job_id, ("repair-item",), ("repair-item",)),
    ]
    assert mcp_context.enrichment.availability_calls == [
        (job.job_id, ("repair-item",)),
        (job.job_id, ("repair-item",)),
    ]
    assert mcp_context.enrichment.retry_calls == [(False, False), (True, True)]
    current = mcp_context.repository.get_job(job.job_id)
    assert current is not None
    assert current.analysis_version == CURRENT_ANALYSIS_VERSION


@pytest.mark.asyncio
async def test_enrich_candidates_accepts_at_most_ten_availability_candidates_from_seller_subset(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "在售刷新短名单")
    candidate_ids = [f"availability-{index:02d}" for index in range(1, 12)]
    for index, candidate_id in enumerate(candidate_ids):
        _seed_candidate(
            mcp_context,
            job,
            candidate_id,
            title=f"候选 {index + 1}",
            price_cents=200_000 + index,
            score=None,
        )
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=len(candidate_ids))
    await _scan_all_candidates(mcp_context, job.job_id)

    over_limit = await mcp_context.server.call_tool(
        "xianyu_enrich_candidates",
        {
            "job_id": job.job_id,
            "seller_candidate_ids": candidate_ids,
            "availability_candidate_ids": candidate_ids,
        },
    )
    assert _error_payload(over_limit)["code"] == "invalid_tool_arguments"

    outside_seller_subset = await mcp_context.server.call_tool(
        "xianyu_enrich_candidates",
        {
            "job_id": job.job_id,
            "seller_candidate_ids": candidate_ids[:10],
            "availability_candidate_ids": [candidate_ids[-1]],
        },
    )
    assert _error_payload(outside_seller_subset)["code"] == "invalid_tool_arguments"

    accepted = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_enrich_candidates",
            {
                "job_id": job.job_id,
                "seller_candidate_ids": candidate_ids[:10],
                "availability_candidate_ids": candidate_ids[:10],
            },
        )
    )
    assert accepted["state"] == "enriching"
    assert mcp_context.enrichment.availability_calls == [(job.job_id, tuple(candidate_ids[:10]))]
    shortlist = cast(list[dict[str, object]], accepted["shortlist"])
    assert all(candidate["availability_requested"] is True for candidate in shortlist)
    assert all(candidate["availability_status"] == "pending" for candidate in shortlist)


@pytest.mark.asyncio
async def test_enrich_candidates_binds_empty_shortlist_after_complete_scan_without_navigation(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "无符合要求的商品")
    _seed_candidate(
        mcp_context,
        job,
        "rejected-by-user",
        title="不满足最终要求",
        price_cents=300_000,
        score=None,
    )
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=1)
    await _scan_all_candidates(mcp_context, job.job_id)
    navigation_count_before = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job.job_id,),
        ).fetchone()[0]
    )

    submitted = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_enrich_candidates",
            {
                "job_id": job.job_id,
                "seller_candidate_ids": [],
                "image_candidate_ids": [],
                "availability_candidate_ids": [],
            },
        )
    )

    assert submitted["state"] == "enriching"
    assert submitted["shortlist"] == []
    assert cast(dict[str, object], submitted["candidate_scan"])["shortlist_bound_at"] is not None
    navigation_count_after = int(
        mcp_context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
            (job.job_id,),
        ).fetchone()[0]
    )
    assert navigation_count_after == navigation_count_before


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
    _seed_candidate(
        mcp_context,
        first_job,
        "unranked-item",
        title="详情成功但不进入当前排名",
        price_cents=110_000,
        score=None,
    )
    _seed_candidate(
        mcp_context,
        first_job,
        "failed-item",
        title="详情失败候选",
        price_cents=120_000,
        score=None,
        with_detail=False,
    )
    evidence_row = mcp_context.connection.execute(
        "SELECT selection_evidence_json FROM research_item WHERE job_id = ? AND item_id = 'unranked-item'",
        (first_job.job_id,),
    ).fetchone()
    assert evidence_row is not None
    evidence = json.loads(str(evidence_row["selection_evidence_json"]))
    evidence.update({"selected": False, "reason": "item_defect", "priority": 100})
    mcp_context.connection.execute(
        """
        UPDATE research_item
        SET detail_selected = 0, detail_selection_reason = 'item_defect',
            detail_priority = 100, selection_evidence_json = ?
        WHERE job_id = ? AND item_id = 'unranked-item'
        """,
        (json.dumps(evidence, ensure_ascii=False, sort_keys=True), first_job.job_id),
    )
    mcp_context.connection.execute(
        "UPDATE research_item SET detail_status = 'failed' WHERE job_id = ? AND item_id = 'failed-item'",
        (first_job.job_id,),
    )
    mcp_context.connection.commit()
    _set_job_state(mcp_context.connection, first_job.job_id, TaskState.COLLECTING_DETAILS)
    _set_job_state(mcp_context.connection, second_job.job_id, TaskState.COLLECTING_DETAILS)

    collecting_progress = _success_payload(
        await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": first_job.job_id})
    )
    unavailable = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {
            "job_id": first_job.job_id,
            "candidate_ids": ["shared-item"],
            "snapshot_revision": collecting_progress["revision"],
        },
    )
    unavailable_error = _error_payload(unavailable)
    assert unavailable_error["code"] == "analysis_not_ready"
    assert unavailable_error["retryable"] is True

    _finish_job_for_analysis(mcp_context, first_job.job_id, item_count=4)
    ResearchAnalyzer(mcp_context.connection).finalize(first_job.job_id, now=NOW + timedelta(hours=1))
    _finish_job_for_analysis(mcp_context, second_job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(second_job.job_id, now=NOW + timedelta(hours=1))

    first_progress = _success_payload(
        await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": first_job.job_id})
    )
    second_progress = _success_payload(
        await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": second_job.job_id})
    )
    first = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": first_job.job_id,
                "candidate_ids": [
                    "shared-item",
                    "failed-item",
                    "unranked-item",
                    "missing-item",
                    "long-item",
                ],
                "snapshot_revision": first_progress["revision"],
            },
        )
    )
    second = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": second_job.job_id,
                "candidate_ids": ["shared-item"],
                "snapshot_revision": second_progress["revision"],
            },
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
    assert first["missing_candidate_ids"] == ["failed-item", "unranked-item", "missing-item"]
    assert second["items"] == []
    assert second["missing_candidate_ids"] == ["shared-item"]
    assert "任务一私有详情证据" not in json.dumps(second, ensure_ascii=False)
    assert "source_url" not in json.dumps(first, ensure_ascii=False)
    _assert_openapi_response("xianyu_get_candidate_details", first)


@pytest.mark.asyncio
async def test_candidate_scan_and_details_expose_selection_signals_comments_and_all_safe_image_urls(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "两阶段候选证据")
    candidate_id = "funnel-evidence-item"
    detail_id = _seed_candidate(
        mcp_context,
        job,
        candidate_id,
        title="小米 Pad 7S Pro 12+256",
        price_cents=238_800,
        score=None,
        description="近乎全新无磕碰，送键盘和保护壳",
    )
    assert detail_id is not None
    profile = mcp_context.repository.ensure_selection_profile(job.job_id, now=NOW)
    selection_evidence = {
        "profile_hash": profile.profile_hash,
        "profile_revision": profile.revision,
        "profile_source": profile.source,
        "classification_policy_version": POLICY_VERSION,
        "selected": True,
        "priority": 0,
        "reason": "relevant_in_budget",
        "evidence": ["relevance=relevant", "price_cents=238800"],
    }
    detail_signals = {
        "profile_hash": profile.profile_hash,
        "profile_revision": profile.revision,
        "profile_source": profile.source,
        "calculation_source": "detail_collection",
        "computed_at": _format_time(NOW),
        "near_new_flags": [{"term": "近乎全新", "evidence": "近乎全新无磕碰"}],
        "condition_flags": [{"term": "95 新", "evidence": "95 新"}],
        "defect_flags": [],
        "accessory_defect_flags": [{"term": "掉漆", "evidence": "键盘有掉漆"}],
        "uncertain_defect_flags": [{"term": "划痕", "evidence": "上面有划痕"}],
        "credit_level": "极好",
        "credit_accepted": True,
        "credit_evidence": "zhima_level=极好",
        "credit_conflict": False,
        "gift_claims": [
            {"term": "键盘", "disposition": "included", "evidence": "送键盘和保护壳"},
            {"term": "保护壳", "disposition": "included", "evidence": "送键盘和保护壳"},
        ],
    }
    mcp_context.connection.execute(
        """
        UPDATE research_item
        SET detail_selected = 1, detail_selection_reason = 'relevant_in_budget',
            detail_priority = 0, selection_evidence_json = ?, detail_signals_json = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (
            json.dumps(selection_evidence, ensure_ascii=False, sort_keys=True),
            json.dumps(detail_signals, ensure_ascii=False, sort_keys=True),
            job.job_id,
            candidate_id,
        ),
    )
    mcp_context.connection.execute(
        """
        UPDATE item_detail
        SET availability_status = 'available', public_comments_json = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (json.dumps(["可以小刀吗？", "支持当面验机"], ensure_ascii=False), job.job_id, candidate_id),
    )
    for position, host in ((1, "gw.alicdn.com"), (2, "img.alicdn.com")):
        mcp_context.connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, collected_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'metadata_only', ?)
            """,
            (
                detail_id,
                job.job_id,
                candidate_id,
                position,
                f"https://{host}/{candidate_id}-{position}.jpg",
                host,
                _format_time(NOW),
            ),
        )
    mcp_context.connection.commit()
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=1)

    page = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 50, "relevance": "all", "order_by": "stable"},
        )
    )
    summary = cast(list[dict[str, object]], page["items"])[0]
    assert summary["selection"] == {
        "detail_selected": True,
        "reason": "relevant_in_budget",
        "priority": 0,
        "profile_hash": profile.profile_hash,
        "profile_revision": profile.revision,
        "profile_source": profile.source,
        "evidence": ["relevance=relevant", "price_cents=238800"],
    }
    signals = cast(dict[str, object], summary["detail_signals"])
    assert signals["profile_hash"] == profile.profile_hash
    assert signals["near_new_flags"] == [{"term": "近乎全新", "evidence": "近乎全新无磕碰"}]
    assert signals["credit_level"] == "极好"
    assert signals["credit_accepted"] is True
    assert signals["accessory_defect_flags"] == [{"term": "掉漆", "evidence": "键盘有掉漆"}]
    assert signals["uncertain_defect_flags"] == [{"term": "划痕", "evidence": "上面有划痕"}]
    assert len(cast(list[object], signals["gift_claims"])) == 2
    assert summary["detail_image_count"] == 2

    result = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": job.job_id,
                "candidate_ids": [candidate_id],
                "snapshot_revision": page["snapshot_revision"],
            },
        )
    )
    detail = cast(list[dict[str, object]], result["items"])[0]
    assert detail["public_comments"] == ["可以小刀吗？", "支持当面验机"]
    assert detail["image_urls"] == [
        f"https://gw.alicdn.com/{candidate_id}-1.jpg",
        f"https://img.alicdn.com/{candidate_id}-2.jpg",
    ]
    assert detail["image_urls_truncated"] is False
    availability = cast(dict[str, object], detail["availability"])
    assert availability["initial_status"] == "available"
    assert availability["refresh_status"] == "not_requested"
    assert availability["status"] == "available"
    _assert_openapi_response("xianyu_get_candidate_details", result)


@pytest.mark.asyncio
async def test_candidate_summaries_extract_bounded_nested_rich_title_and_string_fallback(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "列表 richTitle 说明")
    candidates = (
        ("nested-rich-title", "真实分段列表说明", 238_800),
        ("string-rich-title", "字符串降级列表说明", 239_900),
    )
    for candidate_id, title, price_cents in candidates:
        _seed_candidate(
            mcp_context,
            job,
            candidate_id,
            title=title,
            price_cents=price_cents,
            score=None,
            with_detail=False,
        )

    query_id = mcp_context.repository.get_query_checkpoints(job.job_id)[0].query_id
    page = mcp_context.connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, platform_item_count, source,
            parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 2, 2, 2, 'network_response', '{}', ?)
        """,
        (query_id, hashlib.sha256(b"mcp-rich-title-page").hexdigest(), _format_time(NOW)),
    )
    assert page.lastrowid is not None
    page_id = int(page.lastrowid)
    long_text = "外观完好" * 100
    list_snapshots = {
        "nested-rich-title": {
            "data": {
                "item": {
                    "main": {
                        "exContent": {
                            "richTitle": [
                                {"type": "Text", "data": {"text": " 近乎全新 "}},
                                {"type": "Image", "data": {"text": "图片节点文本不得输出"}},
                                {"type": "Text", "data": {"text": "送原装键盘"}},
                                {"type": "Text", "data": {"text": long_text}},
                            ]
                        }
                    }
                },
                "recommendations": [{"richTitle": [{"type": "Text", "data": {"text": "相关推荐文本不得输出"}}]}],
                "telemetry": {"description": "埋点文本不得输出"},
            }
        },
        "string-rich-title": {
            "data": {
                "item": {
                    "main": {
                        "exContent": {"richTitle": "  仅拆未用   送保护壳  "},
                    }
                }
            }
        },
    }
    for position, (candidate_id, title, price_cents) in enumerate(candidates, start=1):
        snapshot = list_snapshots[candidate_id]
        mcp_context.connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id,
                query_id,
                page_id,
                candidate_id,
                _format_time(NOW),
                position,
                title,
                price_cents,
                hashlib.sha256(f"rich-title:{candidate_id}".encode()).hexdigest(),
                json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
            ),
        )
    mcp_context.connection.commit()
    _prepare_awaiting_analysis(mcp_context, job.job_id, item_count=2)

    responses: dict[str, dict[str, object]] = {}
    for projection in ("summary", "scan"):
        responses[projection] = _success_payload(
            await mcp_context.server.call_tool(
                "xianyu_list_candidates",
                {
                    "job_id": job.job_id,
                    "limit": 50,
                    "relevance": "all",
                    "order_by": "stable",
                    "projection": projection,
                },
            )
        )

    for projection, response in responses.items():
        assert response["projection"] == projection
        summaries = {
            str(summary["candidate_id"]): summary for summary in cast(list[dict[str, object]], response["items"])
        }
        nested_excerpt = cast(str, summaries["nested-rich-title"]["list_excerpt"])
        assert len(nested_excerpt) == 300
        assert nested_excerpt.startswith("近乎全新 送原装键盘 外观完好")
        assert all(
            hidden not in nested_excerpt
            for hidden in ("图片节点文本不得输出", "相关推荐文本不得输出", "埋点文本不得输出")
        )
        assert summaries["string-rich-title"]["list_excerpt"] == "仅拆未用 送保护壳"
        _assert_openapi_response("xianyu_list_candidates", response)

    summary_items = cast(list[dict[str, object]], responses["summary"]["items"])
    assert all(item["score_components"] is None and item["evidence"] is None for item in summary_items)
    scan_items = cast(list[dict[str, object]], responses["scan"]["items"])
    assert all("score_components" not in item and "evidence" not in item for item in scan_items)


@pytest.mark.asyncio
async def test_candidate_details_merge_public_metrics_with_conflict_evidence_and_echo_refresh(
    mcp_context: McpContext,
) -> None:
    job = _new_job(mcp_context, "卖家证据与在售刷新")
    candidate_id = "merged-evidence-item"
    _seed_candidate(
        mcp_context,
        job,
        candidate_id,
        title="刷新前标题",
        price_cents=240_000,
        score=None,
    )
    collected_at = _format_time(NOW)
    profile_collected_at = _format_time(NOW + timedelta(minutes=1))
    checked_at = _format_time(NOW + timedelta(minutes=2))
    seller_id = "seller-merged-evidence"
    mcp_context.connection.execute(
        "INSERT INTO seller(seller_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (seller_id, collected_at, profile_collected_at),
    )
    mcp_context.connection.execute(
        """
        UPDATE item_detail
        SET seller_id = ?, detail_snapshot_json = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (
            seller_id,
            json.dumps(
                {
                    "seller": {
                        "seller_id": seller_id,
                        "display_name": "详情页卖家",
                        "public_metrics": {
                            "zhima_level": "极好",
                        },
                    }
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            job.job_id,
            candidate_id,
        ),
    )
    seller_budget = mcp_context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'seller', ?, ?, 'completed', ?)
        """,
        (f"seller-{job.job_id}", job.job_id, collected_at, collected_at, job.revision),
    )
    assert seller_budget.lastrowid is not None
    seller_attempt = mcp_context.connection.execute(
        """
        INSERT INTO seller_attempt(
            job_id, seller_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (
            job.job_id,
            seller_id,
            int(seller_budget.lastrowid),
            collected_at,
            collected_at,
            profile_collected_at,
        ),
    )
    assert seller_attempt.lastrowid is not None
    mcp_context.connection.execute(
        """
        INSERT INTO seller_snapshot(
            seller_attempt_id, job_id, seller_id, display_name,
            public_metrics_json, collected_at
        ) VALUES (?, ?, ?, '主页卖家', ?, ?)
        """,
        (
            int(seller_attempt.lastrowid),
            job.job_id,
            seller_id,
            json.dumps(
                {"seller_credit_level": "一般", "item_count": 12},
                ensure_ascii=False,
                sort_keys=True,
            ),
            profile_collected_at,
        ),
    )
    mcp_context.connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, availability_requested, availability_status,
            requested_at, updated_at
        ) VALUES (?, ?, 1, 1, 0, 'succeeded', 'not_requested', 1, 'succeeded', ?, ?)
        """,
        (job.job_id, candidate_id, collected_at, checked_at),
    )
    refresh_budget = mcp_context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'detail', ?, ?, 'completed', ?)
        """,
        (f"refresh-{job.job_id}", job.job_id, checked_at, checked_at, job.revision),
    )
    assert refresh_budget.lastrowid is not None
    refresh_attempt = mcp_context.connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (
            job.job_id,
            candidate_id,
            int(refresh_budget.lastrowid),
            checked_at,
            checked_at,
            checked_at,
        ),
    )
    assert refresh_attempt.lastrowid is not None
    mcp_context.connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_attempt_id, job_id, item_id, availability_status,
            checked_at, title, price_cents, source, refresh_snapshot_json
        ) VALUES (?, ?, ?, 'available', ?, '刷新后标题', 238800, 'dom_fallback', '{}')
        """,
        (int(refresh_attempt.lastrowid), job.job_id, candidate_id, checked_at),
    )
    mcp_context.connection.commit()
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    progress = _success_payload(
        await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": job.job_id})
    )
    report = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_report",
            {"job_id": job.job_id, "include_top_candidates": True},
        )
    )
    result = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_candidate_details",
            {
                "job_id": job.job_id,
                "candidate_ids": [candidate_id],
                "snapshot_revision": progress["revision"],
            },
        )
    )
    detail = cast(list[dict[str, object]], result["items"])[0]
    seller = cast(dict[str, object], detail["seller"])
    assert seller["public_metrics"] == {"item_count": 12}
    metric_evidence = cast(dict[str, dict[str, object]], seller["public_metric_evidence"])
    credit_evidence = metric_evidence["public_credit_level"]
    assert credit_evidence["effective_value"] is None
    assert credit_evidence["conflict"] is True
    credit_sources = cast(list[dict[str, object]], credit_evidence["sources"])
    assert [(source["source"], source["source_key"], source["value"]) for source in credit_sources] == [
        ("detail", "zhima_level", "极好"),
        ("seller", "seller_credit_level", "一般"),
    ]
    assert all(source["collected_at"] is not None for source in credit_sources)
    assert detail["title"] == "刷新后标题"
    assert detail["price"] == 2388
    summary = cast(dict[str, object], detail["summary"])
    assert summary["title"] == detail["title"]
    assert summary["price"] == detail["price"]
    assert cast(list[dict[str, object]], report["top_candidates"])[0] == summary
    availability = cast(dict[str, object], detail["availability"])
    assert _parse_time(str(availability.pop("checked_at"))) == _parse_time(checked_at)
    assert _parse_time(str(availability.pop("initial_checked_at"))) == _parse_time(collected_at)
    assert availability == {
        "initial_title": "刷新前标题",
        "initial_price": 2400,
        "initial_status": "unknown",
        "refresh_status": "succeeded",
        "status": "available",
        "refreshed_price": 2388,
        "refreshed_title": "刷新后标题",
    }
    exported = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_export_dataset",
            {"job_id": job.job_id, "format": "jsonl", "include_excluded": True},
        )
    )
    records = tuple(json.loads(line) for line in Path(str(exported["path"])).read_text(encoding="utf-8").splitlines())
    exported_candidate = next(
        record
        for record in records
        if record.get("record_type") == "candidate" and record.get("item_id") == candidate_id
    )
    assert exported_candidate["schema_version"] == 5
    assert exported_candidate["title"] == "刷新后标题"
    assert exported_candidate["price_cents"] == 238_800
    assert exported_candidate["initial_title"] == "刷新前标题"
    assert exported_candidate["initial_price_cents"] == 240_000


@pytest.mark.asyncio
async def test_candidate_page_keeps_effective_refresh_values_after_price_hard_exclusion(
    mcp_context: McpContext,
) -> None:
    job = mcp_context.repository.create_or_reuse_job(
        ResearchRequest(original_keyword="刷新涨价硬筛"),
        selection_profile=SelectionProfile.from_explicit(max_price_cents=250_000),
        now=NOW,
    ).job
    candidate_id = "refresh-price-excluded"
    _seed_candidate(
        mcp_context,
        job,
        candidate_id,
        title="刷新涨价硬筛 初次 2400 标题",
        price_cents=240_000,
        score=None,
    )
    timestamp = _format_time(NOW + timedelta(minutes=2))
    mcp_context.connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, availability_requested, availability_status,
            requested_at, updated_at
        ) VALUES (?, ?, 1, 1, 0, 'succeeded', 'not_requested', 1, 'succeeded', ?, ?)
        """,
        (job.job_id, candidate_id, timestamp, timestamp),
    )
    budget = mcp_context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision
        ) VALUES (?, ?, 'detail', ?, ?, 'completed', ?)
        """,
        (f"refresh-{job.job_id}", job.job_id, timestamp, timestamp, job.revision),
    )
    assert budget.lastrowid is not None
    attempt = mcp_context.connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job.job_id, candidate_id, int(budget.lastrowid), timestamp, timestamp, timestamp),
    )
    assert attempt.lastrowid is not None
    mcp_context.connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_attempt_id, job_id, item_id, availability_status,
            checked_at, title, price_cents, source, refresh_snapshot_json
        ) VALUES (?, ?, ?, 'available', ?, '刷新涨价硬筛 刷新后 3000 标题', 300000,
                  'network_response', '{"availability_status":"available"}')
        """,
        (int(attempt.lastrowid), job.job_id, candidate_id, timestamp),
    )
    mcp_context.connection.commit()
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))

    candidates = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_list_candidates",
            {"job_id": job.job_id, "limit": 50, "order_by": "stable", "projection": "summary"},
        )
    )
    report = _success_payload(
        await mcp_context.server.call_tool(
            "xianyu_get_research_report",
            {"job_id": job.job_id, "include_top_candidates": True},
        )
    )

    item = cast(list[dict[str, object]], candidates["items"])[0]
    assert item["candidate_id"] == candidate_id
    assert item["title"] == "刷新涨价硬筛 刷新后 3000 标题"
    assert item["price"] == 3000
    assert item["score"] is None and item["rank_position"] is None
    assert cast(list[dict[str, object]], report["top_candidates"]) == []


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
                {
                    "job_id": job.job_id,
                    "candidate_ids": ["resumable-item"],
                    "snapshot_revision": progress["revision"],
                },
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

    progress = _success_payload(
        await mcp_context.server.call_tool("xianyu_get_research_progress", {"job_id": job.job_id})
    )
    result = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {
            "job_id": job.job_id,
            "candidate_ids": candidate_ids,
            "snapshot_revision": progress["revision"],
        },
    )
    payload = _success_payload(result)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(cast(list[object], payload["items"])) == 10
    assert len(encoded) <= MAX_TOOL_JSON_BYTES

    rejected = await mcp_context.server.call_tool(
        "xianyu_get_candidate_details",
        {
            "job_id": job.job_id,
            "candidate_ids": [f"candidate-{index}" for index in range(11)],
            "snapshot_revision": progress["revision"],
        },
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
    assert report["analysis_version"] == CURRENT_ANALYSIS_VERSION == 6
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
async def test_report_rejects_cross_connection_revision_change_without_mixing_snapshots(
    mcp_context: McpContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _new_job(mcp_context, "并发报告快照")
    _seed_candidate(mcp_context, job, "report-race", title="旧报告标题", price_cents=100_000, score=None)
    _finish_job_for_analysis(mcp_context, job.job_id, item_count=1)
    ResearchAnalyzer(mcp_context.connection).finalize(job.job_id, now=NOW + timedelta(hours=1))
    baseline = mcp_context.repository.get_job(job.job_id)
    assert baseline is not None
    database_path = Path(str(mcp_context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    writer = open_database(database_path)
    service = cast(Any, mcp_context.service)
    original_report = service._report
    changed = False

    def commit_during_report(
        report: object,
        *,
        job: object,
        include_top_candidates: bool,
    ) -> object:
        nonlocal changed
        if not changed:
            changed = True
            writer.execute(
                "UPDATE item_detail SET title = '新报告标题' WHERE job_id = ? AND item_id = 'report-race'",
                (baseline.job_id,),
            )
            writer.execute(
                """
                UPDATE research_job
                SET updated_at = ?, revision = revision + 1
                WHERE job_id = ?
                """,
                (_format_time(NOW + timedelta(hours=2)), baseline.job_id),
            )
            writer.commit()
        return original_report(report, job=job, include_top_candidates=include_top_candidates)

    monkeypatch.setattr(service, "_report", commit_during_report)
    try:
        result = await mcp_context.server.call_tool(
            "xianyu_get_research_report",
            {"job_id": job.job_id, "include_top_candidates": True},
        )
    finally:
        writer.close()

    error = _error_payload(result)
    assert error["code"] == "report_snapshot_changed"
    assert error["retryable"] is True
    assert "ValidationError" not in json.dumps(error, ensure_ascii=False)
    current = mcp_context.repository.get_job(job.job_id)
    assert current is not None and current.revision == baseline.revision + 1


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
        selection_profile=SelectionProfile.from_explicit(
            condition_terms=("95 新",),
            gift_terms=("键盘", "触控笔", "保护壳"),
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
        description="个人自用整机，95 新，原盒齐全；送键盘；送保护壳；保护壳加 50 元可带；触控笔加 100 元。",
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
    components = {
        str(component["name"]): component for component in cast(list[dict[str, object]], candidate["score_components"])
    }
    assert components["included_gifts"]["raw_value"] == 1.5
    assert "付费、单卖或不确定" in cast(str, components["included_gifts"]["reason"])
    signals = cast(dict[str, object], candidate["detail_signals"])
    assert {
        (str(claim["term"]), str(claim["disposition"]))
        for claim in cast(list[dict[str, object]], signals["gift_claims"])
    } == {
        ("键盘", "included"),
        ("保护壳", "included"),
        ("保护壳", "add_on"),
        ("触控笔", "add_on"),
    }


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
    profile = context.repository.ensure_selection_profile(job.job_id, now=observed_at)
    request = context.repository.get_research_request(job.job_id)
    product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
    list_candidate = ParsedSearchItem(
        item_id=item_id,
        title=title,
        price_cents=price_cents,
        original_price_cents=price_cents + 10_000,
        region=None,
        thumbnail_url=None,
        raw_position=minute + 1,
        first_position=minute + 1,
        list_snapshot={"item_id": item_id, "title": title, "price_cents": price_cents},
    )
    selection = evaluate_list_candidate(
        list_candidate,
        "relevant",
        profile.profile,
        product_context=product_context,
    )
    signals = extract_detail_signals(
        title,
        description,
        "95 新",
        None,
        profile.profile,
        product_context=product_context,
    )
    selection_evidence = {
        "profile_hash": profile.profile_hash,
        "profile_revision": profile.revision,
        "profile_source": profile.source,
        "classification_policy_version": POLICY_VERSION,
        "selected": selection.selected,
        "priority": int(selection.priority),
        "reason": selection.reason,
        "evidence": list(selection.evidence),
    }
    detail_signals = serialize_detail_signals(
        signals,
        profile=profile.profile,
        profile_revision=profile.revision,
        profile_source=profile.source,
        calculation_source="detail_capture",
        computed_at=timestamp,
    )
    context.connection.execute(
        """
        UPDATE research_item
        SET detail_selected = ?, detail_selection_reason = ?, detail_priority = ?,
            selection_evidence_json = ?, detail_signals_json = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (
            int(selection.selected),
            selection.reason,
            int(selection.priority),
            json.dumps(selection_evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(detail_signals, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            job.job_id,
            item_id,
        ),
    )
    context.connection.commit()
    return int(detail.lastrowid)


def _seed_search_snapshot_page(
    context: McpContext,
    job: JobRecord,
    *,
    query_position: int,
    page_number: int,
    raw_item_count: int,
    items: Sequence[tuple[str, str, int, str | None, str | None, Mapping[str, object]]],
) -> None:
    query = next(
        checkpoint
        for checkpoint in context.repository.get_query_checkpoints(job.job_id)
        if checkpoint.position == query_position
    )
    fingerprint = hashlib.sha256(f"first-page:{job.job_id}:{query_position}:{page_number}".encode()).hexdigest()
    page = context.connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, platform_item_count, source,
            parsed_snapshot_json, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'network_response', '{}', ?)
        """,
        (
            query.query_id,
            page_number,
            fingerprint,
            raw_item_count,
            len(items),
            raw_item_count,
            _format_time(NOW + timedelta(minutes=page_number - 1)),
        ),
    )
    assert page.lastrowid is not None
    page_id = int(page.lastrowid)
    for position, (item_id, title, price_cents, region, thumbnail_url, snapshot) in enumerate(items, start=1):
        context.connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, original_price_cents, region, thumbnail_url,
                content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id,
                query.query_id,
                page_id,
                item_id,
                _format_time(NOW + timedelta(minutes=page_number - 1)),
                position,
                title,
                price_cents,
                price_cents + 10_000,
                region,
                thumbnail_url,
                hashlib.sha256(f"{fingerprint}:{item_id}".encode()).hexdigest(),
                json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
            ),
        )
    context.connection.commit()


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
