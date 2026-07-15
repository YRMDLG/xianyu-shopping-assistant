from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Final, Protocol, TextIO, cast
from urllib.parse import urlsplit
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent
from PIL import Image

from xianyu_shopping_assistant.config import (
    ALLOWED_IMAGE_HOSTS,
    DEFAULT_SAFETY_POLICY,
    RuntimePaths,
    load_config,
    normalize_allowed_image_url,
)
from xianyu_shopping_assistant.doctor import DoctorError, assert_lifecycle_idle, diagnose_database
from xianyu_shopping_assistant.enrichment import (
    HttpxImageFetcher,
    ImageFetchCapture,
    ImageFetcher,
    ImageRiskError,
    SanitizedImage,
    sanitize_image_capture,
)
from xianyu_shopping_assistant.logging import REDACTED_TEXT, redact_text
from xianyu_shopping_assistant.safety import RiskKind, RiskSignal, SafetyRepository
from xianyu_shopping_assistant.storage import LATEST_SCHEMA_VERSION, open_database

JOB_ID_PATTERN: Final = re.compile(r"[0-9a-f]{32}\Z")
EXPECTED_TOOL_NAMES: Final = (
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
TERMINAL_STATES: Final = ("completed", "partial", "failed", "cancelled")
FORBIDDEN_STDERR_PATTERN: Final = re.compile(r"(?i)(traceback|transport closed|json parse|windows powershell)")
FORBIDDEN_IMAGE_METADATA: Final = frozenset({"exif", "icc_profile", "xmp", "comment"})
ACTIVE_GATE_COLUMNS: Final = (
    "active_operation_id",
    "active_operation_kind",
    "active_operation_phase",
    "active_job_id",
)
TARGET_DATASET_QUERIES: Final = (
    ("query_variant", "SELECT * FROM query_variant WHERE job_id = ? ORDER BY query_id"),
    (
        "search_page",
        "SELECT page.* FROM search_page AS page "
        "JOIN query_variant AS query ON query.query_id = page.query_id "
        "WHERE query.job_id = ? ORDER BY page.page_id",
    ),
    (
        "catalog_item",
        "SELECT catalog.* FROM catalog_item AS catalog "
        "JOIN research_item AS item ON item.item_id = catalog.item_id "
        "WHERE item.job_id = ? ORDER BY catalog.item_id",
    ),
    ("item_snapshot", "SELECT * FROM item_snapshot WHERE job_id = ? ORDER BY snapshot_id"),
    ("query_item", "SELECT * FROM query_item WHERE job_id = ? ORDER BY query_id, item_id"),
    ("research_item", "SELECT * FROM research_item WHERE job_id = ? ORDER BY item_id"),
    (
        "candidate_enrichment",
        "SELECT * FROM candidate_enrichment WHERE job_id = ? ORDER BY item_id",
    ),
    ("candidate_scan", "SELECT * FROM candidate_scan WHERE job_id = ?"),
    ("candidate_scan_item", "SELECT * FROM candidate_scan_item WHERE job_id = ? ORDER BY ordinal"),
    ("detail_attempt", "SELECT * FROM detail_attempt WHERE job_id = ? ORDER BY attempt_id"),
    ("item_detail", "SELECT * FROM item_detail WHERE job_id = ? ORDER BY detail_id"),
    ("item_image", "SELECT * FROM item_image WHERE job_id = ? ORDER BY image_id"),
    (
        "seller",
        "SELECT DISTINCT seller.* FROM seller "
        "JOIN item_detail AS detail ON detail.seller_id = seller.seller_id "
        "WHERE detail.job_id = ? ORDER BY seller.seller_id",
    ),
    ("seller_attempt", "SELECT * FROM seller_attempt WHERE job_id = ? ORDER BY seller_attempt_id"),
    (
        "seller_snapshot",
        "SELECT * FROM seller_snapshot WHERE job_id = ? ORDER BY seller_snapshot_id",
    ),
    (
        "shortlist_refresh_attempt",
        "SELECT * FROM shortlist_refresh_attempt WHERE job_id = ? ORDER BY refresh_attempt_id",
    ),
    (
        "shortlist_refresh_snapshot",
        "SELECT * FROM shortlist_refresh_snapshot WHERE job_id = ? ORDER BY refresh_snapshot_id",
    ),
    (
        "terminal_enrichment_repair",
        "SELECT * FROM terminal_enrichment_repair WHERE job_id = ? ORDER BY repair_key",
    ),
    (
        "terminal_enrichment_repair_target",
        "SELECT * FROM terminal_enrichment_repair_target WHERE job_id = ? ORDER BY repair_target_id",
    ),
    ("selection_profile", "SELECT * FROM selection_profile WHERE job_id = ? ORDER BY revision"),
    ("export_record", "SELECT * FROM export_record WHERE job_id = ? ORDER BY export_id"),
)


class AuditError(RuntimeError):
    """表示最终安装副本没有满足可重复的安全验收条件。"""


@dataclass(frozen=True, slots=True)
class AuditExpectation:
    """安装版终态报告必须匹配的固定证据。"""

    job_id: str
    state: str
    unique_items: int
    search_navigation: int
    detail_navigation: int
    seller_navigation: int

    @property
    def navigation_counts(self) -> dict[str, int]:
        """返回工具报告使用的精确导航计数对象。"""
        total = self.search_navigation + self.detail_navigation + self.seller_navigation
        return {
            "search": self.search_navigation,
            "detail": self.detail_navigation,
            "seller": self.seller_navigation,
            "total": total,
        }


@dataclass(frozen=True, slots=True)
class DatabaseSnapshot:
    """只包含验证不变量的数据库和图片目录摘要。"""

    job_digest: str
    target_dataset_digest: str
    budget_digest: str
    risk_digest: str
    risk_event_digest: str
    platform_gate_digest: str
    image_row_digest: str | None
    enrichment_row_digest: str | None
    image_files_digest: str
    navigation_counts: tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class ImageCanaryResult:
    """不包含来源 URL 或原始图片内容的 canary 摘要。"""

    image_id: int
    source_host: str
    source_bytes: int
    sanitized_bytes: int
    width: int
    height: int
    sha256: str


class ImageCanaryGuard(Protocol):
    """单次静态图片审计所需的最小持久安全闸门。"""

    def begin(self) -> None:
        """占用全局无预算单飞槽。"""
        ...

    def finish(self) -> None:
        """成功或普通失败后释放单飞槽。"""
        ...

    def trip_risk(self, status_code: int) -> None:
        """对 403/429 持久暂停并释放单飞槽。"""
        ...


class ProductionImageCanaryGuard:
    """复用登录形态的无预算单飞槽保护终态图片 canary。"""

    def __init__(self, database_path: Path) -> None:
        self._connection = open_database(database_path)
        if int(self._connection.execute("PRAGMA user_version").fetchone()[0]) != LATEST_SCHEMA_VERSION:
            self._connection.close()
            raise AuditError("安装运行时与数据库 schema 版本不一致。")
        self._safety = SafetyRepository(self._connection)
        self._operation_id = f"installed-image-canary-{uuid4().hex}"
        self._active = False

    def begin(self) -> None:
        """占用既有 login 形态的无预算单飞槽。"""
        self._safety.begin_login_call(self._operation_id)
        self._active = True

    def finish(self) -> None:
        """释放 canary 单飞槽，但不修改登录或风险状态。"""
        if self._active:
            self._safety.abort_login_call(self._operation_id)
            self._active = False

    def trip_risk(self, status_code: int) -> None:
        """把 CDN 403/429 转成既有全局持久风险暂停。"""
        if not self._active:
            raise AuditError("图片 canary 尚未取得安全单飞槽。")
        kind = RiskKind.HTTP_403 if status_code == 403 else RiskKind.HTTP_429
        self._safety.trip_login_risk(
            self._operation_id,
            RiskSignal(kind=kind, http_status=status_code),
        )
        self._active = False

    def close(self) -> None:
        """关闭数据库连接；活动槽位不会被静默清除。"""
        self._connection.close()


def extract_success_payload(result: CallToolResult) -> dict[str, object]:
    """读取 MCP SDK 的直接业务对象，不接受旧的 ok/data 假设。"""
    if result.isError is True or not isinstance(result.structuredContent, dict):
        raise AuditError("MCP 工具没有返回结构化成功对象。")
    payload = cast(dict[str, object], result.structuredContent)
    if set(payload) == {"ok", "data"}:
        raise AuditError("MCP 工具意外返回了旧式 ok/data 包装。")
    if len(result.content) != 1 or not isinstance(result.content[0], TextContent):
        raise AuditError("MCP 工具正文不是唯一 JSON 文本。")
    text = result.content[0].text
    try:
        text_payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        raise AuditError("MCP 工具正文不是合法 JSON。") from None
    if text_payload != payload:
        raise AuditError("MCP 工具正文与结构化对象不一致。")
    if contains_sensitive_assignment(text):
        raise AuditError("MCP 工具正文包含疑似凭据字段。")
    return payload


def contains_sensitive_assignment(text: str) -> bool:
    """复用生产脱敏器检测长文本中的敏感赋值，不受日志截断影响。"""
    if not text:
        return False
    window_size = 2_000
    step = 1_000
    for start in range(0, len(text), step):
        window = text[start : start + window_size]
        if REDACTED_TEXT in redact_text(window):
            return True
    return False


def validate_audit_stderr(stderr_text: str) -> None:
    """拒绝协议污染、启动失败和任何常见格式的敏感赋值。"""
    if FORBIDDEN_STDERR_PATTERN.search(stderr_text) or contains_sensitive_assignment(stderr_text):
        raise AuditError("已安装 MCP stderr 含启动失败、协议污染或疑似凭据键。")


def validate_mcp_payloads(
    tool_names: Sequence[str],
    status: Mapping[str, object],
    report: Mapping[str, object],
    expectation: AuditExpectation,
) -> None:
    """验证工具白名单、登录状态和完整终态报告证据。"""
    if tuple(tool_names) != EXPECTED_TOOL_NAMES:
        raise AuditError("已安装 MCP 发布的工具清单与 12 个只读白名单不一致。")
    if status.get("login_state") != "logged_in" or status.get("risk_paused") is not False:
        raise AuditError("已安装 MCP 当前未登录或处于风险暂停。")
    if status.get("active_job_count") != 0:
        raise AuditError("存在非终态研究任务，拒绝把 MCP 冒烟当作只读验收。")
    if report.get("job_id") != expectation.job_id or report.get("state") != expectation.state:
        raise AuditError("MCP 终态报告的任务或状态与预期不一致。")
    counts_value = report.get("counts")
    navigation = report.get("platform_navigation_counts")
    scan_value = report.get("candidate_scan")
    if not isinstance(counts_value, dict):
        raise AuditError("MCP 终态报告的去重商品数不一致。")
    counts = cast(dict[str, object], counts_value)
    if counts.get("unique_items") != expectation.unique_items:
        raise AuditError("MCP 终态报告的去重商品数不一致。")
    if navigation != expectation.navigation_counts:
        raise AuditError("MCP 终态报告的平台导航计数不一致。")
    if not isinstance(scan_value, dict):
        raise AuditError("MCP 终态报告缺少完整候选扫描证明。")
    scan = cast(dict[str, object], scan_value)
    if scan.get("complete") is not True:
        raise AuditError("MCP 终态报告缺少完整候选扫描证明。")
    if (
        scan.get("processed_unique") != expectation.unique_items
        or scan.get("expected_total") != expectation.unique_items
    ):
        raise AuditError("MCP 候选扫描证明没有闭合到完整商品数。")


async def fetch_image_canary(
    source_url: str,
    *,
    guard: ImageCanaryGuard,
    fetcher: ImageFetcher,
) -> tuple[ImageFetchCapture, SanitizedImage]:
    """在持久单飞保护下只请求并净化一张图片，绝不重试。"""
    guard.begin()
    try:
        capture = await fetcher.fetch(source_url)
        sanitized = sanitize_image_capture(source_url, capture)
    except ImageRiskError as error:
        guard.trip_risk(error.status_code)
        raise AuditError("图片 CDN 返回 403/429，已持久暂停且未重试。") from None
    except Exception:
        guard.finish()
        raise
    else:
        guard.finish()
        return capture, sanitized


def validate_sanitized_image(
    source_url: str,
    capture: ImageFetchCapture,
    sanitized: SanitizedImage,
) -> None:
    """复核生产净化结果的大小、摘要、像素和元数据不变量。"""
    parsed = urlsplit(source_url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_IMAGE_HOSTS:
        raise AuditError("图片 canary 没有使用精确白名单 HTTPS 地址。")
    if capture.status_code != 200 or capture.final_url != source_url or capture.redirect_url is not None:
        raise AuditError("图片响应状态、最终地址或重定向不符合固定策略。")
    if len(capture.body) > DEFAULT_SAFETY_POLICY.max_image_bytes:
        raise AuditError("图片响应超过固定 5 MiB 上限。")
    if (
        sanitized.mime_type != "image/jpeg"
        or len(sanitized.body) > DEFAULT_SAFETY_POLICY.max_image_bytes
        or hashlib.sha256(sanitized.body).hexdigest() != sanitized.sha256
    ):
        raise AuditError("净化图片的格式、大小或 SHA-256 不一致。")
    if max(sanitized.width, sanitized.height) > DEFAULT_SAFETY_POLICY.max_image_edge_pixels:
        raise AuditError("净化图片最长边超过 1600 像素。")
    with Image.open(io.BytesIO(sanitized.body)) as decoded:
        if decoded.format != "JPEG" or decoded.mode != "RGB" or decoded.size != (sanitized.width, sanitized.height):
            raise AuditError("净化图片不是预期的单帧 RGB JPEG。")
        if int(getattr(decoded, "n_frames", 1)) != 1 or decoded.getexif():
            raise AuditError("净化图片仍包含多帧或 EXIF 元数据。")
        if FORBIDDEN_IMAGE_METADATA.intersection(decoded.info):
            raise AuditError("净化图片仍包含 ICC、XMP 或注释元数据。")


async def run_installed_mcp_audit(expectation: AuditExpectation, paths: RuntimePaths) -> dict[str, object]:
    """从最终 Codex 缓存启动真实 stdio MCP 并验证只读工具。"""
    plugin_root = _resolve_cached_plugin_root()
    command, arguments, working_directory = load_validated_launcher(plugin_root)
    before = collect_database_snapshot(paths, expectation.job_id)
    _assert_safe_preconditions(paths.database_path)

    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    parameters = StdioServerParameters(
        command=command,
        args=arguments,
        env=environment,
        cwd=working_directory,
        encoding="utf-8",
        encoding_error_handler="strict",
    )
    stderr_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="installed-mcp-audit-",
            suffix=".log",
            delete=False,
        ) as stderr:
            stderr_path = Path(stderr.name)
            async with (
                stdio_client(parameters, errlog=cast(TextIO, stderr)) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                listed = await session.list_tools()
                status_result = await session.call_tool("xianyu_get_status", {"include_recent_events": False})
                report_result = await session.call_tool(
                    "xianyu_get_research_report",
                    {"job_id": expectation.job_id, "include_top_candidates": False},
                )
        stderr_text = stderr_path.read_text(encoding="utf-8")
        validate_audit_stderr(stderr_text)
    finally:
        if stderr_path is not None:
            stderr_path.unlink(missing_ok=True)

    status = extract_success_payload(status_result)
    report = extract_success_payload(report_result)
    validate_mcp_payloads([tool.name for tool in listed.tools], status, report, expectation)
    _wait_for_idle(paths.database_path)
    after = collect_database_snapshot(paths, expectation.job_id)
    assert_snapshot_unchanged(before, after)
    return {
        "tool_count": len(listed.tools),
        "login_state": status["login_state"],
        "risk_paused": status["risk_paused"],
        "job_id": report["job_id"],
        "state": report["state"],
        "unique_items": cast(dict[str, object], report["counts"])["unique_items"],
        "platform_navigation_counts": report["platform_navigation_counts"],
    }


async def run_installed_image_canary(
    expectation: AuditExpectation,
    paths: RuntimePaths,
    *,
    image_id: int,
    expected_status: str,
    require_http_upgrade: bool,
) -> ImageCanaryResult:
    """只从目标任务数据库选择一张图片，执行一次内存 HTTPS canary。"""
    _assert_safe_preconditions(paths.database_path)
    before = collect_database_snapshot(paths, expectation.job_id, image_id=image_id)
    image_row = _read_image_row(paths.database_path, expectation.job_id, image_id)
    if image_row["status"] != expected_status:
        raise AuditError("固定图片行状态与显式预期不一致。")
    if int(image_row["position"]) not in range(1, 6):
        raise AuditError("图片 canary 只允许短名单候选的前 5 张图片。")
    source_url = str(image_row["source_url"])
    normalized = normalize_allowed_image_url(source_url)
    if normalized is None:
        raise AuditError("数据库图片 URL 不能规范为精确白名单 HTTPS 地址。")
    if require_http_upgrade and urlsplit(source_url).scheme.lower() != "http":
        raise AuditError("固定 canary 没有覆盖历史 HTTP 到 HTTPS 升级链路。")

    guard = ProductionImageCanaryGuard(paths.database_path)
    try:
        capture, sanitized = await fetch_image_canary(
            normalized,
            guard=guard,
            fetcher=HttpxImageFetcher(),
        )
    finally:
        guard.close()
    validate_sanitized_image(normalized, capture, sanitized)
    _wait_for_idle(paths.database_path)
    after = collect_database_snapshot(paths, expectation.job_id, image_id=image_id)
    assert_snapshot_unchanged(before, after)
    return ImageCanaryResult(
        image_id=image_id,
        source_host=cast(str, urlsplit(normalized).hostname),
        source_bytes=len(capture.body),
        sanitized_bytes=len(sanitized.body),
        width=sanitized.width,
        height=sanitized.height,
        sha256=sanitized.sha256,
    )


def collect_database_snapshot(
    paths: RuntimePaths,
    job_id: str,
    *,
    image_id: int | None = None,
) -> DatabaseSnapshot:
    """读取不会泄露商品文本的确定性数据库和图片目录摘要。"""
    with _read_only_database(paths.database_path) as connection:
        job_digest = _query_digest(connection, "SELECT * FROM research_job WHERE job_id = ?", (job_id,))
        if job_digest == _empty_digest():
            raise AuditError("目标终态任务不存在。")
        target_dataset_digest = _target_dataset_digest(connection, job_id)
        budget_digest = _query_digest(connection, "SELECT * FROM budget_event ORDER BY budget_event_id")
        risk_digest = _query_digest(connection, "SELECT * FROM risk_state WHERE singleton_id = 1")
        risk_event_digest = _query_digest(connection, "SELECT * FROM risk_event ORDER BY risk_event_id")
        platform_gate_digest = _query_digest(
            connection,
            """
            SELECT singleton_id, login_paused, reason_code, detected_at, cleared_at,
                   clear_confirmation, active_operation_id, active_operation_kind,
                   active_operation_phase, active_job_id, active_acquired_at,
                   active_called_at, active_worker_owner_id, active_fencing_token,
                   quarantine_until, quarantine_reason
            FROM platform_gate WHERE singleton_id = 1
            """,
        )
        image_row_digest: str | None = None
        enrichment_row_digest: str | None = None
        if image_id is not None:
            image_row_digest = _query_digest(
                connection,
                "SELECT * FROM item_image WHERE job_id = ? AND image_id = ?",
                (job_id, image_id),
            )
            item_row = connection.execute(
                "SELECT item_id FROM item_image WHERE job_id = ? AND image_id = ?",
                (job_id, image_id),
            ).fetchone()
            if item_row is None:
                raise AuditError("固定图片不属于目标终态任务。")
            enrichment_row_digest = _query_digest(
                connection,
                "SELECT * FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
                (job_id, str(item_row["item_id"])),
            )
            if enrichment_row_digest == _empty_digest():
                raise AuditError("固定图片不属于已经提交的短名单候选。")
        navigation = _navigation_counts(connection, job_id)
    return DatabaseSnapshot(
        job_digest=job_digest,
        target_dataset_digest=target_dataset_digest,
        budget_digest=budget_digest,
        risk_digest=risk_digest,
        risk_event_digest=risk_event_digest,
        platform_gate_digest=platform_gate_digest,
        image_row_digest=image_row_digest,
        enrichment_row_digest=enrichment_row_digest,
        image_files_digest=_directory_digest(paths.images_dir),
        navigation_counts=navigation,
    )


def assert_snapshot_unchanged(before: DatabaseSnapshot, after: DatabaseSnapshot) -> None:
    """拒绝任何研究、预算、风险、图片行或图片目录变化。"""
    if before != after:
        changed = [field for field in asdict(before) if getattr(before, field) != getattr(after, field)]
        raise AuditError(f"只读审计改变了持久状态：{', '.join(changed)}。")


def _assert_safe_preconditions(database_path: Path) -> None:
    _wait_for_idle(database_path)
    with _read_only_database(database_path) as connection:
        nonterminal = int(
            connection.execute(
                "SELECT count(*) FROM research_job WHERE state NOT IN (?, ?, ?, ?)",
                TERMINAL_STATES,
            ).fetchone()[0]
        )
        gate = connection.execute(
            """
            SELECT login_paused, active_operation_id, active_operation_kind,
                   active_operation_phase, active_job_id
            FROM platform_gate WHERE singleton_id = 1
            """
        ).fetchone()
        risk = connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
        pending_budget = int(
            connection.execute(
                "SELECT count(*) FROM budget_event WHERE outcome IN ('reserved', 'platform_called')"
            ).fetchone()[0]
        )
    if nonterminal:
        raise AuditError("存在非终态研究任务，拒绝启动安装版审计。")
    if gate is None or platform_gate_has_active_operation(gate):
        raise AuditError("平台单飞槽仍被占用，拒绝启动安装版审计。")
    if bool(int(gate["login_paused"])) or risk is None or bool(int(risk["paused"])):
        raise AuditError("登录或风险闸门处于暂停状态，拒绝启动安装版审计。")
    if pending_budget:
        raise AuditError("存在未收敛平台预算，拒绝启动安装版审计。")


def platform_gate_has_active_operation(gate: sqlite3.Row) -> bool:
    """只按固定活动列判断 SQLite 平台单飞槽是否被占用。"""
    return any(gate[column] is not None for column in ACTIVE_GATE_COLUMNS)


def _wait_for_idle(database_path: Path, *, timeout_seconds: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: DoctorError | None = None
    while time.monotonic() < deadline:
        try:
            assert_lifecycle_idle(database_path)
            diagnose_database(database_path)
        except DoctorError as error:
            last_error = error
            time.sleep(0.25)
        else:
            return
    raise AuditError("安装运行时未在限定时间内收敛到空闲状态。") from last_error


@contextmanager
def _read_only_database(database_path: Path) -> Generator[sqlite3.Connection]:
    resolved = database_path.resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        version = connection.execute("PRAGMA user_version").fetchone()
        if version is None or int(version[0]) != LATEST_SCHEMA_VERSION:
            raise AuditError("数据库 schema 版本与安装运行时不一致。")
        yield connection
    finally:
        connection.close()


def _query_digest(connection: sqlite3.Connection, statement: str, parameters: Sequence[object] = ()) -> str:
    rows = [row_to_json(row) for row in connection.execute(statement, parameters)]
    material = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _target_dataset_digest(connection: sqlite3.Connection, job_id: str) -> str:
    digest = hashlib.sha256()
    for name, statement in TARGET_DATASET_QUERIES:
        name_bytes = name.encode("utf-8")
        digest.update(len(name_bytes).to_bytes(8, "big"))
        digest.update(name_bytes)
        row_count = 0
        for row in connection.execute(statement, (job_id,)):
            material = json.dumps(
                row_to_json(row),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            digest.update(len(material).to_bytes(8, "big"))
            digest.update(material)
            row_count += 1
        count_bytes = row_count.to_bytes(8, "big")
        digest.update(len(count_bytes).to_bytes(8, "big"))
        digest.update(count_bytes)
    return digest.hexdigest()


def row_to_json(row: sqlite3.Row) -> dict[str, str | int | float | None]:
    """按列索引把 sqlite3.Row 转为只含 JSON 标量的字典。"""
    output: dict[str, str | int | float | None] = {}
    keys = row.keys()
    for index, value in enumerate(row):
        key = keys[index]
        if value is None or type(value) in {str, int, float}:
            output[str(key)] = cast(str | int | float | None, value)
        else:
            raise AuditError("数据库审计遇到不允许的二进制字段。")
    return output


def _empty_digest() -> str:
    return hashlib.sha256(b"[]").hexdigest()


def _navigation_counts(connection: sqlite3.Connection, job_id: str) -> tuple[int, int, int, int]:
    counts = {"search": 0, "detail": 0, "seller": 0}
    for row in connection.execute(
        """
        SELECT navigation_kind, count(*) AS count
        FROM budget_event
        WHERE job_id = ? AND platform_called_at IS NOT NULL
        GROUP BY navigation_kind
        """,
        (job_id,),
    ):
        counts[str(row["navigation_kind"])] = int(row["count"])
    total = counts["search"] + counts["detail"] + counts["seller"]
    return counts["search"], counts["detail"], counts["seller"], total


def _directory_digest(directory: Path) -> str:
    entries: list[tuple[str, int, str]] = []
    for path in sorted(directory.iterdir(), key=lambda candidate: candidate.name):
        if path.is_symlink() or not path.is_file():
            raise AuditError("固定图片目录包含链接或非普通文件。")
        entries.append((path.name, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest()))
    material = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _read_image_row(database_path: Path, job_id: str, image_id: int) -> sqlite3.Row:
    with _read_only_database(database_path) as connection:
        row = connection.execute(
            """
            SELECT image.image_id, image.item_id, image.position, image.source_url,
                   image.source_host, image.status, candidate.image_requested
            FROM item_image AS image
            JOIN candidate_enrichment AS candidate
              ON candidate.job_id = image.job_id AND candidate.item_id = image.item_id
            WHERE image.job_id = ? AND image.image_id = ?
            """,
            (job_id, image_id),
        ).fetchone()
        if row is None or int(row["image_requested"]) != 1:
            raise AuditError("固定图片不属于请求图片证据的短名单候选。")
        return row


def _resolve_cached_plugin_root() -> Path:
    source_manifest = Path.home() / "plugins" / "xianyu-shopping-assistant" / ".codex-plugin" / "plugin.json"
    try:
        manifest = json.loads(source_manifest.read_text(encoding="utf-8"))
        version = manifest["version"]
    except (OSError, KeyError, json.JSONDecodeError, TypeError):
        raise AuditError("个人插件源 manifest 无法读取。") from None
    if not isinstance(version, str) or not version:
        raise AuditError("个人插件版本无效。")
    cache_parent = Path.home() / ".codex" / "plugins" / "cache" / "personal" / "xianyu-shopping-assistant"
    versions = tuple(path for path in cache_parent.iterdir() if path.is_dir())
    expected = cache_parent / version
    if versions != (expected,) or not expected.is_dir():
        raise AuditError("Codex 最终插件缓存不是唯一安装版本。")
    return expected.resolve(strict=True)


def load_validated_launcher(plugin_root: Path) -> tuple[str, list[str], Path]:
    """读取并严格验证最终缓存插件的 stdio 启动白名单。"""
    try:
        config = json.loads((plugin_root / ".mcp.json").read_text(encoding="utf-8"))
        launcher = config["mcpServers"]["xianyu-shopping-assistant"]
        command = launcher["command"]
        arguments = launcher["args"]
        cwd = launcher["cwd"]
    except (OSError, KeyError, json.JSONDecodeError, TypeError):
        raise AuditError("已安装 MCP 启动配置无法读取。") from None
    expected_arguments = [
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        "./scripts/start-mcp.ps1",
    ]
    if command != "powershell.exe" or arguments != expected_arguments or cwd != ".":
        raise AuditError("已安装 MCP 启动命令偏离固定 PowerShell 白名单。")
    return command, cast(list[str], arguments), plugin_root


def _expectation_from_args(args: argparse.Namespace) -> AuditExpectation:
    if not JOB_ID_PATTERN.fullmatch(args.job_id):
        raise AuditError("任务 ID 必须是 32 位小写十六进制。")
    values = (args.unique_items, args.search_navigation, args.detail_navigation, args.seller_navigation)
    if any(type(value) is not int or value < 0 for value in values):
        raise AuditError("商品数和导航计数必须是非负整数。")
    return AuditExpectation(
        job_id=args.job_id,
        state=args.state,
        unique_items=args.unique_items,
        search_navigation=args.search_navigation,
        detail_navigation=args.detail_navigation,
        seller_navigation=args.seller_navigation,
    )


def build_parser() -> argparse.ArgumentParser:
    """创建只接受固定任务和图片标识符的审计命令行。"""
    parser = argparse.ArgumentParser(description="审计闲鱼选品助手最终安装副本。")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("mcp", "image-canary"):
        command = subparsers.add_parser(name)
        command.add_argument("--job-id", required=True)
        command.add_argument("--state", default="partial", choices=TERMINAL_STATES)
        command.add_argument("--unique-items", type=int, required=True)
        command.add_argument("--search-navigation", type=int, required=True)
        command.add_argument("--detail-navigation", type=int, required=True)
        command.add_argument("--seller-navigation", type=int, required=True)
    image = subparsers.choices["image-canary"]
    image.add_argument("--image-id", type=int, required=True)
    image.add_argument("--expected-status", required=True, choices=("metadata_only", "rejected", "failed"))
    image.add_argument("--require-http-upgrade", action="store_true")
    image.add_argument("--confirm-single-network-request", action="store_true", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """运行一个审计子命令并只输出不含商品文本的 JSON 摘要。"""
    args = build_parser().parse_args(argv)
    try:
        paths = load_config().paths
        runtime_root = (paths.root / "venv").resolve(strict=True)
        if not Path(sys.executable).resolve(strict=True).is_relative_to(runtime_root):
            raise AuditError("必须使用已安装隔离运行时执行本审计。")
        expectation = _expectation_from_args(args)
        if args.command == "mcp":
            result: object = asyncio.run(run_installed_mcp_audit(expectation, paths))
        else:
            if not args.confirm_single_network_request:
                raise AuditError("图片 canary 必须显式确认只发送一次静态 HTTPS 请求。")
            result = asdict(
                asyncio.run(
                    run_installed_image_canary(
                        expectation,
                        paths,
                        image_id=args.image_id,
                        expected_status=args.expected_status,
                        require_http_upgrade=args.require_http_upgrade,
                    )
                )
            )
    except (AuditError, DoctorError) as error:
        print(f"[审计失败] {error}", file=sys.stderr)
        return 1
    except Exception:
        print("[审计失败] 审计器内部错误，原始异常已丢弃。", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
