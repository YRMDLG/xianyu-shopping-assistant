from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from pydantic import JsonValue

from xianyu_shopping_assistant.companion import (
    CompanionAlreadyRunningError,
    CompanionAuthStore,
    CompanionExitReason,
    CompanionHost,
    WindowsCompanionMutex,
)
from xianyu_shopping_assistant.companion_client import stop_existing_companion
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.ipc import (
    IPC_AUTH_TOKEN_BYTES,
    NamedPipeServer,
    PipeAddress,
    ServeOutcome,
)
from xianyu_shopping_assistant.registry import RegistryResult
from xianyu_shopping_assistant.runtime import RuntimeActivitySnapshot
from xianyu_shopping_assistant.session import WindowsDpapiProtector


class ReversingProtector:
    def protect(self, plaintext: bytes) -> bytes:
        return b"protected:" + plaintext[::-1]

    def unprotect(self, ciphertext: bytes) -> bytes:
        prefix = b"protected:"
        if not ciphertext.startswith(prefix):
            raise ValueError("invalid envelope")
        return ciphertext[len(prefix) :][::-1]


class StaticAuthProvider:
    def load_or_create(self) -> bytes:
        return b"a" * IPC_AUTH_TOKEN_BYTES


class SharedSingletonState:
    def __init__(self) -> None:
        self.owner: object | None = None
        self.lock = threading.Lock()


class FakeSingleton:
    def __init__(self, state: SharedSingletonState) -> None:
        self._state = state
        self._identity = object()

    def acquire(self) -> None:
        with self._state.lock:
            if self._state.owner is not None:
                raise CompanionAlreadyRunningError("already running")
            self._state.owner = self._identity

    def release(self) -> None:
        with self._state.lock:
            if self._state.owner is self._identity:
                self._state.owner = None


class BlockingServer:
    def __init__(self) -> None:
        self.closed = threading.Event()

    def serve_once(
        self,
        handler: Callable[[str, Mapping[str, JsonValue]], Mapping[str, object]],
    ) -> ServeOutcome:
        del handler
        self.closed.wait(timeout=2)
        return ServeOutcome.CLOSED

    def close(self) -> None:
        self.closed.set()


class FakeRuntime:
    def __init__(self, activity: RuntimeActivitySnapshot) -> None:
        self.activity = activity
        self.start_calls = 0
        self.stop_calls = 0
        self.release_calls = 0
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.released = asyncio.Event()
        self._failed = asyncio.Event()

    async def start(self) -> None:
        self.start_calls += 1
        self.started.set()

    async def wait_failed(self) -> None:
        await self._failed.wait()

    async def stop(self) -> None:
        self.stop_calls += 1
        self.stopped.set()

    def companion_activity(self) -> RuntimeActivitySnapshot:
        return self.activity

    async def release_idle_platform(self) -> None:
        self.release_calls += 1
        self.released.set()

    async def invoke_tool(self, name: str, arguments: Mapping[str, JsonValue]) -> RegistryResult:
        del name, arguments
        return {"status": "ok"}


class ResumingFakeRuntime(FakeRuntime):
    def __init__(self) -> None:
        super().__init__(_activity(nonterminal=1, waiting=1))
        self.resumed = asyncio.Event()
        self._resume_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await super().start()
        self._resume_task = asyncio.create_task(self._resume_after_deadline())

    async def stop(self) -> None:
        task = self._resume_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await super().stop()

    async def _resume_after_deadline(self) -> None:
        await asyncio.sleep(0.04)
        self.activity = _activity(nonterminal=1, waiting=0)
        self.resumed.set()


def _activity(
    *,
    nonterminal: int,
    waiting: int,
    search_waiting: int = 0,
    active: bool = False,
) -> RuntimeActivitySnapshot:
    return RuntimeActivitySnapshot(
        nonterminal_jobs=nonterminal,
        waiting_budget_jobs=waiting,
        waiting_search_jobs=search_waiting,
        next_resume_at=None,
        platform_operation_active=active,
    )


def _host(
    runtime_factory: Callable[[], FakeRuntime],
    singleton: FakeSingleton,
    *,
    idle_timeout_seconds: float = 1.0,
) -> CompanionHost:
    def server_factory(_address: PipeAddress, _token: bytes) -> BlockingServer:
        return BlockingServer()

    return CompanionHost(
        runtime_factory=runtime_factory,
        auth_provider=StaticAuthProvider(),
        singleton=singleton,
        server_factory=server_factory,
        address=PipeAddress.for_current_user("companion"),
        idle_timeout_seconds=idle_timeout_seconds,
        monitor_interval_seconds=0.005,
    )


