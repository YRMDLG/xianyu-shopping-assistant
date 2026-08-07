from __future__ import annotations

import asyncio
import base64
import importlib
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Protocol

from pydantic import JsonValue

from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME, AppConfig, load_config
from xianyu_shopping_assistant.ipc import (
    IPC_AUTH_TOKEN_BYTES,
    NamedPipeServer,
    PipeAddress,
    ServeOutcome,
    current_user_namespace_digest,
    current_user_security_attributes,
)
from xianyu_shopping_assistant.logging import configure_logging, log_event
from xianyu_shopping_assistant.models import ErrorEnvelope, ToolError, validate_json_object
from xianyu_shopping_assistant.registry import CONTRACT_TOOL_NAMES, RegistryResult, RichToolResult
from xianyu_shopping_assistant.runtime import AssistantRuntime, RuntimeActivitySnapshot, create_runtime
from xianyu_shopping_assistant.session import DataProtector, WindowsDpapiProtector

DEFAULT_COMPANION_IDLE_SECONDS: Final = 10 * 60.0
DEFAULT_COMPANION_MONITOR_SECONDS: Final = 1.0
DEFAULT_COMPANION_PIPE_TIMEOUT_SECONDS: Final = 10 * 60.0

_AUTH_FILE_HEADER: Final = b"XSA-COMPANION-AUTH\x00\x01"
_MAX_AUTH_FILE_BYTES: Final = 64 * 1024
_ERROR_ALREADY_EXISTS: Final = 183
_MUTEX_INSTANCE_PATTERN: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")


class CompanionError(RuntimeError):
    """表示 companion 生命周期无法安全完成。"""


class CompanionAlreadyRunningError(CompanionError):
    """表示当前用户已经有一个 companion 实例。"""


class CompanionStateError(CompanionError):
    """表示 companion 调用顺序或持久状态无效。"""


class CompanionAuthError(CompanionError):
    """表示 companion 认证令牌无法安全读取或保存。"""


class CompanionRuntimeError(CompanionError):
    """表示 companion 持有的唯一 runtime 意外退出。"""


class CompanionExitReason(StrEnum):
    """companion 正常退出的固定原因。"""

    IDLE = "idle"
    STOP_REQUESTED = "stop_requested"


class CompanionRuntime(Protocol):
    """companion 独占的后台运行时窄端口。"""

    async def start(self) -> None: ...

    async def wait_failed(self) -> None: ...

    async def stop(self) -> None: ...

    def companion_activity(self) -> RuntimeActivitySnapshot: ...

    async def release_idle_platform(self) -> None: ...

    async def invoke_tool(self, name: str, arguments: Mapping[str, JsonValue]) -> RegistryResult: ...


class CompanionSingleton(Protocol):
    """当前用户单实例所有权端口。"""

    def acquire(self) -> None: ...

    def release(self) -> None: ...


class CompanionAuthProvider(Protocol):
    """提供固定长度 IPC 认证令牌的本地端口。"""

    def load_or_create(self) -> bytes: ...


class CompanionPipeServer(Protocol):
    """companion 所需的单连接 Named Pipe 服务端口。"""

    def serve_once(
        self,
        handler: Callable[[str, Mapping[str, JsonValue]], Mapping[str, object]],
    ) -> ServeOutcome: ...

    def close(self) -> None: ...


type CompanionRuntimeFactory = Callable[[], CompanionRuntime]
type CompanionServerFactory = Callable[[PipeAddress, bytes], CompanionPipeServer]


@dataclass(frozen=True, slots=True)
class _MutexModules:
    win32api: Any
    win32event: Any


