from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sqlite3
import warnings
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final, Protocol, cast
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from xianyu_shopping_assistant.analysis import is_analysis_snapshot_current
from xianyu_shopping_assistant.collector import ItemDetailCapture
from xianyu_shopping_assistant.config import (
    ALLOWED_IMAGE_HOSTS,
    DEFAULT_SAFETY_POLICY,
    normalize_allowed_image_url,
)
from xianyu_shopping_assistant.details import DetailParseError, ParsedItemDetail, parse_item_detail
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.repository import JobRecord, RepositoryError, ResearchRepository
from xianyu_shopping_assistant.safety import (
    BudgetWaitingError,
    GuardedPlatformNavigator,
    LoginPausedError,
    NavigationKind,
    NavigationResponse,
    NavigationScope,
    PlatformCallBusyError,
    PlatformNavigationError,
    PlatformRecoveryWaitingError,
    ProcessSafetyLatch,
    ReservationUsedError,
    RiskKind,
    RiskPausedError,
    RiskSignal,
    SafetyError,
    SafetyInputError,
    SafetyRepository,
)
from xianyu_shopping_assistant.selection import evaluate_hard_eligibility
from xianyu_shopping_assistant.worker import WorkerFence, WorkerLeaseRepository

_MAX_PROFILE_NODES: Final = 256
_MAX_PROFILE_DEPTH: Final = 8
_MAX_PUBLIC_TEXT_LENGTH: Final = 200
_MAX_SOURCE_IMAGE_PIXELS: Final = 40_000_000
_SAFE_PLATFORM_SELLER_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ELIGIBLE_RELEVANCE: Final = frozenset({"relevant", "uncertain"})
_POST_SHORTLIST_STATES: Final = frozenset(
    {
        TaskState.ENRICHING,
        TaskState.WAITING_BUDGET,
        TaskState.PAUSED_LOGIN,
        TaskState.PAUSED_RISK,
        TaskState.COMPLETED,
        TaskState.PARTIAL,
        TaskState.FAILED,
        TaskState.CANCELLED,
    }
)
_TERMINAL_EVIDENCE_STATES: Final = frozenset({"not_requested", "succeeded", "failed", "skipped"})
_TERMINAL_REPAIR_KEY: Final = "terminal-evidence-parse-invalid-legacy-http-v1"
_LEGACY_IMAGE_REJECTION_CODE: Final = "image_policy_rejected"
_IMAGE_MIME_TO_FORMAT: Final = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}
_IMAGE_REJECTION_REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "image_actual_size_rejected",
        "image_body_rejected",
        "image_decode_failed",
        "image_declared_size_rejected",
        "image_dimensions_rejected",
        "image_encode_failed",
        "image_encoded_size_rejected",
        "image_encoding_rejected",
        "image_final_url_mismatch",
        "image_format_mismatch",
        "image_mime_rejected",
        "image_multiframe_rejected",
        "image_redirect_rejected",
        "image_status_rejected",
        "image_url_rejected",
    }
)
_PROFILE_ID_KEYS: Final = ("sellerId", "seller_id", "userId", "user_id")
_PROFILE_NAME_KEYS: Final = ("nick", "displayName", "display_name", "uniqueName")
_PROFILE_SIGNAL_KEYS: Final = frozenset(
    {
        *_PROFILE_ID_KEYS,
        *_PROFILE_NAME_KEYS,
        "creditLevel",
        "sellerCreditLevel",
        "buyerCreditLevel",
        "itemCount",
        "ratingCount",
        "followerCount",
        "publicMetrics",
        "public_metrics",
        "replyRatio24h",
        "replyInterval",
        "userRegDay",
        "publishCity",
        "zhimaLevelInfo",
        "ylzTags",
    }
)
_PROFILE_IGNORED_CONTAINER_KEYS: Final = frozenset(
    {
        "items",
        "itemList",
        "item_list",
        "reviews",
        "rateList",
        "rate_list",
        "rates",
    }
)
_TEXT_METRIC_ALIASES: Final = {
    "seller_credit_level": (
        "sellerCreditLevel",
        "seller_credit_level",
        "creditLevel",
        "credit_level",
    ),
    "buyer_credit_level": ("buyerCreditLevel", "buyer_credit_level"),
    "publish_city": ("publishCity", "publish_city", "city"),
    "zhima_level": ("zhimaLevel", "zhima_level"),
}
_COUNT_METRIC_ALIASES: Final = {
    "item_count": ("itemCount", "item_count", "onSaleCount"),
    "rating_count": ("ratingCount", "rating_count", "evaluateCount"),
    "follower_count": ("followerCount", "follower_count", "fansCount"),
}
_SCALAR_METRIC_ALIASES: Final = {
    "reply_ratio_24h": ("replyRatio24h", "reply_ratio_24h"),
    "reply_interval": ("replyInterval", "reply_interval"),
    "user_reg_day": ("userRegDay", "user_reg_day"),
}


class EnrichmentError(RuntimeError):
    """表示短名单补证据阶段无法安全推进。"""


class EnrichmentInputError(EnrichmentError, ValueError):
    """表示短名单、卖家或图片输入违反固定边界。"""


class EnrichmentStateError(EnrichmentError):
    """表示数据库中的补证据状态不满足事务不变量。"""


class CandidateScanIncompleteError(EnrichmentStateError):
    """表示服务端尚未签发完整候选集的连续扫描证明。"""


class EnrichmentPersistenceError(EnrichmentError):
    """表示补证据检查点无法原子持久化。"""


class EnrichmentRunBusyError(EnrichmentError):
    """表示同一补证据器实例已有步骤在执行。"""


class ImageRejectedError(EnrichmentInputError):
    """表示图片来源或内容违反固定安全策略。"""

    def __init__(self, reason_code: str, message: str) -> None:
        if reason_code not in _IMAGE_REJECTION_REASON_CODES:
            raise EnrichmentInputError("图片拒绝原因码不在固定白名单中。")
        super().__init__(message)
        self.reason_code = reason_code


class ImageFetchError(EnrichmentError):
    """表示静态图片请求未形成可验证响应。"""


class ImageRiskError(ImageFetchError):
    """表示图片 CDN 返回必须持久暂停的 403 或 429。"""

    def __init__(self, status_code: int) -> None:
        if status_code not in {403, 429}:
            raise EnrichmentInputError("图片风险状态码只能是 403 或 429。")
        super().__init__("图片 CDN 返回平台风险状态，已停止继续读取正文。")
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class SellerProfileCapture:
    """卖家主页首屏的自然响应、结构化 DOM 和最终地址。"""

    final_url: str
    network_payload: object | None
    dom_payload: object | None


@dataclass(frozen=True, slots=True)
class ParsedSellerProfile:
    """只包含允许落库的卖家首屏公开标量。"""

    seller_id: str
    display_name: str | None
    public_metrics: dict[str, object]
    source: str
    issues: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ImageFetchCapture:
    """无认证静态 GET 的最小结果，不保留响应 Header 或 Cookie。"""

    status_code: int
    final_url: str
    content_type: str | None
    content_length: int | None
    body: bytes
    redirect_url: str | None = None


@dataclass(frozen=True, slots=True)
class SanitizedImage:
    """统一重编码且不携带源元数据的 JPEG。"""

    mime_type: str
    body: bytes
    width: int
    height: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _SellerCollectionResult:
    profile: ParsedSellerProfile | None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class _RefreshCollectionResult:
    detail: ParsedItemDetail | None
    error_code: str | None = None


class SellerProfilePlatform(Protocol):
    """卖家首屏传输端口。"""

    async def fetch_seller_profile(
        self,
        seller_id: str,
    ) -> NavigationResponse[SellerProfileCapture]: ...


class ItemRefreshPlatform(Protocol):
    """最终短名单商品详情的单次只读刷新端口。"""

    async def fetch_item_detail(
        self,
        *,
        item_id: str,
    ) -> NavigationResponse[ItemDetailCapture]: ...


class ImageFetcher(Protocol):
    """不带登录态的静态图片传输端口。"""

    async def fetch(self, source_url: str) -> ImageFetchCapture: ...


class ResearchStepRunner(Protocol):
    """可由阶段分发器调用的最小 worker 步骤端口。"""

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None: ...


class HttpxImageFetcher:
    """关闭代理继承和重定向的无认证静态图片客户端。"""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_SAFETY_POLICY.max_image_bytes,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not 1 <= max_bytes <= DEFAULT_SAFETY_POLICY.max_image_bytes or timeout_seconds <= 0:
            raise EnrichmentInputError("图片请求限制必须为正数且不能超过固定 5 MiB 上限。")
        self._max_bytes = max_bytes
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def fetch(self, source_url: str) -> ImageFetchCapture:
        """流式读取一张允许域名图片，达到上限时立即停止。"""
        _validate_image_url(source_url)
        try:
            async with (
                asyncio.timeout(self._timeout_seconds),
                httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=self._timeout_seconds,
                    cookies=None,
                    headers={
                        "Accept": "image/jpeg, image/png, image/webp",
                        "Accept-Encoding": "identity",
                    },
                    transport=self._transport,
                ) as client,
                client.stream("GET", source_url) as response,
            ):
                final_url = str(response.url)
                _validate_image_url(final_url)
                redirect_url = response.headers.get("location")
                if response.status_code in {403, 429}:
                    raise ImageRiskError(response.status_code)
                if redirect_url is not None or 300 <= response.status_code <= 399:
                    raise ImageRejectedError("image_redirect_rejected", "图片响应发生重定向，已拒绝。")
                if response.status_code != 200:
                    raise ImageRejectedError("image_status_rejected", "图片响应状态不是 200，已拒绝。")
                if final_url != source_url:
                    raise ImageRejectedError("image_final_url_mismatch", "图片最终地址与已缓存来源不一致。")
                content_type = response.headers.get("content-type")
                if _normalize_content_type(content_type) not in _IMAGE_MIME_TO_FORMAT:
                    raise ImageRejectedError("image_mime_rejected", "图片 MIME 不在 JPEG、PNG、WebP 白名单中。")
                content_encoding = (response.headers.get("content-encoding") or "").strip().lower()
                if content_encoding not in {"", "identity"}:
                    raise ImageRejectedError("image_encoding_rejected", "图片响应使用了不允许的 HTTP 内容编码。")
                content_length = _parse_content_length(response.headers.get("content-length"))
                if content_length is not None and content_length > self._max_bytes:
                    raise ImageRejectedError("image_declared_size_rejected", "图片声明大小超过 5 MiB 上限。")
                chunks: list[bytes] = []
                received = 0
                async for chunk in response.aiter_raw():
                    received += len(chunk)
                    if received > self._max_bytes:
                        raise ImageRejectedError("image_actual_size_rejected", "图片实际大小超过 5 MiB 上限。")
                    chunks.append(chunk)
                return ImageFetchCapture(
                    status_code=response.status_code,
                    final_url=final_url,
                    content_type=content_type,
                    content_length=content_length,
                    body=b"".join(chunks),
                )
        except ImageRejectedError:
            raise
        except ImageRiskError:
            raise
        except (TimeoutError, httpx.HTTPError, OSError):
            raise ImageFetchError("图片静态请求失败，原始异常已丢弃。") from None


