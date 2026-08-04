from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import json
import os
import re
import struct
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Any, Final, NoReturn, cast

from pydantic import JsonValue

from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME
from xianyu_shopping_assistant.models import validate_json_object

IPC_PROTOCOL_VERSION: Final = 1
IPC_AUTH_TOKEN_BYTES: Final = 32
MAX_IPC_FRAME_BYTES: Final = 48 * 1024 * 1024
DEFAULT_IPC_TIMEOUT_SECONDS: Final = 15.0
MAX_IPC_TIMEOUT_SECONDS: Final = 10 * 60.0

_FRAME_HEADER: Final = struct.Struct(">I")
_PIPE_INSTANCE_PATTERN: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_REQUEST_ID_PATTERN: Final = re.compile(r"^[0-9a-f]{32}$")
_METHOD_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_ERROR_IO_PENDING: Final = 997
_ERROR_PIPE_CONNECTED: Final = 535
_ERROR_FILE_NOT_FOUND: Final = 2
_ERROR_INVALID_HANDLE: Final = 6
_ERROR_BROKEN_PIPE: Final = 109
_ERROR_SEM_TIMEOUT: Final = 121
_ERROR_PIPE_BUSY: Final = 231
_ERROR_NO_DATA: Final = 232
_ERROR_PIPE_NOT_CONNECTED: Final = 233
_ERROR_OPERATION_ABORTED: Final = 995
_WAIT_OBJECT_0: Final = 0
_WAIT_TIMEOUT: Final = 258
_FILE_FLAG_FIRST_PIPE_INSTANCE: Final = 0x00080000
_PIPE_REJECT_REMOTE_CLIENTS: Final = 0x00000008
_SECURITY_SQOS_PRESENT: Final = 0x00100000
_SECURITY_IDENTIFICATION: Final = 0x00010000

type IpcHandler = Callable[[str, Mapping[str, JsonValue]], Mapping[str, object]]


class IpcError(RuntimeError):
    """表示 companion IPC 无法安全完成。"""


class IpcUnavailableError(IpcError):
    """表示当前平台或 Named Pipe 端点不可用。"""


class IpcStateError(IpcError):
    """表示 IPC 生命周期调用顺序无效。"""


class IpcProtocolError(IpcError):
    """表示帧或 JSON 协议不符合固定边界。"""


class IpcAuthenticationError(IpcError):
    """表示 IPC 认证令牌不匹配。"""


class IpcTimeoutError(IpcError):
    """表示固定 IPC 操作超过超时。"""


class IpcClosedError(IpcError):
    """表示 IPC 端点正在或已经关闭。"""


