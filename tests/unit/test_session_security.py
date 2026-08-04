from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Response,
    StorageState,
)
from playwright.async_api import (
    Error as PlaywrightError,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

import xianyu_shopping_assistant.session as session_module
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.models import TaskState, ToolError
from xianyu_shopping_assistant.platform import PageSession
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.runtime import RuntimeDependencies, create_runtime
from xianyu_shopping_assistant.safety import (
    ChallengeMarker,
    GuardedLoginNavigator,
    GuardedPlatformNavigator,
    LoginPausedError,
    LoginRouteSignal,
    NavigationKind,
    NavigationResponse,
    ResponseEvidence,
    RiskHandoffError,
    RiskKind,
    RiskPausedError,
    RiskSignal,
    SafetyRepository,
)
from xianyu_shopping_assistant.service import LoginSession
from xianyu_shopping_assistant.session import (
    AuthenticatedPageSession,
    BrowserBackend,
    BrowserSessionError,
    ChromeLoginSession,
    EncryptedStorageStateStore,
    LoginBusyError,
    LoginConfirmationError,
    LoginOpenResult,
    LoginPageError,
    LoginRequiredError,
    LoginSafetyNavigator,
    LoginState,
    LoginTimeoutError,
    PlatformSafetyNavigator,
    PlaywrightChromeBackend,
    SessionFailureStage,
    SessionPlatformError,
    SessionStateError,
    StorageStateModel,
    WindowsDpapiProtector,
    wait_for_goofish_login,
)
from xianyu_shopping_assistant.storage import initialize_database


def _cookie(name: str, value: str, domain: str = ".taobao.com") -> dict[str, object]:
    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": "/",
        "expires": 2_000_000_000.0,
        "httpOnly": True,
        "secure": True,
        "sameSite": "None",
    }


def _valid_state(label: str = "primary") -> dict[str, object]:
    return {
        "cookies": [
            _cookie("_m_h5_tk", f"h5-{label}"),
            _cookie("unb", f"user-{label}"),
            _cookie("cookie2", f"session-{label}"),
            _cookie("display", f"display-{label}", ".goofish.com"),
        ],
        "origins": [
            {
                "origin": "https://www.goofish.com",
                "localStorage": [{"name": "local-key", "value": f"local-{label}"}],
            }
        ],
    }


def _partitioned_state(
    label: str = "partitioned",
    *,
    cross_site_ancestor: bool = True,
) -> dict[str, object]:
    state = _valid_state(label)
    cookies = cast(list[dict[str, object]], state["cookies"])
    cookies[0]["partitionKey"] = "https://www.goofish.com"
    cookies[0]["_crHasCrossSiteAncestor"] = cross_site_ancestor
    return state


class _ReversingProtector:
    prefix = b"FAKE-DPAPI\x00"

    def protect(self, plaintext: bytes) -> bytes:
        return self.prefix + plaintext[::-1]

    def unprotect(self, ciphertext: bytes) -> bytes:
        if not ciphertext.startswith(self.prefix):
            raise SessionStateError("测试密文已损坏。")
        return ciphertext[len(self.prefix) :][::-1]


class _ToggleProtector(_ReversingProtector):
    def __init__(self) -> None:
        self.fail_protect = False
        self.fail_unprotect = False

    def protect(self, plaintext: bytes) -> bytes:
        if self.fail_protect:
            raise RuntimeError("不应泄露的加密异常")
        return super().protect(plaintext)

    def unprotect(self, ciphertext: bytes) -> bytes:
        if self.fail_unprotect:
            raise RuntimeError("不应泄露的解密异常")
        return super().unprotect(ciphertext)


def test_windows_dpapi_roundtrip_is_user_bound_and_tamper_evident() -> None:
    protector = WindowsDpapiProtector()
    plaintext = StorageStateModel.from_mapping(_valid_state("windows-real")).to_json_bytes()

    first = protector.protect(plaintext)
    second = protector.protect(plaintext)

    assert first != plaintext
    assert second != plaintext
    assert first != second
    assert protector.unprotect(first) == plaintext
    tampered = first[:-1] + bytes((first[-1] ^ 0x01,))
    with pytest.raises(SessionStateError, match="DPAPI 解密失败") as error:
        protector.unprotect(tampered)
    assert error.value.stage is SessionFailureStage.STATE_DECRYPT


def test_non_windows_dpapi_refuses_plaintext_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "_is_windows", lambda: False)

    with pytest.raises(SessionPlatformError, match="不允许明文降级"):
        WindowsDpapiProtector()


def test_encrypted_store_roundtrip_never_writes_plaintext(tmp_path: Path) -> None:
    state_path = (tmp_path / "data" / "storage-state.dpapi").resolve()
    store = EncryptedStorageStateStore(state_path, _ReversingProtector())
    state = StorageStateModel.from_mapping(_valid_state("disk-secret"))

    assert store.load() is None
    assert store.exists() is False
    store.save(state)

    encrypted = state_path.read_bytes()
    assert len(encrypted) > len(state.to_json_bytes())
    assert b"disk-secret" not in encrypted
    assert b'"cookies"' not in encrypted
    assert store.exists() is True
    assert store.load() == state
    assert list(state_path.parent.glob("*.tmp")) == []


@pytest.mark.parametrize("cross_site_ancestor", [True, False])
def test_partitioned_playwright_cookie_state_is_strictly_preserved_and_restored(
    tmp_path: Path,
    cross_site_ancestor: bool,
) -> None:
    raw_state = _partitioned_state(cross_site_ancestor=cross_site_ancestor)

    model = StorageStateModel.from_mapping(raw_state)
    serialized = cast(dict[str, object], json.loads(model.to_json_bytes()))
    serialized_cookie = cast(list[dict[str, object]], serialized["cookies"])[0]
    playwright_cookies = model.to_playwright().get("cookies")
    assert playwright_cookies is not None
    playwright_cookie = cast(list[dict[str, object]], playwright_cookies)[0]

    assert serialized_cookie["partitionKey"] == "https://www.goofish.com"
    assert serialized_cookie["_crHasCrossSiteAncestor"] is cross_site_ancestor
    assert playwright_cookie == serialized_cookie
    assert "partitionKey" not in cast(list[dict[str, object]], serialized["cookies"])[1]
    assert "_crHasCrossSiteAncestor" not in cast(list[dict[str, object]], serialized["cookies"])[1]

    store = EncryptedStorageStateStore(
        (tmp_path / "partitioned-state.dpapi").resolve(),
        _ReversingProtector(),
    )
    store.save(model)
    assert store.load() == model


@pytest.mark.parametrize(
    "cookie_update",
    [
        {"unknownCookieField": "拒绝"},
        {"partitionKey": "http://www.goofish.com"},
        {"partitionKey": "https://example.invalid"},
        {"partitionKey": 123},
        {"_crHasCrossSiteAncestor": True},
        {
            "partitionKey": "https://www.goofish.com",
            "_crHasCrossSiteAncestor": "true",
        },
    ],
)
def test_partitioned_cookie_state_rejects_unknown_or_unsafe_shapes(cookie_update: dict[str, object]) -> None:
    raw_state = _valid_state("partitioned-invalid")
    cookies = cast(list[dict[str, object]], raw_state["cookies"])
    cookies[0].update(cookie_update)

    with pytest.raises(SessionStateError) as error:
        StorageStateModel.from_mapping(raw_state)

    assert error.value.stage is SessionFailureStage.STORAGE_SCHEMA


def test_storage_state_rejects_indexed_db_when_capture_is_explicitly_disabled() -> None:
    raw_state = _valid_state("unexpected-indexed-db")
    origins = cast(list[dict[str, object]], raw_state["origins"])
    origins[0]["indexedDB"] = []

    with pytest.raises(SessionStateError):
        StorageStateModel.from_mapping(raw_state)