class CompanionAuthStore:
    """使用当前用户 DPAPI 原子保存 companion IPC 认证令牌。"""

    def __init__(self, path: Path, protector: DataProtector) -> None:
        if not path.is_absolute():
            raise CompanionAuthError("companion 认证文件必须使用固定绝对路径。")
        self._path = path
        self._protector = protector

    @property
    def path(self) -> Path:
        """返回固定认证文件路径，供安装与诊断复用。"""
        return self._path

    def load(self) -> bytes | None:
        """读取并解密已有令牌；不存在时返回空，不允许明文降级。"""
        try:
            metadata = self._path.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise CompanionAuthError("无法读取 companion 认证文件。") from None
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise CompanionAuthError("companion 认证路径不是安全的普通文件。")
        if not len(_AUTH_FILE_HEADER) < metadata.st_size <= _MAX_AUTH_FILE_BYTES:
            raise CompanionAuthError("companion 认证文件大小无效。")
        try:
            envelope = self._path.read_bytes()
        except OSError:
            raise CompanionAuthError("无法读取 companion 认证文件。") from None
        if not envelope.startswith(_AUTH_FILE_HEADER):
            raise CompanionAuthError("companion 认证文件格式或版本无效。")
        try:
            token = self._protector.unprotect(envelope[len(_AUTH_FILE_HEADER) :])
        except Exception:
            raise CompanionAuthError("companion 认证令牌无法由当前用户解密。") from None
        if len(token) != IPC_AUTH_TOKEN_BYTES:
            raise CompanionAuthError("companion 认证令牌长度无效。")
        return token

    def load_or_create(self) -> bytes:
        """复用已有令牌，或生成随机令牌并以 DPAPI 密文原子写入。"""
        existing = self.load()
        if existing is not None:
            return existing
        token = secrets.token_bytes(IPC_AUTH_TOKEN_BYTES)
        try:
            ciphertext = self._protector.protect(token)
        except Exception:
            raise CompanionAuthError("companion 认证令牌加密失败，未写入明文。") from None
        envelope = _AUTH_FILE_HEADER + ciphertext
        if len(envelope) > _MAX_AUTH_FILE_BYTES:
            raise CompanionAuthError("companion 认证密文超过固定大小上限。")
        self._atomic_save(envelope)
        return token

    def _atomic_save(self, envelope: bytes) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            unsafe_target = self._path.is_symlink() or (self._path.exists() and not self._path.is_file())
        except OSError:
            raise CompanionAuthError("无法准备 companion 认证目录。") from None
        if unsafe_target:
            raise CompanionAuthError("companion 认证目标不是安全的普通文件。")
        descriptor = -1
        temporary_path: Path | None = None
        try:
            descriptor, raw_path = tempfile.mkstemp(
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                dir=self._path.parent,
            )
            temporary_path = Path(raw_path)
            with os.fdopen(descriptor, "wb") as temporary_file:
                descriptor = -1
                temporary_file.write(envelope)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            os.replace(temporary_path, self._path)
            temporary_path = None
        except OSError:
            raise CompanionAuthError("无法原子保存 companion 认证令牌。") from None
        finally:
            if descriptor >= 0:
                with suppress(OSError):
                    os.close(descriptor)
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)


class WindowsCompanionMutex:
    """使用只允许当前用户访问的 Windows named mutex 保证进程单实例。"""

    def __init__(self, instance: str = "companion") -> None:
        if _MUTEX_INSTANCE_PATTERN.fullmatch(instance) is None:
            raise ValueError("companion mutex 实例名不符合固定格式。")
        digest = current_user_namespace_digest()
        self.name = rf"Local\{APP_DIRECTORY_NAME}-{digest}-{instance}"
        self._handle: object | None = None
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """立即取得当前用户唯一所有权；已有实例时不等待。"""
        modules = _mutex_modules()
        with self._lock:
            if self._handle is not None:
                raise CompanionStateError("companion 单实例锁已经持有。")
            try:
                modules.win32api.SetLastError(0)
                handle = modules.win32event.CreateMutex(current_user_security_attributes(), True, self.name)
                already_exists = int(modules.win32api.GetLastError()) == _ERROR_ALREADY_EXISTS
            except Exception:
                raise CompanionStateError("无法建立当前用户 companion 单实例锁。") from None
            if already_exists:
                with suppress(Exception):
                    modules.win32api.CloseHandle(handle)
                raise CompanionAlreadyRunningError("当前用户已有 companion 正在运行。")
            self._handle = handle

    def release(self) -> None:
        """幂等释放 mutex 所有权和内核句柄。"""
        modules = _mutex_modules()
        with self._lock:
            handle = self._handle
            self._handle = None
        if handle is None:
            return
        try:
            modules.win32event.ReleaseMutex(handle)
        finally:
            modules.win32api.CloseHandle(handle)