@pytest.mark.asyncio
async def test_companion_singleton_prevents_double_runtime_and_double_chrome() -> None:
    shared = SharedSingletonState()
    first_runtime = FakeRuntime(_activity(nonterminal=1, waiting=0))
    second_runtime = FakeRuntime(_activity(nonterminal=1, waiting=0))
    first_factory_calls = 0
    second_factory_calls = 0

    def first_factory() -> FakeRuntime:
        nonlocal first_factory_calls
        first_factory_calls += 1
        return first_runtime

    def second_factory() -> FakeRuntime:
        nonlocal second_factory_calls
        second_factory_calls += 1
        return second_runtime

    first_host = _host(first_factory, FakeSingleton(shared))
    second_host = _host(second_factory, FakeSingleton(shared))
    first_task = asyncio.create_task(first_host.run())
    await asyncio.wait_for(first_runtime.started.wait(), timeout=1)

    with pytest.raises(CompanionAlreadyRunningError):
        await second_host.run()
    assert first_factory_calls == 1
    assert second_factory_calls == 0
    assert second_runtime.start_calls == 0

    await first_host.request_shutdown()
    assert await asyncio.wait_for(first_task, timeout=1) is CompanionExitReason.STOP_REQUESTED
    assert first_runtime.stop_calls == 1


def test_windows_companion_singleton_mutex_is_released_for_same_user() -> None:
    instance = f"test-{uuid.uuid4().hex[:16]}"
    first = WindowsCompanionMutex(instance)
    second = WindowsCompanionMutex(instance)
    first.acquire()
    try:
        with pytest.raises(CompanionAlreadyRunningError):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


@pytest.mark.asyncio
async def test_companion_resume_waiting_budget_after_deadline_and_releases_idle_page() -> None:
    runtime = ResumingFakeRuntime()
    host = _host(lambda: runtime, FakeSingleton(SharedSingletonState()))
    run_task = asyncio.create_task(host.run())

    await asyncio.wait_for(runtime.released.wait(), timeout=1)
    await asyncio.wait_for(runtime.resumed.wait(), timeout=1)
    assert run_task.done() is False
    assert runtime.release_calls == 1
    assert runtime.stop_calls == 0

    await host.request_shutdown()
    assert await asyncio.wait_for(run_task, timeout=1) is CompanionExitReason.STOP_REQUESTED
    assert runtime.stop_calls == 1


@pytest.mark.asyncio
async def test_companion_preserves_search_page_while_waiting_budget() -> None:
    runtime = FakeRuntime(_activity(nonterminal=1, waiting=1, search_waiting=1))
    host = _host(lambda: runtime, FakeSingleton(SharedSingletonState()))
    run_task = asyncio.create_task(host.run())

    await asyncio.wait_for(runtime.started.wait(), timeout=1)
    await asyncio.sleep(0.03)
    assert runtime.release_calls == 0

    await host.request_shutdown()
    assert await asyncio.wait_for(run_task, timeout=1) is CompanionExitReason.STOP_REQUESTED
    assert runtime.stop_calls == 1


@pytest.mark.asyncio
async def test_companion_idle_exit_after_no_jobs_and_no_clients() -> None:
    runtime = FakeRuntime(_activity(nonterminal=0, waiting=0))
    host = _host(
        lambda: runtime,
        FakeSingleton(SharedSingletonState()),
        idle_timeout_seconds=0.04,
    )

    reason = await asyncio.wait_for(host.run(), timeout=1)

    assert reason is CompanionExitReason.IDLE
    assert runtime.start_calls == 1
    assert runtime.stop_calls == 1
    assert runtime.release_calls == 0


def test_companion_auth_store_encrypts_and_reuses_token(tmp_path: Path) -> None:
    path = (tmp_path / "data" / "companion-auth.dpapi").resolve()
    store = CompanionAuthStore(path, ReversingProtector())

    first = store.load_or_create()
    second = store.load_or_create()

    assert len(first) == IPC_AUTH_TOKEN_BYTES
    assert second == first
    assert first not in path.read_bytes()
    assert store.load() == first


@pytest.mark.asyncio
async def test_stop_existing_companion_uses_authenticated_pipe_without_starting_replacement(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    runtime = FakeRuntime(_activity(nonterminal=1, waiting=0))
    auth_store = CompanionAuthStore(config.paths.companion_auth_path, WindowsDpapiProtector())

    def server_factory(address: PipeAddress, token: bytes) -> NamedPipeServer:
        return NamedPipeServer(address, token, timeout_seconds=2)

    host = CompanionHost(
        runtime_factory=lambda: runtime,
        auth_provider=auth_store,
        singleton=WindowsCompanionMutex(),
        server_factory=server_factory,
        address=PipeAddress.for_current_user(),
        idle_timeout_seconds=1,
        monitor_interval_seconds=0.01,
    )
    run_task = asyncio.create_task(host.run())
    await asyncio.wait_for(runtime.started.wait(), timeout=1)

    assert await stop_existing_companion(config, confirm=True, shutdown_timeout_seconds=2) is True
    assert await asyncio.wait_for(run_task, timeout=2) is CompanionExitReason.STOP_REQUESTED
    assert runtime.stop_calls == 1
    assert await stop_existing_companion(config, confirm=True, shutdown_timeout_seconds=2) is False