@pytest.mark.parametrize(
    "payload",
    [
        b"\xff",
        b"not-json",
        b"[]",
        b'{"cookies": [], "origins": [], "unexpected": true}',
        json.dumps(
            {
                "cookies": [
                    {
                        **_cookie("unb", "value"),
                        "expires": float("nan"),
                    }
                ],
                "origins": [],
            },
            allow_nan=True,
        ).encode("utf-8"),
    ],
)
def test_encrypted_store_rejects_invalid_plaintext_schema(tmp_path: Path, payload: bytes) -> None:
    state_path = (tmp_path / "storage-state.dpapi").resolve()
    protector = _ReversingProtector()
    store = EncryptedStorageStateStore(state_path, protector)
    valid_model = StorageStateModel.from_mapping(_valid_state("header-seed"))
    valid_ciphertext = protector.protect(valid_model.to_json_bytes())
    store.save(valid_model)
    header = state_path.read_bytes()[: -len(valid_ciphertext)]
    state_path.write_bytes(header + protector.protect(payload))

    with pytest.raises(SessionStateError):
        store.load()


def test_encrypted_store_rejects_wrong_header_version_and_oversize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = (tmp_path / "storage-state.dpapi").resolve()
    protector = _ReversingProtector()
    store = EncryptedStorageStateStore(state_path, protector)
    valid_model = StorageStateModel.from_mapping(_valid_state("version-seed"))
    valid_ciphertext = protector.protect(valid_model.to_json_bytes())
    store.save(valid_model)
    header = state_path.read_bytes()[: -len(valid_ciphertext)]
    state_path.write_bytes(b"WRONG" + b"ciphertext")
    with pytest.raises(SessionStateError, match="格式或版本"):
        store.load()

    state_path.write_bytes(header[:-1] + bytes((header[-1] ^ 0x01,)) + b"ciphertext")
    with pytest.raises(SessionStateError, match="格式或版本"):
        store.load()

    monkeypatch.setattr(session_module, "_MAX_ENCRYPTED_FILE_BYTES", 64)
    state_path.write_bytes(b"x" * 65)
    with pytest.raises(SessionStateError, match="大小无效"):
        store.load()


def test_encrypted_store_failures_keep_old_ciphertext_and_remove_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = (tmp_path / "data" / "storage-state.dpapi").resolve()
    protector = _ToggleProtector()
    store = EncryptedStorageStateStore(state_path, protector)
    store.save(_valid_state("old"))
    old_ciphertext = state_path.read_bytes()

    protector.fail_protect = True
    with pytest.raises(SessionStateError, match="旧状态保持不变") as protect_error:
        store.save(_valid_state("new-protect"))
    assert "不应泄露" not in str(protect_error.value)
    assert protect_error.value.stage is SessionFailureStage.STATE_ENCRYPT
    assert state_path.read_bytes() == old_ciphertext

    protector.fail_protect = False

    def fail_replace(_source: object, _target: object) -> None:
        raise OSError("不应泄露的替换路径")

    monkeypatch.setattr(session_module.os, "replace", fail_replace)
    with pytest.raises(SessionStateError, match="旧状态保持不变") as replace_error:
        store.save(_valid_state("new-replace"))
    assert "不应泄露" not in str(replace_error.value)
    assert replace_error.value.stage is SessionFailureStage.STATE_WRITE
    assert state_path.read_bytes() == old_ciphertext
    assert list(state_path.parent.glob("*.tmp")) == []

    original_unlink = Path.unlink

    def fail_temporary_unlink(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".tmp":
            raise PermissionError("不应覆盖原始写入错误")
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_temporary_unlink)
    with pytest.raises(SessionStateError, match="旧状态保持不变") as cleanup_error:
        store.save(_valid_state("new-cleanup-failure"))
    assert cleanup_error.value.stage is SessionFailureStage.STATE_WRITE
    assert "不应覆盖" not in str(cleanup_error.value)
    assert state_path.read_bytes() == old_ciphertext
    assert len(list(state_path.parent.glob("*.tmp"))) == 1

    protector.fail_unprotect = True
    with pytest.raises(SessionStateError, match="无法解密") as unprotect_error:
        store.load()
    assert "不应泄露" not in str(unprotect_error.value)
    assert unprotect_error.value.stage is SessionFailureStage.STATE_DECRYPT


def test_encrypted_store_directory_failure_returns_write_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = (tmp_path / "unavailable" / "storage-state.dpapi").resolve()
    store = EncryptedStorageStateStore(state_path, _ReversingProtector())
    original_mkdir = Path.mkdir

    def fail_target_directory(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if path == state_path.parent:
            raise PermissionError("不应泄露的目录错误")
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", fail_target_directory)

    with pytest.raises(SessionStateError, match="保存目录") as error:
        store.save(_valid_state("mkdir-failure"))

    assert error.value.stage is SessionFailureStage.STATE_WRITE
    assert "不应泄露" not in str(error.value)
    assert state_path.exists() is False


class _FakeRequest:
    def __init__(self, resource_type: str) -> None:
        self.resource_type = resource_type


class _FakeResponse:
    def __init__(self, status: int, frame: object, resource_type: str = "document") -> None:
        self.status = status
        self.frame = frame
        self.request = _FakeRequest(resource_type)


class _FakeVisibilityLocator:
    def __init__(self, visible: bool) -> None:
        self._visible = visible

    @property
    def first(self) -> _FakeVisibilityLocator:
        return self

    async def is_visible(self) -> bool:
        return self._visible


class _FakePage:
    def __init__(
        self,
        context: _FakeContext | None = None,
        target_status: int | None = None,
        visible_selectors: frozenset[str] = frozenset(),
    ) -> None:
        self.context = cast(BrowserContext, context)
        self.main_frame = object()
        self.goto_calls: list[tuple[str, dict[str, object]]] = []
        self.target_response = (
            None if target_status is None else cast(Response, _FakeResponse(target_status, self.main_frame))
        )
        self.visible_selectors = set(visible_selectors)
        self.response_listeners: list[Callable[[Response], None]] = []

    async def goto(self, url: str, **kwargs: object) -> Response | None:
        self.goto_calls.append((url, kwargs))
        return self.target_response

    def locator(self, selector: str) -> _FakeVisibilityLocator:
        return _FakeVisibilityLocator(selector in self.visible_selectors)

    def on(self, event: str, handler: Callable[[Response], None]) -> None:
        assert event == "response"
        self.response_listeners.append(handler)

    def remove_listener(self, event: str, handler: Callable[[Response], None]) -> None:
        assert event == "response"
        self.response_listeners.remove(handler)

    def emit_response(self, status: int, *, resource_type: str = "document") -> None:
        response = cast(Response, _FakeResponse(status, self.main_frame, resource_type))
        for listener in tuple(self.response_listeners):
            listener(response)


class _FakeContext:
    def __init__(
        self,
        state: Mapping[str, object],
        target_status: int | None = None,
        visible_selectors: frozenset[str] = frozenset(),
        close_error: BaseException | None = None,
    ) -> None:
        self.state = state
        self.page = _FakePage(self, target_status, visible_selectors)
        self.storage_state_calls: list[dict[str, object]] = []
        self.closed = False
        self.close_error = close_error

    async def new_page(self) -> Page:
        return cast(Page, self.page)

    async def storage_state(self, **kwargs: object) -> StorageState:
        self.storage_state_calls.append(kwargs)
        return cast(StorageState, self.state)

    async def close(self) -> None:
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


class _FakeBrowser:
    def __init__(self, context: _FakeContext, close_error: BaseException | None = None) -> None:
        self.context = context
        self.new_context_calls: list[dict[str, object]] = []
        self.closed = False
        self.close_error = close_error

    async def new_context(self, **kwargs: object) -> BrowserContext:
        self.new_context_calls.append(kwargs)
        return cast(BrowserContext, self.context)

    async def close(self) -> None:
        if self.close_error is not None:
            raise self.close_error
        self.closed = True

    def is_connected(self) -> bool:
        return not self.closed


class _FakeChromium:
    def __init__(self, browser: _FakeBrowser, launch_error: PlaywrightError | None = None) -> None:
        self.browser = browser
        self.launch_error = launch_error
        self.launch_calls: list[dict[str, object]] = []

    async def launch(self, **kwargs: object) -> Browser:
        self.launch_calls.append(kwargs)
        if self.launch_error is not None:
            raise self.launch_error
        return cast(Browser, self.browser)


class _FakePlaywright:
    def __init__(
        self,
        chromium: _FakeChromium,
        stop_error: BaseException | None = None,
        stop_started: asyncio.Event | None = None,
        stop_release: asyncio.Event | None = None,
    ) -> None:
        self.chromium = chromium
        self.stop_error = stop_error
        self.stop_started = stop_started
        self.stop_release = stop_release
        self.stop_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1
        if self.stop_started is not None:
            self.stop_started.set()
        if self.stop_release is not None:
            await self.stop_release.wait()
        if self.stop_error is not None:
            raise self.stop_error
        self.chromium.browser.closed = True


class _FakePlaywrightManager:
    def __init__(self, playwright: _FakePlaywright) -> None:
        self.playwright = playwright
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> Playwright:
        self.entered = True
        return cast(Playwright, self.playwright)

    async def __aexit__(self, _type: object, _value: object, _traceback: object) -> None:
        self.exited = True


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch,
    state: Mapping[str, object],
    *,
    launch_error: PlaywrightError | None = None,
    target_status: int | None = None,
    visible_selectors: frozenset[str] = frozenset(),
    context_close_error: BaseException | None = None,
    browser_close_error: BaseException | None = None,
    stop_error: BaseException | None = None,
    stop_started: asyncio.Event | None = None,
    stop_release: asyncio.Event | None = None,
) -> tuple[_FakeContext, _FakeBrowser, _FakeChromium, _FakePlaywrightManager]:
    context = _FakeContext(state, target_status, visible_selectors, context_close_error)
    browser = _FakeBrowser(context, browser_close_error)
    chromium = _FakeChromium(browser, launch_error)
    manager = _FakePlaywrightManager(_FakePlaywright(chromium, stop_error, stop_started, stop_release))
    monkeypatch.setattr(session_module, "async_playwright", lambda: manager)
    return context, browser, chromium, manager


