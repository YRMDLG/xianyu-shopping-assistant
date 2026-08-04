from __future__ import annotations

import importlib
import os
import struct
import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any, cast

import pytest
from pydantic import JsonValue

import xianyu_shopping_assistant.ipc as ipc_module
from xianyu_shopping_assistant.ipc import (
    IPC_AUTH_TOKEN_BYTES,
    MAX_IPC_FRAME_BYTES,
    IpcAuthenticationError,
    IpcRemoteError,
    NamedPipeClient,
    NamedPipeServer,
    PipeAddress,
    ServeOutcome,
)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Named Pipe companion 仅支持 Windows")


def _address() -> PipeAddress:
    return PipeAddress.for_current_user(f"test-{uuid.uuid4().hex[:20]}")


def _auth_token(fill: int = 1) -> bytes:
    return bytes([fill]) * IPC_AUTH_TOKEN_BYTES


def _echo_handler(method: str, params: Mapping[str, JsonValue]) -> Mapping[str, object]:
    return {"method": method, "params": dict(params)}


def _start_once(
    server: NamedPipeServer,
    handler: ipc_module.IpcHandler = _echo_handler,
) -> tuple[threading.Thread, list[ServeOutcome], list[BaseException]]:
    outcomes: list[ServeOutcome] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            outcomes.append(server.serve_once(handler))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    assert server.wait_until_listening(2)
    return thread, outcomes, errors


def _join_server(
    server: NamedPipeServer,
    thread: threading.Thread,
    outcomes: list[ServeOutcome],
    errors: list[BaseException],
) -> ServeOutcome:
    thread.join(timeout=5)
    server.close()
    assert not thread.is_alive()
    assert errors == []
    assert len(outcomes) == 1
    return outcomes[0]


def _open_raw_client(address: PipeAddress) -> tuple[Any, Any]:
    win32file = cast(Any, importlib.import_module("win32file"))
    win32pipe = cast(Any, importlib.import_module("win32pipe"))
    win32pipe.WaitNamedPipe(address.value, 2000)
    handle = win32file.CreateFile(
        address.value,
        win32file.GENERIC_READ | win32file.GENERIC_WRITE,
        0,
        None,
        win32file.OPEN_EXISTING,
        0,
        None,
    )
    return handle, win32file


def test_pipe_address_and_dacl_are_bound_to_only_the_current_user() -> None:
    address = _address()
    modules = cast(Any, ipc_module)._windows_modules()
    attributes = cast(Any, ipc_module)._current_user_security_attributes()
    descriptor = attributes.SECURITY_DESCRIPTOR
    dacl = descriptor.GetSecurityDescriptorDacl()

    assert address.value.startswith(r"\\.\pipe\XianyuShoppingAssistant-")
    assert "S-1-" not in address.value
    assert dacl.GetAceCount() == 1
    only_ace = dacl.GetAce(0)
    assert modules.win32security.ConvertSidToStringSid(only_ace[2]) == cast(Any, ipc_module)._current_user_sid_string()
    control, _revision = descriptor.GetSecurityDescriptorControl()
    assert control & modules.win32security.SE_DACL_PROTECTED

    with pytest.raises(ValueError):
        PipeAddress(value=r"\\.\pipe\arbitrary", instance="companion")
    with pytest.raises(ValueError):
        PipeAddress.for_current_user("../escape")


def test_named_pipe_round_trip_preserves_strict_json_objects() -> None:
    address = _address()
    server = NamedPipeServer(address, _auth_token(), timeout_seconds=2)
    thread, outcomes, errors = _start_once(server)

    result = NamedPipeClient(address, _auth_token(), timeout_seconds=2).call(
        "tool_call",
        {"name": "xianyu_get_status", "arguments": {"include_recent_events": False}},
    )

    assert result == {
        "method": "tool_call",
        "params": {"name": "xianyu_get_status", "arguments": {"include_recent_events": False}},
    }
    assert _join_server(server, thread, outcomes, errors) is ServeOutcome.COMPLETED


def test_wrong_authentication_is_rejected_without_calling_handler() -> None:
    address = _address()
    server = NamedPipeServer(address, _auth_token(), timeout_seconds=2)
    called = False

    def handler(_method: str, _params: Mapping[str, JsonValue]) -> Mapping[str, object]:
        nonlocal called
        called = True
        return {"ok": True}

    thread, outcomes, errors = _start_once(server, handler)
    with pytest.raises(IpcAuthenticationError):
        NamedPipeClient(address, _auth_token(2), timeout_seconds=2).call("tool_call", {})

    assert called is False
    assert _join_server(server, thread, outcomes, errors) is ServeOutcome.AUTH_REJECTED


def test_handler_failure_returns_only_a_sanitized_remote_error() -> None:
    address = _address()
    server = NamedPipeServer(address, _auth_token(), timeout_seconds=2)

    def handler(_method: str, _params: Mapping[str, JsonValue]) -> Mapping[str, object]:
        raise RuntimeError("不得通过 IPC 泄漏的内部异常")

    thread, outcomes, errors = _start_once(server, handler)
    with pytest.raises(IpcRemoteError) as raised:
        NamedPipeClient(address, _auth_token(), timeout_seconds=2).call("tool_call", {})

    assert raised.value.code == "handler_failed"
    assert raised.value.retryable is False
    assert raised.value.details == {}
    assert "不得通过 IPC 泄漏" not in str(raised.value)
    assert _join_server(server, thread, outcomes, errors) is ServeOutcome.HANDLER_FAILED


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (struct.pack(">I", MAX_IPC_FRAME_BYTES + 1), ServeOutcome.PROTOCOL_REJECTED),
        (struct.pack(">I", 64) + b"{}", ServeOutcome.PROTOCOL_REJECTED),
    ],
    ids=["oversized", "truncated"],
)
def test_malformed_frames_are_rejected_without_unbounded_reads(payload: bytes, expected: ServeOutcome) -> None:
    address = _address()
    server = NamedPipeServer(address, _auth_token(), timeout_seconds=2)
    thread, outcomes, errors = _start_once(server)
    handle, win32file = _open_raw_client(address)
    try:
        win32file.WriteFile(handle, payload)
    finally:
        win32file.CloseHandle(handle)

    assert _join_server(server, thread, outcomes, errors) is expected


def test_idle_connected_client_is_closed_after_fixed_io_timeout() -> None:
    address = _address()
    server = NamedPipeServer(address, _auth_token(), timeout_seconds=0.1)
    thread, outcomes, errors = _start_once(server)
    handle, win32file = _open_raw_client(address)
    try:
        assert _join_server(server, thread, outcomes, errors) is ServeOutcome.TIMED_OUT
    finally:
        win32file.CloseHandle(handle)


def test_concurrent_close_unblocks_a_pending_accept_and_is_idempotent() -> None:
    address = _address()
    server = NamedPipeServer(address, _auth_token(), timeout_seconds=5)
    thread, outcomes, errors = _start_once(server)

    server.close()
    server.close()

    assert _join_server(server, thread, outcomes, errors) is ServeOutcome.CLOSED


def test_client_wait_is_bounded_when_no_server_exists() -> None:
    address = _address()
    started = time.monotonic()
    with pytest.raises(ipc_module.IpcTimeoutError):
        NamedPipeClient(address, _auth_token(), timeout_seconds=0.1).call("tool_call", {})
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("size", [0, IPC_AUTH_TOKEN_BYTES - 1, IPC_AUTH_TOKEN_BYTES + 1])
def test_auth_token_has_a_fixed_size(size: int) -> None:
    with pytest.raises(ValueError):
        NamedPipeClient(_address(), b"x" * size)