class ImageStore:
    """只向固定图片目录原子写入内容寻址文件。"""

    def __init__(self, root: Path) -> None:
        if not root.is_absolute():
            raise EnrichmentInputError("图片缓存目录必须为绝对路径。")
        self._root = root.resolve(strict=False)
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        """返回固定图片缓存根目录。"""
        return self._root

    def store(self, image: SanitizedImage) -> str:
        """按 SHA-256 幂等写入 JPEG，并返回无路径分隔符的文件名。"""
        if image.mime_type != "image/jpeg" or sha256(image.body).hexdigest() != image.sha256:
            raise EnrichmentInputError("净化图片的格式或摘要不一致。")
        filename = f"{image.sha256}.jpg"
        target = (self._root / filename).resolve(strict=False)
        if not target.is_relative_to(self._root):
            raise EnrichmentPersistenceError("图片缓存路径越过固定目录。")
        if target.is_file() and _file_digest(target) == image.sha256:
            return filename

        temporary = self._root / f".{filename}.{uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as stream:
                stream.write(image.body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        except OSError:
            raise EnrichmentPersistenceError("净化图片无法写入固定缓存目录。") from None
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        return filename


def parse_seller_profile(
    capture: SellerProfileCapture,
    *,
    expected_seller_id: str,
) -> ParsedSellerProfile:
    """绑定卖家身份，仅解析网络优先的首屏公开白名单标量。"""
    seller_id = _validate_identifier(expected_seller_id, "卖家 ID")
    _validate_seller_final_url(capture.final_url, seller_id)

    network, network_mismatch = _parse_profile_payload(
        capture.network_payload,
        expected_seller_id=seller_id,
        source="network_response",
    )
    if network is not None:
        return network
    if network_mismatch:
        raise EnrichmentInputError("卖家自然响应身份与目标卖家不一致。")

    dom, dom_mismatch = _parse_profile_payload(
        capture.dom_payload,
        expected_seller_id=seller_id,
        source="dom_fallback",
    )
    if dom is not None:
        return dom
    if dom_mismatch:
        raise EnrichmentInputError("卖家 DOM 身份与目标卖家不一致。")
    raise EnrichmentInputError("卖家首屏缺少可绑定的公开画像。")


def sanitize_image_capture(
    source_url: str,
    capture: ImageFetchCapture,
) -> SanitizedImage:
    """校验来源和真实格式，缩放后复制到无元数据 RGB JPEG。"""
    _validate_image_url(source_url)
    _validate_image_url(capture.final_url)
    if capture.redirect_url is not None or 300 <= capture.status_code <= 399:
        raise ImageRejectedError("image_redirect_rejected", "图片响应发生重定向，已拒绝。")
    if capture.status_code != 200:
        raise ImageRejectedError("image_status_rejected", "图片响应状态不是 200，已拒绝。")
    if capture.final_url != source_url:
        raise ImageRejectedError("image_final_url_mismatch", "图片最终地址与已缓存来源不一致。")
    if capture.content_length is not None:
        if type(capture.content_length) is not int or capture.content_length < 0:
            raise ImageRejectedError("image_declared_size_rejected", "图片 Content-Length 无效。")
        if capture.content_length > DEFAULT_SAFETY_POLICY.max_image_bytes:
            raise ImageRejectedError("image_declared_size_rejected", "图片声明大小超过 5 MiB 上限。")
    body = _require_image_body(capture.body)
    if len(body) > DEFAULT_SAFETY_POLICY.max_image_bytes:
        raise ImageRejectedError("image_actual_size_rejected", "图片实际大小超过 5 MiB 上限。")

    mime_type = _normalize_content_type(capture.content_type)
    expected_format = _IMAGE_MIME_TO_FORMAT.get(mime_type)
    if expected_format is None:
        raise ImageRejectedError("image_mime_rejected", "图片 MIME 不在 JPEG、PNG、WebP 白名单中。")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(body)) as probe:
                actual_format = (probe.format or "").upper()
                frame_count = int(getattr(probe, "n_frames", 1))
                animated = bool(getattr(probe, "is_animated", False))
                width, height = probe.size
                if actual_format != expected_format:
                    raise ImageRejectedError("image_format_mismatch", "图片 MIME 与实际格式不一致。")
                if frame_count != 1 or animated:
                    raise ImageRejectedError("image_multiframe_rejected", "动画或多帧图片不进入 AI 会话。")
                if width < 1 or height < 1 or width * height > _MAX_SOURCE_IMAGE_PIXELS:
                    raise ImageRejectedError("image_dimensions_rejected", "图片像素规模超过安全上限。")
                probe.verify()

            with Image.open(io.BytesIO(body)) as decoded:
                if int(getattr(decoded, "n_frames", 1)) != 1:
                    raise ImageRejectedError("image_multiframe_rejected", "动画或多帧图片不进入 AI 会话。")
                oriented = ImageOps.exif_transpose(decoded)
                flattened = _flatten_to_rgb(oriented)
                flattened.thumbnail(
                    (
                        DEFAULT_SAFETY_POLICY.max_image_edge_pixels,
                        DEFAULT_SAFETY_POLICY.max_image_edge_pixels,
                    ),
                    Image.Resampling.LANCZOS,
                )
                cleaned = Image.new("RGB", flattened.size, (255, 255, 255))
                cleaned.paste(flattened)
    except ImageRejectedError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageRejectedError("image_dimensions_rejected", "图片像素规模超过安全上限。") from None
    except (UnidentifiedImageError, OSError, ValueError):
        raise ImageRejectedError("image_decode_failed", "图片无法安全解码。") from None

    output = io.BytesIO()
    try:
        cleaned.save(output, format="JPEG", quality=90, optimize=True)
    except OSError:
        raise ImageRejectedError("image_encode_failed", "图片无法安全重编码。") from None
    body = output.getvalue()
    if not body or len(body) > DEFAULT_SAFETY_POLICY.max_image_bytes:
        raise ImageRejectedError("image_encoded_size_rejected", "净化后的图片超过 5 MiB 上限。")
    return SanitizedImage(
        mime_type="image/jpeg",
        body=body,
        width=cleaned.width,
        height=cleaned.height,
        sha256=sha256(body).hexdigest(),
    )