async def _successful_probe(page: Page, timeout_seconds: int) -> bool:
    del page, timeout_seconds
    return True


async def _timeout_probe(page: Page, timeout_seconds: int) -> bool:
    del page, timeout_seconds
    return False


async def _cancelled_probe(page: Page, timeout_seconds: int) -> bool:
    del page, timeout_seconds
    raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_playwright_backend_uses_exact_headful_system_chrome_and_memory_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, browser, chromium, manager = _install_fake_playwright(monkeypatch, _valid_state("browser"))
    backend = PlaywrightChromeBackend(login_probe=_successful_probe)

    captured_response = await backend.capture_login_state(timeout_seconds=3)
    captured = captured_response.value

    assert chromium.launch_calls == [{"channel": "chrome", "headless": False}]
    assert browser.new_context_calls == [{}]
    assert context.page.goto_calls == [(session_module.GOOFISH_HOME_URL, {"wait_until": "domcontentloaded"})]
    assert context.storage_state_calls == [{"indexed_db": False}]
    assert captured == StorageStateModel.from_mapping(_valid_state("browser"))
    assert captured_response.evidence == ResponseEvidence()
    assert context.closed is True
    assert browser.closed is True
    assert manager.entered is True and manager.exited is True

    restored_context, restored_browser, restored_chromium, restored_manager = _install_fake_playwright(
        monkeypatch,
        _valid_state("restored"),
    )
    assert captured is not None
    async with backend.open_page(captured) as page:
        assert page is cast(Page, restored_context.page)
    assert restored_chromium.launch_calls == [{"channel": "chrome", "headless": False}]
    assert len(restored_browser.new_context_calls) == 1
    assert set(restored_browser.new_context_calls[0]) == {"storage_state"}
    assert isinstance(restored_browser.new_context_calls[0]["storage_state"], dict)
    assert restored_context.closed is True
    assert restored_browser.closed is True
    assert restored_manager.exited is True


@pytest.mark.asyncio
async def test_playwright_backend_accepts_partitioned_cookie_storage_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_state = _partitioned_state("browser-chips")
    context, _, _, _ = _install_fake_playwright(monkeypatch, raw_state)
    backend = PlaywrightChromeBackend(login_probe=_successful_probe)

    response = await backend.capture_login_state(timeout_seconds=3)

    assert response.value == StorageStateModel.from_mapping(raw_state)
    assert context.storage_state_calls == [{"indexed_db": False}]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_status", [403, 429])
async def test_playwright_backend_returns_target_risk_without_reading_login_state(
    monkeypatch: pytest.MonkeyPatch,
    target_status: int,
) -> None:
    probe_calls = 0

    async def probe_must_not_run(page: Page, timeout_seconds: int) -> bool:
        nonlocal probe_calls
        del page, timeout_seconds
        probe_calls += 1
        return True

    context, _, _, _ = _install_fake_playwright(
        monkeypatch,
        _valid_state("target-risk"),
        target_status=target_status,
    )

    response = await PlaywrightChromeBackend(login_probe=probe_must_not_run).capture_login_state(3)

    assert response.value is None
    assert response.evidence == ResponseEvidence(http_status=target_status)
    assert probe_calls == 0
    assert context.storage_state_calls == []


@pytest.mark.asyncio
async def test_playwright_login_cleanup_failure_preserves_only_minimal_risk_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = "UNIQUE_LOGIN_BODY_COOKIE_AND_URL"
    context, browser, _, manager = _install_fake_playwright(
        monkeypatch,
        _valid_state("login-cleanup-risk"),
        target_status=429,
        context_close_error=RuntimeError(f"{sentinel}: context"),
        browser_close_error=RuntimeError(f"{sentinel}: browser"),
        stop_error=RuntimeError(f"{sentinel}: playwright"),
    )

    with pytest.raises(RiskHandoffError) as handoff_error:
        await PlaywrightChromeBackend(login_probe=_successful_probe).capture_login_state(3)

    assert handoff_error.value.signal == RiskSignal(kind=RiskKind.HTTP_429, http_status=429)
    assert handoff_error.value.cancelled is False
    assert sentinel not in str(handoff_error.value)
    assert context.closed is False
    assert browser.closed is False
    assert manager.exited is True


