from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from mcp.types import CallToolResult, TextContent
from PIL import Image

from scripts import audit_installed_plugin as audit
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.enrichment import HttpxImageFetcher
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.storage import initialize_database


class RecordingGuard:
    """记录图片 canary 是否严格执行一次 begin/finish 或 trip。"""

    def __init__(self) -> None:
        self.events: list[object] = []

    def begin(self) -> None:
        self.events.append("begin")

    def finish(self) -> None:
        self.events.append("finish")

    def trip_risk(self, status_code: int) -> None:
        self.events.append(("trip", status_code))


class OneShotAsyncStream(httpx.AsyncByteStream):
    """向生产流式读取器提供一次未经预消费的响应正文。"""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._body

    async def aclose(self) -> None:
        return None


def test_extract_success_payload_reads_direct_structured_object() -> None:
    payload = {"login_state": "logged_in", "risk_paused": False}
    result = _success_result(payload)

    assert audit.extract_success_payload(result) == payload


def test_extract_success_payload_rejects_obsolete_ok_data_envelope() -> None:
    result = _success_result({"ok": True, "data": {}})

    with pytest.raises(audit.AuditError, match="ok/data"):
        audit.extract_success_payload(result)


def test_extract_success_payload_rejects_mismatched_or_sensitive_text_content() -> None:
    payload = {"login_state": "logged_in", "risk_paused": False}
    mismatch = CallToolResult(
        content=[TextContent(type="text", text=json.dumps({"login_state": "logged_out"}))],
        structuredContent=payload,
        isError=False,
    )
    sensitive = CallToolResult(
        content=[TextContent(type="text", text='{"access_token":"private-value"}')],
        structuredContent={"access_token": "private-value"},
        isError=False,
    )

    with pytest.raises(audit.AuditError, match="不一致"):
        audit.extract_success_payload(mismatch)
    with pytest.raises(audit.AuditError, match="凭据"):
        audit.extract_success_payload(sensitive)


@pytest.mark.parametrize(
    "stderr_text",
    [
        '{"token": "private-value"}',
        '"Authorization": "Bearer private-value"',
        "Set-Cookie: private=value",
        "access_token=private-value",
    ],
)
def test_validate_audit_stderr_rejects_common_sensitive_formats(stderr_text: str) -> None:
    with pytest.raises(audit.AuditError, match="疑似凭据"):
        audit.validate_audit_stderr(stderr_text)


def test_validate_mcp_payloads_requires_exact_manifest_and_closed_scan() -> None:
    expectation = _expectation()
    status = {"login_state": "logged_in", "risk_paused": False, "active_job_count": 0}
    report = _report(expectation)

    audit.validate_mcp_payloads(audit.EXPECTED_TOOL_NAMES, status, report, expectation)

    with pytest.raises(audit.AuditError, match="工具清单"):
        audit.validate_mcp_payloads((*audit.EXPECTED_TOOL_NAMES, "unexpected"), status, report, expectation)
    with pytest.raises(audit.AuditError, match="没有闭合"):
        audit.validate_mcp_payloads(
            audit.EXPECTED_TOOL_NAMES,
            status,
            {**report, "candidate_scan": {"complete": True, "processed_unique": 539, "expected_total": 540}},
            expectation,
        )