class CompanionHost:
    """独占 runtime、worker 和平台页面的按需 companion 宿主。"""

    def __init__(
        self,
        *,
        runtime_factory: CompanionRuntimeFactory,
        auth_provider: CompanionAuthProvider,
        singleton: CompanionSingleton,
        server_factory: CompanionServerFactory,
        address: PipeAddress,
        idle_timeout_seconds: float = DEFAULT_COMPANION_IDLE_SECONDS,
        monitor_interval_seconds: float = DEFAULT_COMPANION_MONITOR_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if idle_timeout_seconds <= 0 or monitor_interval_seconds <= 0:
            raise ValueError("companion 空闲超时和监视间隔必须大于零。")
        self._runtime_factory = runtime_factory
        self._auth_provider = auth_provider
        self._singleton = singleton
        self._server_factory = server_factory
        self._address = address
        self._idle_timeout_seconds = idle_timeout_seconds
        self._monitor_interval_seconds = monitor_interval_seconds
        self._monotonic = monotonic
        self._stop_event = asyncio.Event()
        self._stop_after_response = threading.Event()
        self._client_lock = threading.Lock()
        self._last_client_at = 0.0
        self._server: CompanionPipeServer | None = None
        self._runtime: CompanionRuntime | None = None
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._exit_reason: CompanionExitReason | None = None
        self._running = False
        self._ran = False

    async def run(self) -> CompanionExitReason:
        """取得单实例所有权并持续运行，直到空闲或收到显式停止请求。"""
        if self._running or self._ran:
            raise CompanionStateError("同一个 companion host 只能运行一次。")
        self._ran = True
        self._singleton.acquire()
        runtime: CompanionRuntime | None = None
        runtime_started = False
        accept_task: asyncio.Task[None] | None = None
        monitor_task: asyncio.Task[None] | None = None
        failure_task: asyncio.Task[None] | None = None
        self._running = True
        try:
            runtime = self._runtime_factory()
            self._runtime = runtime
            self._event_loop = asyncio.get_running_loop()
            auth_token = self._auth_provider.load_or_create()
            if len(auth_token) != IPC_AUTH_TOKEN_BYTES:
                raise CompanionAuthError("companion 认证提供方返回了无效令牌。")
            self._server = self._server_factory(self._address, auth_token)
            self._record_authenticated_client()
            await runtime.start()
            runtime_started = True
            accept_task = asyncio.create_task(self._accept_loop(), name="xianyu-companion-ipc")
            monitor_task = asyncio.create_task(
                self._monitor_loop(runtime),
                name="xianyu-companion-monitor",
            )
            failure_task = asyncio.create_task(runtime.wait_failed(), name="xianyu-companion-runtime-watch")
            done, _pending = await asyncio.wait(
                {accept_task, monitor_task, failure_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure_task in done:
                try:
                    await failure_task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise CompanionRuntimeError("companion 后台 worker 意外退出。") from None
                raise CompanionRuntimeError("companion 后台 worker 无故停止。")
            if monitor_task in done:
                await monitor_task
            if accept_task in done:
                await accept_task
            if self._exit_reason is None:
                raise CompanionRuntimeError("companion 宿主循环意外结束。")
            return self._exit_reason
        finally:
            self._stop_event.set()
            server = self._server
            if server is not None:
                server.close()
            await _finish_companion_tasks(accept_task, monitor_task, failure_task)
            if runtime_started and runtime is not None:
                await runtime.stop()
            self._server = None
            self._runtime = None
            self._event_loop = None
            self._running = False
            self._singleton.release()

    async def request_shutdown(self) -> None:
        """请求当前宿主在本轮本地收尾；供测试和进程入口处理信号。"""
        if not self._running:
            return
        self._exit_reason = CompanionExitReason.STOP_REQUESTED
        self._stop_event.set()
        server = self._server
        if server is not None:
            server.close()
        await asyncio.sleep(0)

    async def _accept_loop(self) -> None:
        server = self._server
        if server is None:
            raise CompanionStateError("companion IPC 服务端尚未建立。")
        while not self._stop_event.is_set():
            outcome = await asyncio.to_thread(server.serve_once, self._handle_request)
            if self._stop_after_response.is_set():
                self._exit_reason = CompanionExitReason.STOP_REQUESTED
                self._stop_event.set()
                return
            if outcome is ServeOutcome.CLOSED:
                if self._stop_event.is_set():
                    return
                raise CompanionRuntimeError("companion IPC 监听意外关闭。")

    async def _monitor_loop(self, runtime: CompanionRuntime) -> None:
        idle_since: float | None = None
        waiting_release_applied = False
        while not self._stop_event.is_set():
            activity = runtime.companion_activity()
            if (
                activity.can_release_waiting_platform
                and not activity.platform_operation_active
                and not waiting_release_applied
            ):
                await runtime.release_idle_platform()
                waiting_release_applied = True
            elif not activity.all_jobs_waiting_budget:
                waiting_release_applied = False

            now = self._monotonic()
            if activity.nonterminal_jobs > 0:
                idle_since = None
            else:
                if idle_since is None:
                    idle_since = now
                with self._client_lock:
                    last_client_at = self._last_client_at
                quiet_since = max(idle_since, last_client_at)
                if now - quiet_since >= self._idle_timeout_seconds:
                    self._exit_reason = CompanionExitReason.IDLE
                    self._stop_event.set()
                    return
            await asyncio.sleep(self._monitor_interval_seconds)

    def _handle_request(self, method: str, params: Mapping[str, JsonValue]) -> Mapping[str, object]:
        self._record_authenticated_client()
        if method == "ping" and not params:
            runtime = self._runtime
            event_loop = self._event_loop
            if runtime is None or event_loop is None:
                raise CompanionStateError("companion runtime 尚未启动。")
            activity_future = asyncio.run_coroutine_threadsafe(
                self._read_runtime_activity(runtime),
                event_loop,
            )
            try:
                activity = activity_future.result()
            except Exception:
                activity_future.cancel()
                raise CompanionStateError("companion 无法读取当前活动状态。") from None
            next_resume_at = activity.next_resume_at
            return {
                "status": "running",
                "nonterminal_jobs": activity.nonterminal_jobs,
                "waiting_budget_jobs": activity.waiting_budget_jobs,
                "next_resume_at": (
                    None
                    if next_resume_at is None
                    else next_resume_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                ),
                "platform_operation_active": activity.platform_operation_active,
            }
        if method == "stop" and dict(params) == {"confirm": True}:
            self._stop_after_response.set()
            return {"stopping": True}
        if method == "tool_call":
            return self._handle_tool_call(params)
        raise CompanionStateError("companion IPC 方法或参数无效。")

    async def _read_runtime_activity(self, runtime: CompanionRuntime) -> RuntimeActivitySnapshot:
        """在 companion 事件循环线程读取其 SQLite 活动快照。"""
        return runtime.companion_activity()

    def _handle_tool_call(self, params: Mapping[str, JsonValue]) -> Mapping[str, object]:
        if set(params) != {"name", "arguments"}:
            raise CompanionStateError("companion 工具调用参数结构无效。")
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or name not in CONTRACT_TOOL_NAMES or not isinstance(arguments, dict):
            raise CompanionStateError("companion 工具调用不在显式白名单中。")
        runtime = self._runtime
        event_loop = self._event_loop
        if runtime is None or event_loop is None:
            raise CompanionStateError("companion runtime 尚未启动。")
        try:
            protected_arguments = validate_json_object(arguments)
        except Exception:
            raise CompanionStateError("companion 工具参数不是有效 JSON 对象。") from None
        future = asyncio.run_coroutine_threadsafe(runtime.invoke_tool(name, protected_arguments), event_loop)
        try:
            result = future.result()
        except ToolError as error:
            return {"tool_ok": False, "error": error.error.to_payload()}
        except Exception as error:
            envelope = ErrorEnvelope(
                code="tool_execution_failed",
                message="工具执行失败，内部异常内容已被隐藏。",
                retryable=False,
                details={"tool_name": name, "error_type": type(error).__name__},
            )
            return {"tool_ok": False, "error": envelope.to_payload()}
        if isinstance(result, RichToolResult):
            return {
                "tool_ok": True,
                "result_kind": "rich",
                "payload": validate_json_object(result.payload),
                "attachments": [
                    {
                        "mime_type": attachment.mime_type,
                        "data": base64.b64encode(attachment.data).decode("ascii"),
                    }
                    for attachment in result.attachments
                ],
            }
        return {
            "tool_ok": True,
            "result_kind": "json",
            "payload": validate_json_object(result),
            "attachments": [],
        }

    def _record_authenticated_client(self) -> None:
        with self._client_lock:
            self._last_client_at = self._monotonic()


def create_companion_host(config: AppConfig | None = None) -> CompanionHost:
    """装配生产 companion；构造过程不启动 worker、Chrome 或平台访问。"""
    resolved = load_config() if config is None else config
    resolved.paths.ensure_directories()
    auth_store = CompanionAuthStore(resolved.paths.companion_auth_path, WindowsDpapiProtector())

    def runtime_factory() -> AssistantRuntime:
        return create_runtime(resolved)

    def server_factory(address: PipeAddress, auth_token: bytes) -> NamedPipeServer:
        return NamedPipeServer(
            address,
            auth_token,
            timeout_seconds=DEFAULT_COMPANION_PIPE_TIMEOUT_SECONDS,
        )

    return CompanionHost(
        runtime_factory=runtime_factory,
        auth_provider=auth_store,
        singleton=WindowsCompanionMutex(),
        server_factory=server_factory,
        address=PipeAddress.for_current_user(),
    )


async def run_companion_async(config: AppConfig | None = None) -> CompanionExitReason:
    """运行一个当前用户 companion 直到安全退出。"""
    return await create_companion_host(config).run()


def main() -> int:
    """提供 `python -m xianyu_shopping_assistant.companion` 进程入口。"""
    logger: logging.Logger | None = None
    try:
        config = load_config()
        logger = configure_logging(
            config.paths,
            logger_name="xianyu_shopping_assistant.companion",
            log_file=config.paths.companion_log_file,
        )
        asyncio.run(run_companion_async(config))
    except CompanionAlreadyRunningError:
        return 2
    except CompanionError as error:
        if logger is not None:
            log_event(logger, logging.ERROR, "闲鱼 companion 运行失败。", error_type=type(error).__name__)
        return 1
    return 0


async def _finish_companion_tasks(*tasks: asyncio.Task[None] | None) -> None:
    current = asyncio.current_task()
    pending = [task for task in tasks if task is not None and task is not current and not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    completed = [task for task in tasks if task is not None and task is not current and task.done()]
    for task in completed:
        with suppress(asyncio.CancelledError, Exception):
            task.result()


@lru_cache(maxsize=1)
def _mutex_modules() -> _MutexModules:
    try:
        return _MutexModules(
            win32api=importlib.import_module("win32api"),
            win32event=importlib.import_module("win32event"),
        )
    except ImportError:
        raise CompanionStateError("缺少 Windows companion 单实例运行依赖。") from None


if __name__ == "__main__":
    raise SystemExit(main())