@pytest.mark.asyncio
async def test_login_risk_force_close_failure_persists_pause_before_cancel_propagates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    sentinel = "UNIQUE_CANCELLED_LOGIN_BODY_COOKIE_AND_URL"
    _, browser, _, manager = _install_fake_playwright(
        monkeypatch,
        _valid_state("cancelled-login-cleanup-risk"),
        target_status=429,
        context_close_error=RuntimeError(f"{sentinel}: context"),
        browser_close_error=RuntimeError(f"{sentinel}: browser"),
        stop_error=RuntimeError(f"{sentinel}: playwright"),
        stop_started=stop_started,
        stop_release=stop_release,
    )
    backend = PlaywrightChromeBackend(login_probe=_successful_probe)
    database_path = tmp_path / "cancelled-login-risk.sqlite3"
    connection = initialize_database(database_path)
    operation_calls = 0
    now = datetime(2026, 7, 12, 0, 50, tzinfo=UTC)

    async def capture_risk() -> NavigationResponse[StorageStateModel | None]:
        nonlocal operation_calls
        operation_calls += 1
        return await backend.capture_login_state(3)

    try:
        login_task = asyncio.create_task(
            GuardedLoginNavigator(SafetyRepository(connection)).execute(
                operation_key="cancelled-login-risk-handoff",
                operation=capture_risk,
                persist_success=lambda _value: None,
                now=now,
            )
        )
        await stop_started.wait()
        login_task.cancel()
        await asyncio.sleep(0)

        assert login_task.done() is False
        stop_release.set()
        with pytest.raises(asyncio.CancelledError):
            await login_task

        assert operation_calls == 1
        assert manager.playwright.stop_calls == 1
        assert browser.closed is False
        snapshot = SafetyRepository(connection).get_pause_snapshot()
        assert snapshot.risk_paused is True
        assert snapshot.risk_reason == RiskKind.HTTP_429.value
        event = connection.execute("SELECT safe_details_json FROM risk_event").fetchone()
        assert event is not None
        assert sentinel not in str(event["safe_details_json"])
        assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None
    finally:
        connection.close()

    async def must_not_run() -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    reopened = initialize_database(database_path)
    try:
        with pytest.raises(RiskPausedError):
            await GuardedLoginNavigator(SafetyRepository(reopened)).execute(
                operation_key="cancelled-login-risk-after-restart",
                operation=must_not_run,
                persist_success=lambda _value: None,
                now=now,
            )
        assert operation_calls == 1
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selector", "expected_marker"),
    [
        ("#baxia-dialog-content, div.baxia-dialog-mask", ChallengeMarker.BAXIA_DIALOG),
        ("div.J_MIDDLEWARE_FRAME_WIDGET", ChallengeMarker.MIDDLEWARE_FRAME),
    ],
)
async def test_playwright_backend_reports_only_visible_known_challenge_controls(
    monkeypatch: pytest.MonkeyPatch,
    selector: str,
    expected_marker: ChallengeMarker,
) -> None:
    probe_calls = 0

    async def probe_must_not_run(page: Page, timeout_seconds: int) -> bool:
        nonlocal probe_calls
        del page, timeout_seconds
        probe_calls += 1
        return True

    context, _, _, _ = _install_fake_playwright(
        monkeypatch,
        _valid_state("visible-challenge"),
        target_status=200,
        visible_selectors=frozenset({selector}),
    )

    response = await PlaywrightChromeBackend(login_probe=probe_must_not_run).capture_login_state(3)

    assert response.value is None
    assert response.evidence.visible_challenge is expected_marker
    assert probe_calls == 0
    assert context.storage_state_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("risk_kind", ["document_429", "visible_challenge"])
async def test_playwright_backend_monitors_risk_throughout_qr_wait(
    monkeypatch: pytest.MonkeyPatch,
    risk_kind: str,
) -> None:
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def waiting_probe(page: Page, timeout_seconds: int) -> bool:
        del page, timeout_seconds
        probe_started.set()
        await probe_release.wait()
        return True

    context, _, _, _ = _install_fake_playwright(
        monkeypatch,
        _valid_state("risk-during-wait"),
        target_status=200,
    )
    monkeypatch.setattr(session_module, "LOGIN_RISK_POLL_SECONDS", 0.01)
    capture_task = asyncio.create_task(PlaywrightChromeBackend(login_probe=waiting_probe).capture_login_state(3))
    await probe_started.wait()
    if risk_kind == "document_429":
        context.page.emit_response(429)
    else:
        context.page.visible_selectors.add("div.J_MIDDLEWARE_FRAME_WIDGET")

    response = await asyncio.wait_for(capture_task, timeout=1)

    assert response.value is None
    if risk_kind == "document_429":
        assert response.evidence == ResponseEvidence(http_status=429)
    else:
        assert response.evidence.visible_challenge is ChallengeMarker.MIDDLEWARE_FRAME
    assert context.storage_state_calls == []
    assert context.page.response_listeners == []


@pytest.mark.asyncio
async def test_playwright_backend_ignores_subresource_429_during_qr_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def waiting_probe(page: Page, timeout_seconds: int) -> bool:
        del page, timeout_seconds
        probe_started.set()
        await probe_release.wait()
        return True

    context, _, _, _ = _install_fake_playwright(
        monkeypatch,
        _valid_state("subresource-risk"),
        target_status=200,
    )
    capture_task = asyncio.create_task(PlaywrightChromeBackend(login_probe=waiting_probe).capture_login_state(3))
    await probe_started.wait()
    context.page.emit_response(429, resource_type="fetch")
    probe_release.set()

    response = await asyncio.wait_for(capture_task, timeout=1)

    assert response.value == StorageStateModel.from_mapping(_valid_state("subresource-risk"))
    assert response.evidence == ResponseEvidence(http_status=200)
    assert context.page.response_listeners == []


@pytest.mark.asyncio
async def test_playwright_backend_timeout_cancel_and_launch_failure_always_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeout_context, timeout_browser, _, timeout_manager = _install_fake_playwright(
        monkeypatch,
        _valid_state("timeout"),
    )
    with pytest.raises(LoginTimeoutError):
        await PlaywrightChromeBackend(login_probe=_timeout_probe).capture_login_state(1)
    assert timeout_context.closed and timeout_browser.closed and timeout_manager.exited

    cancel_context, cancel_browser, _, cancel_manager = _install_fake_playwright(
        monkeypatch,
        _valid_state("cancel"),
    )
    with pytest.raises(asyncio.CancelledError):
        await PlaywrightChromeBackend(login_probe=_cancelled_probe).capture_login_state(1)
    assert cancel_context.closed and cancel_browser.closed and cancel_manager.exited

    _, _, _, failure_manager = _install_fake_playwright(
        monkeypatch,
        _valid_state("failure"),
        launch_error=PlaywrightError("Cookie: 不应泄露的浏览器异常"),
    )
    with pytest.raises(BrowserSessionError, match="系统 Chrome") as browser_error:
        await PlaywrightChromeBackend(login_probe=_successful_probe).capture_login_state(1)
    assert "不应泄露" not in str(browser_error.value)
    assert failure_manager.exited is True


class _ProbeLocator:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.wait_calls: list[dict[str, object]] = []

    def locator(self, selector: str) -> _ProbeLocator:
        assert selector == ".qrcode-login canvas"
        return self

    async def wait_for(self, **kwargs: object) -> None:
        self.wait_calls.append(kwargs)
        if self.error is not None:
            raise self.error


class _ProbeContext:
    def __init__(self, cookie_batches: list[list[dict[str, object]]]) -> None:
        self.cookie_batches = cookie_batches
        self.calls = 0

    async def cookies(self) -> list[dict[str, object]]:
        index = min(self.calls, len(self.cookie_batches) - 1)
        self.calls += 1
        return self.cookie_batches[index]


class _ProbePage:
    def __init__(self, context: _ProbeContext, locator: _ProbeLocator) -> None:
        self.context = cast(BrowserContext, context)
        self._locator = locator

    def frame_locator(self, selector: str) -> _ProbeLocator:
        assert selector == "#alibaba-login-box"
        return self._locator


@pytest.mark.asyncio
async def test_default_login_probe_requires_all_nonempty_markers_on_allowed_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incomplete = [
        _cookie("_m_h5_tk", "h5"),
        _cookie("unb", "", ".taobao.com"),
        _cookie("cookie2", "evil", ".taobao.com.evil.invalid"),
    ]
    complete = [
        _cookie("_m_h5_tk", "h5"),
        _cookie("unb", "user"),
        _cookie("cookie2", "session", ".goofish.com"),
    ]
    context = _ProbeContext([incomplete, complete])
    locator = _ProbeLocator()
    page = cast(Page, _ProbePage(context, locator))
    monkeypatch.setattr(session_module, "LOGIN_POLL_SECONDS", 0.0)

    assert await wait_for_goofish_login(page, timeout_seconds=1) is True
    assert context.calls == 2
    assert locator.wait_calls == [{"state": "visible", "timeout": 15_000}]

    timeout_page = cast(Page, _ProbePage(_ProbeContext([incomplete]), _ProbeLocator()))
    assert await wait_for_goofish_login(timeout_page, timeout_seconds=0) is False


@pytest.mark.asyncio
async def test_default_login_probe_reports_qr_dom_change_without_polling() -> None:
    context = _ProbeContext([[]])
    locator = _ProbeLocator(PlaywrightTimeoutError("不应暴露的 DOM 内容"))
    page = cast(Page, _ProbePage(context, locator))

    with pytest.raises(LoginPageError, match="页面结构可能已经变化") as error:
        await wait_for_goofish_login(page, timeout_seconds=1)
    assert "不应暴露" not in str(error.value)
    assert context.calls == 0