@pytest.mark.asyncio
async def test_fetch_image_canary_performs_one_https_request_and_cleans_metadata() -> None:
    requests: list[httpx.Request] = []
    source_body = _jpeg_bytes(comment=b"source-comment")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "image/jpeg", "content-length": str(len(source_body))},
            stream=OneShotAsyncStream(source_body),
            request=request,
        )

    guard = RecordingGuard()
    source_url = "https://img.alicdn.com/bao/uploaded/canary.jpg"
    capture, sanitized = await audit.fetch_image_canary(
        source_url,
        guard=guard,
        fetcher=HttpxImageFetcher(transport=httpx.MockTransport(handler)),
    )

    assert guard.events == ["begin", "finish"]
    assert len(requests) == 1
    assert requests[0].url == source_url
    assert requests[0].headers["accept-encoding"] == "identity"
    assert "cookie" not in requests[0].headers
    assert "authorization" not in requests[0].headers
    audit.validate_sanitized_image(source_url, capture, sanitized)
    with Image.open(io.BytesIO(sanitized.body)) as decoded:
        assert decoded.getexif() == {}
        assert "comment" not in decoded.info


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 429])
async def test_fetch_image_canary_persists_risk_path_without_retry(status_code: int) -> None:
    request_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(
            status_code,
            headers={"location": "https://img.alicdn.com/challenge"},
            request=request,
        )

    guard = RecordingGuard()
    with pytest.raises(audit.AuditError, match="已持久暂停且未重试"):
        await audit.fetch_image_canary(
            "https://img.alicdn.com/bao/uploaded/risk.jpg",
            guard=guard,
            fetcher=HttpxImageFetcher(transport=httpx.MockTransport(handler)),
        )

    assert request_count == 1
    assert guard.events == ["begin", ("trip", status_code)]


