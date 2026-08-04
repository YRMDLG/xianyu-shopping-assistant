from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sqlite3
import stat
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from ctypes import wintypes
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal, Protocol, Self, cast
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Response,
    StorageState,
    async_playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)
from playwright.async_api import (
    Request as Request,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from xianyu_shopping_assistant.config import AppConfig
from xianyu_shopping_assistant.safety import (
    ChallengeMarker,
    GuardedLoginNavigator,
    GuardedPlatformNavigator,
    NavigationKind,
    NavigationResponse,
    PlatformCallBusyError,
    ResponseEvidence,
    RiskHandoffError,
    RiskSignal,
    SafePlatformOperationError,
    SafetyRepository,
    WorkerFenceIdentity,
    classify_risk,
)

GOOFISH_HOME_URL: Final = "https://www.goofish.com"
LOGIN_TIMEOUT_SECONDS: Final = 180
LOGIN_POLL_SECONDS: Final = 1.0
LOGIN_RISK_POLL_SECONDS: Final = 0.25
LOGIN_PAGE_READY_TIMEOUT_MS: Final = 15_000
FORCE_CLOSE_TIMEOUT_SECONDS: Final = 15.0

_LOGIN_IFRAME_SELECTOR: Final = "#alibaba-login-box"
_QR_CANVAS_SELECTOR: Final = ".qrcode-login canvas"
_BAXIA_CHALLENGE_SELECTOR: Final = "#baxia-dialog-content, div.baxia-dialog-mask"
_MIDDLEWARE_CHALLENGE_SELECTOR: Final = "div.J_MIDDLEWARE_FRAME_WIDGET"
_REQUIRED_LOGIN_MARKERS: Final = frozenset({"_m_h5_tk", "unb", "cookie2"})
_AUTH_COOKIE_ROOT_DOMAINS: Final = ("goofish.com", "taobao.com")
_STATE_FILE_MAGIC: Final = b"XYSA-STATE\x00"
_STATE_FILE_VERSION: Final = 1
_STATE_FILE_HEADER: Final = _STATE_FILE_MAGIC + bytes((_STATE_FILE_VERSION,))
_MAX_PLAINTEXT_BYTES: Final = 8 * 1024 * 1024
_MAX_ENCRYPTED_FILE_BYTES: Final = 12 * 1024 * 1024
_CRYPTPROTECT_UI_FORBIDDEN: Final = 0x01


class SessionError(SafePlatformOperationError):
    """表示登录态加密、存储或浏览器会话无法安全完成。"""


class SessionPlatformError(SessionError):
    """表示当前平台不支持所需的 Windows 安全能力。"""


class SessionFailureStage(StrEnum):
    """可安全返回给本地调用方的登录态失败阶段，不包含凭据或路径。"""

    STORAGE_SCHEMA = "storage_schema"
    STATE_READ = "state_read"
    STATE_ENCRYPT = "state_encrypt"
    STATE_DECRYPT = "state_decrypt"
    STATE_WRITE = "state_write"


class SessionStateError(SessionError):
    """表示加密登录态缺失、损坏或无法安全保存。"""

    def __init__(
        self,
        message: str,
        *,
        stage: SessionFailureStage = SessionFailureStage.STORAGE_SCHEMA,
    ) -> None:
        super().__init__(message)
        self.stage = stage


class LoginConfirmationError(SessionError):
    """表示调用方未明确确认打开可见登录窗口。"""


class LoginBusyError(SessionError):
    """表示已有扫码登录窗口正在等待用户操作。"""


class LoginRequiredError(SessionError):
    """表示尚无可用于专用浏览器上下文的登录态。"""


class LoginTimeoutError(SessionError):
    """表示用户未在固定时间内完成扫码与手机确认。"""


class LoginPageError(SessionError):
    """表示登录页面结构变化，无法确认二维码已经就绪。"""


class BrowserSessionError(SessionError):
    """表示系统 Chrome 或 Playwright 会话无法正常工作。"""


class _StrictStateModel(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        populate_by_name=False,
    )


class StorageCookieModel(_StrictStateModel):
    """Playwright 登录态中的单个 Cookie；敏感值不会出现在 repr 中。"""

    name: str = Field(min_length=1, max_length=1024, repr=False)
    value: str = Field(max_length=65_536, repr=False)
    domain: str = Field(min_length=1, max_length=1024, repr=False)
    path: str = Field(min_length=1, max_length=4096, repr=False)
    expires: int | float = Field(ge=-1, le=253_402_300_799, repr=False)
    http_only: bool = Field(alias="httpOnly", repr=False)
    secure: bool = Field(repr=False)
    same_site: Literal["Strict", "Lax", "None"] = Field(alias="sameSite", repr=False)
    partition_key: str | None = Field(
        default=None,
        alias="partitionKey",
        min_length=1,
        max_length=4096,
        repr=False,
    )
    cross_site_ancestor: bool | None = Field(
        default=None,
        alias="_crHasCrossSiteAncestor",
        repr=False,
    )

    @field_validator("partition_key")
    @classmethod
    def require_allowed_partition_origin(cls, value: str | None) -> str | None:
        if value is not None and not _is_allowed_auth_origin(value):
            raise ValueError("分区 Cookie 顶层站点必须是允许的 HTTPS 登录域")
        return value

    @model_validator(mode="after")
    def require_partition_key_for_cross_site_metadata(self) -> Self:
        if self.cross_site_ancestor is not None and self.partition_key is None:
            raise ValueError("分区 Cookie 元数据缺少顶层站点")
        return self


class LocalStorageEntryModel(_StrictStateModel):
    """Playwright origin 中的一条本地存储记录。"""

    name: str = Field(min_length=1, max_length=16_384, repr=False)
    value: str = Field(max_length=2 * 1024 * 1024, repr=False)


class StorageOriginModel(_StrictStateModel):
    """Playwright 登录态中的单个 origin。"""

    origin: str = Field(min_length=1, max_length=4096, repr=False)
    local_storage: list[LocalStorageEntryModel] = Field(
        alias="localStorage",
        max_length=2000,
        repr=False,
    )

    @field_validator("origin")
    @classmethod
    def require_https_origin(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("登录态 origin 必须使用 HTTPS")
        return value


class StorageStateModel(_StrictStateModel):
    """严格且有界的 Playwright storage_state。"""

    cookies: list[StorageCookieModel] = Field(max_length=500, repr=False)
    origins: list[StorageOriginModel] = Field(max_length=100, repr=False)

    @classmethod
    def from_mapping(cls, state: Mapping[str, object]) -> Self:
        """从 Playwright 内存对象建立严格模型，不接受额外结构。"""
        try:
            return cls.model_validate(dict(state), strict=True)
        except ValidationError:
            raise SessionStateError("浏览器返回的登录态结构无效，未保存任何数据。") from None

    @classmethod
    def from_json_bytes(cls, payload: bytes) -> Self:
        """从解密后的 UTF-8 JSON 建立严格模型。"""
        if not payload or len(payload) > _MAX_PLAINTEXT_BYTES:
            raise SessionStateError("解密后的登录态大小无效。")
        try:
            decoded = cast(object, json.loads(payload.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SessionStateError("解密后的登录态不是有效 UTF-8 JSON。") from None
        if not isinstance(decoded, dict):
            raise SessionStateError("解密后的登录态顶层结构无效。")
        return cls.from_mapping(cast(dict[str, object], decoded))

    def to_json_bytes(self) -> bytes:
        """序列化为仅存在于内存中的紧凑 UTF-8 JSON。"""
        payload = self.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")
        if len(payload) > _MAX_PLAINTEXT_BYTES:
            raise SessionStateError("浏览器登录态超过本地安全大小上限。")
        return payload

    def to_playwright(self) -> StorageState:
        """转换为 Playwright 官方内存 storage_state 类型。"""
        return cast(StorageState, self.model_dump(mode="python", by_alias=True, exclude_none=True))

    def restricted_to_auth_domains(self) -> StorageStateModel:
        """只保留闲鱼登录所需根域的 Cookie 与 HTTPS origin。"""
        payload: dict[str, object] = {
            "cookies": [
                cookie.model_dump(mode="python", by_alias=True, exclude_none=True)
                for cookie in self.cookies
                if _is_allowed_auth_cookie_domain(cookie.domain)
            ],
            "origins": [
                origin.model_dump(mode="python", by_alias=True, exclude_none=True)
                for origin in self.origins
                if _is_allowed_auth_origin(origin.origin)
            ],
        }
        return StorageStateModel.from_mapping(payload)


class DataProtector(Protocol):
    """保护和还原仅存在于内存中的敏感字节。"""

    def protect(self, plaintext: bytes) -> bytes: ...

    def unprotect(self, ciphertext: bytes) -> bytes: ...


class _DataBlob(ctypes.Structure):
    _fields_ = (
        ("cb_data", wintypes.DWORD),
        ("pb_data", ctypes.POINTER(ctypes.c_ubyte)),
    )


class _NativeFunction(Protocol):
    argtypes: list[object]
    restype: object

    def __call__(self, *args: object) -> object: ...


class _DpapiBindings:
    """只在 Windows 实例化的 DPAPI 函数绑定。"""

    def __init__(self) -> None:
        try:
            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except OSError:
            raise SessionPlatformError("无法加载 Windows DPAPI 系统组件。") from None

        self.protect = cast(_NativeFunction, crypt32.CryptProtectData)
        self.protect.argtypes = [
            ctypes.POINTER(_DataBlob),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        self.protect.restype = wintypes.BOOL

        self.unprotect = cast(_NativeFunction, crypt32.CryptUnprotectData)
        self.unprotect.argtypes = [
            ctypes.POINTER(_DataBlob),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        self.unprotect.restype = wintypes.BOOL

        self.local_free = cast(_NativeFunction, kernel32.LocalFree)
        self.local_free.argtypes = [ctypes.c_void_p]
        self.local_free.restype = ctypes.c_void_p


class WindowsDpapiProtector:
    """使用当前 Windows 用户范围 DPAPI，绝不降级为明文。"""

    def __init__(self) -> None:
        if not _is_windows():
            raise SessionPlatformError("DPAPI 仅支持 Windows，当前平台不允许明文降级。")
        self._bindings = _DpapiBindings()

    def protect(self, plaintext: bytes) -> bytes:
        """使用当前 Windows 用户身份加密非空字节。"""
        return self._transform(
            self._bindings.protect,
            plaintext,
            operation="加密",
            stage=SessionFailureStage.STATE_ENCRYPT,
        )

    def unprotect(self, ciphertext: bytes) -> bytes:
        """使用当前 Windows 用户身份解密非空字节。"""
        return self._transform(
            self._bindings.unprotect,
            ciphertext,
            operation="解密",
            stage=SessionFailureStage.STATE_DECRYPT,
        )

    def _transform(
        self,
        function: _NativeFunction,
        payload: bytes,
        *,
        operation: str,
        stage: SessionFailureStage,
    ) -> bytes:
        if not payload:
            raise SessionStateError(f"DPAPI {operation}输入不能为空。", stage=stage)
        buffer_type = ctypes.c_ubyte * len(payload)
        input_buffer = buffer_type.from_buffer_copy(payload)
        input_blob = _DataBlob(
            cb_data=len(payload),
            pb_data=ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)),
        )
        output_blob = _DataBlob()
        ctypes.set_last_error(0)
        try:
            succeeded = bool(
                function(
                    ctypes.byref(input_blob),
                    None,
                    None,
                    None,
                    None,
                    _CRYPTPROTECT_UI_FORBIDDEN,
                    ctypes.byref(output_blob),
                )
            )
            if not succeeded:
                error_code = ctypes.get_last_error()
                raise SessionStateError(
                    f"DPAPI {operation}失败（Windows 错误码 {error_code}）。",
                    stage=stage,
                )
            if not output_blob.pb_data or output_blob.cb_data <= 0:
                raise SessionStateError(f"DPAPI {operation}返回了无效结果。", stage=stage)
            return ctypes.string_at(output_blob.pb_data, int(output_blob.cb_data))
        finally:
            if output_blob.pb_data:
                self._bindings.local_free(ctypes.cast(output_blob.pb_data, ctypes.c_void_p))


class EncryptedStorageStateStore:
    """只在固定文件中原子保存 DPAPI 密文。"""

    def __init__(self, path: Path, protector: DataProtector) -> None:
        if not path.is_absolute():
            raise SessionStateError(
                "登录态文件必须使用固定绝对路径。",
                stage=SessionFailureStage.STATE_WRITE,
            )
        self._path = path
        self._protector = protector

    @property
    def path(self) -> Path:
        """返回内部固定路径，供本地诊断显示。"""
        return self._path

    def exists(self) -> bool:
        """仅检查加密文件是否存在，不产生浏览器或平台访问。"""
        return self._path.is_file() and not self._path.is_symlink()

    def load(self) -> StorageStateModel | None:
        """读取、验证并用当前 Windows 用户解密登录态。"""
        try:
            file_stat = self._path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise SessionStateError(
                "无法读取本地加密登录态文件。",
                stage=SessionFailureStage.STATE_READ,
            ) from None
        if stat.S_ISLNK(file_stat.st_mode) or not stat.S_ISREG(file_stat.st_mode):
            raise SessionStateError(
                "本地登录态路径不是安全的普通文件。",
                stage=SessionFailureStage.STATE_READ,
            )
        if not len(_STATE_FILE_HEADER) < file_stat.st_size <= _MAX_ENCRYPTED_FILE_BYTES:
            raise SessionStateError(
                "本地加密登录态文件大小无效。",
                stage=SessionFailureStage.STATE_READ,
            )
        try:
            envelope = self._path.read_bytes()
        except OSError:
            raise SessionStateError(
                "无法读取本地加密登录态文件。",
                stage=SessionFailureStage.STATE_READ,
            ) from None
        if not envelope.startswith(_STATE_FILE_HEADER):
            raise SessionStateError(
                "本地登录态文件格式或版本无效。",
                stage=SessionFailureStage.STATE_READ,
            )
        ciphertext = envelope[len(_STATE_FILE_HEADER) :]
        try:
            plaintext = self._protector.unprotect(ciphertext)
        except SessionError:
            raise
        except Exception:
            raise SessionStateError(
                "本地登录态无法解密，未进行明文降级。",
                stage=SessionFailureStage.STATE_DECRYPT,
            ) from None
        return StorageStateModel.from_json_bytes(plaintext).restricted_to_auth_domains()

    def save(self, state: StorageStateModel | Mapping[str, object]) -> None:
        """严格校验后先加密，再将完整密文原子替换到固定路径。"""
        raw_model = state if isinstance(state, StorageStateModel) else StorageStateModel.from_mapping(state)
        model = raw_model.restricted_to_auth_domains()
        plaintext = model.to_json_bytes()
        try:
            ciphertext = self._protector.protect(plaintext)
        except SessionError:
            raise
        except Exception:
            raise SessionStateError(
                "本地登录态加密失败，旧状态保持不变。",
                stage=SessionFailureStage.STATE_ENCRYPT,
            ) from None
        envelope = _STATE_FILE_HEADER + ciphertext
        if len(envelope) > _MAX_ENCRYPTED_FILE_BYTES:
            raise SessionStateError(
                "加密登录态超过本地安全大小上限。",
                stage=SessionFailureStage.STATE_WRITE,
            )

        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            unsafe_target = self._path.is_symlink() or (self._path.exists() and not self._path.is_file())
        except OSError:
            raise SessionStateError(
                "无法准备加密登录态保存目录，旧状态保持不变。",
                stage=SessionFailureStage.STATE_WRITE,
            ) from None
        if unsafe_target:
            raise SessionStateError(
                "本地登录态目标不是安全的普通文件。",
                stage=SessionFailureStage.STATE_WRITE,
            )
        descriptor = -1
        temporary_path: Path | None = None
        try:
            descriptor, raw_temporary_path = tempfile.mkstemp(
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                dir=self._path.parent,
            )
            temporary_path = Path(raw_temporary_path)
            with os.fdopen(descriptor, "wb") as temporary_file:
                descriptor = -1
                temporary_file.write(envelope)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, self._path)
            temporary_path = None
        except OSError:
            raise SessionStateError(
                "无法原子保存加密登录态，旧状态保持不变。",
                stage=SessionFailureStage.STATE_WRITE,
            ) from None
        finally:
            if descriptor >= 0:
                with suppress(OSError):
                    os.close(descriptor)
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)


class LoginState(StrEnum):
    """不暴露任何登录凭据的本地会话状态。"""

    NOT_LOGGED_IN = "not_logged_in"
    SAVED = "saved"


@dataclass(frozen=True, slots=True)
class LoginOpenResult:
    """扫码完成后的最小结果，不包含 Cookie、URL 或页面内容。"""

    opened: bool
    state: LoginState
    message: str


class LoginProbe(Protocol):
    """在固定页面中有界等待用户完成扫码。"""

    async def __call__(self, page: Page, timeout_seconds: int) -> bool: ...


class ChallengeProbe(Protocol):
    """只根据已知可见控件识别挑战页，不扫描 HTML 文本。"""

    async def __call__(self, page: Page) -> ChallengeMarker | None: ...


class BrowserBackend(Protocol):
    """隔离 Playwright 生命周期，便于离线测试。"""

    async def capture_login_state(
        self,
        timeout_seconds: int,
    ) -> NavigationResponse[StorageStateModel | None]: ...

    def open_page(self, state: StorageStateModel) -> AbstractAsyncContextManager[Page]: ...

    async def force_close(self) -> None:
        """强制终止后端仍持有的全部专用浏览器运行时。"""
        ...


def _navigation_risk_signal(value: object) -> RiskSignal | None:
    if type(value) is not NavigationResponse:
        return None
    response = cast(NavigationResponse[object], value)
    return classify_risk(response.evidence)


def _consume_force_close_result(task: asyncio.Task[None]) -> None:
    with suppress(BaseException):
        task.result()


async def _force_close_backend(backend: BrowserBackend) -> asyncio.CancelledError | None:
    """屏蔽调用方取消直到强制清理完成，并将取消留给上层传播。"""
    force_close_task = asyncio.create_task(backend.force_close())
    cancelled: asyncio.CancelledError | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FORCE_CLOSE_TIMEOUT_SECONDS
    while not force_close_task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            force_close_task.add_done_callback(_consume_force_close_result)
            raise BrowserSessionError("强制终止专用系统 Chrome 超时，当前运行时必须停止。")
        try:
            async with asyncio.timeout(remaining):
                await asyncio.shield(force_close_task)
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
        except TimeoutError:
            if not force_close_task.done():
                force_close_task.add_done_callback(_consume_force_close_result)
                raise BrowserSessionError("强制终止专用系统 Chrome 超时，当前运行时必须停止。") from None
        except BaseException:
            break
    try:
        force_close_task.result()
    except BaseException:
        raise BrowserSessionError("无法强制终止专用系统 Chrome，当前运行时必须停止。") from None
    return cancelled


class LoginSafetyNavigator(Protocol):
    """扫码登录所需的持久单飞和风险编排契约。"""

    async def execute[T](
        self,
        *,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
        persist_success: Callable[[T], None],
    ) -> T: ...


class PlatformSafetyNavigator(Protocol):
    """认证页面操作必须经过的预算、单飞和风险编排契约。"""

    async def execute[T](
        self,
        *,
        job_id: str,
        expected_job_revision: int,
        kind: NavigationKind,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
        commit_success: Callable[[sqlite3.Connection, T], None] | None = None,
    ) -> T: ...


class _LoginResponseRiskTracker:
    """只记录登录页主框架 document 的 403/429，不保留 URL 或响应内容。"""

    def __init__(self, page: Page) -> None:
        self._main_frame = page.main_frame
        self._evidence: ResponseEvidence | None = None
        self.changed = asyncio.Event()

    @property
    def evidence(self) -> ResponseEvidence | None:
        return self._evidence

    def observe(self, response: Response) -> None:
        if self._evidence is not None:
            return
        if response.frame != self._main_frame or response.request.resource_type != "document":
            return
        if response.status in {403, 429}:
            self._evidence = ResponseEvidence(http_status=response.status)
            self.changed.set()


async def wait_for_goofish_login(page: Page, timeout_seconds: int) -> bool:
    """等待二维码就绪，并仅检查专用上下文中的登录标志名称。"""
    try:
        await (
            page.frame_locator(_LOGIN_IFRAME_SELECTOR)
            .locator(_QR_CANVAS_SELECTOR)
            .wait_for(state="visible", timeout=LOGIN_PAGE_READY_TIMEOUT_MS)
        )
    except PlaywrightTimeoutError:
        raise LoginPageError("未检测到闲鱼扫码二维码，页面结构可能已经变化。") from None

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        cookies = await page.context.cookies()
        if _has_required_login_markers(cast(Sequence[Mapping[str, object]], cookies)):
            return True
        remaining = deadline - loop.time()
        if remaining > 0:
            await asyncio.sleep(min(LOGIN_POLL_SECONDS, remaining))
    return False


async def detect_visible_challenge(page: Page) -> ChallengeMarker | None:
    """按固定优先级检查两个已知挑战控件是否真实可见。"""
    selectors = (
        (_BAXIA_CHALLENGE_SELECTOR, ChallengeMarker.BAXIA_DIALOG),
        (_MIDDLEWARE_CHALLENGE_SELECTOR, ChallengeMarker.MIDDLEWARE_FRAME),
    )
    for selector, marker in selectors:
        if await page.locator(selector).first.is_visible():
            return marker
    return None


async def _current_login_risk(
    page: Page,
    response_tracker: _LoginResponseRiskTracker,
    challenge_probe: ChallengeProbe,
) -> ResponseEvidence | None:
    if response_tracker.evidence is not None:
        return response_tracker.evidence
    visible_challenge = await challenge_probe(page)
    if response_tracker.evidence is not None:
        return response_tracker.evidence
    if visible_challenge is not None:
        return ResponseEvidence(visible_challenge=visible_challenge)
    return None


async def _monitor_login_risk(
    page: Page,
    response_tracker: _LoginResponseRiskTracker,
    challenge_probe: ChallengeProbe,
) -> ResponseEvidence:
    while True:
        evidence = await _current_login_risk(page, response_tracker, challenge_probe)
        if evidence is not None:
            return evidence
        response_tracker.changed.clear()
        if response_tracker.evidence is not None:
            continue
        with suppress(TimeoutError):
            await asyncio.wait_for(
                response_tracker.changed.wait(),
                timeout=LOGIN_RISK_POLL_SECONDS,
            )


async def _cancel_monitor_task(task: asyncio.Task[object] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@dataclass(frozen=True, slots=True)
class _ActiveBrowserRuntime:
    playwright: Playwright
    browser: Browser


class PlaywrightChromeBackend:
    """以固定安全参数启动系统 Chrome 的非持久专用上下文。"""

    def __init__(
        self,
        login_probe: LoginProbe = wait_for_goofish_login,
        challenge_probe: ChallengeProbe = detect_visible_challenge,
    ) -> None:
        self._login_probe = login_probe
        self._challenge_probe = challenge_probe
        self._active_runtimes: dict[int, _ActiveBrowserRuntime] = {}

    async def force_close(self) -> None:
        """停止仍存活的 Playwright 运行时，确保风险页面不会继续自行联网。"""
        failed = False
        for runtime_id, runtime in tuple(self._active_runtimes.items()):
            if runtime.browser.is_connected():
                try:
                    await runtime.playwright.stop()
                except BaseException:
                    failed = True
            if runtime.browser.is_connected():
                failed = True
            else:
                self._active_runtimes.pop(runtime_id, None)
        if failed or self._active_runtimes:
            raise BrowserSessionError("无法强制终止专用系统 Chrome，当前运行时必须停止。")

    async def capture_login_state(
        self,
        timeout_seconds: int,
    ) -> NavigationResponse[StorageStateModel | None]:
        """在空上下文中等待扫码，并只从内存取得 storage_state。"""
        detected_signal: RiskSignal | None = None

        def risk_response(evidence: ResponseEvidence) -> NavigationResponse[StorageStateModel | None]:
            nonlocal detected_signal
            detected_signal = classify_risk(evidence)
            if detected_signal is None:
                raise BrowserSessionError("登录风险证据无法分类，当前运行时必须停止。")
            return NavigationResponse(value=None, evidence=evidence)

        try:
            async with self._open_context(state=None) as context:
                page = await context.new_page()
                response_tracker = _LoginResponseRiskTracker(page)
                page.on("response", response_tracker.observe)
                login_task: asyncio.Task[bool] | None = None
                risk_task: asyncio.Task[ResponseEvidence] | None = None
                try:
                    target_response = await page.goto(
                        GOOFISH_HOME_URL,
                        wait_until="domcontentloaded",
                    )
                    target_status = None if target_response is None else target_response.status
                    if target_status in {403, 429}:
                        return risk_response(ResponseEvidence(http_status=target_status))
                    initial_risk = await _current_login_risk(
                        page,
                        response_tracker,
                        self._challenge_probe,
                    )
                    if initial_risk is not None:
                        return risk_response(initial_risk)

                    login_task = asyncio.create_task(self._login_probe(page, timeout_seconds))
                    risk_task = asyncio.create_task(
                        _monitor_login_risk(
                            page,
                            response_tracker,
                            self._challenge_probe,
                        )
                    )
                    done, _ = await asyncio.wait(
                        {login_task, risk_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if risk_task in done:
                        return risk_response(risk_task.result())
                    if not login_task.result():
                        final_risk = await _current_login_risk(
                            page,
                            response_tracker,
                            self._challenge_probe,
                        )
                        if final_risk is not None:
                            return risk_response(final_risk)
                        raise LoginTimeoutError("扫码登录超时，原有加密登录态保持不变。")

                    final_risk = await _current_login_risk(
                        page,
                        response_tracker,
                        self._challenge_probe,
                    )
                    if final_risk is not None:
                        return risk_response(final_risk)
                    raw_state = await context.storage_state(indexed_db=False)
                    state = StorageStateModel.from_mapping(cast(Mapping[str, object], raw_state))
                    final_risk = await _current_login_risk(
                        page,
                        response_tracker,
                        self._challenge_probe,
                    )
                    if final_risk is not None:
                        return risk_response(final_risk)
                    if not _storage_state_has_required_markers(state):
                        raise LoginPageError("浏览器未形成完整登录态，原有状态未被覆盖。")
                    return NavigationResponse(
                        value=state,
                        evidence=ResponseEvidence(http_status=target_status),
                    )
                finally:
                    await _cancel_monitor_task(login_task)
                    await _cancel_monitor_task(risk_task)
                    page.remove_listener("response", response_tracker.observe)
        except BaseException as error:
            if detected_signal is not None:
                current_task = asyncio.current_task()
                cancelled = isinstance(error, asyncio.CancelledError) or bool(
                    current_task is not None and current_task.cancelling()
                )
                try:
                    force_cancelled = await _force_close_backend(self)
                except BrowserSessionError:
                    force_cancelled = None
                if force_cancelled is not None:
                    cancelled = True
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    cancelled = True
                raise RiskHandoffError(detected_signal, cancelled=cancelled) from None
            if isinstance(error, (SessionError, asyncio.CancelledError)):
                raise
            if isinstance(error, PlaywrightError):
                raise BrowserSessionError("无法启动或控制系统 Chrome，请运行本地诊断。") from None
            raise

    @asynccontextmanager
    async def open_page(self, state: StorageStateModel) -> AsyncGenerator[Page, None]:
        """用 DPAPI 状态创建可见专用上下文，不读取日常浏览器 Profile。"""
        try:
            async with self._open_context(state=state) as context:
                yield await context.new_page()
        except SessionError:
            raise
        except PlaywrightError:
            raise BrowserSessionError("无法启动或控制系统 Chrome，请运行本地诊断。") from None

    @asynccontextmanager
    async def _open_context(self, state: StorageStateModel | None) -> AsyncGenerator[BrowserContext, None]:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=False)
            runtime_id = id(browser)
            self._active_runtimes[runtime_id] = _ActiveBrowserRuntime(
                playwright=playwright,
                browser=browser,
            )
            context: BrowserContext | None = None
            try:
                if state is None:
                    context = await browser.new_context()
                else:
                    context = await browser.new_context(storage_state=state.to_playwright())
                yield context
            finally:
                try:
                    if context is not None:
                        await context.close()
                finally:
                    await browser.close()
                    self._active_runtimes.pop(runtime_id, None)


class AuthenticatedPageSession:
    """只恢复加密登录态并串行借出专用页面，不参与预算或风险记账。"""

    def __init__(
        self,
        store: EncryptedStorageStateStore,
        backend: BrowserBackend,
    ) -> None:
        self._store = store
        self._backend = backend
        self._page_context: AbstractAsyncContextManager[Page] | None = None
        self._page: Page | None = None
        self._state_digest: bytes | None = None
        self._operation_lock = asyncio.Lock()
        self._closed = False
        self._poisoned = False

    async def run_authenticated[T](
        self,
        operation: Callable[[Page], Awaitable[T]],
        *,
        discard_when: Callable[[T], bool] | None = None,
    ) -> T:
        """在同一专用页面上执行一次已由外层安全门授权的页面操作。"""
        async with self._operation_lock:
            if self._closed or self._poisoned:
                raise BrowserSessionError("专用浏览器页面会话已经关闭。")
            state = self._store.load()
            if state is None or not _storage_state_has_required_markers(state):
                raise LoginRequiredError("尚无有效本地登录态，请先明确打开扫码登录。")
            digest = sha256(state.to_json_bytes()).digest()
            if self._page is None or self._state_digest != digest or self._page.is_closed():
                await self._close_page()
                context = self._backend.open_page(state)
                page = await context.__aenter__()
                self._page_context = context
                self._page = page
                self._state_digest = digest
            try:
                result = await operation(self._page)
                if discard_when is not None and discard_when(result):
                    try:
                        await self._discard_page()
                    except (BrowserSessionError, asyncio.CancelledError) as error:
                        signal = _navigation_risk_signal(result)
                        if signal is None:
                            raise
                        current_task = asyncio.current_task()
                        cancelled = isinstance(error, asyncio.CancelledError) or bool(
                            current_task is not None and current_task.cancelling()
                        )
                        raise RiskHandoffError(signal, cancelled=cancelled) from None
                return result
            except RiskHandoffError:
                raise
            except PlaywrightError:
                await self._discard_page()
                raise BrowserSessionError("无法控制专用系统 Chrome 页面，请运行本地诊断。") from None
            except BaseException:
                await self._discard_page()
                raise

    async def aclose(self) -> None:
        """等待当前页面操作结束后幂等关闭页面、上下文和浏览器。"""
        async with self._operation_lock:
            if self._closed:
                return
            await self._close_page_protected()
            self._closed = True
            self._poisoned = False

    async def release_idle_page(self) -> None:
        """临时释放空闲页面与浏览器，后续授权操作仍可按登录态重建。"""
        async with self._operation_lock:
            if self._closed:
                return
            await self._close_page_protected()

    async def _close_page(self, *, clear_on_success: bool = True) -> None:
        context = self._page_context
        if context is not None:
            try:
                await context.__aexit__(None, None, None)
            except BaseException:
                page = self._page
                close_page = None if page is None else getattr(page, "close", None)
                if callable(close_page):
                    with suppress(Exception, asyncio.CancelledError):
                        await cast(Callable[[], Awaitable[None]], close_page)()
                raise
            if clear_on_success and self._page_context is context:
                self._page_context = None
                self._page = None
                self._state_digest = None

    async def _close_page_protected(self, *, clear_on_success: bool = True) -> None:
        close_task = asyncio.create_task(self._close_page(clear_on_success=clear_on_success))
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            await close_task
            raise

    async def _discard_page(self) -> None:
        close_failed = False
        close_cancelled: asyncio.CancelledError | None = None
        for _attempt in range(2):
            try:
                await self._close_page_protected(clear_on_success=not close_failed)
            except asyncio.CancelledError as error:
                close_cancelled = error
                if self._page_context is not None:
                    close_failed = True
                    continue
                break
            except Exception:
                close_failed = True
                continue
            break

        force_cancelled: asyncio.CancelledError | None = None
        if close_failed or self._page_context is not None:
            self._poisoned = True
            force_cancelled = await _force_close_backend(self._backend)
            self._page_context = None
            self._page = None
            self._state_digest = None

        if close_cancelled is not None:
            raise close_cancelled
        if force_cancelled is not None:
            raise force_cancelled
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling():
            raise asyncio.CancelledError


class ChromeLoginSession:
    """协调显式扫码、加密持久化和后续专用页面。"""

    def __init__(
        self,
        store: EncryptedStorageStateStore,
        backend: BrowserBackend,
        login_navigator: LoginSafetyNavigator,
        platform_navigator: PlatformSafetyNavigator,
    ) -> None:
        self._store = store
        self._backend = backend
        self._login_navigator = login_navigator
        self._platform_navigator = platform_navigator
        self._login_lock = asyncio.Lock()

    def status(self) -> LoginState:
        """只读取本地加密状态，不启动浏览器或访问平台。"""
        state = self._store.load()
        if state is None or not _storage_state_has_required_markers(state):
            return LoginState.NOT_LOGGED_IN
        return LoginState.SAVED

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        """仅在明确确认后打开一个有头系统 Chrome 并等待扫码完成。"""
        if not confirm:
            raise LoginConfirmationError("必须明确确认后才能打开可见扫码登录窗口。")
        if self._login_lock.locked():
            raise LoginBusyError("已有扫码登录窗口正在等待处理，请勿重复打开。")
        async with self._login_lock:

            def persist_login_state(state: StorageStateModel | None) -> None:
                if state is None or not _storage_state_has_required_markers(state):
                    raise LoginPageError("浏览器未形成完整登录态，原有状态未被覆盖。")
                self._store.save(state)

            try:
                state = await self._login_navigator.execute(
                    operation_key=f"login-{uuid4().hex}",
                    operation=lambda: self._backend.capture_login_state(LOGIN_TIMEOUT_SECONDS),
                    persist_success=persist_login_state,
                )
            except PlatformCallBusyError:
                raise LoginBusyError("后台研究正在使用平台页面，请稍后再打开扫码登录。") from None
            if state is None:
                raise LoginPageError("登录安全编排未返回有效状态。")
            return LoginOpenResult(
                opened=True,
                state=LoginState.SAVED,
                message="扫码登录已完成，加密登录态已保存。",
            )

    async def execute_authenticated[T](
        self,
        *,
        job_id: str,
        expected_job_revision: int,
        kind: NavigationKind,
        operation_key: str,
        operation: Callable[[Page], Awaitable[NavigationResponse[T]]],
        commit_success: Callable[[sqlite3.Connection, T], None] | None = None,
    ) -> T:
        """在唯一安全导航门面内恢复专用页面并执行一个类型化操作。"""
        state = self._store.load()
        if state is None or not _storage_state_has_required_markers(state):
            raise LoginRequiredError("尚无有效本地登录态，请先明确打开扫码登录。")

        async def run_with_page() -> NavigationResponse[T]:
            async with self._backend.open_page(state) as page:
                return await operation(page)

        if commit_success is None:
            return await self._platform_navigator.execute(
                job_id=job_id,
                expected_job_revision=expected_job_revision,
                kind=kind,
                operation_key=operation_key,
                operation=run_with_page,
            )
        return await self._platform_navigator.execute(
            job_id=job_id,
            expected_job_revision=expected_job_revision,
            kind=kind,
            operation_key=operation_key,
            operation=run_with_page,
            commit_success=commit_success,
        )


def create_chrome_login_session(
    config: AppConfig,
    safety_repository: SafetyRepository,
    worker_fence: WorkerFenceIdentity | None = None,
) -> ChromeLoginSession:
    """使用固定运行路径和当前 Windows 用户 DPAPI 创建会话。"""
    store = EncryptedStorageStateStore(
        config.paths.encrypted_session_path,
        WindowsDpapiProtector(),
    )
    return ChromeLoginSession(
        store,
        PlaywrightChromeBackend(),
        GuardedLoginNavigator(safety_repository),
        GuardedPlatformNavigator(safety_repository, worker_fence),
    )


def create_authenticated_page_session(config: AppConfig) -> AuthenticatedPageSession:
    """创建仅借出专用认证页面、绝不重复预算编排的生产会话。"""
    store = EncryptedStorageStateStore(
        config.paths.encrypted_session_path,
        WindowsDpapiProtector(),
    )
    return AuthenticatedPageSession(store, PlaywrightChromeBackend())


def _has_required_login_markers(cookies: Sequence[Mapping[str, object]]) -> bool:
    found: set[str] = set()
    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        domain = cookie.get("domain")
        if (
            isinstance(name, str)
            and name in _REQUIRED_LOGIN_MARKERS
            and isinstance(value, str)
            and bool(value)
            and isinstance(domain, str)
            and _is_allowed_auth_cookie_domain(domain)
        ):
            found.add(name)
    return len(found) == len(_REQUIRED_LOGIN_MARKERS)


def _storage_state_has_required_markers(state: StorageStateModel) -> bool:
    cookies = (
        {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
        }
        for cookie in state.cookies
    )
    return _has_required_login_markers(tuple(cookies))


def _is_allowed_auth_cookie_domain(domain: str) -> bool:
    normalized = domain.casefold().lstrip(".")
    return any(normalized == root or normalized.endswith(f".{root}") for root in _AUTH_COOKIE_ROOT_DOMAINS)


def _is_allowed_auth_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        return False
    hostname = (parsed.hostname or "").casefold()
    return (
        parsed.scheme.casefold() == "https"
        and parsed.username is None
        and parsed.password is None
        and port in {None, 443}
        and not parsed.path.rstrip("/")
        and not parsed.query
        and not parsed.fragment
        and any(hostname == root or hostname.endswith(f".{root}") for root in _AUTH_COOKIE_ROOT_DOMAINS)
    )


def _is_windows() -> bool:
    return os.name == "nt"