class _FakeBackend:
    def __init__(self, state: StorageStateModel) -> None:
        self.state = state
        self.capture_calls = 0
        self.open_states: list[StorageStateModel] = []
        self.started: asyncio.Event | None = None
        self.release: asyncio.Event | None = None
        self.page = cast(Page, object())

    async def capture_login_state(
        self,
        _timeout_seconds: int,
    ) -> NavigationResponse[StorageStateModel | None]:
        self.capture_calls += 1
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        return NavigationResponse(value=self.state, evidence=ResponseEvidence())

    async def force_close(self) -> None:
        return None

    @asynccontextmanager
    async def open_page(self, state: StorageStateModel) -> AsyncGenerator[Page, None]:
        self.open_states.append(state)
        yield self.page


class _ReusablePage:
    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed


class _ReusablePageContext:
    def __init__(self, timeline: list[str]) -> None:
        self.page = _ReusablePage()
        self.timeline = timeline
        self.enter_calls = 0
        self.exit_calls = 0
        self.close_failures_remaining = 0
        self.close_started = asyncio.Event()
        self.close_release: asyncio.Event | None = None
        self.close_was_cancelled = False
        self.closed = False

    async def __aenter__(self) -> Page:
        self.enter_calls += 1
        return cast(Page, self.page)

    async def __aexit__(self, _type: object, _value: object, _traceback: object) -> bool:
        self.exit_calls += 1
        self.close_started.set()
        try:
            if self.close_release is not None:
                await self.close_release.wait()
        except asyncio.CancelledError:
            self.close_was_cancelled = True
            raise
        if self.close_failures_remaining > 0:
            self.close_failures_remaining -= 1
            raise RuntimeError("测试页面上下文关闭失败")
        self.closed = True
        self.page.closed = True
        self.timeline.append("closed")
        return False


class _ReusablePageBackend:
    def __init__(self) -> None:
        self.timeline: list[str] = []
        self.open_states: list[StorageStateModel] = []
        self.contexts: list[_ReusablePageContext] = []
        self.force_close_calls = 0
        self.force_close_error: BaseException | None = None
        self.force_close_started: asyncio.Event | None = None
        self.force_close_release: asyncio.Event | None = None
        self.force_close_finished: asyncio.Event | None = None

    def open_page(self, state: StorageStateModel) -> AbstractAsyncContextManager[Page]:
        context = _ReusablePageContext(self.timeline)
        self.open_states.append(state)
        self.contexts.append(context)
        return cast(AbstractAsyncContextManager[Page], context)

    async def force_close(self) -> None:
        self.force_close_calls += 1
        try:
            if self.force_close_started is not None:
                self.force_close_started.set()
            if self.force_close_release is not None:
                await self.force_close_release.wait()
            if self.force_close_error is not None:
                raise self.force_close_error
            for context in self.contexts:
                context.closed = True
                context.page.closed = True
            self.timeline.append("force_closed")
        finally:
            if self.force_close_finished is not None:
                self.force_close_finished.set()


def _create_authenticated_page_session(
    tmp_path: Path,
) -> tuple[EncryptedStorageStateStore, _ReusablePageBackend, AuthenticatedPageSession]:
    store = EncryptedStorageStateStore(
        (tmp_path / "reusable-storage-state.dpapi").resolve(),
        _ReversingProtector(),
    )
    store.save(_valid_state("reusable"))
    backend = _ReusablePageBackend()
    session = AuthenticatedPageSession(store, cast(BrowserBackend, backend))
    return store, backend, session


@pytest.mark.asyncio
async def test_authenticated_page_session_reuses_page_for_unchanged_encrypted_state(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)

    async def return_page(page: Page) -> Page:
        return page

    first = await session.run_authenticated(return_page)
    second = await session.run_authenticated(return_page)

    assert first is second
    assert len(backend.contexts) == 1
    assert backend.contexts[0].enter_calls == 1
    assert len(backend.open_states) == 1
    await session.aclose()


@pytest.mark.asyncio
async def test_authenticated_page_session_release_idle_page_reopens_on_next_operation(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)

    await session.run_authenticated(lambda _page: asyncio.sleep(0))
    first_context = backend.contexts[0]
    await session.release_idle_page()

    assert first_context.closed is True
    assert backend.force_close_calls == 0

    await session.run_authenticated(lambda _page: asyncio.sleep(0))
    assert len(backend.contexts) == 2
    assert backend.contexts[1].closed is False

    await session.aclose()
    assert backend.contexts[1].closed is True


@pytest.mark.asyncio
async def test_authenticated_page_session_rebuilds_for_state_change_or_closed_page(
    tmp_path: Path,
) -> None:
    store, backend, session = _create_authenticated_page_session(tmp_path)

    async def return_page(page: Page) -> Page:
        return page

    first = await session.run_authenticated(return_page)
    first_context = backend.contexts[0]

    rotated_state = StorageStateModel.from_mapping(_valid_state("rotated"))
    store.save(rotated_state)
    second = await session.run_authenticated(return_page)
    second_context = backend.contexts[1]

    assert second is not first
    assert first_context.closed is True
    assert first_context.exit_calls == 1
    assert backend.open_states == [
        StorageStateModel.from_mapping(_valid_state("reusable")),
        rotated_state,
    ]

    second_context.page.closed = True
    third = await session.run_authenticated(return_page)

    assert third is not second
    assert second_context.closed is True
    assert second_context.exit_calls == 1
    assert len(backend.contexts) == 3
    assert backend.open_states[-1] == rotated_state
    await session.aclose()


@pytest.mark.asyncio
async def test_authenticated_page_session_discards_risk_page_before_return(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)
    risk_response = NavigationResponse(value="risk", evidence=ResponseEvidence(http_status=429))

    async def return_risk(_page: Page) -> NavigationResponse[str]:
        backend.timeline.append("operation")
        return risk_response

    result = await session.run_authenticated(
        return_risk,
        discard_when=lambda response: response.evidence.http_status in {403, 429},
    )
    backend.timeline.append("returned")

    assert result is risk_response
    assert backend.timeline == ["operation", "closed", "returned"]
    assert backend.contexts[0].closed is True
    await session.aclose()


class _ExhaustingCleanupBackend:
    def __init__(self) -> None:
        self.page = _ReusablePage()
        self.cleanup_calls = 0
        self.force_close_calls = 0
        self.runtime_closed = False

    def open_page(self, _state: StorageStateModel) -> AbstractAsyncContextManager[Page]:
        return self._open_page()

    @asynccontextmanager
    async def _open_page(self) -> AsyncGenerator[Page, None]:
        try:
            yield cast(Page, self.page)
        finally:
            self.cleanup_calls += 1
            raise RuntimeError("测试 asynccontextmanager 清理失败")

    async def force_close(self) -> None:
        self.force_close_calls += 1
        self.runtime_closed = True
        self.page.closed = True


@pytest.mark.asyncio
async def test_authenticated_page_session_force_closes_after_asynccontextmanager_is_exhausted(
    tmp_path: Path,
) -> None:
    store = EncryptedStorageStateStore(
        (tmp_path / "exhausted-storage-state.dpapi").resolve(),
        _ReversingProtector(),
    )
    store.save(_valid_state("exhausted"))
    backend = _ExhaustingCleanupBackend()
    session = AuthenticatedPageSession(store, cast(BrowserBackend, backend))
    risk_response = NavigationResponse(value="risk", evidence=ResponseEvidence(http_status=429))

    result = await session.run_authenticated(
        lambda _page: asyncio.sleep(0, result=risk_response),
        discard_when=lambda response: response.evidence.http_status == 429,
    )

    assert result is risk_response
    assert backend.cleanup_calls == 1
    assert backend.force_close_calls == 1
    assert backend.runtime_closed is True
    with pytest.raises(BrowserSessionError, match="已经关闭"):
        await session.run_authenticated(lambda _page: asyncio.sleep(0))