@pytest.mark.parametrize(("status_code", "event_kind"), [(403, "http_403"), (429, "http_429")])
def test_production_image_guard_persists_global_pause_and_releases_slot(
    tmp_path: Path,
    status_code: int,
    event_kind: str,
) -> None:
    database_path = tmp_path / "data" / "research.sqlite3"
    database_path.parent.mkdir()
    initialize_database(database_path).close()
    guard = audit.ProductionImageCanaryGuard(database_path)

    guard.begin()
    guard.trip_risk(status_code)
    guard.close()

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        risk = connection.execute("SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1").fetchone()
        event = connection.execute("SELECT event_kind, job_id FROM risk_event").fetchone()
        gate = connection.execute(
            "SELECT active_operation_id, active_operation_kind FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert risk is not None and (int(risk["paused"]), str(risk["reason_code"])) == (1, event_kind)
    assert event is not None and (str(event["event_kind"]), event["job_id"]) == (event_kind, None)
    assert gate is not None and (gate["active_operation_id"], gate["active_operation_kind"]) == (None, None)


def test_assert_snapshot_unchanged_reports_exact_changed_fields() -> None:
    before = audit.DatabaseSnapshot(
        job_digest="job",
        target_dataset_digest="dataset",
        budget_digest="budget",
        risk_digest="risk",
        risk_event_digest="events",
        platform_gate_digest="gate",
        image_row_digest="image",
        enrichment_row_digest="candidate",
        image_files_digest="files",
        navigation_counts=(21, 309, 10, 340),
    )

    audit.assert_snapshot_unchanged(before, before)
    with pytest.raises(audit.AuditError, match="budget_digest, navigation_counts"):
        audit.assert_snapshot_unchanged(
            before,
            replace(before, budget_digest="changed", navigation_counts=(21, 310, 10, 341)),
        )


def test_target_dataset_digest_includes_terminal_repair_ledger_and_targets() -> None:
    query_names = {name for name, _ in audit.TARGET_DATASET_QUERIES}

    assert {"terminal_enrichment_repair", "terminal_enrichment_repair_target"} <= query_names


def test_database_snapshot_covers_target_dataset_but_allows_gate_timestamp(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    try:
        job = (
            ResearchRepository(connection)
            .create_or_reuse_job(
                ResearchRequest(original_keyword="小米pad7S Pro 12+256"),
                now=datetime(2026, 7, 15, 6, 0, tzinfo=UTC),
            )
            .job
        )
    finally:
        connection.close()

    before = audit.collect_database_snapshot(config.paths, job.job_id)
    connection = sqlite3.connect(config.paths.database_path)
    try:
        connection.execute(
            "UPDATE platform_gate SET updated_at = ? WHERE singleton_id = 1",
            ("2026-07-15T06:01:00.000Z",),
        )
        connection.commit()
    finally:
        connection.close()
    after_gate_timestamp = audit.collect_database_snapshot(config.paths, job.job_id)
    audit.assert_snapshot_unchanged(before, after_gate_timestamp)

    connection = sqlite3.connect(config.paths.database_path)
    try:
        connection.execute(
            """
            INSERT INTO terminal_enrichment_repair(
                job_id, repair_key, source_state, source_finished_at,
                source_coverage_state, source_coverage_conclusion,
                source_revision, source_analysis_version, started_at
            ) VALUES (?, 'audit-test-repair', 'partial', ?, 'partial', ?, 0, 5, ?)
            """,
            (
                job.job_id,
                "2026-07-15T05:59:00.000Z",
                "审计测试原部分覆盖结论",
                "2026-07-15T06:02:00.000Z",
            ),
        )
        connection.commit()
    finally:
        connection.close()
    after_dataset_change = audit.collect_database_snapshot(config.paths, job.job_id)
    with pytest.raises(audit.AuditError, match="target_dataset_digest"):
        audit.assert_snapshot_unchanged(before, after_dataset_change)


def test_row_to_json_pairs_sqlite_columns_with_values() -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute("SELECT 'alpha' AS label, 2 AS count, NULL AS missing").fetchone()
    finally:
        connection.close()

    assert row is not None
    assert audit.row_to_json(row) == {"label": "alpha", "count": 2, "missing": None}


def test_platform_gate_activity_uses_fixed_column_names() -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        idle = connection.execute(
            """
            SELECT 0 AS login_paused, NULL AS active_operation_id,
                   NULL AS active_operation_kind, NULL AS active_operation_phase,
                   NULL AS active_job_id
            """
        ).fetchone()
        active = connection.execute(
            """
            SELECT 0 AS login_paused, 'audit-op' AS active_operation_id,
                   'login' AS active_operation_kind, 'platform_called' AS active_operation_phase,
                   NULL AS active_job_id
            """
        ).fetchone()
    finally:
        connection.close()

    assert idle is not None and audit.platform_gate_has_active_operation(idle) is False
    assert active is not None and audit.platform_gate_has_active_operation(active) is True


def test_load_validated_launcher_rejects_protocol_polluting_command(tmp_path: Path) -> None:
    config_path = tmp_path / ".mcp.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "xianyu-shopping-assistant": {
                        "command": "powershell.exe",
                        "args": [
                            "-NoLogo",
                            "-NoProfile",
                            "-NonInteractive",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            "./scripts/start-mcp.ps1",
                        ],
                        "cwd": ".",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    command, arguments, working_directory = audit.load_validated_launcher(tmp_path)
    assert command == "powershell.exe"
    assert arguments[0] == "-NoLogo"
    assert working_directory == tmp_path

    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["mcpServers"]["xianyu-shopping-assistant"]["args"].remove("-NoLogo")
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(audit.AuditError, match="启动命令"):
        audit.load_validated_launcher(tmp_path)


def _expectation() -> audit.AuditExpectation:
    return audit.AuditExpectation(
        job_id="4" * 32,
        state="partial",
        unique_items=540,
        search_navigation=21,
        detail_navigation=309,
        seller_navigation=10,
    )


def _success_result(payload: Mapping[str, object]) -> CallToolResult:
    normalized = dict(payload)
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
        ],
        structuredContent=normalized,
        isError=False,
    )


def _report(expectation: audit.AuditExpectation) -> dict[str, object]:
    return {
        "job_id": expectation.job_id,
        "state": expectation.state,
        "counts": {"unique_items": expectation.unique_items},
        "platform_navigation_counts": expectation.navigation_counts,
        "candidate_scan": {
            "complete": True,
            "processed_unique": expectation.unique_items,
            "expected_total": expectation.unique_items,
        },
    }


def _jpeg_bytes(*, comment: bytes) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (32, 24), (20, 40, 60)).save(output, format="JPEG", comment=comment)
    return output.getvalue()