class IpcRemoteError(IpcError):
    """表示 companion 返回了结构化业务失败。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool,
        details: Mapping[str, JsonValue],
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = dict(details)


class ServeOutcome(StrEnum):
    """单个 Named Pipe 客户端连接的脱敏处理结论。"""

    COMPLETED = "completed"
    AUTH_REJECTED = "auth_rejected"
    PROTOCOL_REJECTED = "protocol_rejected"
    HANDLER_FAILED = "handler_failed"
    TIMED_OUT = "timed_out"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class PipeAddress:
    """绑定当前 Windows 用户 SID 的固定 Named Pipe 地址。"""

    value: str
    instance: str

    @classmethod
    def for_current_user(cls, instance: str = "companion") -> PipeAddress:
        """为当前用户和受限实例名生成不可跨用户碰撞的地址。"""
        return cls(value=_pipe_value_for_current_user(instance), instance=instance)

    def __post_init__(self) -> None:
        expected = _pipe_value_for_current_user(self.instance)
        if self.value != expected:
            raise ValueError("Named Pipe 地址不属于当前用户固定命名空间。")


@dataclass(frozen=True, slots=True)
class _WindowsModules:
    win32api: Any
    win32con: Any
    win32event: Any
    win32file: Any
    win32pipe: Any
    win32security: Any
    pywintypes: Any


@dataclass(frozen=True, slots=True)
class _ParsedRequest:
    request_id: str
    method: str
    params: Mapping[str, JsonValue]


class _PipeConnection:
    """在一个已连接句柄上执行有界长度前缀帧读写。"""

    def __init__(self, handle: object, *, timeout_seconds: float) -> None:
        self._handle: object | None = handle
        self._timeout_seconds = _validate_timeout(timeout_seconds)
        self._lock = threading.Lock()

    def send(self, payload: Mapping[str, object]) -> None:
        """发送单个严格 JSON 对象帧。"""
        normalized = validate_json_object(payload)
        try:
            body = json.dumps(
                normalized,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeError):
            raise IpcProtocolError("IPC 响应包含无法编码的数据。") from None
        if not body or len(body) > MAX_IPC_FRAME_BYTES:
            raise IpcProtocolError("IPC 帧大小超过固定上限。")
        self._write_all(_FRAME_HEADER.pack(len(body)) + body)

    def receive(self) -> dict[str, JsonValue]:
        """读取并验证单个严格 JSON 对象帧。"""
        header = self._read_exact(_FRAME_HEADER.size)
        (length,) = _FRAME_HEADER.unpack(header)
        if length <= 0 or length > MAX_IPC_FRAME_BYTES:
            raise IpcProtocolError("IPC 帧长度无效或超过固定上限。")
        body = self._read_exact(length)
        try:
            payload: object = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise IpcProtocolError("IPC 帧不是有效 UTF-8 JSON。") from None
        if not isinstance(payload, dict):
            raise IpcProtocolError("IPC 帧根必须是 JSON 对象。")
        unknown_mapping = cast(dict[object, object], payload)
        if any(not isinstance(key, str) for key in unknown_mapping):
            raise IpcProtocolError("IPC 帧包含无效字段名。")
        try:
            return validate_json_object(cast(dict[str, object], unknown_mapping))
        except Exception:
            raise IpcProtocolError("IPC 帧包含无效 JSON 值。") from None

    def close(self) -> None:
        """幂等关闭句柄，并中断同句柄上的等待操作。"""
        with self._lock:
            handle = self._handle
            self._handle = None
        if handle is not None:
            _close_handle(handle)

    def _current_handle(self) -> object:
        with self._lock:
            if self._handle is None:
                raise IpcClosedError("IPC 连接已经关闭。")
            return self._handle

    def _read_exact(self, length: int) -> bytes:
        handle = self._current_handle()
        chunks: list[bytes] = []
        remaining = length
        deadline = time.monotonic() + self._timeout_seconds
        while remaining:
            modules = _windows_modules()
            event = modules.win32event.CreateEvent(None, True, False, None)
            overlapped = modules.pywintypes.OVERLAPPED()
            overlapped.hEvent = event
            try:
                try:
                    error_code, raw_buffer = cast(
                        tuple[int, object],
                        modules.win32file.ReadFile(handle, remaining, overlapped),
                    )
                except Exception as error:
                    _raise_io_error(error, reading=True)
                if error_code not in {0, _ERROR_IO_PENDING}:
                    raise IpcProtocolError("IPC 读取无法安全开始。")
                transferred = _wait_overlapped(
                    handle,
                    overlapped,
                    deadline=deadline,
                    operation="读取",
                )
                if transferred <= 0:
                    raise IpcProtocolError("IPC 帧在完整读取前被截断。")
                buffer = cast(memoryview, raw_buffer)
                chunks.append(bytes(buffer[:transferred]))
                remaining -= transferred
            finally:
                _close_handle(event)
        return b"".join(chunks)

    def _write_all(self, data: bytes) -> None:
        handle = self._current_handle()
        offset = 0
        deadline = time.monotonic() + self._timeout_seconds
        while offset < len(data):
            modules = _windows_modules()
            event = modules.win32event.CreateEvent(None, True, False, None)
            overlapped = modules.pywintypes.OVERLAPPED()
            overlapped.hEvent = event
            try:
                try:
                    error_code, _written = cast(
                        tuple[int, int],
                        modules.win32file.WriteFile(handle, data[offset:], overlapped),
                    )
                except Exception as error:
                    _raise_io_error(error, reading=False)
                if error_code not in {0, _ERROR_IO_PENDING}:
                    raise IpcProtocolError("IPC 写入无法安全开始。")
                transferred = _wait_overlapped(
                    handle,
                    overlapped,
                    deadline=deadline,
                    operation="写入",
                )
                if transferred <= 0:
                    raise IpcProtocolError("IPC 帧未能完整写入。")
                offset += transferred
            finally:
                _close_handle(event)


class NamedPipeServer:
    """按连接处理受 DACL 与令牌双重保护的本地请求。"""

    def __init__(
        self,
        address: PipeAddress,
        auth_token: bytes,
        *,
        timeout_seconds: float = DEFAULT_IPC_TIMEOUT_SECONDS,
    ) -> None:
        self.address = address
        self._auth_value = _encode_auth_token(auth_token)
        self._timeout_seconds = _validate_timeout(timeout_seconds)
        self._state_lock = threading.RLock()
        self._current_handle: object | None = None
        self._closed = False
        self._serving = False
        self._listening = threading.Event()

    @property
    def is_closed(self) -> bool:
        """返回服务端是否已进入不可逆关闭状态。"""
        with self._state_lock:
            return self._closed

    def wait_until_listening(self, timeout_seconds: float) -> bool:
        """仅供进程编排等待本地监听句柄创建，不产生平台访问。"""
        return self._listening.wait(_validate_timeout(timeout_seconds))

    def serve_once(self, handler: IpcHandler) -> ServeOutcome:
        """接受一个客户端、处理一个请求并关闭连接。"""
        if not callable(handler):
            raise TypeError("IPC handler 必须可调用。")
        with self._state_lock:
            if self._closed:
                return ServeOutcome.CLOSED
            if self._serving:
                raise IpcStateError("同一个 Named Pipe 服务端不能并发接受连接。")
            self._serving = True
        handle: object | None = None
        connection: _PipeConnection | None = None
        request_payload: dict[str, JsonValue] | None = None
        try:
            handle = _create_server_pipe(self.address)
            with self._state_lock:
                if self._closed:
                    _close_handle(handle)
                    handle = None
                    return ServeOutcome.CLOSED
                self._current_handle = handle
                self._listening.set()
            _connect_server_pipe(handle, timeout_seconds=self._timeout_seconds)
            connection = _PipeConnection(handle, timeout_seconds=self._timeout_seconds)
            request_payload = connection.receive()
            request = self._parse_request(request_payload)
            try:
                result = validate_json_object(handler(request.method, request.params))
            except Exception:
                connection.send(
                    _error_response(
                        request.request_id,
                        code="handler_failed",
                        message="companion 无法安全完成请求，内部异常已隐藏。",
                        retryable=False,
                    )
                )
                return ServeOutcome.HANDLER_FAILED
            connection.send(
                {
                    "version": IPC_PROTOCOL_VERSION,
                    "request_id": request.request_id,
                    "ok": True,
                    "result": result,
                }
            )
            return ServeOutcome.COMPLETED
        except IpcAuthenticationError:
            request_id = _safe_request_id(request_payload)
            if connection is not None and request_id is not None:
                with suppress(IpcError):
                    connection.send(
                        _error_response(
                            request_id,
                            code="authentication_failed",
                            message="companion IPC 认证失败。",
                            retryable=False,
                        )
                    )
            return ServeOutcome.AUTH_REJECTED
        except IpcTimeoutError:
            return ServeOutcome.TIMED_OUT
        except IpcClosedError:
            return ServeOutcome.CLOSED
        except IpcProtocolError:
            return ServeOutcome.CLOSED if self.is_closed else ServeOutcome.PROTOCOL_REJECTED
        finally:
            if connection is not None:
                connection.close()
            elif handle is not None:
                _close_handle(handle)
            with self._state_lock:
                if self._current_handle is handle:
                    self._current_handle = None
                self._listening.clear()
                self._serving = False

    def close(self) -> None:
        """幂等停止监听，并安全唤醒正在等待的连接操作。"""
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            handle = self._current_handle
            self._current_handle = None
            self._listening.clear()
        if handle is not None:
            _close_handle(handle)

    def _parse_request(self, payload: Mapping[str, JsonValue]) -> _ParsedRequest:
        expected_fields = {"version", "request_id", "auth", "method", "params"}
        if set(payload) != expected_fields or payload.get("version") != IPC_PROTOCOL_VERSION:
            raise IpcProtocolError("IPC 请求结构或协议版本无效。")
        request_id = payload.get("request_id")
        auth_value = payload.get("auth")
        method = payload.get("method")
        params = payload.get("params")
        if not isinstance(request_id, str) or _REQUEST_ID_PATTERN.fullmatch(request_id) is None:
            raise IpcProtocolError("IPC 请求 ID 无效。")
        if not isinstance(auth_value, str) or not hmac.compare_digest(auth_value, self._auth_value):
            raise IpcAuthenticationError("companion IPC 认证失败。")
        if not isinstance(method, str) or _METHOD_PATTERN.fullmatch(method) is None:
            raise IpcProtocolError("IPC 方法名无效。")
        if not isinstance(params, dict):
            raise IpcProtocolError("IPC 方法参数必须是对象。")
        unknown_params = cast(dict[object, object], params)
        if any(not isinstance(key, str) for key in unknown_params):
            raise IpcProtocolError("IPC 方法参数字段名无效。")
        return _ParsedRequest(
            request_id=request_id,
            method=method,
            params=cast(Mapping[str, JsonValue], params),
        )


class NamedPipeClient:
    """为单次 companion 调用建立受限 Named Pipe 连接。"""

    def __init__(
        self,
        address: PipeAddress,
        auth_token: bytes,
        *,
        timeout_seconds: float = DEFAULT_IPC_TIMEOUT_SECONDS,
    ) -> None:
        self.address = address
        self._auth_value = _encode_auth_token(auth_token)
        self._timeout_seconds = _validate_timeout(timeout_seconds)

    def call(self, method: str, params: Mapping[str, object]) -> dict[str, JsonValue]:
        """发送一次严格请求，并返回 companion 的 JSON 对象结果。"""
        if _METHOD_PATTERN.fullmatch(method) is None:
            raise ValueError("IPC 方法名不符合固定格式。")
        normalized_params = validate_json_object(params)
        request_id = uuid.uuid4().hex
        handle = _open_client_pipe(self.address, timeout_seconds=self._timeout_seconds)
        connection = _PipeConnection(handle, timeout_seconds=self._timeout_seconds)
        try:
            connection.send(
                {
                    "version": IPC_PROTOCOL_VERSION,
                    "request_id": request_id,
                    "auth": self._auth_value,
                    "method": method,
                    "params": normalized_params,
                }
            )
            response = connection.receive()
        finally:
            connection.close()
        return _parse_response(response, expected_request_id=request_id)


def _parse_response(payload: Mapping[str, JsonValue], *, expected_request_id: str) -> dict[str, JsonValue]:
    if payload.get("version") != IPC_PROTOCOL_VERSION or payload.get("request_id") != expected_request_id:
        raise IpcProtocolError("IPC 响应版本或请求 ID 不匹配。")
    ok = payload.get("ok")
    if ok is True and set(payload) == {"version", "request_id", "ok", "result"}:
        result = payload.get("result")
        if not isinstance(result, dict):
            raise IpcProtocolError("IPC 成功响应结果必须是对象。")
        return cast(dict[str, JsonValue], result)
    if ok is not False or set(payload) != {"version", "request_id", "ok", "error"}:
        raise IpcProtocolError("IPC 响应结构无效。")
    error = payload.get("error")
    if not isinstance(error, dict) or set(error) != {"code", "message", "retryable", "details"}:
        raise IpcProtocolError("IPC 错误响应结构无效。")
    code = error.get("code")
    message = error.get("message")
    retryable = error.get("retryable")
    details = error.get("details")
    if (
        not isinstance(code, str)
        or not code
        or not isinstance(message, str)
        or not message
        or type(retryable) is not bool
        or not isinstance(details, dict)
    ):
        raise IpcProtocolError("IPC 错误响应字段无效。")
    if code == "authentication_failed":
        raise IpcAuthenticationError(message)
    raise IpcRemoteError(
        code,
        message,
        retryable=retryable,
        details=cast(Mapping[str, JsonValue], details),
    )


def _error_response(
    request_id: str,
    *,
    code: str,
    message: str,
    retryable: bool,
) -> dict[str, object]:
    return {
        "version": IPC_PROTOCOL_VERSION,
        "request_id": request_id,
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "details": {},
        },
    }


def _safe_request_id(payload: Mapping[str, JsonValue] | None) -> str | None:
    if payload is None:
        return None
    request_id = payload.get("request_id")
    return request_id if isinstance(request_id, str) and _REQUEST_ID_PATTERN.fullmatch(request_id) else None


def _encode_auth_token(auth_token: bytes) -> str:
    if type(auth_token) is not bytes or len(auth_token) != IPC_AUTH_TOKEN_BYTES:
        raise ValueError(f"IPC 认证令牌必须恰好为 {IPC_AUTH_TOKEN_BYTES} 字节。")
    return base64.urlsafe_b64encode(auth_token).rstrip(b"=").decode("ascii")


def _validate_timeout(timeout_seconds: float) -> float:
    if type(timeout_seconds) is bool:
        raise TypeError("IPC 超时必须是数值。")
    normalized = float(timeout_seconds)
    if not 0 < normalized <= MAX_IPC_TIMEOUT_SECONDS:
        raise ValueError("IPC 超时必须大于 0 且不超过 600 秒。")
    return normalized


@lru_cache(maxsize=1)
def _windows_modules() -> _WindowsModules:
    if os.name != "nt":
        raise IpcUnavailableError("Named Pipe companion 仅支持 Windows。")
    try:
        return _WindowsModules(
            win32api=importlib.import_module("win32api"),
            win32con=importlib.import_module("win32con"),
            win32event=importlib.import_module("win32event"),
            win32file=importlib.import_module("win32file"),
            win32pipe=importlib.import_module("win32pipe"),
            win32security=importlib.import_module("win32security"),
            pywintypes=importlib.import_module("pywintypes"),
        )
    except ImportError:
        raise IpcUnavailableError("缺少 Windows Named Pipe 运行依赖。") from None


def _current_user_sid_string() -> str:
    modules = _windows_modules()
    token = modules.win32security.OpenProcessToken(
        modules.win32api.GetCurrentProcess(),
        modules.win32con.TOKEN_QUERY,
    )
    try:
        sid = modules.win32security.GetTokenInformation(token, modules.win32security.TokenUser)[0]
        sid_string = modules.win32security.ConvertSidToStringSid(sid)
    finally:
        token.Close()
    if not isinstance(sid_string, str) or not sid_string.startswith("S-1-"):
        raise IpcUnavailableError("当前 Windows 用户 SID 无法安全读取。")
    return sid_string


def current_user_namespace_digest() -> str:
    """返回当前用户 SID 的不可逆固定摘要，供本地内核对象命名。"""
    return hashlib.sha256(_current_user_sid_string().encode("ascii")).hexdigest()[:24]


def _pipe_value_for_current_user(instance: str) -> str:
    if _PIPE_INSTANCE_PATTERN.fullmatch(instance) is None:
        raise ValueError("Named Pipe 实例名不符合固定格式。")
    return rf"\\.\pipe\{APP_DIRECTORY_NAME}-{current_user_namespace_digest()}-{instance}"


def current_user_security_attributes() -> object:
    """建立只允许当前 Windows 用户访问且不继承的安全属性。"""
    modules = _windows_modules()
    sid_string = _current_user_sid_string()
    descriptor = modules.win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{sid_string}D:P(A;;GA;;;{sid_string})",
        modules.win32security.SDDL_REVISION_1,
    )
    attributes = modules.pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    attributes.bInheritHandle = False
    return attributes


def _current_user_security_attributes() -> object:
    """保留 Action 3.1 内部调用兼容性。"""
    return current_user_security_attributes()


def _create_server_pipe(address: PipeAddress) -> object:
    modules = _windows_modules()
    try:
        return modules.win32pipe.CreateNamedPipe(
            address.value,
            modules.win32pipe.PIPE_ACCESS_DUPLEX
            | modules.win32file.FILE_FLAG_OVERLAPPED
            | _FILE_FLAG_FIRST_PIPE_INSTANCE,
            modules.win32pipe.PIPE_TYPE_BYTE
            | modules.win32pipe.PIPE_READMODE_BYTE
            | modules.win32pipe.PIPE_WAIT
            | _PIPE_REJECT_REMOTE_CLIENTS,
            1,
            64 * 1024,
            64 * 1024,
            int(DEFAULT_IPC_TIMEOUT_SECONDS * 1000),
            _current_user_security_attributes(),
        )
    except Exception as error:
        error_code = _winerror(error)
        raise IpcUnavailableError(f"Named Pipe 创建失败，Windows 错误码：{error_code or 0}。") from None


def _connect_server_pipe(handle: object, *, timeout_seconds: float) -> None:
    modules = _windows_modules()
    event = modules.win32event.CreateEvent(None, True, False, None)
    overlapped = modules.pywintypes.OVERLAPPED()
    overlapped.hEvent = event
    try:
        try:
            result = cast(int, modules.win32pipe.ConnectNamedPipe(handle, overlapped))
        except Exception as error:
            if _winerror(error) == _ERROR_PIPE_CONNECTED:
                return
            _raise_io_error(error, reading=True)
        if result == _ERROR_PIPE_CONNECTED:
            return
        if result not in {0, _ERROR_IO_PENDING}:
            raise IpcUnavailableError("Named Pipe 无法进入监听状态。")
        _wait_overlapped(
            handle,
            overlapped,
            deadline=time.monotonic() + timeout_seconds,
            operation="连接",
        )
    finally:
        _close_handle(event)


def _open_client_pipe(address: PipeAddress, *, timeout_seconds: float) -> object:
    modules = _windows_modules()
    deadline = time.monotonic() + timeout_seconds
    last_error_code = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise IpcTimeoutError(f"等待 companion Named Pipe 超时，Windows 错误码：{last_error_code}。")
        try:
            modules.win32pipe.WaitNamedPipe(address.value, max(1, min(250, int(remaining * 1000))))
            return modules.win32file.CreateFile(
                address.value,
                modules.win32file.GENERIC_READ | modules.win32file.GENERIC_WRITE,
                0,
                None,
                modules.win32file.OPEN_EXISTING,
                modules.win32file.FILE_FLAG_OVERLAPPED | _SECURITY_SQOS_PRESENT | _SECURITY_IDENTIFICATION,
                None,
            )
        except Exception as error:
            last_error_code = _winerror(error) or 0
            if last_error_code not in {
                _ERROR_FILE_NOT_FOUND,
                _ERROR_SEM_TIMEOUT,
                _ERROR_PIPE_BUSY,
                _ERROR_PIPE_NOT_CONNECTED,
            }:
                raise IpcUnavailableError(
                    f"无法连接 companion Named Pipe，Windows 错误码：{last_error_code}。"
                ) from None
            time.sleep(min(0.01, max(0.0, remaining)))


def _wait_overlapped(
    handle: object,
    overlapped: Any,
    *,
    deadline: float,
    operation: str,
) -> int:
    modules = _windows_modules()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _cancel_io(handle)
        raise IpcTimeoutError(f"IPC {operation}超时。")
    wait_result = modules.win32event.WaitForSingleObject(
        overlapped.hEvent,
        max(1, min(2_147_483_647, int(remaining * 1000))),
    )
    if wait_result == _WAIT_TIMEOUT:
        _cancel_io(handle)
        raise IpcTimeoutError(f"IPC {operation}超时。")
    if wait_result != _WAIT_OBJECT_0:
        raise IpcProtocolError(f"IPC {operation}等待失败。")
    try:
        transferred = cast(int, modules.win32file.GetOverlappedResult(handle, overlapped, False))
    except Exception as error:
        _raise_io_error(error, reading=operation != "写入")
    return transferred


def _cancel_io(handle: object) -> None:
    with suppress(Exception):
        _windows_modules().win32file.CancelIo(handle)


def _raise_io_error(error: Exception, *, reading: bool) -> NoReturn:
    error_code = _winerror(error)
    if error_code in {_ERROR_INVALID_HANDLE, _ERROR_OPERATION_ABORTED}:
        raise IpcClosedError("IPC 连接正在关闭。") from None
    if error_code in {_ERROR_BROKEN_PIPE, _ERROR_NO_DATA, _ERROR_PIPE_NOT_CONNECTED}:
        if reading:
            raise IpcProtocolError("IPC 帧在完整读取前被截断。") from None
        raise IpcProtocolError("IPC 对端在完整写入前关闭。") from None
    raise IpcProtocolError(f"IPC 读写失败，Windows 错误码：{error_code or 0}。") from None


def _winerror(error: BaseException) -> int | None:
    value = getattr(error, "winerror", None)
    if isinstance(value, int):
        return value
    args = getattr(error, "args", ())
    if isinstance(args, tuple) and args and isinstance(args[0], int):
        return args[0]
    return None


def _close_handle(handle: object) -> None:
    with suppress(Exception):
        _windows_modules().win32file.CloseHandle(handle)