@pytest.mark.asyncio
async def test_authenticated_page_session_force_closes_risk_runtime_before_return_after_repeated_close_failure(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)
    connection = initialize_database(tmp_path / "risk-close.sqlite3")
    operation_calls = 0
    now = datetime(2026, 7, 12, 1, 0, tzinfo=UTC)

    async def open_page(_page: Page) -> None:
        return None

    async def return_risk(_page: Page) -> NavigationResponse[str]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value="risk", evidence=ResponseEvidence(http_status=429))

    async def must_not_run(_page: Page) -> None:
        nonlocal operation_calls
        operation_calls += 1

    await session.run_authenticated(open_page)
    page_context = backend.contexts[0]
    page_context.close_failures_remaining = 2

    try:
        repository = ResearchRepository(connection)
        created = repository.create_or_reuse_job(
            ResearchRequest(original_keyword="风险页面关闭失败"),
            now=now,
        ).job
        active = repository.compare_and_set_job_state(
            created.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=created.revision,
            target_state=TaskState.COLLECTING_SEARCH,
            now=now,
        )
        navigator = GuardedPlatformNavigator(SafetyRepository(connection))

        async def collect_risk() -> NavigationResponse[str]:
            return await session.run_authenticated(
                return_risk,
                discard_when=lambda response: response.evidence.http_status in {403, 429},
            )

        with pytest.raises(RiskPausedError):
            await navigator.execute(
                job_id=active.job_id,
                expected_job_revision=active.revision,
                kind=NavigationKind.SEARCH,
                operation_key="risk-close-failure",
                operation=collect_risk,
                now=now,
            )
        backend.timeline.append("risk_persisted")

        assert page_context.exit_calls == 2
        assert page_context.closed is True
        assert backend.force_close_calls == 1
        assert backend.timeline[-2:] == ["force_closed", "risk_persisted"]
        assert connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()[0] == 1
        assert operation_calls == 1

        with pytest.raises(RiskPausedError):
            await navigator.execute(
                job_id=active.job_id,
                expected_job_revision=active.revision,
                kind=NavigationKind.SEARCH,
                operation_key="risk-close-followup",
                operation=collect_risk,
                now=now,
            )
        with pytest.raises(BrowserSessionError, match="已经关闭"):
            await session.run_authenticated(must_not_run)
        assert operation_calls == 1

        await session.aclose()
        assert page_context.closed is True
    finally:
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evidence", "expected_error", "expected_kind", "expected_state"),
    [
        (ResponseEvidence(http_status=403), RiskPausedError, RiskKind.HTTP_403, TaskState.PAUSED_RISK),
        (ResponseEvidence(http_status=429), RiskPausedError, RiskKind.HTTP_429, TaskState.PAUSED_RISK),
        (
            ResponseEvidence(visible_challenge=ChallengeMarker.BAXIA_DIALOG),
            RiskPausedError,
            RiskKind.CHALLENGE,
            TaskState.PAUSED_RISK,
        ),
        (
            ResponseEvidence(login_route=LoginRouteSignal.PASSPORT_HOST),
            LoginPausedError,
            RiskKind.LOGIN_REQUIRED,
            TaskState.PAUSED_LOGIN,
        ),
    ],
)
async def test_risk_cleanup_failure_persists_minimal_pause_and_restart_makes_zero_calls(
    tmp_path: Path,
    evidence: ResponseEvidence,
    expected_error: type[Exception],
    expected_kind: RiskKind,
    expected_state: TaskState,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)
    database_path = tmp_path / f"risk-handoff-{expected_kind.value}.sqlite3"
    connection = initialize_database(database_path)
    call_count = 0
    sentinel = "UNIQUE_RISK_PAGE_BODY_AND_COOKIE"
    now = datetime(2026, 7, 12, 1, 10, tzinfo=UTC)

    async def open_page(_page: Page) -> None:
        return None

    async def risky_operation(_page: Page) -> NavigationResponse[str]:
        nonlocal call_count
        call_count += 1
        return NavigationResponse(value=sentinel, evidence=evidence)

    async def must_not_run() -> NavigationResponse[str]:
        nonlocal call_count
        call_count += 1
        return NavigationResponse(value="unexpected", evidence=ResponseEvidence())

    await session.run_authenticated(open_page)
    page_context = backend.contexts[0]
    page_context.close_failures_remaining = 2
    backend.force_close_error = RuntimeError(f"{sentinel}: 强制关闭失败")

    try:
        repository = ResearchRepository(connection)
        trigger = repository.create_or_reuse_job(
            ResearchRequest(original_keyword=f"风险交接-{expected_kind.value}"),
            now=now,
        ).job
        active = repository.compare_and_set_job_state(
            trigger.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=trigger.revision,
            target_state=TaskState.COLLECTING_SEARCH,
            now=now,
        )
        queued = repository.create_or_reuse_job(
            ResearchRequest(original_keyword=f"后续零外呼-{expected_kind.value}"),
            now=now,
        ).job
        navigator = GuardedPlatformNavigator(SafetyRepository(connection))

        async def collect_risk() -> NavigationResponse[str]:
            return await session.run_authenticated(
                risky_operation,
                discard_when=lambda response: response.evidence == evidence,
            )

        with pytest.raises(expected_error) as pause_error:
            await navigator.execute(
                job_id=active.job_id,
                expected_job_revision=active.revision,
                kind=NavigationKind.SEARCH,
                operation_key=f"risk-handoff-{expected_kind.value}",
                operation=collect_risk,
                now=now,
            )

        assert sentinel not in str(pause_error.value)
        assert backend.force_close_calls == 1
        assert call_count == 1
        snapshot = SafetyRepository(connection).get_pause_snapshot()
        assert snapshot.risk_paused is (expected_state is TaskState.PAUSED_RISK)
        assert snapshot.login_paused is (expected_state is TaskState.PAUSED_LOGIN)
        event = connection.execute("SELECT event_kind, safe_details_json FROM risk_event").fetchone()
        assert event is not None
        assert str(event["event_kind"]) == expected_kind.value
        assert sentinel not in str(event["safe_details_json"])
        paused_trigger = repository.get_job(active.job_id)
        assert paused_trigger is not None and paused_trigger.state is expected_state

        with pytest.raises(expected_error):
            await navigator.execute(
                job_id=queued.job_id,
                expected_job_revision=queued.revision,
                kind=NavigationKind.DETAIL,
                operation_key=f"same-process-zero-call-{expected_kind.value}",
                operation=must_not_run,
                now=now,
            )
        assert call_count == 1
    finally:
        connection.close()

    reopened = initialize_database(database_path)
    try:
        with pytest.raises(expected_error):
            await GuardedPlatformNavigator(SafetyRepository(reopened)).execute(
                job_id=queued.job_id,
                expected_job_revision=queued.revision,
                kind=NavigationKind.DETAIL,
                operation_key=f"restart-zero-call-{expected_kind.value}",
                operation=must_not_run,
                now=now,
            )
        assert call_count == 1
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_risk_force_close_finishes_and_persists_pause_before_cancel_propagates(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)
    connection = initialize_database(tmp_path / "risk-force-close-cancel.sqlite3")
    now = datetime(2026, 7, 12, 1, 20, tzinfo=UTC)
    backend.force_close_started = asyncio.Event()
    backend.force_close_release = asyncio.Event()

    async def open_page(_page: Page) -> None:
        return None

    async def return_risk(_page: Page) -> NavigationResponse[None]:
        return NavigationResponse(value=None, evidence=ResponseEvidence(http_status=429))

    await session.run_authenticated(open_page)
    page_context = backend.contexts[0]
    page_context.close_failures_remaining = 2

    try:
        repository = ResearchRepository(connection)
        created = repository.create_or_reuse_job(
            ResearchRequest(original_keyword="风险强制关闭取消传播"),
            now=now,
        ).job
        active = repository.compare_and_set_job_state(
            created.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=created.revision,
            target_state=TaskState.COLLECTING_SEARCH,
            now=now,
        )

        async def collect_risk() -> NavigationResponse[None]:
            return await session.run_authenticated(
                return_risk,
                discard_when=lambda response: response.evidence.http_status == 429,
            )

        navigation_task = asyncio.create_task(
            GuardedPlatformNavigator(SafetyRepository(connection)).execute(
                job_id=active.job_id,
                expected_job_revision=active.revision,
                kind=NavigationKind.SEARCH,
                operation_key="risk-force-close-cancel",
                operation=collect_risk,
                now=now,
            )
        )
        await backend.force_close_started.wait()
        navigation_task.cancel()
        await asyncio.sleep(0)

        assert navigation_task.done() is False
        assert backend.contexts[0].closed is False
        backend.force_close_release.set()
        with pytest.raises(asyncio.CancelledError):
            await navigation_task

        assert backend.contexts[0].closed is True
        assert backend.force_close_calls == 1
        snapshot = SafetyRepository(connection).get_pause_snapshot()
        assert snapshot.risk_paused is True
        assert snapshot.risk_reason == RiskKind.HTTP_429.value
        assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_risk_force_close_timeout_pauses_promptly_and_background_error_is_consumed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(session_module, "FORCE_CLOSE_TIMEOUT_SECONDS", 0.01)
    _, backend, session = _create_authenticated_page_session(tmp_path)
    connection = initialize_database(tmp_path / "risk-force-close-timeout.sqlite3")
    now = datetime(2026, 7, 12, 1, 25, tzinfo=UTC)
    backend.force_close_started = asyncio.Event()
    backend.force_close_release = asyncio.Event()
    backend.force_close_finished = asyncio.Event()
    sentinel = "UNIQUE_BACKGROUND_FORCE_CLOSE_ERROR"
    backend.force_close_error = RuntimeError(sentinel)
    operation_calls = 0

    async def open_page(_page: Page) -> None:
        return None

    async def return_risk(_page: Page) -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence(http_status=429))

    async def must_not_run() -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    await session.run_authenticated(open_page)
    backend.contexts[0].close_failures_remaining = 2
    loop = asyncio.get_running_loop()
    unhandled_contexts: list[dict[str, object]] = []
    previous_exception_handler = loop.get_exception_handler()

    def record_unhandled(_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
        unhandled_contexts.append(context)

    loop.set_exception_handler(record_unhandled)
    try:
        repository = ResearchRepository(connection)
        created = repository.create_or_reuse_job(
            ResearchRequest(original_keyword="风险强制关闭超时"),
            now=now,
        ).job
        active = repository.compare_and_set_job_state(
            created.job_id,
            expected_state=TaskState.QUEUED,
            expected_revision=created.revision,
            target_state=TaskState.COLLECTING_SEARCH,
            now=now,
        )
        queued = repository.create_or_reuse_job(
            ResearchRequest(original_keyword="风险超时后零外呼"),
            now=now,
        ).job
        navigator = GuardedPlatformNavigator(SafetyRepository(connection))

        async def collect_risk() -> NavigationResponse[None]:
            return await session.run_authenticated(
                return_risk,
                discard_when=lambda response: response.evidence.http_status == 429,
            )

        started_at = loop.time()
        with pytest.raises(RiskPausedError):
            await navigator.execute(
                job_id=active.job_id,
                expected_job_revision=active.revision,
                kind=NavigationKind.SEARCH,
                operation_key="risk-force-close-timeout",
                operation=collect_risk,
                now=now,
            )
        elapsed = loop.time() - started_at

        assert elapsed < 0.5
        assert backend.force_close_started.is_set()
        assert backend.force_close_finished.is_set() is False
        assert operation_calls == 1
        snapshot = SafetyRepository(connection).get_pause_snapshot()
        assert snapshot.risk_paused is True
        assert snapshot.risk_reason == RiskKind.HTTP_429.value

        with pytest.raises(RiskPausedError):
            await navigator.execute(
                job_id=queued.job_id,
                expected_job_revision=queued.revision,
                kind=NavigationKind.DETAIL,
                operation_key="risk-force-close-timeout-followup",
                operation=must_not_run,
                now=now,
            )
        assert operation_calls == 1

        backend.force_close_release.set()
        await asyncio.wait_for(backend.force_close_finished.wait(), timeout=0.5)
        await asyncio.sleep(0)
        assert unhandled_contexts == []
    finally:
        backend.force_close_release.set()
        if backend.force_close_started.is_set() and not backend.force_close_finished.is_set():
            await asyncio.wait_for(backend.force_close_finished.wait(), timeout=0.5)
            await asyncio.sleep(0)
        loop.set_exception_handler(previous_exception_handler)
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("exception_type", [asyncio.CancelledError, RuntimeError])
async def test_authenticated_page_session_closes_before_propagating_operation_error(
    tmp_path: Path,
    exception_type: type[BaseException],
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)

    async def fail_operation(_page: Page) -> None:
        backend.timeline.append("operation")
        raise exception_type("测试操作失败")

    with pytest.raises(exception_type):
        await session.run_authenticated(fail_operation)
    backend.timeline.append("raised")

    assert backend.timeline == ["operation", "closed", "raised"]
    assert backend.contexts[0].closed is True
    await session.aclose()


@pytest.mark.asyncio
async def test_authenticated_page_session_poisoned_when_operation_and_close_both_fail(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)
    operation_calls = 0

    async def open_page(_page: Page) -> None:
        return None

    async def fail_operation(_page: Page) -> None:
        nonlocal operation_calls
        operation_calls += 1
        raise RuntimeError("原始页面操作失败")

    await session.run_authenticated(open_page)
    context = backend.contexts[0]
    context.close_failures_remaining = 2

    with pytest.raises(RuntimeError, match="原始页面操作失败"):
        await session.run_authenticated(fail_operation)

    assert context.exit_calls == 2
    assert context.closed is True
    assert backend.force_close_calls == 1
    with pytest.raises(BrowserSessionError, match="已经关闭"):
        await session.run_authenticated(fail_operation)
    assert operation_calls == 1

    await session.aclose()
    assert context.closed is True


@pytest.mark.asyncio
async def test_authenticated_page_session_aclose_is_idempotent_and_retries_failed_close(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)

    async def no_op(_page: Page) -> None:
        return None

    await session.run_authenticated(no_op)
    context = backend.contexts[0]
    context.close_failures_remaining = 1

    with pytest.raises(RuntimeError, match="关闭失败"):
        await session.aclose()
    assert context.exit_calls == 1
    assert context.closed is False

    await session.aclose()
    await session.aclose()

    assert context.exit_calls == 2
    assert context.closed is True
    assert len(backend.contexts) == 1
    with pytest.raises(BrowserSessionError, match="已经关闭"):
        await session.run_authenticated(no_op)


@pytest.mark.asyncio
async def test_authenticated_page_session_aclose_cancellation_finishes_context_close(
    tmp_path: Path,
) -> None:
    _, backend, session = _create_authenticated_page_session(tmp_path)

    async def no_op(_page: Page) -> None:
        return None

    await session.run_authenticated(no_op)
    context = backend.contexts[0]
    close_release = asyncio.Event()
    context.close_release = close_release

    close_task = asyncio.create_task(session.aclose())
    await context.close_started.wait()
    close_task.cancel()
    await asyncio.sleep(0)

    assert close_task.done() is False
    assert context.closed is False
    assert context.close_was_cancelled is False

    close_release.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert context.closed is True
    assert context.close_was_cancelled is False
    assert context.exit_calls == 1
    await session.aclose()
    await session.aclose()
    assert context.exit_calls == 1


class _FakeLoginNavigator:
    def __init__(self) -> None:
        self.operation_keys: list[str] = []
        self.persist_calls = 0

    async def execute[T](
        self,
        *,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
        persist_success: Callable[[T], None],
    ) -> T:
        self.operation_keys.append(operation_key)
        response = await operation()
        persist_success(response.value)
        self.persist_calls += 1
        return response.value


class _FakePlatformNavigator:
    def __init__(self) -> None:
        self.operation_keys: list[str] = []

    async def execute[T](
        self,
        *,
        job_id: str,
        expected_job_revision: int,
        kind: NavigationKind,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
    ) -> T:
        del job_id, expected_job_revision, kind
        self.operation_keys.append(operation_key)
        return (await operation()).value


@pytest.mark.asyncio
async def test_chrome_login_session_requires_confirmation_and_restores_only_encrypted_state(
    tmp_path: Path,
) -> None:
    store = EncryptedStorageStateStore(
        (tmp_path / "data" / "storage-state.dpapi").resolve(),
        _ReversingProtector(),
    )
    backend = _FakeBackend(StorageStateModel.from_mapping(_valid_state("manager")))
    navigator = _FakeLoginNavigator()
    platform_navigator = _FakePlatformNavigator()
    login = ChromeLoginSession(
        store,
        cast(BrowserBackend, backend),
        cast(LoginSafetyNavigator, navigator),
        cast(PlatformSafetyNavigator, platform_navigator),
    )

    assert login.status() is LoginState.NOT_LOGGED_IN
    assert backend.capture_calls == 0
    with pytest.raises(LoginConfirmationError):
        await login.open_login(confirm=False)
    assert backend.capture_calls == 0

    result = await login.open_login(confirm=True)

    assert result.opened is True
    assert result.state is LoginState.SAVED
    assert "登录" in result.message
    assert login.status() is LoginState.SAVED
    assert navigator.persist_calls == 1
    assert len(navigator.operation_keys) == 1
    assert navigator.operation_keys[0].startswith("login-")

    async def inspect_page(page: Page) -> NavigationResponse[Page]:
        return NavigationResponse(value=page, evidence=ResponseEvidence())

    page = await login.execute_authenticated(
        job_id="a" * 32,
        expected_job_revision=0,
        kind=NavigationKind.SEARCH,
        operation_key="guarded-page",
        operation=inspect_page,
    )
    assert page is backend.page
    assert platform_navigator.operation_keys == ["guarded-page"]
    assert backend.open_states == [backend.state]


@pytest.mark.asyncio
async def test_chrome_login_session_rejects_missing_state_and_concurrent_login(
    tmp_path: Path,
) -> None:
    store = EncryptedStorageStateStore(
        (tmp_path / "storage-state.dpapi").resolve(),
        _ReversingProtector(),
    )
    backend = _FakeBackend(StorageStateModel.from_mapping(_valid_state("concurrent")))
    backend.started = asyncio.Event()
    backend.release = asyncio.Event()
    login = ChromeLoginSession(
        store,
        cast(BrowserBackend, backend),
        cast(LoginSafetyNavigator, _FakeLoginNavigator()),
        cast(PlatformSafetyNavigator, _FakePlatformNavigator()),
    )

    async def missing_state_operation(_page: Page) -> NavigationResponse[None]:
        pytest.fail("缺少登录态时不应打开页面")

    with pytest.raises(LoginRequiredError):
        await login.execute_authenticated(
            job_id="b" * 32,
            expected_job_revision=0,
            kind=NavigationKind.SEARCH,
            operation_key="missing-state",
            operation=missing_state_operation,
        )

    first_login = asyncio.create_task(login.open_login(confirm=True))
    await backend.started.wait()
    with pytest.raises(LoginBusyError):
        await login.open_login(confirm=True)
    assert backend.capture_calls == 1
    backend.release.set()
    await first_login
    assert backend.capture_calls == 1


@pytest.mark.asyncio
async def test_login_save_failure_does_not_replace_previous_state(tmp_path: Path) -> None:
    state_path = (tmp_path / "storage-state.dpapi").resolve()
    protector = _ToggleProtector()
    store = EncryptedStorageStateStore(state_path, protector)
    store.save(_valid_state("old-login"))
    old_ciphertext = state_path.read_bytes()
    protector.fail_protect = True
    backend = _FakeBackend(StorageStateModel.from_mapping(_valid_state("new-login")))
    navigator = _FakeLoginNavigator()
    login = ChromeLoginSession(
        store,
        cast(BrowserBackend, backend),
        cast(LoginSafetyNavigator, navigator),
        cast(PlatformSafetyNavigator, _FakePlatformNavigator()),
    )

    with pytest.raises(SessionStateError, match="旧状态保持不变"):
        await login.open_login(confirm=True)

    assert state_path.read_bytes() == old_ciphertext
    assert navigator.persist_calls == 0


class _RuntimeConnectionFactory:
    def __init__(self) -> None:
        self.connections: list[sqlite3.Connection] = []

    def __call__(self, database_path: Path) -> sqlite3.Connection:
        connection = initialize_database(database_path)
        self.connections.append(connection)
        return connection


class _BlockingGateLoginSession:
    def __init__(self, connections: _RuntimeConnectionFactory, timeline: list[str]) -> None:
        self._connections = connections
        self._timeline = timeline
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def status(self) -> LoginState:
        return LoginState.NOT_LOGGED_IN

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        assert confirm is True
        safety = SafetyRepository(self._connections.connections[0])
        operation_id = "runtime-blocking-login"
        safety.begin_login_call(operation_id)
        self._timeline.append("login_started")
        self.started.set()
        try:
            await self.release.wait()
        finally:
            safety.abort_login_call(operation_id)
            self._timeline.append("login_gate_released")
        return LoginOpenResult(
            opened=True,
            state=LoginState.SAVED,
            message="离线阻塞登录已完成。",
        )


class _RuntimePageSession:
    def __init__(self, connections: _RuntimeConnectionFactory, timeline: list[str]) -> None:
        self._connections = connections
        self._timeline = timeline
        self.closed = False

    async def run_authenticated(
        self,
        _operation: Callable[[Page], Awaitable[object]],
        *,
        discard_when: Callable[[object], bool] | None = None,
    ) -> object:
        del discard_when
        raise AssertionError("运行时关闭回归不允许访问平台页面。")

    async def aclose(self) -> None:
        gate = (
            self._connections.connections[0]
            .execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1")
            .fetchone()
        )
        assert gate is not None and gate["active_operation_id"] is None
        self._timeline.append("platform_closed")
        self.closed = True


@pytest.mark.asyncio
async def test_runtime_stop_closes_admission_then_waits_login_gate_before_database_close(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    connections = _RuntimeConnectionFactory()
    timeline: list[str] = []
    login = _BlockingGateLoginSession(connections, timeline)
    page_session = _RuntimePageSession(connections, timeline)
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, page_session),
            login_session=cast(LoginSession, login),
            connection_factory=connections,
            poll_interval_seconds=0.001,
        ),
    )
    await runtime.start()
    login_task = asyncio.create_task(runtime.service.registry.invoke("xianyu_open_login", {"confirm": True}))
    await login.started.wait()

    stop_task = asyncio.create_task(runtime.stop())
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    with pytest.raises(ToolError) as stopping:
        await runtime.service.registry.invoke(
            "xianyu_get_status",
            {"include_recent_events": False},
        )
    assert stopping.value.error.code == "runtime_stopping"
    assert stopping.value.error.retryable is True
    assert stop_task.done() is False
    assert page_session.closed is False
    gate = (
        connections.connections[0]
        .execute("SELECT active_operation_id, active_operation_kind FROM platform_gate WHERE singleton_id = 1")
        .fetchone()
    )
    assert gate is not None
    assert (gate["active_operation_id"], gate["active_operation_kind"]) == (
        "runtime-blocking-login",
        "login",
    )

    login.release.set()
    login_result = await login_task
    assert isinstance(login_result, dict)
    assert login_result["login_state"] == "logged_in"
    await stop_task

    assert timeline == ["login_started", "login_gate_released", "platform_closed"]
    for connection in connections.connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


def test_session_source_contains_no_cookie_injection_profile_or_fingerprint_bypass() -> None:
    source = Path(session_module.__file__).read_text(encoding="utf-8")
    forbidden = (
        "browser_cookie3",
        "add_cookies(",
        "launch_persistent_context(",
        "user_data_dir",
        "AutomationControlled",
        "navigator.webdriver",
        "add_init_script(",
        "user_agent=",
        "proxy=",
        "storage_state(path=",
    )

    assert all(fragment not in source for fragment in forbidden)
    assert "def authenticated_page" not in source
    assert "def execute_authenticated" in source