class ResearchEnricher:
    """按唯一卖家和单张图片推进短名单补证据。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        seller_platform: SellerProfilePlatform,
        image_fetcher: ImageFetcher,
        image_store: ImageStore,
        *,
        detail_platform: ItemRefreshPlatform | None = None,
        clock: Callable[[], datetime] | None = None,
        login_available: Callable[[], bool] | None = None,
        process_latch: ProcessSafetyLatch | None = None,
    ) -> None:
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise EnrichmentStateError("数据库连接必须启用外键约束。")
        self._connection = connection
        self._seller_platform = seller_platform
        self._detail_platform = detail_platform
        self._image_fetcher = image_fetcher
        self._image_store = image_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._login_available = login_available if login_available is not None else (lambda: False)
        self._jobs = ResearchRepository(connection)
        self._leases = WorkerLeaseRepository(connection)
        self._safety = SafetyRepository(connection, process_latch=process_latch)
        self._run_lock = asyncio.Lock()

    def submit_shortlist(
        self,
        job_id: str,
        *,
        seller_candidate_ids: Sequence[str],
        image_candidate_ids: Sequence[str] = (),
        availability_candidate_ids: Sequence[str] = (),
        retry_failed: bool = False,
        confirm_retry: bool = False,
        now: datetime | None = None,
    ) -> JobRecord:
        """原子校验短名单，按调用顺序建立补证据队列。"""
        normalized_job_id = _validate_identifier(job_id, "任务 ID")
        sellers = _validate_candidate_ids(
            seller_candidate_ids,
            label="卖家候选",
            maximum=DEFAULT_SAFETY_POLICY.max_seller_candidates,
            required=False,
        )
        images = _validate_candidate_ids(
            image_candidate_ids,
            label="图片候选",
            maximum=DEFAULT_SAFETY_POLICY.max_image_candidates,
            required=False,
        )
        availability = _validate_candidate_ids(
            availability_candidate_ids,
            label="在售刷新候选",
            maximum=10,
            required=False,
        )
        if not set(images).issubset(sellers):
            raise EnrichmentInputError("图片候选必须是卖家候选的子集。")
        if not set(availability).issubset(sellers):
            raise EnrichmentInputError("在售刷新候选必须是卖家候选的子集。")
        if retry_failed != confirm_retry:
            raise EnrichmentInputError("终态修复必须同时明确请求并确认。")

        timestamp = _format_time(_ensure_utc(now))
        with self._transaction():
            job = self._connection.execute(
                """
                SELECT state, revision, cancel_requested, analysis_version, analysis_revision,
                       finished_at, coverage_state, coverage_conclusion
                FROM research_job WHERE job_id = ?
                """,
                (normalized_job_id,),
            ).fetchone()
            if job is None:
                raise EnrichmentInputError("研究任务不存在。")
            existing = tuple(
                self._connection.execute(
                    """
                    SELECT item_id, seller_requested, image_requested, availability_requested
                    FROM candidate_enrichment
                    WHERE job_id = ? ORDER BY shortlist_rank
                    """,
                    (normalized_job_id,),
                )
            )
            state = TaskState(str(job["state"]))
            scan = self._connection.execute(
                "SELECT * FROM candidate_scan WHERE job_id = ?",
                (normalized_job_id,),
            ).fetchone()
            if scan is None or not bool(scan["complete"]):
                raise CandidateScanIncompleteError("完整候选扫描尚未完成，不能提交短名单。")
            scan_member_count = int(
                self._connection.execute(
                    "SELECT count(*) FROM candidate_scan_item WHERE job_id = ?",
                    (normalized_job_id,),
                ).fetchone()[0]
            )
            research_item_count = int(
                self._connection.execute(
                    "SELECT count(*) FROM research_item WHERE job_id = ?",
                    (normalized_job_id,),
                ).fetchone()[0]
            )
            if (
                int(scan["processed_unique"]) != int(scan["expected_total"])
                or scan_member_count != int(scan["expected_total"])
                or research_item_count != int(scan["expected_total"])
            ):
                raise EnrichmentStateError("完整候选扫描证明与当前候选集不一致。")
            requested_member_count = 0
            if sellers:
                requested_member_count = int(
                    self._connection.execute(
                        f"""
                        SELECT count(*) FROM candidate_scan_item
                        WHERE job_id = ? AND item_id IN ({",".join("?" for _ in sellers)})
                        """,
                        (normalized_job_id, *sellers),
                    ).fetchone()[0]
                )
            if requested_member_count != len(sellers):
                raise EnrichmentInputError("短名单包含未由完整扫描签发的候选。")
            shortlist_bound = scan["shortlist_bound_at"] is not None
            if existing or shortlist_bound:
                if (
                    state not in _POST_SHORTLIST_STATES
                    or not shortlist_bound
                    or not _shortlist_matches(existing, sellers, images, availability)
                ):
                    raise EnrichmentInputError("该任务已经提交过不同的短名单。")
                if retry_failed:
                    self._reopen_terminal_repair(
                        normalized_job_id,
                        job=job,
                        state=state,
                        sellers=sellers,
                        images=images,
                        availability=availability,
                        timestamp=timestamp,
                    )
            else:
                if retry_failed:
                    raise EnrichmentStateError("终态修复只能用于已经完成补证据的原短名单。")
                if state is not TaskState.AWAITING_SHORTLIST or bool(job["cancel_requested"]):
                    raise EnrichmentStateError("当前任务不在等待短名单阶段。")
                if (
                    int(job["analysis_version"]) != CURRENT_ANALYSIS_VERSION
                    or int(job["analysis_revision"]) != int(job["revision"])
                    or not is_analysis_snapshot_current(self._connection, normalized_job_id)
                ):
                    raise EnrichmentStateError("全市场评分尚未完成，不能提前提交短名单。")
                if int(scan["snapshot_revision"]) != int(job["revision"]) or scan["shortlist_bound_at"] is not None:
                    raise EnrichmentStateError("完整候选扫描证明不属于当前评分快照。")
                evidence = _load_shortlist_evidence(self._connection, normalized_job_id, sellers)
                image_set = set(images)
                availability_set = set(availability)
                for rank, item_id in enumerate(sellers, start=1):
                    row = evidence[item_id]
                    seller_status = "pending" if _is_safe_platform_seller_id(row["seller_id"]) else "skipped"
                    image_requested = item_id in image_set
                    image_status = (
                        _initial_image_status(self._connection, normalized_job_id, item_id)
                        if image_requested
                        else "not_requested"
                    )
                    availability_requested = item_id in availability_set
                    availability_status = "pending" if availability_requested else "not_requested"
                    self._connection.execute(
                        """
                        INSERT INTO candidate_enrichment(
                            job_id, item_id, shortlist_rank, seller_requested, image_requested,
                            seller_status, image_status, requested_at, updated_at,
                            availability_requested, availability_status
                        ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            normalized_job_id,
                            item_id,
                            rank,
                            int(image_requested),
                            seller_status,
                            image_status,
                            timestamp,
                            timestamp,
                            int(availability_requested),
                            availability_status,
                        ),
                    )
                scan_cursor = self._connection.execute(
                    """
                    UPDATE candidate_scan SET shortlist_bound_at = ?, updated_at = ?
                    WHERE job_id = ? AND snapshot_revision = ? AND complete = 1
                      AND shortlist_bound_at IS NULL
                    """,
                    (timestamp, timestamp, normalized_job_id, int(job["revision"])),
                )
                if scan_cursor.rowcount != 1:
                    raise EnrichmentPersistenceError("完整候选扫描证明绑定失败，全部变更已回滚。")
                cursor = self._connection.execute(
                    """
                    UPDATE research_job
                    SET state = 'enriching', updated_at = ?, revision = revision + 1
                    WHERE job_id = ? AND state = 'awaiting_shortlist' AND revision = ?
                      AND cancel_requested = 0
                    """,
                    (timestamp, normalized_job_id, int(job["revision"])),
                )
                if cursor.rowcount != 1:
                    raise EnrichmentPersistenceError("短名单提交时任务状态已变化，全部变更已回滚。")

        result = self._jobs.get_job(normalized_job_id)
        if result is None:
            raise EnrichmentPersistenceError("短名单提交后无法读取研究任务。")
        return result

    def _reopen_terminal_repair(
        self,
        job_id: str,
        *,
        job: sqlite3.Row,
        state: TaskState,
        sellers: tuple[str, ...],
        images: tuple[str, ...],
        availability: tuple[str, ...],
        timestamp: str,
    ) -> None:
        if state not in {TaskState.COMPLETED, TaskState.PARTIAL}:
            raise EnrichmentStateError("只有 completed 或 partial 任务可以执行终态证据修复。")
        if bool(job["cancel_requested"]) or job["finished_at"] is None:
            raise EnrichmentStateError("任务尚未形成可修复的终态快照。")
        if (
            int(job["analysis_version"]) != CURRENT_ANALYSIS_VERSION
            or int(job["analysis_revision"]) != int(job["revision"])
            or not is_analysis_snapshot_current(self._connection, job_id)
        ):
            raise EnrichmentStateError("终态分析快照已过期，禁止基于旧短名单重试。")
        coverage_state = str(job["coverage_state"])
        coverage_conclusion = job["coverage_conclusion"]
        if (
            coverage_state not in {"complete", "partial"}
            or not isinstance(coverage_conclusion, str)
            or not coverage_conclusion.strip()
        ):
            raise EnrichmentStateError("终态覆盖结论不完整，禁止修复。")

        pause = self._safety.get_pause_snapshot()
        if pause.risk_paused or pause.login_paused or pause.process_failed_closed:
            raise EnrichmentStateError("安全闸门或登录闸门已暂停，禁止终态重试。")
        gate = self._connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        if gate is None or gate["active_operation_id"] is not None:
            raise EnrichmentStateError("当前存在平台操作或安全闸门缺失，禁止终态重试。")
        try:
            login_available = self._login_available()
        except Exception:
            login_available = False
        if not login_available:
            raise EnrichmentStateError("当前没有可用的专用登录态，禁止终态重试。")
        previous = self._connection.execute(
            "SELECT 1 FROM terminal_enrichment_repair WHERE job_id = ? AND repair_key = ?",
            (job_id, _TERMINAL_REPAIR_KEY),
        ).fetchone()
        if previous is not None:
            raise EnrichmentStateError("该终态证据修复已经执行过，禁止再次重试。")

        availability_targets = _legacy_availability_repair_targets(
            self._connection,
            job_id,
            availability,
        )
        image_targets = _legacy_image_repair_targets(
            self._connection,
            job_id,
            images,
        )
        if not availability_targets and not image_targets:
            raise EnrichmentStateError("原短名单中没有命中固定白名单的旧失败证据。")

        self._connection.execute(
            """
            INSERT INTO terminal_enrichment_repair(
                job_id, repair_key, source_state, source_finished_at,
                source_coverage_state, source_coverage_conclusion, source_revision,
                source_analysis_version, started_at, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')
            """,
            (
                job_id,
                _TERMINAL_REPAIR_KEY,
                state.value,
                str(job["finished_at"]),
                coverage_state,
                coverage_conclusion,
                int(job["revision"]),
                int(job["analysis_version"]),
                timestamp,
            ),
        )
        for item_id in availability_targets:
            self._connection.execute(
                """
                INSERT INTO terminal_enrichment_repair_target(
                    job_id, repair_key, kind, item_id, image_id, original_status,
                    original_reason_code, source_url_sha256
                ) VALUES (?, ?, 'availability', ?, NULL, 'unknown',
                          'availability_status_invalid', NULL)
                """,
                (job_id, _TERMINAL_REPAIR_KEY, item_id),
            )
            cursor = self._connection.execute(
                """
                UPDATE candidate_enrichment
                SET availability_status = 'pending', updated_at = ?
                WHERE job_id = ? AND item_id = ? AND availability_requested = 1
                  AND availability_status = 'succeeded'
                """,
                (timestamp, job_id, item_id),
            )
            if cursor.rowcount != 1:
                raise EnrichmentPersistenceError("在售修复目标状态已经变化，全部变更已回滚。")

        image_items: set[str] = set()
        for image_id, item_id, source_url, normalized_url in image_targets:
            self._connection.execute(
                """
                INSERT INTO terminal_enrichment_repair_target(
                    job_id, repair_key, kind, item_id, image_id, original_status,
                    original_reason_code, source_url_sha256
                ) VALUES (?, ?, 'image', ?, ?, 'rejected', ?, ?)
                """,
                (
                    job_id,
                    _TERMINAL_REPAIR_KEY,
                    item_id,
                    image_id,
                    _LEGACY_IMAGE_REJECTION_CODE,
                    sha256(source_url.encode("utf-8")).hexdigest(),
                ),
            )
            cursor = self._connection.execute(
                """
                UPDATE item_image
                SET source_url = ?, status = 'metadata_only', mime_type = NULL,
                    byte_size = NULL, width = NULL, height = NULL, sha256 = NULL,
                    cached_name = NULL, rejection_reason = NULL, collected_at = NULL
                WHERE image_id = ? AND job_id = ? AND item_id = ?
                  AND status = 'rejected' AND rejection_reason = ?
                """,
                (
                    normalized_url,
                    image_id,
                    job_id,
                    item_id,
                    _LEGACY_IMAGE_REJECTION_CODE,
                ),
            )
            if cursor.rowcount != 1:
                raise EnrichmentPersistenceError("图片修复目标状态已经变化，全部变更已回滚。")
            image_items.add(item_id)
        for item_id in image_items:
            cursor = self._connection.execute(
                """
                UPDATE candidate_enrichment
                SET image_status = 'pending', updated_at = ?
                WHERE job_id = ? AND item_id = ? AND image_requested = 1
                  AND image_status = 'failed'
                """,
                (timestamp, job_id, item_id),
            )
            if cursor.rowcount != 1:
                raise EnrichmentPersistenceError("图片候选修复状态已经变化，全部变更已回滚。")

        cursor = self._connection.execute(
            """
            UPDATE research_job
            SET state = 'enriching', finished_at = NULL, resume_at = NULL,
                pause_reason = NULL, blocked_from_state = NULL, updated_at = ?,
                analysis_version = 0, analysis_revision = 0, revision = revision + 1
            WHERE job_id = ? AND state = ? AND revision = ? AND cancel_requested = 0
            """,
            (timestamp, job_id, state.value, int(job["revision"])),
        )
        if cursor.rowcount != 1:
            raise EnrichmentPersistenceError("终态修复重开时任务状态已经变化，全部变更已回滚。")

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        """依次推进一个卖家、一张图片或一个最终在售刷新。"""
        if self._run_lock.locked():
            raise EnrichmentRunBusyError("同一补证据器实例已有步骤正在执行。")
        async with self._run_lock:
            current_time = _ensure_utc(now)
            fresh = self._jobs.get_job(job.job_id)
            if fresh is None or fresh.cancel_requested or fresh.state is TaskState.CANCELLED:
                return
            if fresh.revision != job.revision or fresh.state is not job.state:
                return
            if fresh.state is not TaskState.ENRICHING:
                return

            seller_id = self._next_seller(fresh.job_id)
            if seller_id is not None:
                await self._run_seller_step(
                    fresh,
                    seller_id=seller_id,
                    worker_fence=worker_fence,
                    now=current_time,
                )
                return
            image = self._next_image(fresh.job_id)
            if image is not None:
                await self._run_image_step(
                    fresh,
                    image=image,
                    worker_fence=worker_fence,
                    now=current_time,
                )
                return
            refresh_item_id = self._next_refresh(fresh.job_id)
            if refresh_item_id is not None:
                await self._run_refresh_step(
                    fresh,
                    item_id=refresh_item_id,
                    worker_fence=worker_fence,
                    now=current_time,
                )

    def evidence_complete(self, job_id: str) -> bool:
        """仅在补证据任务仍活动且所有请求状态终结时返回真。"""
        placeholders = ",".join("?" for _ in _TERMINAL_EVIDENCE_STATES)
        terminal = tuple(sorted(_TERMINAL_EVIDENCE_STATES))
        row = self._connection.execute(
            f"""
            SELECT EXISTS(
                SELECT 1 FROM research_job job
                WHERE job.job_id = ? AND job.state = 'enriching'
                  AND job.cancel_requested = 0
                  AND EXISTS(
                      SELECT 1 FROM candidate_enrichment candidate
                      WHERE candidate.job_id = job.job_id
                  )
                  AND NOT EXISTS(
                      SELECT 1 FROM candidate_enrichment candidate
                      WHERE candidate.job_id = job.job_id
                        AND (
                            candidate.seller_status NOT IN ({placeholders})
                            OR candidate.image_status NOT IN ({placeholders})
                            OR candidate.availability_status NOT IN ({placeholders})
                        )
                  )
            )
            """,
            (job_id, *terminal, *terminal, *terminal),
        ).fetchone()
        if row is not None and row[0]:
            return True
        empty_bound = self._connection.execute(
            """
            SELECT 1 FROM research_job job
            JOIN candidate_scan scan ON scan.job_id = job.job_id
            WHERE job.job_id = ? AND job.state = 'enriching'
              AND job.cancel_requested = 0 AND scan.shortlist_bound_at IS NOT NULL
              AND NOT EXISTS(
                  SELECT 1 FROM candidate_enrichment candidate
                  WHERE candidate.job_id = job.job_id
              )
            """,
            (job_id,),
        ).fetchone()
        return empty_bound is not None

    def _next_seller(self, job_id: str) -> str | None:
        row = self._connection.execute(
            """
            SELECT detail.seller_id
            FROM candidate_enrichment enrichment
            JOIN item_detail detail
              ON detail.job_id = enrichment.job_id AND detail.item_id = enrichment.item_id
            WHERE enrichment.job_id = ? AND enrichment.seller_requested = 1
              AND enrichment.seller_status = 'pending' AND detail.seller_id IS NOT NULL
            GROUP BY detail.seller_id
            ORDER BY min(enrichment.shortlist_rank), detail.seller_id
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        return None if row is None else str(row["seller_id"])

    def _next_image(self, job_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT image.image_id, image.item_id, image.position, image.source_url
            FROM candidate_enrichment enrichment
            JOIN item_image image
              ON image.job_id = enrichment.job_id AND image.item_id = enrichment.item_id
            WHERE enrichment.job_id = ? AND enrichment.image_requested = 1
              AND enrichment.image_status IN ('pending', 'collecting')
              AND image.position <= ? AND image.status = 'metadata_only'
            ORDER BY enrichment.shortlist_rank, image.position
            LIMIT 1
            """,
            (job_id, DEFAULT_SAFETY_POLICY.max_images_per_candidate),
        ).fetchone()

    def _next_refresh(self, job_id: str) -> str | None:
        row = self._connection.execute(
            """
            SELECT item_id FROM candidate_enrichment
            WHERE job_id = ? AND availability_requested = 1
              AND availability_status = 'pending'
            ORDER BY shortlist_rank, item_id
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        return None if row is None else str(row["item_id"])

    async def _run_seller_step(
        self,
        job: JobRecord,
        *,
        seller_id: str,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        if self._settle_existing_seller(job, seller_id=seller_id, worker_fence=worker_fence, now=now):
            return
        if not self._ensure_login(job, worker_fence=worker_fence):
            return
        sequence = (
            int(
                self._connection.execute(
                    "SELECT count(*) FROM budget_event WHERE job_id = ? AND navigation_kind = 'seller'",
                    (job.job_id,),
                ).fetchone()[0]
            )
            + 1
        )
        seller_key = sha256(seller_id.encode("utf-8")).hexdigest()[:16]
        operation_key = f"seller-{job.job_id}-{sequence}-{seller_key}"

        async def fetch_and_parse() -> NavigationResponse[_SellerCollectionResult]:
            response = await self._seller_platform.fetch_seller_profile(seller_id)
            try:
                profile = parse_seller_profile(response.value, expected_seller_id=seller_id)
            except ValueError:
                result = _SellerCollectionResult(profile=None, error_code="seller_profile_invalid")
            else:
                result = _SellerCollectionResult(profile=profile)
            return NavigationResponse(value=result, evidence=response.evidence)

        navigator = GuardedPlatformNavigator(self._safety, worker_fence, clock=self._clock)
        await self._run_navigation(
            navigator.execute(
                job_id=job.job_id,
                expected_job_revision=job.revision,
                kind=NavigationKind.SELLER,
                operation_key=operation_key,
                operation=fetch_and_parse,
                prepare_call=lambda connection, budget_event_id: _prepare_seller_attempt(
                    connection,
                    budget_event_id=budget_event_id,
                    job_id=job.job_id,
                    seller_id=seller_id,
                ),
                commit_success=lambda connection, result: _commit_seller_result(
                    connection,
                    budget_event_id=_budget_event_id(connection, operation_key),
                    job=job,
                    seller_id=seller_id,
                    result=result,
                    observed_at=_ensure_utc(self._clock()),
                ),
                failure_checkpoint=lambda connection, budget_event_id: _commit_seller_failure(
                    connection,
                    budget_event_id=budget_event_id,
                    job=job,
                    seller_id=seller_id,
                    error_code="platform_navigation_failed",
                    observed_at=_ensure_utc(self._clock()),
                ),
                cancelled_checkpoint=lambda connection, budget_event_id: _commit_seller_cancelled(
                    connection,
                    budget_event_id=budget_event_id,
                    job_id=job.job_id,
                    seller_id=seller_id,
                    observed_at=_ensure_utc(self._clock()),
                ),
                now=now,
            ),
            job_id=job.job_id,
            seller_id=seller_id,
            operation_key=operation_key,
        )

    async def _run_image_step(
        self,
        job: JobRecord,
        *,
        image: sqlite3.Row,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        image_id = int(image["image_id"])
        item_id = str(image["item_id"])
        stored_source_url = str(image["source_url"])
        source_url = normalize_allowed_image_url(stored_source_url) or stored_source_url
        if not self._assert_image_step(job, image_id=image_id, worker_fence=worker_fence, now=now):
            return

        operation_key = f"image-{job.job_id}-{image_id}"
        try:
            self._safety.begin_static_resource_call(
                operation_key,
                job.job_id,
                expected_job_revision=job.revision,
                worker_fence=worker_fence,
                now=_ensure_utc(self._clock()),
            )
        except (
            PlatformCallBusyError,
            PlatformRecoveryWaitingError,
            LoginPausedError,
            RiskPausedError,
            SafetyInputError,
        ):
            return

        status = "failed"
        reason = "image_fetch_failed"
        sanitized: SanitizedImage | None = None
        cached_name: str | None = None
        operation_active = True
        try:
            capture = await self._image_fetcher.fetch(source_url)
            if capture.status_code in {403, 429}:
                raise ImageRiskError(capture.status_code)
            sanitized = sanitize_image_capture(source_url, capture)
            cached_name = self._image_store.store(sanitized)
        except ImageRiskError as error:
            status_code = error.status_code
            signal = RiskSignal(
                kind=RiskKind.HTTP_403 if status_code == 403 else RiskKind.HTTP_429,
                http_status=status_code,
            )

            def commit_risk_image(connection: sqlite3.Connection) -> None:
                _commit_image_result(
                    connection,
                    job=job,
                    image_id=image_id,
                    item_id=item_id,
                    status="failed",
                    reason=f"image_http_{status_code}",
                    sanitized=None,
                    cached_name=None,
                    observed_at=_ensure_utc(self._clock()),
                )

            operation_active = False
            self._safety.trip_passive_http_risk(
                job.job_id,
                signal,
                operation_id=operation_key,
                expected_job_revision=job.revision,
                worker_fence=worker_fence,
                failure_checkpoint=commit_risk_image,
                now=_ensure_utc(self._clock()),
            )
            return
        except SafetyError:
            raise
        except ImageRejectedError as error:
            status = "rejected"
            reason = error.reason_code
        except asyncio.CancelledError:
            raise
        except Exception:
            status = "failed"
            reason = "image_processing_failed"
        else:
            status = "cached"
            reason = ""
        finally:
            if operation_active:
                self._safety.finish_static_resource_call(
                    operation_key,
                    worker_fence=worker_fence,
                    now=_ensure_utc(self._clock()),
                )

        checkpoint_time = _ensure_utc(self._clock())
        with self._leases.fenced_transaction(worker_fence, now=checkpoint_time):
            if not _image_step_is_current(self._connection, job, image_id=image_id):
                return
            _commit_image_result(
                self._connection,
                job=job,
                image_id=image_id,
                item_id=item_id,
                status=status,
                reason=reason,
                sanitized=sanitized,
                cached_name=cached_name,
                observed_at=checkpoint_time,
            )

    async def _run_refresh_step(
        self,
        job: JobRecord,
        *,
        item_id: str,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        if self._settle_existing_refresh(
            job,
            item_id=item_id,
            worker_fence=worker_fence,
            now=now,
        ):
            return
        if self._detail_platform is None:
            raise EnrichmentStateError("当前运行时没有装配短名单在售刷新端口。")
        if not self._ensure_login(job, worker_fence=worker_fence):
            return
        sequence = (
            int(
                self._connection.execute(
                    "SELECT count(*) FROM shortlist_refresh_attempt WHERE job_id = ?",
                    (job.job_id,),
                ).fetchone()[0]
            )
            + 1
        )
        item_key = sha256(item_id.encode("utf-8")).hexdigest()[:16]
        operation_key = f"refresh-{job.job_id}-{sequence}-{item_key}"

        async def fetch_and_parse() -> NavigationResponse[_RefreshCollectionResult]:
            if self._detail_platform is None:
                raise EnrichmentStateError("短名单在售刷新端口在调用前失效。")
            response = await self._detail_platform.fetch_item_detail(item_id=item_id)
            try:
                detail = parse_item_detail(
                    response.value.network_payload,
                    response.value.dom_payload,
                    expected_item_id=item_id,
                )
            except DetailParseError:
                result = _RefreshCollectionResult(detail=None, error_code="refresh_parse_error")
            else:
                result = _RefreshCollectionResult(detail=detail)
            return NavigationResponse(value=result, evidence=response.evidence)

        navigator = GuardedPlatformNavigator(self._safety, worker_fence, clock=self._clock)
        await self._run_refresh_navigation(
            navigator.execute(
                job_id=job.job_id,
                expected_job_revision=job.revision,
                kind=NavigationKind.DETAIL,
                scope=NavigationScope.SHORTLIST_REFRESH,
                operation_key=operation_key,
                operation=fetch_and_parse,
                prepare_call=lambda connection, budget_event_id: _prepare_refresh_attempt(
                    connection,
                    budget_event_id=budget_event_id,
                    job_id=job.job_id,
                    item_id=item_id,
                ),
                commit_success=lambda connection, result: _commit_refresh_result(
                    connection,
                    budget_event_id=_budget_event_id(connection, operation_key),
                    job=job,
                    item_id=item_id,
                    result=result,
                    observed_at=_ensure_utc(self._clock()),
                ),
                failure_checkpoint=lambda connection, budget_event_id: _commit_refresh_failure(
                    connection,
                    budget_event_id=budget_event_id,
                    job=job,
                    item_id=item_id,
                    error_code="platform_navigation_failed",
                    observed_at=_ensure_utc(self._clock()),
                ),
                cancelled_checkpoint=lambda connection, budget_event_id: _commit_refresh_cancelled(
                    connection,
                    budget_event_id=budget_event_id,
                    job_id=job.job_id,
                    item_id=item_id,
                    observed_at=_ensure_utc(self._clock()),
                ),
                now=now,
            ),
            job_id=job.job_id,
            item_id=item_id,
            operation_key=operation_key,
        )

    def _settle_existing_refresh(
        self,
        job: JobRecord,
        *,
        item_id: str,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> bool:
        snapshot = self._connection.execute(
            """
            SELECT refresh_attempt_id FROM latest_shortlist_refresh_snapshot
            WHERE job_id = ? AND item_id = ?
            """,
            (job.job_id, item_id),
        ).fetchone()
        called_attempt = self._connection.execute(
            """
            SELECT attempt.refresh_attempt_id, attempt.attempt_number, attempt.status
            FROM shortlist_refresh_attempt attempt
            JOIN budget_event event ON event.budget_event_id = attempt.budget_event_id
            WHERE attempt.job_id = ? AND attempt.item_id = ?
              AND event.platform_called_at IS NOT NULL
            ORDER BY attempt.attempt_number DESC LIMIT 1
            """,
            (job.job_id, item_id),
        ).fetchone()
        repair_target = _active_terminal_repair_target(
            self._connection,
            job_id=job.job_id,
            item_id=item_id,
            kind="availability",
        )
        if repair_target and (called_attempt is None or int(called_attempt["attempt_number"]) == 1):
            return False
        if called_attempt is None:
            if snapshot is None:
                return False
            raise EnrichmentStateError("在售刷新快照缺少对应的平台调用记录。")
        settled_attempt = cast(sqlite3.Row, called_attempt)
        snapshot_matches_latest_attempt = bool(
            snapshot is not None and int(snapshot["refresh_attempt_id"]) == int(settled_attempt["refresh_attempt_id"])
        )
        target_status = "succeeded" if snapshot_matches_latest_attempt else "failed"
        if not snapshot_matches_latest_attempt and str(settled_attempt["status"]) in {"reserved", "started"}:
            raise EnrichmentStateError("在售刷新结果未知，必须先由 worker 崩溃恢复收敛。")
        with self._leases.fenced_transaction(worker_fence, now=now):
            if not _enrichment_job_is_current(self._connection, job):
                return True
            cursor = self._connection.execute(
                """
                UPDATE candidate_enrichment
                SET availability_status = ?, updated_at = ?
                WHERE job_id = ? AND item_id = ? AND availability_requested = 1
                  AND availability_status IN ('pending', 'collecting')
                """,
                (target_status, _format_time(now), job.job_id, item_id),
            )
            if cursor.rowcount != 1:
                raise EnrichmentStateError("在售刷新复用检查点没有匹配的短名单候选。")
            _bump_enrichment_job(self._connection, job, now)
        return True

    def _settle_existing_seller(
        self,
        job: JobRecord,
        *,
        seller_id: str,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> bool:
        snapshot = self._connection.execute(
            "SELECT 1 FROM seller_snapshot WHERE job_id = ? AND seller_id = ?",
            (job.job_id, seller_id),
        ).fetchone()
        called_attempt = self._connection.execute(
            """
            SELECT attempt.status
            FROM seller_attempt attempt
            JOIN budget_event event ON event.budget_event_id = attempt.budget_event_id
            WHERE attempt.job_id = ? AND attempt.seller_id = ?
              AND event.platform_called_at IS NOT NULL
            ORDER BY attempt.attempt_number DESC LIMIT 1
            """,
            (job.job_id, seller_id),
        ).fetchone()
        if snapshot is None and called_attempt is None:
            return False
        target_status = "succeeded" if snapshot is not None else "failed"
        if snapshot is None and str(called_attempt["status"]) in {"reserved", "started"}:
            raise EnrichmentStateError("卖家调用结果未知，必须先由 worker 崩溃恢复收敛。")
        with self._leases.fenced_transaction(worker_fence, now=now):
            if not _enrichment_job_is_current(self._connection, job):
                return True
            cursor = self._connection.execute(
                """
                UPDATE candidate_enrichment
                SET seller_status = ?, updated_at = ?
                WHERE job_id = ? AND seller_requested = 1
                  AND seller_status IN ('pending', 'collecting')
                  AND item_id IN (
                      SELECT item_id FROM item_detail WHERE job_id = ? AND seller_id = ?
                  )
                """,
                (target_status, _format_time(now), job.job_id, job.job_id, seller_id),
            )
            if cursor.rowcount < 1:
                raise EnrichmentStateError("卖家复用检查点没有匹配的短名单候选。")
            _bump_enrichment_job(self._connection, job, now)
        return True

    def _assert_image_step(
        self,
        job: JobRecord,
        *,
        image_id: int,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> bool:
        with self._leases.fenced_transaction(worker_fence, now=now):
            return _image_step_is_current(self._connection, job, image_id=image_id)

    def _ensure_login(self, job: JobRecord, *, worker_fence: WorkerFence) -> bool:
        try:
            available = self._login_available()
        except Exception:
            available = False
        if available:
            return True
        try:
            self._safety.pause_for_missing_login(
                job.job_id,
                expected_job_revision=job.revision,
                worker_fence=worker_fence,
                now=_ensure_utc(self._clock()),
            )
        except (LoginPausedError, RiskPausedError, SafetyInputError):
            current = self._jobs.get_job(job.job_id)
            if current is not None and current.state in {
                TaskState.PAUSED_LOGIN,
                TaskState.PAUSED_RISK,
                TaskState.CANCELLED,
            }:
                return False
            raise
        return False

    async def _run_navigation(
        self,
        navigation: Awaitable[object],
        *,
        job_id: str,
        seller_id: str,
        operation_key: str,
    ) -> None:
        try:
            await navigation
        except BudgetWaitingError:
            if self._job_state_settled(job_id, TaskState.WAITING_BUDGET):
                return
            raise
        except LoginPausedError:
            if self._job_state_settled(job_id, TaskState.PAUSED_LOGIN):
                return
            raise
        except RiskPausedError:
            if self._job_state_settled(job_id, TaskState.PAUSED_RISK):
                return
            raise
        except SafetyInputError:
            current = self._jobs.get_job(job_id)
            if current is not None and current.state is TaskState.CANCELLED:
                return
            raise
        except ReservationUsedError:
            if _seller_cancelled_is_settled(self._connection, job_id, seller_id, operation_key):
                return
            raise
        except PlatformNavigationError:
            if _seller_failure_is_settled(self._connection, job_id, seller_id, operation_key):
                return
            raise

    async def _run_refresh_navigation(
        self,
        navigation: Awaitable[object],
        *,
        job_id: str,
        item_id: str,
        operation_key: str,
    ) -> None:
        try:
            await navigation
        except BudgetWaitingError:
            if self._job_state_settled(job_id, TaskState.WAITING_BUDGET):
                return
            raise
        except LoginPausedError:
            if self._job_state_settled(job_id, TaskState.PAUSED_LOGIN):
                return
            raise
        except RiskPausedError:
            if self._job_state_settled(job_id, TaskState.PAUSED_RISK):
                return
            raise
        except SafetyInputError:
            current = self._jobs.get_job(job_id)
            if current is not None and current.state is TaskState.CANCELLED:
                return
            raise
        except ReservationUsedError:
            if _refresh_cancelled_is_settled(self._connection, job_id, item_id, operation_key):
                return
            raise
        except PlatformNavigationError:
            if _refresh_failure_is_settled(self._connection, job_id, item_id, operation_key):
                return
            raise

    def _job_state_settled(self, job_id: str, expected: TaskState) -> bool:
        current = self._jobs.get_job(job_id)
        gate = self._connection.execute(
            "SELECT active_operation_id, login_paused FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        risk = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
        if current is None or gate is None or risk is None or gate["active_operation_id"] is not None:
            return False
        if current.state is TaskState.CANCELLED:
            return True
        if current.state is not expected:
            return False
        if expected is TaskState.WAITING_BUDGET:
            return current.resume_at is not None
        if expected is TaskState.PAUSED_LOGIN:
            return bool(gate["login_paused"])
        return expected is TaskState.PAUSED_RISK and bool(risk["paused"])

    @contextmanager
    def _transaction(self) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            raise EnrichmentStateError("补证据仓库不能嵌套未完成事务。")
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            yield
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise


class ResearchPipeline:
    """将 worker 选中的任务严格分发给采集或补证据阶段。"""

    def __init__(
        self,
        collector: ResearchStepRunner,
        enricher: ResearchStepRunner,
        *,
        finalizer: ResearchStepRunner,
    ) -> None:
        self._collector = collector
        self._enricher = enricher
        self._finalizer = finalizer

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        """只向与任务状态匹配的单一阶段执行器转发一次。"""
        if job.state in {TaskState.COLLECTING_SEARCH, TaskState.COLLECTING_DETAILS}:
            await self._collector.run_step(job, worker_fence=worker_fence, now=now)
        elif job.state is TaskState.AWAITING_SHORTLIST:
            await self._finalizer.run_step(job, worker_fence=worker_fence, now=now)
        elif job.state is TaskState.ENRICHING:
            await self._enricher.run_step(job, worker_fence=worker_fence, now=now)
            await self._finalizer.run_step(job, worker_fence=worker_fence, now=now)


def _parse_profile_payload(
    payload: object | None,
    *,
    expected_seller_id: str,
    source: str,
) -> tuple[ParsedSellerProfile | None, bool]:
    if _authoritative_profile_mismatch(payload, expected_seller_id):
        return None, True
    module_profile, module_mismatch = _parse_module_profile(
        payload,
        expected_seller_id=expected_seller_id,
        source=source,
    )
    if module_mismatch:
        return None, True
    if module_profile is not None:
        return module_profile, False

    candidates = _profile_candidates(payload)
    idless: list[tuple[int, Mapping[str, object]]] = []
    matching: list[tuple[int, Mapping[str, object]]] = []
    for node in candidates:
        explicit_ids, invalid_id = _profile_identifiers(node)
        if invalid_id or any(identifier != expected_seller_id for identifier in explicit_ids):
            return None, True
        score = sum(key in node for key in _PROFILE_SIGNAL_KEYS)
        if not explicit_ids:
            idless.append((score, node))
        else:
            matching.append((score, node))

    pool = matching or idless
    if not pool:
        return None, False
    _, selected = max(pool, key=lambda item: item[0])
    display_name = _first_public_text(selected, _PROFILE_NAME_KEYS)
    metrics = _parse_public_metrics(selected)
    if display_name is None and not metrics:
        return None, False
    return (
        ParsedSellerProfile(
            seller_id=expected_seller_id,
            display_name=display_name,
            public_metrics=metrics,
            source=source,
        ),
        False,
    )


def _authoritative_profile_mismatch(payload: object | None, expected_seller_id: str) -> bool:
    root = _as_mapping(payload)
    data = None if root is None else _as_mapping(root.get("data"))
    module = None if data is None else _as_mapping(data.get("module"))
    nodes = (
        None if module is None else _as_mapping(module.get("base")),
        None if data is None else _as_mapping(data.get("userDO")),
        None if data is None else _as_mapping(data.get("user")),
        None if data is None else _as_mapping(data.get("sellerDO")),
        None if data is None else _as_mapping(data.get("seller")),
        None if data is None else _as_mapping(data.get("profile")),
    )
    for node in nodes:
        if node is None:
            continue
        identifiers, invalid_id = _profile_identifiers(node)
        if invalid_id or any(identifier != expected_seller_id for identifier in identifiers):
            return True
    return False


def _parse_module_profile(
    payload: object | None,
    *,
    expected_seller_id: str,
    source: str,
) -> tuple[ParsedSellerProfile | None, bool]:
    root = _as_mapping(payload)
    data = None if root is None else _as_mapping(root.get("data"))
    module = None if data is None else _as_mapping(data.get("module"))
    base = None if module is None else _as_mapping(module.get("base"))
    tabs = None if module is None else _as_mapping(module.get("tabs"))
    if base is None:
        return None, False
    explicit_ids, invalid_id = _profile_identifiers(base)
    if invalid_id or any(identifier != expected_seller_id for identifier in explicit_ids):
        return None, True
    display_name = _first_public_text(base, _PROFILE_NAME_KEYS)
    metrics = _parse_public_metrics(base)
    raw_tags = base.get("ylzTags")
    if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes, bytearray)):
        for raw_tag in cast(Sequence[object], raw_tags):
            tag = _as_mapping(raw_tag)
            attributes = None if tag is None else _as_mapping(tag.get("attributes"))
            role = None if attributes is None else _public_text(attributes.get("role"))
            text = None if tag is None else _public_text(tag.get("text"))
            if role == "seller" and text is not None:
                metrics.setdefault("seller_credit_level", text)
            elif role == "buyer" and text is not None:
                metrics.setdefault("buyer_credit_level", text)
    if tabs is not None:
        for tab_key, metric_key in (("item", "item_count"), ("rate", "rating_count")):
            tab = _as_mapping(tabs.get(tab_key))
            number = None if tab is None else tab.get("number")
            if type(number) is int and number >= 0:
                metrics[metric_key] = number
    if display_name is None and not metrics:
        return None, False
    return (
        ParsedSellerProfile(
            seller_id=expected_seller_id,
            display_name=display_name,
            public_metrics=metrics,
            source=source,
        ),
        False,
    )


def _profile_candidates(payload: object | None) -> tuple[Mapping[str, object], ...]:
    if payload is None:
        return ()
    queue: deque[tuple[object, int]] = deque([(payload, 0)])
    result: list[Mapping[str, object]] = []
    visited = 0
    while queue and visited < _MAX_PROFILE_NODES:
        value, depth = queue.popleft()
        visited += 1
        if depth > _MAX_PROFILE_DEPTH:
            continue
        mapping = _as_mapping(value)
        if mapping is not None:
            if any(key in mapping for key in _PROFILE_SIGNAL_KEYS):
                result.append(mapping)
            if depth >= _MAX_PROFILE_DEPTH:
                continue
            preferred = (
                "userDO",
                "user",
                "seller",
                "profile",
                "data",
                "result",
                "module",
                "base",
                "tabs",
            )
            queued_ids: set[int] = set()
            for key in preferred:
                if visited + len(queue) >= _MAX_PROFILE_NODES:
                    break
                child = mapping.get(key)
                if child is not None and _is_profile_container(child):
                    queued_ids.add(id(child))
                    queue.append((child, depth + 1))
            for key, child in mapping.items():
                if visited + len(queue) >= _MAX_PROFILE_NODES:
                    break
                if (
                    key not in _PROFILE_IGNORED_CONTAINER_KEYS
                    and id(child) not in queued_ids
                    and _is_profile_container(child)
                ):
                    queue.append((child, depth + 1))
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            for child in cast(Sequence[object], value):
                if visited + len(queue) >= _MAX_PROFILE_NODES:
                    break
                queue.append((child, depth + 1))
    return tuple(result)


def _parse_public_metrics(node: Mapping[str, object]) -> dict[str, object]:
    nested = _as_mapping(node.get("publicMetrics")) or _as_mapping(node.get("public_metrics"))
    sources = (node,) if nested is None else (node, nested)
    metrics: dict[str, object] = {}
    for target, aliases in _TEXT_METRIC_ALIASES.items():
        value = _first_from_sources(sources, aliases)
        parsed = _public_text(value)
        if parsed is not None:
            metrics[target] = parsed
    for target, aliases in _COUNT_METRIC_ALIASES.items():
        value = _first_from_sources(sources, aliases)
        if type(value) is int and value >= 0:
            metrics[target] = value
    verified = _first_from_sources(sources, ("verified", "isVerified", "is_verified"))
    if isinstance(verified, bool):
        metrics["verified"] = verified
    for target, aliases in _SCALAR_METRIC_ALIASES.items():
        value = _first_from_sources(sources, aliases)
        parsed = _public_scalar(value)
        if parsed is not None:
            metrics[target] = parsed
    if "zhima_level" not in metrics:
        zhima = _as_mapping(node.get("zhimaLevelInfo"))
        if zhima is not None:
            level = _first_public_text(zhima, ("levelName", "level_name"))
            if level is not None:
                metrics["zhima_level"] = level
    return metrics


def _prepare_seller_attempt(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    seller_id: str,
) -> None:
    event = connection.execute(
        "SELECT job_id, navigation_kind, outcome, reserved_at FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    pending = int(
        connection.execute(
            """
            SELECT count(*)
            FROM candidate_enrichment enrichment
            JOIN item_detail detail
              ON detail.job_id = enrichment.job_id AND detail.item_id = enrichment.item_id
            WHERE enrichment.job_id = ? AND enrichment.seller_status = 'pending'
              AND detail.seller_id = ?
            """,
            (job_id, seller_id),
        ).fetchone()[0]
    )
    called = connection.execute(
        """
        SELECT 1 FROM seller_attempt attempt
        JOIN budget_event old_event ON old_event.budget_event_id = attempt.budget_event_id
        WHERE attempt.job_id = ? AND attempt.seller_id = ?
          AND old_event.platform_called_at IS NOT NULL
        LIMIT 1
        """,
        (job_id, seller_id),
    ).fetchone()
    if (
        event is None
        or str(event["job_id"]) != job_id
        or str(event["navigation_kind"]) != NavigationKind.SELLER.value
        or str(event["outcome"]) != "reserved"
        or pending < 1
        or called is not None
    ):
        raise EnrichmentStateError("卖家预算预留与短名单检查点不一致。")
    attempt_number = int(
        connection.execute(
            "SELECT COALESCE(max(attempt_number), 0) + 1 FROM seller_attempt WHERE job_id = ? AND seller_id = ?",
            (job_id, seller_id),
        ).fetchone()[0]
    )
    connection.execute(
        """
        INSERT INTO seller_attempt(
            job_id, seller_id, budget_event_id, attempt_number, status, reserved_at
        ) VALUES (?, ?, ?, ?, 'reserved', ?)
        """,
        (job_id, seller_id, budget_event_id, attempt_number, str(event["reserved_at"])),
    )
    cursor = connection.execute(
        """
        UPDATE candidate_enrichment
        SET seller_status = 'collecting', updated_at = ?
        WHERE job_id = ? AND seller_status = 'pending'
          AND item_id IN (
              SELECT item_id FROM item_detail WHERE job_id = ? AND seller_id = ?
          )
        """,
        (str(event["reserved_at"]), job_id, job_id, seller_id),
    )
    if cursor.rowcount != pending:
        raise EnrichmentPersistenceError("卖家候选无法原子进入采集中状态。")


def _prepare_refresh_attempt(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    item_id: str,
) -> None:
    event = connection.execute(
        "SELECT job_id, navigation_kind, outcome, reserved_at FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    candidate = connection.execute(
        """
        SELECT availability_requested, availability_status
        FROM candidate_enrichment WHERE job_id = ? AND item_id = ?
        """,
        (job_id, item_id),
    ).fetchone()
    attempt_history = tuple(
        connection.execute(
            """
        SELECT attempt.attempt_number, attempt.status, attempt.error_code,
               old_event.navigation_kind, old_event.outcome, old_event.platform_called_at,
               snapshot.refresh_snapshot_id,
               snapshot.availability_status AS snapshot_status
        FROM shortlist_refresh_attempt attempt
        JOIN budget_event old_event ON old_event.budget_event_id = attempt.budget_event_id
        LEFT JOIN shortlist_refresh_snapshot snapshot
          ON snapshot.refresh_attempt_id = attempt.refresh_attempt_id
        WHERE attempt.job_id = ? AND attempt.item_id = ?
        ORDER BY attempt.attempt_number
        """,
            (job_id, item_id),
        )
    )
    repair_target = _active_terminal_repair_target(
        connection,
        job_id=job_id,
        item_id=item_id,
        kind="availability",
    )
    numbered_history_valid = all(
        int(row["attempt_number"]) == position for position, row in enumerate(attempt_history, start=1)
    )
    repair_base_valid = bool(
        repair_target
        and attempt_history
        and int(attempt_history[0]["attempt_number"]) == 1
        and str(attempt_history[0]["status"]) == "succeeded"
        and attempt_history[0]["error_code"] is None
        and str(attempt_history[0]["navigation_kind"]) == NavigationKind.DETAIL.value
        and str(attempt_history[0]["outcome"]) == "completed"
        and attempt_history[0]["platform_called_at"] is not None
        and attempt_history[0]["refresh_snapshot_id"] is not None
        and str(attempt_history[0]["snapshot_status"]) == "unknown"
    )
    retry_history = attempt_history[1:] if repair_target else attempt_history
    cancelled_before_call_history_valid = all(
        str(row["status"]) == "cancelled"
        and str(row["error_code"]) == "worker_crash_before_platform_call"
        and str(row["navigation_kind"]) == NavigationKind.DETAIL.value
        and str(row["outcome"]) == "cancelled_without_call"
        and row["platform_called_at"] is None
        and row["refresh_snapshot_id"] is None
        and row["snapshot_status"] is None
        for row in retry_history
    )
    refresh_history_valid = bool(
        numbered_history_valid
        and cancelled_before_call_history_valid
        and (repair_base_valid if repair_target else True)
    )
    if (
        event is None
        or str(event["job_id"]) != job_id
        or str(event["navigation_kind"]) != NavigationKind.DETAIL.value
        or str(event["outcome"]) != "reserved"
        or candidate is None
        or not bool(candidate["availability_requested"])
        or str(candidate["availability_status"]) != "pending"
        or not refresh_history_valid
    ):
        raise EnrichmentStateError("在售刷新预算预留与短名单检查点不一致。")
    attempt_number = len(attempt_history) + 1
    connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status, reserved_at
        ) VALUES (?, ?, ?, ?, 'reserved', ?)
        """,
        (job_id, item_id, budget_event_id, attempt_number, str(event["reserved_at"])),
    )
    cursor = connection.execute(
        """
        UPDATE candidate_enrichment
        SET availability_status = 'collecting', updated_at = ?
        WHERE job_id = ? AND item_id = ? AND availability_requested = 1
          AND availability_status = 'pending'
        """,
        (str(event["reserved_at"]), job_id, item_id),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("在售刷新候选无法原子进入采集中状态。")


def _commit_refresh_result(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    item_id: str,
    result: _RefreshCollectionResult,
    observed_at: datetime,
) -> None:
    detail = result.detail
    if detail is None:
        _commit_refresh_failure(
            connection,
            budget_event_id=budget_event_id,
            job=job,
            item_id=item_id,
            error_code=result.error_code or "refresh_parse_error",
            observed_at=observed_at,
        )
        return
    if detail.item_id != item_id:
        raise EnrichmentPersistenceError("在售刷新解析结果身份与短名单候选不一致。")
    event, attempt = _refresh_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job.job_id,
        item_id=item_id,
    )
    timestamp = _format_time(observed_at)
    safe_details = {
        "source": detail.source.value,
        "availability_status": detail.availability_status.value,
        "issues": list(detail.issues),
    }
    cursor = connection.execute(
        """
        UPDATE shortlist_refresh_attempt
        SET status = 'succeeded', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = NULL, safe_details_json = ?
        WHERE refresh_attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            _canonical_json(safe_details),
            int(attempt["refresh_attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("在售刷新尝试状态已变化，禁止重复提交。")
    snapshot = {
        "source": detail.source.value,
        "item_id": detail.item_id,
        "availability_status": detail.availability_status.value,
        "title": detail.title,
        "price_cents": detail.price_cents,
        "public_comments": list(detail.public_comments),
        "issues": list(detail.issues),
    }
    connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_attempt_id, job_id, item_id, availability_status,
            checked_at, title, price_cents, source, refresh_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(attempt["refresh_attempt_id"]),
            job.job_id,
            item_id,
            detail.availability_status.value,
            timestamp,
            detail.title,
            detail.price_cents,
            detail.source.value,
            _canonical_json(snapshot),
        ),
    )
    candidate_cursor = connection.execute(
        """
        UPDATE candidate_enrichment
        SET availability_status = 'succeeded', updated_at = ?
        WHERE job_id = ? AND item_id = ? AND availability_requested = 1
          AND availability_status = 'collecting'
        """,
        (timestamp, job.job_id, item_id),
    )
    if candidate_cursor.rowcount != 1:
        raise EnrichmentPersistenceError("在售刷新结果没有匹配的短名单候选。")
    _bump_enrichment_job(connection, job, observed_at)


def _commit_refresh_failure(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    item_id: str,
    error_code: str,
    observed_at: datetime,
) -> None:
    event, attempt = _refresh_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job.job_id,
        item_id=item_id,
    )
    timestamp = _format_time(observed_at)
    cursor = connection.execute(
        """
        UPDATE shortlist_refresh_attempt
        SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = ?, safe_details_json = ?
        WHERE refresh_attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            error_code,
            _canonical_json({"error_code": error_code}),
            int(attempt["refresh_attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("失败在售刷新尝试状态已变化。")
    candidate_cursor = connection.execute(
        """
        UPDATE candidate_enrichment
        SET availability_status = 'failed', updated_at = ?
        WHERE job_id = ? AND item_id = ? AND availability_requested = 1
          AND availability_status = 'collecting'
        """,
        (timestamp, job.job_id, item_id),
    )
    if candidate_cursor.rowcount != 1:
        raise EnrichmentPersistenceError("失败在售刷新没有匹配的短名单候选。")
    _bump_enrichment_job(connection, job, observed_at, allow_cancelled=True)


def _commit_refresh_cancelled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    item_id: str,
    observed_at: datetime,
) -> None:
    event, attempt = _refresh_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job_id,
        item_id=item_id,
    )
    job = connection.execute(
        "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if job is None or str(job["state"]) != TaskState.CANCELLED.value or not bool(job["cancel_requested"]):
        raise EnrichmentPersistenceError("在售刷新取消检查点缺少已取消任务。")
    timestamp = _format_time(observed_at)
    cursor = connection.execute(
        """
        UPDATE shortlist_refresh_attempt
        SET status = 'cancelled', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = 'cancelled_during_platform_call',
            safe_details_json = '{"error_code":"cancelled_during_platform_call"}'
        WHERE refresh_attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            int(attempt["refresh_attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("在售刷新取消尝试状态已变化。")
    connection.execute(
        """
        UPDATE candidate_enrichment
        SET availability_status = 'failed', updated_at = ?
        WHERE job_id = ? AND item_id = ? AND availability_requested = 1
          AND availability_status IN ('pending', 'collecting')
        """,
        (timestamp, job_id, item_id),
    )


def _commit_seller_result(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    seller_id: str,
    result: _SellerCollectionResult,
    observed_at: datetime,
) -> None:
    if result.profile is None:
        _commit_seller_failure(
            connection,
            budget_event_id=budget_event_id,
            job=job,
            seller_id=seller_id,
            error_code=result.error_code or "seller_profile_invalid",
            observed_at=observed_at,
        )
        return
    if result.profile.seller_id != seller_id:
        raise EnrichmentPersistenceError("卖家解析结果身份与尝试不一致。")
    event, attempt = _seller_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job.job_id,
        seller_id=seller_id,
    )
    timestamp = _format_time(observed_at)
    safe_details = {
        "source": result.profile.source,
        "issues": list(result.profile.issues),
    }
    cursor = connection.execute(
        """
        UPDATE seller_attempt
        SET status = 'succeeded', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = NULL, safe_details_json = ?
        WHERE seller_attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            _canonical_json(safe_details),
            int(attempt["seller_attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("卖家尝试状态已变化，禁止重复提交。")
    connection.execute(
        """
        INSERT INTO seller_snapshot(
            seller_attempt_id, job_id, seller_id, display_name,
            public_metrics_json, collected_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            int(attempt["seller_attempt_id"]),
            job.job_id,
            seller_id,
            result.profile.display_name,
            _canonical_json(result.profile.public_metrics),
            timestamp,
        ),
    )
    connection.execute(
        "UPDATE seller SET last_seen_at = max(last_seen_at, ?) WHERE seller_id = ?",
        (timestamp, seller_id),
    )
    _update_seller_candidates(connection, job.job_id, seller_id, "succeeded", timestamp)
    _bump_enrichment_job(connection, job, observed_at)


def _commit_seller_failure(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job: JobRecord,
    seller_id: str,
    error_code: str,
    observed_at: datetime,
) -> None:
    event, attempt = _seller_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job.job_id,
        seller_id=seller_id,
    )
    timestamp = _format_time(observed_at)
    cursor = connection.execute(
        """
        UPDATE seller_attempt
        SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = ?, safe_details_json = ?
        WHERE seller_attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            error_code,
            _canonical_json({"error_code": error_code}),
            int(attempt["seller_attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("失败卖家尝试状态已变化，禁止重复提交。")
    _update_seller_candidates(connection, job.job_id, seller_id, "failed", timestamp)
    _bump_enrichment_job(connection, job, observed_at, allow_cancelled=True)


def _commit_seller_cancelled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    seller_id: str,
    observed_at: datetime,
) -> None:
    event, attempt = _seller_event_and_attempt(
        connection,
        budget_event_id=budget_event_id,
        job_id=job_id,
        seller_id=seller_id,
    )
    job = connection.execute(
        "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if job is None or str(job["state"]) != TaskState.CANCELLED.value or not bool(job["cancel_requested"]):
        raise EnrichmentPersistenceError("卖家取消检查点缺少已取消任务。")
    timestamp = _format_time(observed_at)
    cursor = connection.execute(
        """
        UPDATE seller_attempt
        SET status = 'cancelled', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = 'cancelled_during_platform_call',
            safe_details_json = '{"error_code":"cancelled_during_platform_call"}'
        WHERE seller_attempt_id = ? AND status = 'reserved'
        """,
        (
            str(event["platform_called_at"] or event["reserved_at"]),
            timestamp,
            int(attempt["seller_attempt_id"]),
        ),
    )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("卖家取消尝试状态已变化，禁止重复提交。")
    _update_seller_candidates(connection, job_id, seller_id, "failed", timestamp)


def _commit_image_result(
    connection: sqlite3.Connection,
    *,
    job: JobRecord,
    image_id: int,
    item_id: str,
    status: str,
    reason: str,
    sanitized: SanitizedImage | None,
    cached_name: str | None,
    observed_at: datetime,
) -> None:
    timestamp = _format_time(observed_at)
    stored = connection.execute(
        """
        SELECT image.status, image.position, enrichment.image_requested
        FROM item_image image
        JOIN candidate_enrichment enrichment
          ON enrichment.job_id = image.job_id AND enrichment.item_id = image.item_id
        WHERE image.image_id = ? AND image.job_id = ? AND image.item_id = ?
        """,
        (image_id, job.job_id, item_id),
    ).fetchone()
    if (
        stored is None
        or str(stored["status"]) != "metadata_only"
        or not bool(stored["image_requested"])
        or int(stored["position"]) > DEFAULT_SAFETY_POLICY.max_images_per_candidate
    ):
        raise EnrichmentPersistenceError("图片结果与当前短名单检查点不一致。")
    if status == "cached":
        if sanitized is None or cached_name is None:
            raise EnrichmentPersistenceError("缓存图片缺少净化内容或固定文件名。")
        cursor = connection.execute(
            """
            UPDATE item_image
            SET status = 'cached', mime_type = ?, byte_size = ?, width = ?, height = ?,
                sha256 = ?, cached_name = ?, rejection_reason = NULL, collected_at = ?
            WHERE image_id = ? AND status = 'metadata_only'
            """,
            (
                sanitized.mime_type,
                len(sanitized.body),
                sanitized.width,
                sanitized.height,
                sanitized.sha256,
                cached_name,
                timestamp,
                image_id,
            ),
        )
    else:
        if status not in {"rejected", "failed"} or not reason:
            raise EnrichmentPersistenceError("图片失败结果缺少固定状态或原因。")
        cursor = connection.execute(
            """
            UPDATE item_image
            SET status = ?, rejection_reason = ?, collected_at = ?
            WHERE image_id = ? AND status = 'metadata_only'
            """,
            (status, reason, timestamp, image_id),
        )
    if cursor.rowcount != 1:
        raise EnrichmentPersistenceError("图片检查点已变化，禁止重复提交。")

    remaining = int(
        connection.execute(
            """
            SELECT count(*) FROM item_image
            WHERE job_id = ? AND item_id = ? AND position <= ? AND status = 'metadata_only'
            """,
            (job.job_id, item_id, DEFAULT_SAFETY_POLICY.max_images_per_candidate),
        ).fetchone()[0]
    )
    if remaining:
        image_status = "pending"
    else:
        cached_count = int(
            connection.execute(
                """
                SELECT count(*) FROM item_image
                WHERE job_id = ? AND item_id = ? AND position <= ? AND status = 'cached'
                """,
                (job.job_id, item_id, DEFAULT_SAFETY_POLICY.max_images_per_candidate),
            ).fetchone()[0]
        )
        image_status = "succeeded" if cached_count else "failed"
    connection.execute(
        """
        UPDATE candidate_enrichment
        SET image_status = ?, updated_at = ?
        WHERE job_id = ? AND item_id = ? AND image_requested = 1
        """,
        (image_status, timestamp, job.job_id, item_id),
    )
    _bump_enrichment_job(connection, job, observed_at)


def _image_step_is_current(
    connection: sqlite3.Connection,
    job: JobRecord,
    *,
    image_id: int,
) -> bool:
    row = connection.execute(
        """
        SELECT research.state, research.revision, research.cancel_requested,
               image.status, image.position, enrichment.image_requested,
               enrichment.image_status
        FROM research_job research
        JOIN item_image image ON image.job_id = research.job_id
        JOIN candidate_enrichment enrichment
          ON enrichment.job_id = image.job_id AND enrichment.item_id = image.item_id
        WHERE research.job_id = ? AND image.image_id = ?
        """,
        (job.job_id, image_id),
    ).fetchone()
    return bool(
        row is not None
        and _enrichment_row_is_current(row, job)
        and str(row["status"]) == "metadata_only"
        and int(row["position"]) <= DEFAULT_SAFETY_POLICY.max_images_per_candidate
        and bool(row["image_requested"])
        and str(row["image_status"]) in {"pending", "collecting"}
    )


def _enrichment_job_is_current(connection: sqlite3.Connection, job: JobRecord) -> bool:
    row = connection.execute(
        "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    return bool(row is not None and _enrichment_row_is_current(row, job))


def _enrichment_row_is_current(row: sqlite3.Row, job: JobRecord) -> bool:
    return bool(
        str(row["state"]) == TaskState.ENRICHING.value
        and int(row["revision"]) == job.revision
        and not bool(row["cancel_requested"])
    )


def _seller_event_and_attempt(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    seller_id: str,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    event = connection.execute(
        "SELECT * FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    attempt = connection.execute(
        "SELECT * FROM seller_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    if (
        event is None
        or attempt is None
        or str(event["job_id"]) != job_id
        or str(event["navigation_kind"]) != NavigationKind.SELLER.value
        or str(event["outcome"]) != "platform_called"
        or str(attempt["job_id"]) != job_id
        or str(attempt["seller_id"]) != seller_id
        or str(attempt["status"]) != "reserved"
    ):
        raise EnrichmentPersistenceError("卖家尝试与已授权预算事件不一致。")
    return event, attempt


def _refresh_event_and_attempt(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
    item_id: str,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    event = connection.execute(
        "SELECT * FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    attempt = connection.execute(
        "SELECT * FROM shortlist_refresh_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    if (
        event is None
        or attempt is None
        or str(event["job_id"]) != job_id
        or str(event["navigation_kind"]) != NavigationKind.DETAIL.value
        or str(event["outcome"]) != "platform_called"
        or str(attempt["job_id"]) != job_id
        or str(attempt["item_id"]) != item_id
        or str(attempt["status"]) != "reserved"
    ):
        raise EnrichmentPersistenceError("在售刷新尝试与已授权预算事件不一致。")
    return event, attempt


def _update_seller_candidates(
    connection: sqlite3.Connection,
    job_id: str,
    seller_id: str,
    status: str,
    timestamp: str,
) -> None:
    cursor = connection.execute(
        """
        UPDATE candidate_enrichment
        SET seller_status = ?, updated_at = ?
        WHERE job_id = ? AND seller_requested = 1
          AND seller_status IN ('pending', 'collecting')
          AND item_id IN (
              SELECT item_id FROM item_detail WHERE job_id = ? AND seller_id = ?
          )
        """,
        (status, timestamp, job_id, job_id, seller_id),
    )
    if cursor.rowcount < 1:
        raise EnrichmentPersistenceError("卖家结果没有匹配的短名单候选。")


def _bump_enrichment_job(
    connection: sqlite3.Connection,
    job: JobRecord,
    observed_at: datetime,
    *,
    allow_cancelled: bool = False,
) -> None:
    cursor = connection.execute(
        """
        UPDATE research_job
        SET updated_at = ?, revision = revision + 1
        WHERE job_id = ? AND state = 'enriching' AND revision = ?
          AND cancel_requested = 0
        """,
        (_format_time(observed_at), job.job_id, job.revision),
    )
    if cursor.rowcount == 1:
        return
    if allow_cancelled:
        row = connection.execute(
            "SELECT state, cancel_requested FROM research_job WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()
        if row is not None and str(row["state"]) == TaskState.CANCELLED.value and bool(row["cancel_requested"]):
            return
    raise EnrichmentPersistenceError("卖家或图片提交时任务状态已变化，全部变更已回滚。")


def _seller_failure_is_settled(
    connection: sqlite3.Connection,
    job_id: str,
    seller_id: str,
    operation_key: str,
) -> bool:
    row = connection.execute(
        """
        SELECT attempt.status
        FROM budget_event event
        JOIN seller_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        WHERE event.reservation_id = ? AND attempt.job_id = ? AND attempt.seller_id = ?
        """,
        (operation_key, job_id, seller_id),
    ).fetchone()
    pending = int(
        connection.execute(
            """
            SELECT count(*) FROM candidate_enrichment enrichment
            JOIN item_detail detail
              ON detail.job_id = enrichment.job_id AND detail.item_id = enrichment.item_id
            WHERE enrichment.job_id = ? AND detail.seller_id = ?
              AND enrichment.seller_status IN ('pending', 'collecting')
            """,
            (job_id, seller_id),
        ).fetchone()[0]
    )
    return bool(row is not None and str(row["status"]) == "permanent_failure" and pending == 0)


def _seller_cancelled_is_settled(
    connection: sqlite3.Connection,
    job_id: str,
    seller_id: str,
    operation_key: str,
) -> bool:
    row = connection.execute(
        """
        SELECT attempt.status, attempt.error_code
        FROM budget_event event
        JOIN seller_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        WHERE event.reservation_id = ? AND attempt.job_id = ? AND attempt.seller_id = ?
        """,
        (operation_key, job_id, seller_id),
    ).fetchone()
    return bool(
        row is not None
        and str(row["status"]) == "cancelled"
        and str(row["error_code"]) in {"cancelled_before_platform_call", "cancelled_during_platform_call"}
    )


def _refresh_failure_is_settled(
    connection: sqlite3.Connection,
    job_id: str,
    item_id: str,
    operation_key: str,
) -> bool:
    row = connection.execute(
        """
        SELECT attempt.status, enrichment.availability_status
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt
          ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment enrichment
          ON enrichment.job_id = attempt.job_id AND enrichment.item_id = attempt.item_id
        WHERE event.reservation_id = ? AND attempt.job_id = ? AND attempt.item_id = ?
        """,
        (operation_key, job_id, item_id),
    ).fetchone()
    return bool(
        row is not None and str(row["status"]) == "permanent_failure" and str(row["availability_status"]) == "failed"
    )


def _refresh_cancelled_is_settled(
    connection: sqlite3.Connection,
    job_id: str,
    item_id: str,
    operation_key: str,
) -> bool:
    row = connection.execute(
        """
        SELECT attempt.status, attempt.error_code
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt
          ON attempt.budget_event_id = event.budget_event_id
        WHERE event.reservation_id = ? AND attempt.job_id = ? AND attempt.item_id = ?
        """,
        (operation_key, job_id, item_id),
    ).fetchone()
    return bool(
        row is not None
        and str(row["status"]) == "cancelled"
        and str(row["error_code"]) in {"cancelled_before_platform_call", "cancelled_during_platform_call"}
    )


def _load_shortlist_evidence(
    connection: sqlite3.Connection,
    job_id: str,
    item_ids: tuple[str, ...],
) -> dict[str, sqlite3.Row]:
    if not item_ids:
        return {}
    try:
        profile_record = ResearchRepository(connection).get_selection_profile(job_id)
    except RepositoryError:
        raise EnrichmentStateError("当前筛选档案无法通过完整性校验，不能提交短名单。") from None
    if profile_record is None:
        raise EnrichmentStateError("当前筛选档案缺失，不能提交短名单。")
    placeholders = ",".join("?" for _ in item_ids)
    rows = tuple(
        connection.execute(
            f"""
            SELECT item.item_id, item.relevance, item.detail_status,
                   item.detail_selected, item.selection_evidence_json,
                   item.detail_signals_json, detail.seller_id,
                   detail.price_cents, detail.availability_status
            FROM research_item item
            JOIN item_detail detail
              ON detail.job_id = item.job_id AND detail.item_id = item.item_id
            WHERE item.job_id = ? AND item.item_id IN ({placeholders})
            """,
            (job_id, *item_ids),
        )
    )
    evidence = {str(row["item_id"]): row for row in rows}
    if len(evidence) != len(item_ids):
        raise EnrichmentInputError("短名单包含跨任务、缺失详情或未知商品。")
    for row in evidence.values():
        decision = evaluate_hard_eligibility(
            profile=profile_record.profile,
            profile_revision=profile_record.revision,
            relevance=str(row["relevance"]),
            detail_status=str(row["detail_status"]),
            detail_selected=bool(row["detail_selected"]),
            availability_status=str(row["availability_status"]),
            price_cents=int(row["price_cents"]),
            selection_evidence=_parse_shortlist_json_object(
                row["selection_evidence_json"],
                label="列表筛选证据",
            ),
            detail_signals=_parse_shortlist_json_object(
                row["detail_signals_json"],
                label="详情筛选信号",
            ),
        )
        if not decision.evidence_valid:
            raise EnrichmentStateError("短名单硬资格证据不完整或已过期，禁止继续补证据。")
        if not decision.eligible:
            raise EnrichmentInputError(f"短名单包含当前不符合硬资格的商品（{decision.reason}）。")
    return evidence


def _parse_shortlist_json_object(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, str):
        raise EnrichmentStateError(f"{label}不是 JSON 对象，不能提交短名单。")
    try:
        parsed = cast(object, json.loads(value))
    except (json.JSONDecodeError, TypeError, ValueError):
        raise EnrichmentStateError(f"{label}不是有效 JSON，不能提交短名单。") from None
    if not isinstance(parsed, dict):
        raise EnrichmentStateError(f"{label}不是 JSON 对象，不能提交短名单。")
    mapping = cast(dict[object, object], parsed)
    if not all(isinstance(key, str) for key in mapping):
        raise EnrichmentStateError(f"{label}不是 JSON 对象，不能提交短名单。")
    return cast(dict[str, object], mapping)


def _initial_image_status(connection: sqlite3.Connection, job_id: str, item_id: str) -> str:
    rows = tuple(
        connection.execute(
            """
            SELECT status FROM item_image
            WHERE job_id = ? AND item_id = ? AND position <= ?
            ORDER BY position
            """,
            (job_id, item_id, DEFAULT_SAFETY_POLICY.max_images_per_candidate),
        )
    )
    if not rows:
        return "skipped"
    if any(str(row["status"]) == "metadata_only" for row in rows):
        return "pending"
    return "succeeded" if any(str(row["status"]) == "cached" for row in rows) else "failed"


def _shortlist_matches(
    rows: tuple[sqlite3.Row, ...],
    sellers: tuple[str, ...],
    images: tuple[str, ...],
    availability: tuple[str, ...],
) -> bool:
    image_set = set(images)
    availability_set = set(availability)
    return len(rows) == len(sellers) and all(
        str(row["item_id"]) == item_id
        and bool(row["seller_requested"])
        and bool(row["image_requested"]) == (item_id in image_set)
        and bool(row["availability_requested"]) == (item_id in availability_set)
        for row, item_id in zip(rows, sellers, strict=True)
    )


def _legacy_availability_repair_targets(
    connection: sqlite3.Connection,
    job_id: str,
    item_ids: tuple[str, ...],
) -> tuple[str, ...]:
    if not item_ids:
        return ()
    placeholders = ",".join("?" for _ in item_ids)
    rows = tuple(
        connection.execute(
            f"""
            SELECT enrichment.item_id,
                   enrichment.availability_status AS enrichment_status,
                   snapshot.availability_status AS snapshot_status,
                   snapshot.source, snapshot.refresh_snapshot_json,
                   attempt.attempt_number, attempt.status AS attempt_status,
                   attempt.error_code, attempt.safe_details_json,
                   event.navigation_kind, event.platform_called_at, event.outcome
            FROM candidate_enrichment enrichment
            LEFT JOIN latest_shortlist_refresh_snapshot snapshot
              ON snapshot.job_id = enrichment.job_id AND snapshot.item_id = enrichment.item_id
            LEFT JOIN shortlist_refresh_attempt attempt
              ON attempt.refresh_attempt_id = snapshot.refresh_attempt_id
            LEFT JOIN budget_event event
              ON event.budget_event_id = attempt.budget_event_id
            WHERE enrichment.job_id = ?
              AND enrichment.item_id IN ({placeholders})
              AND enrichment.availability_requested = 1
            """,
            (job_id, *item_ids),
        )
    )
    by_item = {str(row["item_id"]): row for row in rows}
    targets: list[str] = []
    for item_id in item_ids:
        row = by_item.get(item_id)
        if row is None:
            continue
        if (
            str(row["enrichment_status"]) != "succeeded"
            or str(row["snapshot_status"]) != "unknown"
            or str(row["source"]) != "network_response"
            or int(row["attempt_number"] or 0) != 1
            or str(row["attempt_status"]) != "succeeded"
            or row["error_code"] is not None
            or str(row["navigation_kind"]) != NavigationKind.DETAIL.value
            or row["platform_called_at"] is None
            or str(row["outcome"]) != "completed"
            or not _legacy_invalid_availability_evidence(row["safe_details_json"])
            or not _legacy_invalid_availability_evidence(row["refresh_snapshot_json"])
        ):
            continue
        targets.append(item_id)
    return tuple(targets)


def _legacy_image_repair_targets(
    connection: sqlite3.Connection,
    job_id: str,
    item_ids: tuple[str, ...],
) -> tuple[tuple[int, str, str, str], ...]:
    if not item_ids:
        return ()
    placeholders = ",".join("?" for _ in item_ids)
    rows = tuple(
        connection.execute(
            f"""
            SELECT image.image_id, image.item_id, image.source_url, image.source_host,
                   image.status, image.rejection_reason, image.mime_type, image.byte_size,
                   image.width, image.height, image.sha256, image.cached_name,
                   enrichment.image_status,
                   refresh.availability_status AS refreshed_availability_status
            FROM item_image image
            JOIN candidate_enrichment enrichment
              ON enrichment.job_id = image.job_id AND enrichment.item_id = image.item_id
            LEFT JOIN latest_shortlist_refresh_snapshot refresh
              ON refresh.job_id = image.job_id AND refresh.item_id = image.item_id
            WHERE image.job_id = ? AND image.item_id IN ({placeholders})
              AND image.position <= ? AND enrichment.image_requested = 1
            ORDER BY enrichment.shortlist_rank, image.position
            """,
            (job_id, *item_ids, DEFAULT_SAFETY_POLICY.max_images_per_candidate),
        )
    )
    targets: list[tuple[int, str, str, str]] = []
    for row in rows:
        if (
            str(row["image_status"]) != "failed"
            or str(row["status"]) != "rejected"
            or str(row["rejection_reason"]) != _LEGACY_IMAGE_REJECTION_CODE
            or str(row["refreshed_availability_status"] or "") == "unavailable"
            or any(
                row[column] is not None
                for column in ("mime_type", "byte_size", "width", "height", "sha256", "cached_name")
            )
        ):
            continue
        source_url = str(row["source_url"])
        normalized_url = normalize_allowed_image_url(source_url)
        if normalized_url is None or normalized_url == source_url:
            continue
        try:
            source = urlsplit(source_url)
            normalized = urlsplit(normalized_url)
        except ValueError:
            continue
        source_host = (source.hostname or "").casefold()
        if (
            source.scheme.casefold() != "http"
            or source_host != str(row["source_host"]).casefold()
            or normalized.scheme != "https"
            or normalized.hostname != source_host
        ):
            continue
        targets.append((int(row["image_id"]), str(row["item_id"]), source_url, normalized_url))
    return tuple(targets)


def _legacy_invalid_availability_evidence(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed: object = json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    mapping = cast(dict[object, object], parsed)
    if mapping.get("source") != "network_response" or mapping.get("availability_status") != "unknown":
        return False
    issues = mapping.get("issues")
    if not isinstance(issues, list):
        return False
    issue_values = cast(list[object], issues)
    return "availability_status_invalid" in issue_values and all(isinstance(issue, str) for issue in issue_values)


def _active_terminal_repair_target(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    item_id: str,
    kind: str,
) -> bool:
    row = connection.execute(
        """
        SELECT 1
        FROM terminal_enrichment_repair_target target
        JOIN terminal_enrichment_repair repair
          ON repair.job_id = target.job_id AND repair.repair_key = target.repair_key
        WHERE target.job_id = ? AND target.item_id = ? AND target.kind = ?
          AND repair.outcome = 'active'
        LIMIT 1
        """,
        (job_id, item_id, kind),
    ).fetchone()
    return row is not None


def _validate_candidate_ids(
    values: Sequence[str],
    *,
    label: str,
    maximum: int,
    required: bool,
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes, bytearray)):
        raise EnrichmentInputError(f"{label}必须是商品 ID 序列。")
    normalized = tuple(_validate_identifier(value, f"{label}商品 ID") for value in values)
    if required and not normalized:
        raise EnrichmentInputError(f"{label}至少需要一项。")
    if len(normalized) > maximum:
        raise EnrichmentInputError(f"{label}最多允许 {maximum} 项。")
    if len(set(normalized)) != len(normalized):
        raise EnrichmentInputError(f"{label}不能包含重复商品。")
    return normalized


def _validate_seller_final_url(url: object, expected_seller_id: str) -> None:
    if not isinstance(url, str) or len(url) > 2048:
        raise EnrichmentInputError("卖家最终地址无效。")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise EnrichmentInputError("卖家最终地址无法安全解析。") from None
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower() != "www.goofish.com"
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.path.rstrip("/") != "/personal"
        or parsed.fragment
        or query.get("userId") != [expected_seller_id]
    ):
        raise EnrichmentInputError("卖家最终地址未通过身份和主机校验。")


def _validate_image_url(url: object) -> None:
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise ImageRejectedError("image_url_rejected", "图片地址无效。")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ImageRejectedError("image_url_rejected", "图片地址无法安全解析。") from None
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower() not in ALLOWED_IMAGE_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or not parsed.path
        or parsed.fragment
    ):
        raise ImageRejectedError("image_url_rejected", "图片地址未通过 HTTPS、域名或端口白名单。")


def _parse_content_length(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped.isascii() or not stripped.isdigit():
        raise ImageRejectedError("image_declared_size_rejected", "图片 Content-Length 无效。")
    return int(stripped)


def _normalize_content_type(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(";", 1)[0].strip().lower()


def _require_image_body(value: object) -> bytes:
    if not isinstance(value, bytes) or not value:
        raise ImageRejectedError("image_body_rejected", "图片正文为空或类型无效。")
    return value


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        background.alpha_composite(rgba)
        return background.convert("RGB")
    return image.convert("RGB")


def _file_digest(path: Path) -> str:
    digest = sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(64 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _profile_identifiers(mapping: Mapping[str, object]) -> tuple[tuple[str, ...], bool]:
    identifiers: list[str] = []
    for key in _PROFILE_ID_KEYS:
        if key not in mapping:
            continue
        value = mapping[key]
        if value is None:
            continue
        if isinstance(value, str) and value.strip() and len(value.strip()) <= 128:
            identifiers.append(value.strip())
        elif type(value) is int and value >= 0:
            identifiers.append(str(value))
        else:
            return (), True
    return tuple(identifiers), False


def _is_safe_platform_seller_id(value: object) -> bool:
    return isinstance(value, str) and _SAFE_PLATFORM_SELLER_ID.fullmatch(value) is not None


def _is_profile_container(value: object) -> bool:
    return isinstance(value, Mapping) or (
        isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))
    )


def _first_public_text(mapping: Mapping[str, object], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        parsed = _public_text(mapping.get(key))
        if parsed is not None:
            return parsed
    return None


def _public_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or len(stripped) > _MAX_PUBLIC_TEXT_LENGTH:
        return None
    return stripped


def _public_scalar(value: object) -> str | int | float | None:
    if isinstance(value, bool):
        return None
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and 0 <= value < float("inf"):
        return value
    return _public_text(value)


def _first_from_sources(
    sources: tuple[Mapping[str, object], ...],
    aliases: tuple[str, ...],
) -> object | None:
    for source in sources:
        for alias in aliases:
            if alias in source:
                return source[alias]
    return None


def _budget_event_id(connection: sqlite3.Connection, reservation_id: str) -> int:
    row = connection.execute(
        "SELECT budget_event_id FROM budget_event WHERE reservation_id = ?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        raise EnrichmentPersistenceError("卖家预算事件不存在。")
    return int(row["budget_event_id"])


def _validate_identifier(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise EnrichmentInputError(f"{label}必须是字符串。")
    stripped = value.strip()
    if not stripped or len(stripped) > 128 or any(ord(character) < 32 for character in stripped):
        raise EnrichmentInputError(f"{label}无效。")
    return stripped


def _as_mapping(value: object | None) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return cast(Mapping[str, object], value)


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _ensure_utc(value: datetime | None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise EnrichmentInputError("时间必须包含时区。")
    return current.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")
