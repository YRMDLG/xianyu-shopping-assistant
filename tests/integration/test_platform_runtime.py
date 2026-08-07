from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Request,
    Response,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

import xianyu_shopping_assistant.mcp_server as mcp_server_module
import xianyu_shopping_assistant.platform as platform_module
import xianyu_shopping_assistant.session as session_module
from xianyu_shopping_assistant.config import AppConfig, load_config
from xianyu_shopping_assistant.details import parse_item_detail
from xianyu_shopping_assistant.doctor import diagnose_database
from xianyu_shopping_assistant.enrichment import (
    ImageFetchCapture,
    parse_seller_profile,
)
from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.platform import (
    GoofishPagePlatform,
    PageSession,
    PlatformContinuityError,
    PlatformIdentityError,
)
from xianyu_shopping_assistant.repository import ResearchRepository
from xianyu_shopping_assistant.runtime import (
    AssistantRuntime,
    RuntimeDependencies,
    RuntimePlatform,
    RuntimeWorkerError,
    create_runtime,
)
from xianyu_shopping_assistant.safety import (
    BusinessCode,
    ChallengeMarker,
    LoginRouteSignal,
    ResponseScope,
)
from xianyu_shopping_assistant.search import (
    ParsedSearchPage,
    SearchPageContinuityProof,
    parse_search_page,
    validate_search_continuity_page,
)
from xianyu_shopping_assistant.service import AssistantService
from xianyu_shopping_assistant.session import (
    LoginOpenResult,
    LoginState,
    PlaywrightChromeBackend,
    StorageStateModel,
)
from xianyu_shopping_assistant.storage import initialize_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
ORIGINAL_KEYWORD = "小米7sPRO12+256"
SEARCH_PAGE_URL = f"https://www.goofish.com/search?{urlencode({'q': ORIGINAL_KEYWORD})}"
DETAIL_PAGE_URL = "https://www.goofish.com/item?id=item-a"
SELLER_PAGE_URL = "https://www.goofish.com/personal?userId=seller-a"
SEARCH_API_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/"
DETAIL_API_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idle.pc.detail/1.0/"
SELLER_API_URL = "https://h5api.m.goofish.com/h5/mtop.idle.web.user.page.head/1.0/"
PLATFORM_JSON_LIMIT = 8 * 1024 * 1024


def _default_request_data(page_url: str, response_url: str) -> dict[str, object] | None:
    page_query = parse_qs(urlsplit(page_url).query, keep_blank_values=True)
    response_path = urlsplit(response_url).path
    if response_path == urlsplit(SEARCH_API_URL).path:
        keyword = page_query.get("q", [ORIGINAL_KEYWORD])[0]
        return {"keyword": keyword, "pageNumber": 1}
    if response_path == urlsplit(DETAIL_API_URL).path:
        return {"itemId": page_query.get("id", ["item-a"])[0]}
    if response_path == urlsplit(SELLER_API_URL).path:
        return {"userId": page_query.get("userId", ["seller-a"])[0]}
    return None


class _FakeRequest:
    def __init__(self, resource_type: str, url: str, method: str, request_data: object | None) -> None:
        self.resource_type = resource_type
        self.url = url
        self.method = method
        self.post_data_json = request_data
        self.post_data = None


class _FakeResponse:
    def __init__(
        self,
        *,
        url: str,
        status: int,
        frame: object,
        payload: object | None,
        resource_type: str,
        method: str,
        request_data: object | None,
        headers: tuple[tuple[str, str], ...],
        body_bytes: bytes | None,
        body_error: Exception | None,
    ) -> None:
        self.url = url
        self.status = status
        self.frame = frame
        self.request = cast(Request, _FakeRequest(resource_type, url, method, request_data))
        self.headers = dict(headers)
        self._payload = payload
        self._body_bytes = body_bytes
        self._body_error = body_error
        self.body_calls = 0

    async def json(self) -> object:
        if self._payload is None:
            raise ValueError("响应没有 JSON 正文。")
        return self._payload

    async def text(self) -> str:
        return "" if self._payload is None else json.dumps(self._payload, ensure_ascii=False)

    async def body(self) -> bytes:
        self.body_calls += 1
        if self._body_error is not None:
            raise self._body_error
        if self._body_bytes is not None:
            return self._body_bytes
        return (await self.text()).encode("utf-8")


@dataclass(frozen=True, slots=True)
class ResponseScript:
    url: str
    status: int = 200
    payload: object | None = None
    resource_type: str = "xhr"
    method: str = "POST"
    request_data: object | None = None
    headers: tuple[tuple[str, str], ...] = ()
    body_bytes: bytes | None = None
    body_error: Exception | None = None
    emit_request: bool = True


class _FakeLocator:
    def __init__(
        self,
        visible: bool,
        *,
        enabled: bool = True,
        count: int = 0,
        on_count: Callable[[], None] | None = None,
        on_click: Callable[[dict[str, object]], Awaitable[None]] | None = None,
        on_evaluate: Callable[[str], Awaitable[object]] | None = None,
        click_error: Exception | None = None,
    ) -> None:
        self._visible = visible
        self._enabled = enabled
        self._count = count
        self._on_count = on_count
        self._on_click = on_click
        self._on_evaluate = on_evaluate
        self._click_error = click_error

    @property
    def first(self) -> _FakeLocator:
        return self

    async def is_visible(self) -> bool:
        return self._visible

    async def is_enabled(self) -> bool:
        return self._enabled

    async def count(self) -> int:
        if self._on_count is not None:
            self._on_count()
        return self._count

    async def click(self, **kwargs: object) -> None:
        if self._click_error is not None:
            raise self._click_error
        if self._on_click is None:
            raise AssertionError("当前离线定位器不允许点击。")
        await self._on_click(dict(kwargs))

    async def evaluate(self, expression: str) -> object:
        if self._on_evaluate is None:
            raise AssertionError("当前离线定位器不允许执行受控激活。")
        return await self._on_evaluate(expression)


class ScriptedPage:
    def __init__(
        self,
        *,
        final_url: str,
        responses: tuple[ResponseScript, ...] = (),
        dom_payload: object | None = None,
        dom_payloads: tuple[object | None, ...] | None = None,
        document_status: int = 200,
        challenge: ChallengeMarker | None = None,
        block_navigation: bool = False,
        next_page_responses: tuple[tuple[ResponseScript, ...], ...] = (),
        next_button_count: int = 1,
        next_click_error: Exception | None = None,
    ) -> None:
        self.url = final_url
        self.main_frame = object()
        self.responses = responses
        self.dom_payload = dom_payload
        self.dom_payloads = dom_payloads
        self.document_status = document_status
        self.challenge = challenge
        self.block_navigation = block_navigation
        self.next_page_responses = next_page_responses
        self.next_button_count = next_button_count
        self.next_click_error = next_click_error
        self.goto_calls: list[tuple[str, dict[str, object]]] = []
        self.evaluate_calls: list[tuple[str, tuple[object, ...]]] = []
        self.locator_calls: list[str] = []
        self.next_button_count_calls = 0
        self.next_click_calls = 0
        self.next_click_options: list[dict[str, object]] = []
        self.emitted_responses: list[_FakeResponse] = []
        self.listeners: list[Callable[[Response], object]] = []
        self.request_listeners: list[Callable[[Request], object]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.borrow_closed = False
        self.discarded = False

    async def goto(self, url: str, **kwargs: object) -> Response:
        self.goto_calls.append((url, dict(kwargs)))
        self.started.set()
        if self.block_navigation:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        await self._emit_responses(self.responses)
        return cast(
            Response,
            _FakeResponse(
                url=self.url,
                status=self.document_status,
                frame=self.main_frame,
                payload=None,
                resource_type="document",
                method="GET",
                request_data=None,
                headers=(),
                body_bytes=None,
                body_error=None,
            ),
        )

    async def _emit_responses(self, scripts: tuple[ResponseScript, ...]) -> None:
        for script in scripts:
            fake_response = _FakeResponse(
                url=script.url,
                status=script.status,
                frame=self.main_frame,
                payload=script.payload,
                resource_type=script.resource_type,
                method=script.method,
                request_data=(
                    script.request_data
                    if script.request_data is not None
                    else _default_request_data(self.url, script.url)
                ),
                headers=script.headers,
                body_bytes=script.body_bytes,
                body_error=script.body_error,
            )
            self.emitted_responses.append(fake_response)
            request = fake_response.request
            if script.emit_request:
                for listener in tuple(self.request_listeners):
                    result = listener(request)
                    if inspect.isawaitable(result):
                        await cast(Awaitable[object], result)
            response = cast(Response, fake_response)
            for listener in tuple(self.listeners):
                result = listener(response)
                if inspect.isawaitable(result):
                    await cast(Awaitable[object], result)

    async def _click_next_page(self, options: dict[str, object]) -> None:
        await self._activate_next_page(options)
        if self.next_click_error is not None:
            raise self.next_click_error

    async def _evaluate_next_page(self, expression: str) -> object:
        await self._activate_next_page({"expression": expression})
        return None

    async def _activate_next_page(self, options: dict[str, object]) -> None:
        script_index = self.next_click_calls
        if script_index >= len(self.next_page_responses):
            raise AssertionError("没有为本次下一页点击准备离线响应。")
        self.next_click_calls += 1
        self.next_click_options.append(options)
        await self._emit_responses(self.next_page_responses[script_index])

    def _record_next_button_count(self) -> None:
        self.next_button_count_calls += 1

    def on(self, event: str, handler: Callable[[object], object]) -> None:
        if event == "request":
            self.request_listeners.append(cast(Callable[[Request], object], handler))
            return
        assert event == "response"
        self.listeners.append(cast(Callable[[Response], object], handler))

    def remove_listener(self, event: str, handler: Callable[[object], object]) -> None:
        if event == "request":
            self.request_listeners.remove(cast(Callable[[Request], object], handler))
            return
        assert event == "response"
        self.listeners.remove(cast(Callable[[Response], object], handler))

    async def evaluate(self, expression: str, *args: object) -> object:
        self.evaluate_calls.append((expression, args))
        if self.dom_payloads is not None:
            index = len(self.evaluate_calls) - 1
            if index >= len(self.dom_payloads):
                raise AssertionError("没有为本次 DOM 读取准备离线响应。")
            return self.dom_payloads[index]
        return self.dom_payload

    def locator(self, selector: str) -> _FakeLocator:
        self.locator_calls.append(selector)
        normalized = selector.casefold()
        if "search-pagination-arrow-container" in normalized:
            return _FakeLocator(
                self.next_button_count == 1,
                count=self.next_button_count,
                on_count=self._record_next_button_count,
                on_click=self._click_next_page,
                on_evaluate=self._evaluate_next_page,
                click_error=self.next_click_error,
            )
        visible = bool(
            self.challenge is ChallengeMarker.BAXIA_DIALOG
            and "baxia" in normalized
            or self.challenge is ChallengeMarker.MIDDLEWARE_FRAME
            and "middleware" in normalized
        )
        return _FakeLocator(visible)


class DelayedRiskPage(ScriptedPage):
    """在首个 document 完成后异步暴露风险，用于验证自然等待可立即中断。"""

    def __init__(
        self,
        *,
        delayed_risk: str,
        final_url: str,
        responses: tuple[ResponseScript, ...] = (),
        dom_payload: object | None = None,
    ) -> None:
        super().__init__(final_url=final_url, responses=responses, dom_payload=dom_payload)
        self.delayed_risk = delayed_risk
        self.delayed_task: asyncio.Task[None] | None = None

    async def goto(self, url: str, **kwargs: object) -> Response:
        document = await super().goto(url, **kwargs)
        self.delayed_task = asyncio.create_task(self._emit_delayed_risk())
        return document

    async def wait_for_timeout(self, _milliseconds: float) -> None:
        await asyncio.sleep(0)

    async def _emit_delayed_risk(self) -> None:
        await asyncio.sleep(0.02)
        if self.delayed_risk == "document_429":
            await self._emit_responses(
                (
                    ResponseScript(
                        self.url,
                        status=429,
                        resource_type="document",
                        method="GET",
                        emit_request=False,
                    ),
                )
            )
            return
        if self.delayed_risk == "challenge":
            self.challenge = ChallengeMarker.BAXIA_DIALOG
            return
        raise AssertionError("未知的延迟风险脚本。")


class ScriptedPageSession:
    def __init__(self, pages: tuple[ScriptedPage, ...], *, reuse_page: bool = False) -> None:
        self._pages = list(pages)
        self._reuse_page = reuse_page
        self.calls = 0
        self.active_calls = 0
        self.max_active_calls = 0

    def status(self) -> LoginState:
        return LoginState.SAVED

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        assert confirm is True
        return LoginOpenResult(opened=True, state=LoginState.SAVED, message="离线登录态已就绪。")

    async def run_authenticated[T](
        self,
        operation: Callable[[Page], Awaitable[T]],
        *,
        discard_when: Callable[[T], bool] | None = None,
    ) -> T:
        if not self._pages:
            raise AssertionError("没有为本次页面操作准备离线脚本。")
        page = self._pages[0] if self._reuse_page else self._pages.pop(0)
        self.calls += 1
        self.active_calls += 1
        self.max_active_calls = max(self.max_active_calls, self.active_calls)
        try:
            result = await operation(cast(Page, page))
            if discard_when is not None and discard_when(result):
                page.discarded = True
            return result
        finally:
            page.borrow_closed = True
            self.active_calls -= 1


class NoNetworkImageFetcher:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch(self, source_url: str) -> ImageFetchCapture:
        self.calls.append(source_url)
        raise AssertionError("本测试不允许图片网络访问。")


class RecordingConnectionFactory:
    def __init__(self) -> None:
        self.connections: list[sqlite3.Connection] = []
        self.paths: list[Path] = []

    def __call__(self, database_path: Path) -> sqlite3.Connection:
        connection = initialize_database(database_path)
        self.connections.append(connection)
        self.paths.append(database_path)
        return connection


class FailOnceClosePlatform:
    def __init__(self) -> None:
        self.close_calls = 0
        self.closed = False

    async def aclose(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            raise RuntimeError("首次关闭失败。")
        self.closed = True


class TrackingClosePlatform:
    def __init__(self) -> None:
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


@dataclass(slots=True)
class MutableClock:
    value: datetime

    def __call__(self) -> datetime:
        return self.value


def _network_search_payload(item_id: str = "network-item") -> dict[str, object]:
    return {
        "data": {
            "resultList": [
                {
                    "itemId": item_id,
                    "title": "网络响应商品",
                    "price": "1599",
                    "region": "杭州",
                    "thumbnail_url": f"https://gw.alicdn.com/{item_id}.jpg",
                }
            ],
            "hasMore": True,
            "nextCursor": "cursor-2",
            "totalCount": 9,
        }
    }


def _paginated_network_search_payload(
    item_id: str,
    *,
    has_more: bool,
    next_cursor: str | None,
    telemetry_token: str | None = None,
) -> dict[str, object]:
    payload = _network_search_payload(item_id)
    data = cast(dict[str, object], payload["data"])
    data["hasMore"] = has_more
    data["totalCount"] = 3
    if next_cursor is None:
        data.pop("nextCursor", None)
    else:
        data["nextCursor"] = next_cursor
    if telemetry_token is not None:
        payload["traceId"] = f"trace-{telemetry_token}"
        item = cast(list[dict[str, object]], data["resultList"])[0]
        item["clickParam"] = {
            "args": {
                "search_id": telemetry_token,
                "rn": f"rn-{telemetry_token}",
                "spm": f"spm-{telemetry_token}",
            }
        }
        item["targetUrl"] = f"https://www.goofish.com/item?id={item_id}&track={telemetry_token}"
    return payload


def _dom_search_payload(item_id: str = "dom-item") -> dict[str, object]:
    return {
        "items": [
            {
                "item_id": item_id,
                "title": "DOM 降级商品",
                "price_cents": 168_800,
                "region": "上海",
                "thumbnail_url": f"https://gw.alicdn.com/{item_id}.jpg",
            }
        ],
        "has_more": False,
        "next_cursor": None,
        "platform_item_count": 1,
        "current_page": 1,
    }


def _paginated_dom_search_payload(
    item_id: str,
    *,
    page_number: int,
    has_more: bool,
    next_cursor: str | None,
) -> dict[str, object]:
    payload = _dom_search_payload(item_id)
    payload["has_more"] = has_more
    payload["next_cursor"] = next_cursor
    payload["platform_item_count"] = 3
    payload["current_page"] = page_number
    return payload


def _continuity_proof(page_number: int, page: ParsedSearchPage) -> SearchPageContinuityProof:
    return SearchPageContinuityProof(
        page_number=page_number,
        cursor_in=page.cursor_in,
        cursor_out=page.cursor_out,
        content_fingerprint=page.fingerprint,
        page_number_evidence=page.page_number_evidence,
        has_more=page.has_more,
        platform_item_count=page.platform_item_count,
    )


def _network_detail_payload(item_id: str = "item-a") -> dict[str, object]:
    return {
        "data": {
            "itemDO": {
                "itemId": item_id,
                "title": "网络详情商品",
                "desc": "网络详情公开描述",
                "soldPrice": "1599",
                "imageInfos": [{"url": "https://gw.alicdn.com/item-a.jpg"}],
            },
            "sellerDO": {"sellerId": "seller-a", "nick": "网络卖家"},
        }
    }


def _dom_detail_payload(item_id: str = "item-a") -> dict[str, object]:
    return {
        "item_id": item_id,
        "title": "DOM 详情商品",
        "description": "DOM 详情公开描述",
        "price_cents": 168_800,
        "condition_text": "95 新",
        "interaction_metrics": {"view_count": 8},
        "image_urls": ["https://gw.alicdn.com/dom-item-a.jpg"],
        "seller": {"seller_id": "seller-a", "display_name": "DOM 卖家"},
    }


def _network_seller_payload(seller_id: str = "seller-a") -> dict[str, object]:
    return {
        "data": {
            "module": {
                "base": {
                    "sellerId": seller_id,
                    "nick": "网络卖家",
                    "itemCount": 6,
                }
            }
        }
    }


def _dom_seller_payload(seller_id: str = "seller-a") -> dict[str, object]:
    return {
        "seller_id": seller_id,
        "display_name": "DOM 卖家",
        "public_metrics": {"item_count": 3},
    }


def _target_risk_script(
    url: str,
    *,
    risk_kind: str,
    request_data: dict[str, object],
    emit_request: bool = True,
) -> ResponseScript:
    if risk_kind == "business":
        return ResponseScript(
            url,
            payload={"ret": ["FAIL_SYS_USER_VALIDATE::请验证"]},
            request_data=request_data,
            emit_request=emit_request,
        )
    return ResponseScript(
        url,
        status=int(risk_kind),
        request_data=request_data,
        emit_request=emit_request,
    )


def _empty_search_page(*, block_navigation: bool = False) -> ScriptedPage:
    payload: dict[str, object] = {"data": {"resultList": [], "emptyPage": True, "hasMore": False, "totalCount": 0}}
    return ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(ResponseScript(SEARCH_API_URL, payload=payload),),
        dom_payload={"items": [], "empty": True, "has_more": False, "platform_item_count": 0},
        block_navigation=block_navigation,
    )


@pytest.mark.asyncio
async def test_search_prefers_identity_bound_network_response_over_conflicting_dom_and_decoys() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                "https://h5api.m.goofish.com/h5/unrelated.operation/1.0/",
                payload=_network_search_payload("decoy-item"),
            ),
            ResponseScript(
                SEARCH_API_URL,
                payload=_network_search_payload("get-decoy"),
                method="GET",
            ),
            ResponseScript(
                "https://example.invalid/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/",
                payload=_network_search_payload("host-decoy"),
            ),
            ResponseScript(
                f"{SEARCH_API_URL}shade",
                payload=_network_search_payload("shade-decoy"),
            ),
            ResponseScript(SEARCH_API_URL, payload=_network_search_payload("network-item")),
        ),
        dom_payload=_dom_search_payload("dom-item"),
    )
    session = ScriptedPageSession((page,))
    platform = GoofishPagePlatform(cast(PageSession, session))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed = parse_search_page(response.value.network_payload, response.value.dom_payload, cursor_in=None)

    assert parsed.source == "network_response"
    assert [item.item_id for item in parsed.items] == ["network-item"]
    assert page.goto_calls == [(SEARCH_PAGE_URL, {"wait_until": "domcontentloaded"})]
    assert page.listeners == []
    assert page.borrow_closed is True
    assert response.evidence.response_scope is ResponseScope.TARGET
    assert response.evidence.http_status == 200


@pytest.mark.asyncio
async def test_platform_json_content_length_over_limit_skips_body_and_uses_dom_fallback() -> None:
    secret = "content-length-预检不应读取正文"
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                headers=(("CoNtEnT-LeNgTh", str(PLATFORM_JSON_LIMIT + 1)),),
                body_error=RuntimeError(secret),
            ),
        ),
        dom_payload=_dom_search_payload("content-length-dom-item"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed = parse_search_page(response.value.network_payload, response.value.dom_payload, cursor_in=None)

    assert len(page.emitted_responses) == 1
    assert page.emitted_responses[0].body_calls == 0
    assert response.value.network_payload is None
    assert parsed.source == "dom_fallback"
    assert [item.item_id for item in parsed.items] == ["content-length-dom-item"]
    assert response.evidence.http_status == 200
    assert page.discarded is False
    assert secret not in repr(response)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_kind",
    ("oversized_body", "invalid_utf8", "invalid_json", "body_read_error"),
)
async def test_platform_json_body_failures_do_not_leak_and_use_dom_fallback(failure_kind: str) -> None:
    secret = f"平台响应敏感哨兵-{failure_kind}"
    body_bytes: bytes | None
    body_error: Exception | None
    if failure_kind == "oversized_body":
        body_bytes = b"x" * (PLATFORM_JSON_LIMIT + 1) + secret.encode("utf-8")
        body_error = None
    elif failure_kind == "invalid_utf8":
        body_bytes = b"\xff\xfe" + secret.encode("utf-8")
        body_error = None
    elif failure_kind == "invalid_json":
        body_bytes = b'{"secret":"' + secret.encode("utf-8")
        body_error = None
    else:
        body_bytes = None
        body_error = RuntimeError(secret)
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                body_bytes=body_bytes,
                body_error=body_error,
            ),
        ),
        dom_payload=_dom_search_payload(f"{failure_kind}-dom-item"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed = parse_search_page(response.value.network_payload, response.value.dom_payload, cursor_in=None)

    assert len(page.emitted_responses) == 1
    assert page.emitted_responses[0].body_calls >= 1
    assert response.value.network_payload is None
    assert parsed.source == "dom_fallback"
    assert [item.item_id for item in parsed.items] == [f"{failure_kind}-dom-item"]
    assert response.evidence.http_status == 200
    assert page.discarded is False
    assert secret not in repr(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("document_status", (403, 429))
async def test_target_document_risk_wins_over_api_success_and_discards_page(document_status: int) -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(ResponseScript(SEARCH_API_URL, payload=_network_search_payload("ignored-success")),),
        dom_payload=_dom_search_payload("ignored-dom"),
        document_status=document_status,
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

    assert response.evidence.http_status == document_status
    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert page.evaluate_calls == []
    assert page.discarded is True
    assert page.borrow_closed is True
    assert page.listeners == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed_risk", ("document_429", "challenge"))
async def test_delayed_document_or_challenge_interrupts_natural_wait_immediately(
    delayed_risk: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform_module, "_NATURAL_RESPONSE_WAIT_SECONDS", 0.5)
    page = DelayedRiskPage(
        delayed_risk=delayed_risk,
        final_url=SEARCH_PAGE_URL,
        dom_payload=_dom_search_payload("must-not-be-read"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))
    loop = asyncio.get_running_loop()
    started_at = loop.time()

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    elapsed = loop.time() - started_at
    if page.delayed_task is not None:
        await page.delayed_task

    assert elapsed < 0.4
    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert page.evaluate_calls == []
    assert page.discarded is True
    assert page.listeners == []
    assert page.request_listeners == []
    if delayed_risk == "document_429":
        assert response.evidence.http_status == 429
        assert response.evidence.visible_challenge is None
    else:
        assert response.evidence.visible_challenge is ChallengeMarker.BAXIA_DIALOG


@pytest.mark.asyncio
async def test_search_ignores_same_endpoint_responses_for_old_keyword_and_wrong_page() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_network_search_payload("old-keyword-item"),
                request_data={"keyword": "小米 7S Pro", "pageNumber": 1},
            ),
            ResponseScript(
                SEARCH_API_URL,
                payload=_network_search_payload("wrong-page-item"),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 2},
            ),
            ResponseScript(
                SEARCH_API_URL,
                payload=_network_search_payload("current-request-item"),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payload=_dom_search_payload("dom-item"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed = parse_search_page(response.value.network_payload, response.value.dom_payload, cursor_in=None)

    assert [item.item_id for item in parsed.items] == ["current-request-item"]
    assert response.evidence.http_status == 200
    assert page.discarded is False


@pytest.mark.asyncio
@pytest.mark.parametrize("risk_kind", ("403", "429", "business"))
async def test_search_goto_risk_from_wrong_keyword_and_page_wins_over_valid_data(risk_kind: str) -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            _target_risk_script(
                SEARCH_API_URL,
                risk_kind=risk_kind,
                request_data={"keyword": "小米 7S Pro", "pageNumber": 2},
            ),
            ResponseScript(
                SEARCH_API_URL,
                payload=_network_search_payload("must-not-be-used"),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payload=_dom_search_payload("must-not-be-used"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert page.evaluate_calls == []
    assert page.discarded is True
    assert page.emitted_responses[0].body_calls == (1 if risk_kind == "business" else 0)
    assert page.emitted_responses[1].body_calls == 0
    if risk_kind == "business":
        assert response.evidence.business_codes == (BusinessCode.USER_VALIDATE,)
    else:
        assert response.evidence.http_status == int(risk_kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("risk_kind", ("403", "429", "business"))
async def test_detail_goto_risk_from_wrong_item_wins_over_valid_data(risk_kind: str) -> None:
    page = ScriptedPage(
        final_url=DETAIL_PAGE_URL,
        responses=(
            _target_risk_script(
                DETAIL_API_URL,
                risk_kind=risk_kind,
                request_data={"itemId": "item-b"},
            ),
            ResponseScript(
                DETAIL_API_URL,
                payload=_network_detail_payload("item-a"),
                request_data={"itemId": "item-a"},
            ),
        ),
        dom_payload=_dom_detail_payload("item-a"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_item_detail(item_id="item-a")

    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert page.evaluate_calls == []
    assert page.discarded is True
    assert page.emitted_responses[0].body_calls == (1 if risk_kind == "business" else 0)
    assert page.emitted_responses[1].body_calls == 0
    if risk_kind == "business":
        assert response.evidence.business_codes == (BusinessCode.USER_VALIDATE,)
    else:
        assert response.evidence.http_status == int(risk_kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("risk_kind", ("403", "429", "business"))
async def test_seller_goto_risk_from_wrong_seller_wins_over_valid_data(risk_kind: str) -> None:
    page = ScriptedPage(
        final_url=SELLER_PAGE_URL,
        responses=(
            _target_risk_script(
                SELLER_API_URL,
                risk_kind=risk_kind,
                request_data={"userId": "seller-b"},
            ),
            ResponseScript(
                SELLER_API_URL,
                payload=_network_seller_payload("seller-a"),
                request_data={"userId": "seller-a"},
            ),
        ),
        dom_payload=_dom_seller_payload("seller-a"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_seller_profile("seller-a")

    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert page.evaluate_calls == []
    assert page.discarded is True
    assert page.emitted_responses[0].body_calls == (1 if risk_kind == "business" else 0)
    assert page.emitted_responses[1].body_calls == 0
    if risk_kind == "business":
        assert response.evidence.business_codes == (BusinessCode.USER_VALIDATE,)
    else:
        assert response.evidence.http_status == int(risk_kind)


@pytest.mark.asyncio
async def test_target_api_risk_from_request_started_before_action_is_ignored() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            _target_risk_script(
                SEARCH_API_URL,
                risk_kind="business",
                request_data={"keyword": "stale-keyword", "pageNumber": 9},
                emit_request=False,
            ),
            ResponseScript(
                SEARCH_API_URL,
                payload=_network_search_payload("current-item"),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payload=_dom_search_payload("dom-item"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    response = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed = parse_search_page(response.value.network_payload, response.value.dom_payload, cursor_in=None)

    assert [item.item_id for item in parsed.items] == ["current-item"]
    assert response.evidence.business_codes == ()
    assert page.emitted_responses[0].body_calls == 0
    assert page.emitted_responses[1].body_calls == 1
    assert page.discarded is False


@pytest.mark.asyncio
async def test_second_page_accepts_only_current_action_request_and_matching_available_cursor() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload(
                    "page-1-item",
                    has_more=True,
                    next_cursor="cursor-2",
                ),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payloads=(
            _paginated_dom_search_payload(
                "page-1-item",
                page_number=1,
                has_more=True,
                next_cursor="cursor-2",
            ),
            _paginated_dom_search_payload(
                "current-page-2-item",
                page_number=2,
                has_more=False,
                next_cursor=None,
            ),
        ),
        next_page_responses=(
            (
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "old-same-identity-item",
                        has_more=False,
                        next_cursor=None,
                    ),
                    request_data={
                        "keyword": ORIGINAL_KEYWORD,
                        "pageNumber": 2,
                        "cursor": "cursor-2",
                    },
                    emit_request=False,
                ),
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "wrong-cursor-item",
                        has_more=False,
                        next_cursor=None,
                    ),
                    request_data={
                        "keyword": ORIGINAL_KEYWORD,
                        "pageNumber": 2,
                        "cursor": "stale-cursor",
                    },
                ),
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "current-page-2-item",
                        has_more=False,
                        next_cursor=None,
                    ),
                    request_data={
                        "keyword": ORIGINAL_KEYWORD,
                        "pageNumber": 2,
                        "cursor": "cursor-2",
                    },
                ),
            ),
        ),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,), reuse_page=True)))
    await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

    second = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor="cursor-2",
    )
    parsed = parse_search_page(second.value.network_payload, second.value.dom_payload, cursor_in="cursor-2")

    assert [item.item_id for item in parsed.items] == ["current-page-2-item"]
    assert page.emitted_responses[1].body_calls == 0
    assert page.emitted_responses[2].body_calls == 1
    assert page.emitted_responses[3].body_calls == 1
    assert page.listeners == []
    assert page.request_listeners == []


@pytest.mark.asyncio
async def test_second_page_uses_native_activation_when_actionability_click_would_time_out() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload(
                    "page-1-item",
                    has_more=True,
                    next_cursor=None,
                ),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payloads=(
            _paginated_dom_search_payload(
                "page-1-item",
                page_number=1,
                has_more=True,
                next_cursor=None,
            ),
            _paginated_dom_search_payload(
                "page-2-item",
                page_number=2,
                has_more=False,
                next_cursor=None,
            ),
        ),
        next_page_responses=(
            (
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "page-2-item",
                        has_more=False,
                        next_cursor=None,
                    ),
                    request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 2},
                ),
            ),
        ),
        next_click_error=PlaywrightTimeoutError("页面动作已经发出，但点击仍等待页面导航。"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,), reuse_page=True)))
    await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

    second = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor=None,
    )
    parsed = parse_search_page(second.value.network_payload, second.value.dom_payload, cursor_in=None)

    assert [item.item_id for item in parsed.items] == ["page-2-item"]
    assert page.next_click_calls == 1
    assert page.next_click_options == [{"expression": "(button) => button.click()"}]
    assert page.goto_calls == [(SEARCH_PAGE_URL, {"wait_until": "domcontentloaded"})]
    assert page.listeners == []
    assert page.request_listeners == []


@pytest.mark.asyncio
async def test_second_page_uses_dom_when_click_times_out_after_unbound_target_request() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload(
                    "page-1-item",
                    has_more=True,
                    next_cursor=None,
                ),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payloads=(
            _paginated_dom_search_payload(
                "page-1-item",
                page_number=1,
                has_more=True,
                next_cursor=None,
            ),
            _paginated_dom_search_payload(
                "page-2-dom-item",
                page_number=2,
                has_more=False,
                next_cursor=None,
            ),
        ),
        next_page_responses=(
            (
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "unbound-network-item",
                        has_more=False,
                        next_cursor=None,
                    ),
                    request_data={"pageNumber": 2},
                ),
            ),
        ),
        next_click_error=PlaywrightTimeoutError("下一页请求已发出，但点击仍等待页面导航。"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,), reuse_page=True)))
    await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

    second = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor=None,
    )
    parsed = parse_search_page(second.value.network_payload, second.value.dom_payload, cursor_in=None)

    assert parsed.source.value == "dom_fallback"
    assert [item.item_id for item in parsed.items] == ["page-2-dom-item"]
    assert page.emitted_responses[1].body_calls == 1
    assert page.next_click_calls == 1
    assert page.next_click_options == [{"expression": "(button) => button.click()"}]
    assert page.goto_calls == [(SEARCH_PAGE_URL, {"wait_until": "domcontentloaded"})]
    assert page.listeners == []
    assert page.request_listeners == []


@pytest.mark.asyncio
@pytest.mark.parametrize("risk_kind", ("403", "429", "business"))
async def test_next_search_risk_from_wrong_page_wins_over_valid_data(risk_kind: str) -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload("page-1-item", has_more=True, next_cursor="cursor-2"),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payloads=(
            _paginated_dom_search_payload(
                "page-1-item",
                page_number=1,
                has_more=True,
                next_cursor="cursor-2",
            ),
            _paginated_dom_search_payload(
                "must-not-be-used",
                page_number=2,
                has_more=False,
                next_cursor=None,
            ),
        ),
        next_page_responses=(
            (
                _target_risk_script(
                    SEARCH_API_URL,
                    risk_kind=risk_kind,
                    request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 9, "cursor": "wrong-cursor"},
                ),
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload("must-not-be-used", has_more=False, next_cursor=None),
                    request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 2, "cursor": "cursor-2"},
                ),
            ),
        ),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,), reuse_page=True)))
    await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

    response = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor="cursor-2",
    )

    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert len(page.evaluate_calls) == 1
    assert page.discarded is True
    assert page.emitted_responses[1].body_calls == (1 if risk_kind == "business" else 0)
    assert page.emitted_responses[2].body_calls == 0
    if risk_kind == "business":
        assert response.evidence.business_codes == (BusinessCode.USER_VALIDATE,)
    else:
        assert response.evidence.http_status == int(risk_kind)


@pytest.mark.asyncio
async def test_three_search_pages_reuse_one_page_and_click_next_exactly_once_per_followup() -> None:
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload(
                    "page-1-item",
                    has_more=True,
                    next_cursor="cursor-2",
                ),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payloads=(
            _paginated_dom_search_payload(
                "page-1-item",
                page_number=1,
                has_more=True,
                next_cursor="cursor-2",
            ),
            _paginated_dom_search_payload(
                "page-2-item",
                page_number=2,
                has_more=True,
                next_cursor="cursor-3",
            ),
            _paginated_dom_search_payload(
                "page-3-item",
                page_number=3,
                has_more=False,
                next_cursor=None,
            ),
        ),
        next_page_responses=(
            (
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "page-2-item",
                        has_more=True,
                        next_cursor="cursor-3",
                    ),
                    request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 2},
                ),
            ),
            (
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload(
                        "page-3-item",
                        has_more=False,
                        next_cursor=None,
                    ),
                    request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 3},
                ),
            ),
        ),
        next_button_count=1,
    )
    session = ScriptedPageSession((page,), reuse_page=True)
    platform = GoofishPagePlatform(cast(PageSession, session))

    first = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    second = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor="cursor-2",
    )
    third = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=3,
        cursor="cursor-3",
    )
    parsed_pages = (
        parse_search_page(first.value.network_payload, first.value.dom_payload, cursor_in=None),
        parse_search_page(second.value.network_payload, second.value.dom_payload, cursor_in="cursor-2"),
        parse_search_page(third.value.network_payload, third.value.dom_payload, cursor_in="cursor-3"),
    )

    assert [[item.item_id for item in parsed.items] for parsed in parsed_pages] == [
        ["page-1-item"],
        ["page-2-item"],
        ["page-3-item"],
    ]
    assert [parsed.cursor_in for parsed in parsed_pages] == [None, "cursor-2", "cursor-3"]
    assert [parsed.cursor_out for parsed in parsed_pages] == ["cursor-2", "cursor-3", None]
    assert [parsed.page_number_evidence for parsed in parsed_pages] == [1, 2, 3]
    assert all(parsed.pagination_safe for parsed in parsed_pages)
    assert session.calls == 3
    assert page.goto_calls == [(SEARCH_PAGE_URL, {"wait_until": "domcontentloaded"})]
    assert page.next_button_count == 1
    assert page.next_button_count_calls == 2
    assert page.next_click_calls == 2
    assert sum("search-pagination-arrow-container" in selector for selector in page.locator_calls) == 2
    assert page.listeners == []


@pytest.mark.asyncio
async def test_rebuilt_platform_restores_committed_page_before_fetching_second_page() -> None:
    first_page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload(
                    "page-1-item",
                    has_more=True,
                    next_cursor="cursor-2",
                    telemetry_token="first-session",
                ),
            ),
        ),
        dom_payload=_paginated_dom_search_payload(
            "page-1-item",
            page_number=1,
            has_more=True,
            next_cursor="cursor-2",
        ),
    )
    original_platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((first_page,))))
    first_capture = await original_platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed_first = parse_search_page(
        first_capture.value.network_payload, first_capture.value.dom_payload, cursor_in=None
    )
    proof = _continuity_proof(1, parsed_first)

    rebuilt_page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload(
                    "page-1-item",
                    has_more=True,
                    next_cursor="cursor-2",
                    telemetry_token="recovered-session",
                ),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payloads=(
            _paginated_dom_search_payload(
                "page-1-item",
                page_number=1,
                has_more=True,
                next_cursor="cursor-2",
            ),
            _paginated_dom_search_payload(
                "page-2-item",
                page_number=2,
                has_more=False,
                next_cursor=None,
            ),
        ),
        next_page_responses=(
            (
                ResponseScript(
                    SEARCH_API_URL,
                    payload=_paginated_network_search_payload("page-2-item", has_more=False, next_cursor=None),
                    request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 2},
                ),
            ),
        ),
    )
    restarted_session = ScriptedPageSession((rebuilt_page,), reuse_page=True)
    restarted_platform = GoofishPagePlatform(cast(PageSession, restarted_session))

    recovery = await restarted_platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor="cursor-2",
        continuity_proofs=(proof,),
    )
    recovered_page = parse_search_page(
        recovery.value.network_payload,
        recovery.value.dom_payload,
        cursor_in=proof.cursor_in,
    )
    validate_search_continuity_page(recovered_page, proof)

    assert parsed_first.raw_entries != recovered_page.raw_entries
    assert parsed_first.fingerprint == recovered_page.fingerprint

    second = await restarted_platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor="cursor-2",
        continuity_proofs=(proof,),
    )
    parsed_second = parse_search_page(
        second.value.network_payload,
        second.value.dom_payload,
        cursor_in="cursor-2",
    )

    assert recovery.value.continuity_page_number == 1
    assert second.value.continuity_page_number is None
    assert [item.item_id for item in parsed_second.items] == ["page-2-item"]
    assert restarted_session.calls == 2
    assert rebuilt_page.goto_calls == [(SEARCH_PAGE_URL, {"wait_until": "domcontentloaded"})]
    assert rebuilt_page.next_click_calls == 1
    assert rebuilt_page.next_button_count_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("risk_kind", ("403", "429", "business"))
async def test_recovery_search_risk_from_wrong_keyword_and_page_wins_over_valid_data(risk_kind: str) -> None:
    first_page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload("page-1-item", has_more=True, next_cursor="cursor-2"),
            ),
        ),
        dom_payload=_paginated_dom_search_payload(
            "page-1-item",
            page_number=1,
            has_more=True,
            next_cursor="cursor-2",
        ),
    )
    original_platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((first_page,))))
    first_capture = await original_platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    parsed_first = parse_search_page(
        first_capture.value.network_payload,
        first_capture.value.dom_payload,
        cursor_in=None,
    )
    proof = _continuity_proof(1, parsed_first)
    rebuilt_page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            _target_risk_script(
                SEARCH_API_URL,
                risk_kind=risk_kind,
                request_data={"keyword": "小米 7S Pro", "pageNumber": 2, "cursor": "wrong-cursor"},
            ),
            ResponseScript(
                SEARCH_API_URL,
                payload=_paginated_network_search_payload("page-1-item", has_more=True, next_cursor="cursor-2"),
                request_data={"keyword": ORIGINAL_KEYWORD, "pageNumber": 1},
            ),
        ),
        dom_payload=_paginated_dom_search_payload(
            "page-1-item",
            page_number=1,
            has_more=True,
            next_cursor="cursor-2",
        ),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((rebuilt_page,))))

    response = await platform.fetch_search_page(
        keyword=ORIGINAL_KEYWORD,
        page_number=2,
        cursor="cursor-2",
        continuity_proofs=(proof,),
    )

    assert response.value.continuity_page_number == 1
    assert response.value.network_payload is None
    assert response.value.dom_payload is None
    assert rebuilt_page.evaluate_calls == []
    assert rebuilt_page.discarded is True
    assert rebuilt_page.emitted_responses[0].body_calls == (1 if risk_kind == "business" else 0)
    assert rebuilt_page.emitted_responses[1].body_calls == 0
    if risk_kind == "business":
        assert response.evidence.business_codes == (BusinessCode.USER_VALIDATE,)
    else:
        assert response.evidence.http_status == int(risk_kind)


@pytest.mark.asyncio
async def test_rebuilt_platform_rejects_second_page_without_persisted_proof_before_navigation() -> None:
    rebuilt_page = ScriptedPage(final_url=SEARCH_PAGE_URL)
    session = ScriptedPageSession((rebuilt_page,))
    platform = GoofishPagePlatform(cast(PageSession, session))

    with pytest.raises(PlatformContinuityError):
        await platform.fetch_search_page(
            keyword=ORIGINAL_KEYWORD,
            page_number=2,
            cursor="cursor-2",
        )

    assert session.calls == 0
    assert rebuilt_page.next_button_count_calls == 0
    assert rebuilt_page.next_click_calls == 0
    assert rebuilt_page.goto_calls == []
    assert rebuilt_page.evaluate_calls == []
    assert rebuilt_page.locator_calls == []
    assert rebuilt_page.borrow_closed is False


@pytest.mark.asyncio
async def test_detail_and_seller_keep_matching_post_response_when_later_decoys_shadow_endpoint() -> None:
    detail_page = ScriptedPage(
        final_url=DETAIL_PAGE_URL,
        responses=(
            ResponseScript(DETAIL_API_URL, payload=_network_detail_payload("item-a")),
            ResponseScript(DETAIL_API_URL, payload=_network_detail_payload("item-b"), method="GET"),
            ResponseScript(
                "https://example.invalid/h5/mtop.taobao.idle.pc.detail/1.0/",
                payload=_network_detail_payload("item-b"),
            ),
            ResponseScript(f"{DETAIL_API_URL}shade", payload=_network_detail_payload("item-b")),
            ResponseScript(DETAIL_API_URL, payload=_network_detail_payload("item-b")),
        ),
        dom_payload=_dom_detail_payload("item-a"),
    )
    seller_page = ScriptedPage(
        final_url=SELLER_PAGE_URL,
        responses=(
            ResponseScript(SELLER_API_URL, payload=_network_seller_payload("seller-a")),
            ResponseScript(SELLER_API_URL, payload=_network_seller_payload("seller-b"), method="GET"),
            ResponseScript(
                "https://example.invalid/h5/mtop.idle.web.user.page.head/1.0/",
                payload=_network_seller_payload("seller-b"),
            ),
            ResponseScript(f"{SELLER_API_URL}shade", payload=_network_seller_payload("seller-b")),
            ResponseScript(SELLER_API_URL, payload=_network_seller_payload("seller-b")),
        ),
        dom_payload=_dom_seller_payload("seller-a"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((detail_page, seller_page))))

    detail_capture = await platform.fetch_item_detail(item_id="item-a")
    seller_capture = await platform.fetch_seller_profile("seller-a")
    detail = parse_item_detail(
        detail_capture.value.network_payload,
        detail_capture.value.dom_payload,
        expected_item_id="item-a",
    )
    seller = parse_seller_profile(seller_capture.value, expected_seller_id="seller-a")

    assert detail.source == "network_response"
    assert detail.item_id == "item-a"
    assert detail.title == "网络详情商品"
    assert seller.source == "network_response"
    assert seller.seller_id == "seller-a"
    assert seller.display_name == "网络卖家"


@pytest.mark.asyncio
async def test_detail_accepts_authoritative_item_with_unrelated_recommendation_ids() -> None:
    payload = _network_detail_payload("item-a")
    data = cast(dict[str, object], payload["data"])
    data["recommendations"] = [
        {"itemId": "recommended-b"},
        {"item_id": "recommended-c"},
    ]
    page = ScriptedPage(
        final_url=DETAIL_PAGE_URL,
        responses=(ResponseScript(DETAIL_API_URL, payload=payload),),
        dom_payload=_dom_detail_payload("wrong-dom-item"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    capture = await platform.fetch_item_detail(item_id="item-a")

    assert capture.value.network_payload == payload
    assert page.emitted_responses[0].body_calls == 1


def test_authoritative_detail_identity_rejects_decoy_match_and_conflicts() -> None:
    matches = cast(
        Callable[[object, str], bool],
        platform_module.__dict__["_detail_payload_matches_identifier"],
    )
    wrong_primary = _network_detail_payload("item-b")
    cast(dict[str, object], wrong_primary["data"])["recommendations"] = [{"itemId": "item-a"}]
    conflicting_primary = _network_detail_payload("item-a")
    cast(dict[str, object], conflicting_primary["data"])["item"] = {"itemId": "item-b"}

    assert matches(wrong_primary, "item-a") is False
    assert matches(conflicting_primary, "item-a") is False
    assert matches({"data": {"recommendations": [{"itemId": "item-a"}]}}, "item-a") is False


def test_authoritative_seller_identity_ignores_unrelated_items_but_rejects_profile_conflicts() -> None:
    matches = cast(
        Callable[[object, str], bool],
        platform_module.__dict__["_seller_payload_matches_identifier"],
    )
    payload = _network_seller_payload("seller-a")
    cast(dict[str, object], payload["data"])["recommendations"] = [{"sellerId": "seller-b"}]
    conflicting = _network_seller_payload("seller-a")
    cast(dict[str, object], conflicting["data"])["userDO"] = {"userId": "seller-b"}

    assert matches(payload, "seller-a") is True
    assert matches(conflicting, "seller-a") is False
    assert matches({"data": {"module": {"base": {"nick": "卖家"}}}}, "seller-a") is True
    assert matches({"data": {"module": {"base": {}}}}, "seller-a") is False
    assert matches({"data": {}}, "seller-a") is False


@pytest.mark.asyncio
async def test_seller_empty_response_does_not_shadow_later_authoritative_profile() -> None:
    page = ScriptedPage(
        final_url=SELLER_PAGE_URL,
        responses=(
            ResponseScript(SELLER_API_URL, payload={"data": {}}),
            ResponseScript(SELLER_API_URL, payload=_network_seller_payload("seller-a")),
        ),
        dom_payload=_dom_seller_payload("wrong-seller"),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    capture = await platform.fetch_seller_profile("seller-a")

    assert capture.value.network_payload == _network_seller_payload("seller-a")
    assert [response.body_calls for response in page.emitted_responses] == [1, 1]


@pytest.mark.asyncio
async def test_search_detail_and_seller_use_structured_dom_fallback_without_matching_network() -> None:
    pages = (
        ScriptedPage(final_url=SEARCH_PAGE_URL, dom_payload=_dom_search_payload()),
        ScriptedPage(final_url=DETAIL_PAGE_URL, dom_payload=_dom_detail_payload()),
        ScriptedPage(final_url=SELLER_PAGE_URL, dom_payload=_dom_seller_payload()),
    )
    session = ScriptedPageSession(pages)
    platform = GoofishPagePlatform(cast(PageSession, session))

    search_capture = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    detail_capture = await platform.fetch_item_detail(item_id="item-a")
    seller_capture = await platform.fetch_seller_profile("seller-a")
    search = parse_search_page(search_capture.value.network_payload, search_capture.value.dom_payload, cursor_in=None)
    detail = parse_item_detail(
        detail_capture.value.network_payload,
        detail_capture.value.dom_payload,
        expected_item_id="item-a",
    )
    seller = parse_seller_profile(seller_capture.value, expected_seller_id="seller-a")

    assert search.source == "dom_fallback"
    assert detail.source == "dom_fallback"
    assert seller.source == "dom_fallback"
    assert (search.items[0].item_id, detail.item_id, seller.seller_id) == ("dom-item", "item-a", "seller-a")
    assert session.calls == 3
    assert session.max_active_calls == 1
    assert all(page.borrow_closed and page.listeners == [] for page in pages)


@pytest.mark.asyncio
async def test_detail_and_seller_dom_fallback_require_independent_identity_sources() -> None:
    detail_page = ScriptedPage(final_url=DETAIL_PAGE_URL, dom_payload=None)
    seller_page = ScriptedPage(final_url=SELLER_PAGE_URL, dom_payload=None)
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((detail_page, seller_page))))

    detail = await platform.fetch_item_detail(item_id="item-a")
    seller = await platform.fetch_seller_profile("seller-a")

    assert detail.value.network_payload is None
    assert detail.value.dom_payload is None
    assert seller.value.network_payload is None
    assert seller.value.dom_payload is None
    detail_script = detail_page.evaluate_calls[0][0]
    seller_script = seller_page.evaluate_calls[0][0]
    assert "new URL(location.href)" not in detail_script
    assert "location.href" not in seller_script
    assert 'link[rel="canonical"][href]' in detail_script
    assert 'link[rel="canonical"][href]' in seller_script
    assert "data-item-id" in detail_script
    assert "data-seller-id" in seller_script
    assert "application/ld+json" in detail_script
    assert "application/ld+json" in seller_script
    assert "root.querySelectorAll('[data-item-id]" not in detail_script
    assert "root.querySelectorAll(" not in seller_script
    assert "expectedItemId" in detail_script
    assert "expectedSellerId" in seller_script
    assert "value?.data?.itemDO" in detail_script
    assert "value?.data?.module?.base" in seller_script
    assert "const primaryIds = new Set()" in detail_script
    assert "const primaryIds = new Set()" in seller_script
    assert "if (identityIds.size === 0)" in detail_script
    assert "if (identityIds.size === 0)" in seller_script
    assert "searchParams.getAll('id')" in detail_script
    assert "searchParams.getAll('userId')" in seller_script
    assert detail_page.evaluate_calls[0][1] == ({"expectedItemId": "item-a"},)
    assert seller_page.evaluate_calls[0][1] == ({"expectedSellerId": "seller-a"},)


def test_dom_capture_bounds_visible_list_summary_and_scopes_detail_images_to_gallery() -> None:
    search_script = cast(str, platform_module.__dict__["_SEARCH_DOM_SCRIPT"])
    detail_script = cast(str, platform_module.__dict__["_DETAIL_DOM_SCRIPT"])

    assert "briefNode?.innerText" in search_script
    assert "description:" in search_script
    assert "Array.from(clean(value)).slice(0, maxLength).join('')" in search_script
    assert "bounded(briefNode?.innerText, 300)" in search_script

    assert "const gallerySelectors = [" in detail_script
    assert "galleryRoot.querySelectorAll('img[src], img[data-src]')" in detail_script
    assert "root.querySelectorAll('img[src]')" not in detail_script
    assert '[class*="avatar"]' in detail_script
    assert '[class*="recommend"]' in detail_script
    assert "new Set(imageNodes" in detail_script
    assert ".slice(0, 30)" in detail_script


def test_detail_dom_availability_uses_only_bound_explicit_status_or_enabled_exact_cta() -> None:
    detail_script = cast(str, platform_module.__dict__["_DETAIL_DOM_SCRIPT"])

    assert "root.querySelectorAll(selector)" in detail_script
    assert "const availableStatusTexts = new Set(['在售', '售卖中'])" in detail_script
    assert "const unavailableStatusTexts = new Set(['已售出', '已下架', '交易成功', '已删除'])" in detail_script
    assert "if (hasAvailableStatus && hasUnavailableStatus) return 'unknown'" in detail_script
    assert "if (hasUnavailableStatus) return 'unavailable'" in detail_script
    assert "if (hasAvailableStatus) return 'available'" in detail_script
    assert "const exactCtaTexts = new Set(['我想要', '立即购买'])" in detail_script
    assert "!isDisabledAction(node)" in detail_script
    assert "return hasEnabledExactCta ? 'available' : 'unknown'" in detail_script
    assert "availability_status: availabilityStatus" in detail_script
    assert "document.querySelectorAll('button" not in detail_script


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "final_url"),
    (
        ("search", "https://www.goofish.com/search?q=另一个关键词"),
        ("detail", "https://www.goofish.com/item?id=item-b"),
        ("detail", "https://www.goofish.com/item?id=item-a&id=item-b"),
        ("seller", "https://www.goofish.com/personal?userId=seller-b"),
        ("seller", "https://example.invalid/personal?userId=seller-a"),
    ),
)
async def test_platform_rejects_wrong_or_ambiguous_final_url_identity(kind: str, final_url: str) -> None:
    page = ScriptedPage(final_url=final_url)
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))

    with pytest.raises(PlatformIdentityError):
        if kind == "search":
            await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
        elif kind == "detail":
            await platform.fetch_item_detail(item_id="item-a")
        else:
            await platform.fetch_seller_profile("seller-a")

    assert page.borrow_closed is True
    assert page.listeners == []


@pytest.mark.asyncio
async def test_platform_returns_minimized_target_risk_evidence_and_ignores_subresource_403() -> None:
    target_429 = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(ResponseScript(SEARCH_API_URL, status=429),),
        dom_payload=_dom_search_payload(),
    )
    unrelated_403 = ScriptedPage(
        final_url=DETAIL_PAGE_URL,
        responses=(
            ResponseScript(
                "https://gw.alicdn.com/unrelated.jpg",
                status=403,
                resource_type="image",
                method="GET",
            ),
            ResponseScript(DETAIL_API_URL, payload=_network_detail_payload()),
        ),
        dom_payload=_dom_detail_payload(),
    )
    business_risk = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(
            ResponseScript(
                SEARCH_API_URL,
                payload={"ret": ["FAIL_SYS_USER_VALIDATE::请验证"]},
            ),
        ),
        dom_payload=_dom_search_payload(),
    )
    challenge = ScriptedPage(
        final_url=DETAIL_PAGE_URL,
        responses=(ResponseScript(DETAIL_API_URL, payload=_network_detail_payload()),),
        dom_payload=_dom_detail_payload(),
        challenge=ChallengeMarker.BAXIA_DIALOG,
    )
    login_redirect = ScriptedPage(
        final_url="https://passport.goofish.com/mini_login.htm",
        document_status=200,
    )
    platform = GoofishPagePlatform(
        cast(
            PageSession,
            ScriptedPageSession((target_429, unrelated_403, business_risk, challenge, login_redirect)),
        )
    )

    rate_limited = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    clean_detail = await platform.fetch_item_detail(item_id="item-a")
    business = await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)
    challenged = await platform.fetch_item_detail(item_id="item-a")
    login = await platform.fetch_seller_profile("seller-a")

    assert rate_limited.evidence.http_status == 429
    assert clean_detail.evidence.http_status == 200
    assert clean_detail.evidence.business_codes == ()
    assert business.evidence.business_codes == (BusinessCode.USER_VALIDATE,)
    assert challenged.evidence.visible_challenge is ChallengeMarker.BAXIA_DIALOG
    assert login.evidence.login_route is LoginRouteSignal.PASSPORT_HOST
    for response in (rate_limited, clean_detail, business, challenged, login):
        rendered = repr(response.evidence)
        assert "goofish.com" not in rendered
        assert "请验证" not in rendered
        assert "header" not in rendered.casefold()


@pytest.mark.asyncio
async def test_page_session_borrowing_does_not_create_budget_events(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "page-session.sqlite3")
    page = ScriptedPage(
        final_url=SEARCH_PAGE_URL,
        responses=(ResponseScript(SEARCH_API_URL, payload=_network_search_payload()),),
        dom_payload=_dom_search_payload(),
    )
    platform = GoofishPagePlatform(cast(PageSession, ScriptedPageSession((page,))))
    try:
        await platform.fetch_search_page(keyword=ORIGINAL_KEYWORD, page_number=1, cursor=None)

        assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
        assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None
    finally:
        connection.close()


class _HeadfulContext:
    def __init__(self) -> None:
        self.page = cast(Page, object())
        self.closed = False

    async def new_page(self) -> Page:
        return self.page

    async def close(self) -> None:
        self.closed = True


class _HeadfulBrowser:
    def __init__(self) -> None:
        self.contexts: list[_HeadfulContext] = []
        self.new_context_calls: list[dict[str, object]] = []
        self.closed = False

    async def new_context(self, **kwargs: object) -> BrowserContext:
        self.new_context_calls.append(dict(kwargs))
        context = _HeadfulContext()
        self.contexts.append(context)
        return cast(BrowserContext, context)

    async def close(self) -> None:
        self.closed = True


class _HeadfulChromium:
    def __init__(self) -> None:
        self.browsers: list[_HeadfulBrowser] = []
        self.launch_calls: list[dict[str, object]] = []

    async def launch(self, **kwargs: object) -> Browser:
        self.launch_calls.append(dict(kwargs))
        browser = _HeadfulBrowser()
        self.browsers.append(browser)
        return cast(Browser, browser)


class _HeadfulPlaywright:
    def __init__(self, chromium: _HeadfulChromium) -> None:
        self.chromium = chromium


class _HeadfulManager:
    def __init__(self, playwright: _HeadfulPlaywright) -> None:
        self.playwright = playwright
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> Playwright:
        self.entered += 1
        return cast(Playwright, self.playwright)

    async def __aexit__(self, _type: object, _value: object, _traceback: object) -> None:
        self.exited += 1


@pytest.mark.asyncio
async def test_dedicated_backend_uses_exact_headful_system_chrome_for_all_page_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chromium = _HeadfulChromium()
    manager = _HeadfulManager(_HeadfulPlaywright(chromium))
    monkeypatch.setattr(session_module, "async_playwright", lambda: manager)
    backend = PlaywrightChromeBackend()
    state = StorageStateModel.from_mapping({"cookies": [], "origins": []})

    for _kind in ("search", "detail", "seller"):
        async with backend.open_page(state):
            pass

    assert chromium.launch_calls == [{"channel": "chrome", "headless": False}] * 3
    assert all(set(browser.new_context_calls[0]) == {"storage_state"} for browser in chromium.browsers)
    assert all(browser.closed for browser in chromium.browsers)
    assert all(context.closed for browser in chromium.browsers for context in browser.contexts)
    assert manager.entered == manager.exited == 3


def _runtime_dependencies(
    session: ScriptedPageSession,
    connection_factory: RecordingConnectionFactory,
    *,
    poll_interval_seconds: float = 0.001,
) -> RuntimeDependencies:
    return RuntimeDependencies(
        page_session=cast(PageSession, session),
        image_fetcher=NoNetworkImageFetcher(),
        connection_factory=connection_factory,
        clock=MutableClock(NOW),
        poll_interval_seconds=poll_interval_seconds,
    )


async def _start_research(runtime: AssistantRuntime, keyword: str = ORIGINAL_KEYWORD) -> str:
    result = await runtime.service.registry.invoke(
        "xianyu_start_research",
        {"original_keyword": keyword},
    )
    assert isinstance(result, dict)
    return cast(str, result["job_id"])


async def _wait_until(predicate: Callable[[], bool], *, timeout_seconds: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("等待离线 runtime 状态超时。")
        await asyncio.sleep(0.005)


class _LifecycleRuntimeDouble:
    def __init__(self, *, worker_fails: bool) -> None:
        self.service = object()
        self.worker_fails = worker_fails
        self.worker_watch_started = asyncio.Event()
        self.worker_watch_release = asyncio.Event()
        self.start_calls = 0
        self.wait_failed_calls = 0
        self.stop_calls = 0
        self.worker_watch_cancelled = False

    async def start(self) -> None:
        self.start_calls += 1

    async def wait_failed(self) -> None:
        self.wait_failed_calls += 1
        self.worker_watch_started.set()
        if self.worker_fails:
            await asyncio.sleep(0)
            raise RuntimeWorkerError("离线 worker 故障。")
        try:
            await self.worker_watch_release.wait()
        except asyncio.CancelledError:
            self.worker_watch_cancelled = True
            raise

    async def stop(self) -> None:
        self.stop_calls += 1


class _LifecycleStdioServer:
    def __init__(self, runtime: _LifecycleRuntimeDouble, *, return_normally: bool) -> None:
        self._runtime = runtime
        self._return_normally = return_normally
        self._release = asyncio.Event()
        self.run_calls = 0
        self.started = False
        self.cancelled = False

    async def run_stdio_async(self) -> None:
        self.run_calls += 1
        self.started = True
        await self._runtime.worker_watch_started.wait()
        if self._return_normally:
            return
        try:
            await self._release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pause_kind", "expected_state"),
    (
        ("risk", TaskState.PAUSED_RISK),
        ("login", TaskState.PAUSED_LOGIN),
    ),
)
async def test_runtime_persists_platform_pause_and_blocks_all_followup_page_calls(
    tmp_path: Path,
    pause_kind: str,
    expected_state: TaskState,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    if pause_kind == "risk":
        page = ScriptedPage(
            final_url=SEARCH_PAGE_URL,
            responses=(
                ResponseScript(
                    SEARCH_API_URL,
                    payload={"ret": ["FAIL_SYS_USER_VALIDATE::请验证"]},
                ),
            ),
            dom_payload=_dom_search_payload(),
        )
    else:
        page = ScriptedPage(
            final_url="https://passport.goofish.com/mini_login.htm",
            document_status=200,
        )
    session = ScriptedPageSession((page,))
    connections = RecordingConnectionFactory()
    runtime = create_runtime(config, dependencies=_runtime_dependencies(session, connections))
    observer = initialize_database(config.paths.database_path)
    await runtime.start()
    try:
        first_job = await _start_research(runtime)
        await _wait_until(
            lambda: (
                observer.execute(
                    "SELECT state FROM research_job WHERE job_id = ?",
                    (first_job,),
                ).fetchone()["state"]
                == expected_state.value
            )
        )

        risk_paused = bool(
            observer.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()["paused"]
        )
        login_paused = bool(
            observer.execute("SELECT login_paused FROM platform_gate WHERE singleton_id = 1").fetchone()["login_paused"]
        )
        assert (risk_paused, login_paused) == (
            pause_kind == "risk",
            pause_kind == "login",
        )
        assert session.calls == 1
        assert page.discarded is True
        assert page.borrow_closed is True

        second_job = await _start_research(runtime, f"暂停后-{pause_kind}-新任务")
        await asyncio.sleep(0.05)

        assert session.calls == 1
        second_state = observer.execute(
            "SELECT state FROM research_job WHERE job_id = ?",
            (second_job,),
        ).fetchone()["state"]
        assert second_state == TaskState.QUEUED.value
        assert observer.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 1
    finally:
        await runtime.stop()
        observer.close()


@pytest.mark.asyncio
async def test_runtime_stdio_normal_exit_cancels_worker_watch_and_stops_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _LifecycleRuntimeDouble(worker_fails=False)
    server = _LifecycleStdioServer(runtime, return_normally=True)

    def create_server(_service: AssistantService) -> _LifecycleStdioServer:
        return server

    monkeypatch.setattr(mcp_server_module, "create_mcp_server", create_server)

    await mcp_server_module.run_runtime_stdio_async(cast(AssistantRuntime, runtime))

    assert runtime.start_calls == 1
    assert runtime.wait_failed_calls == 1
    assert runtime.worker_watch_cancelled is True
    assert runtime.stop_calls == 1
    assert server.run_calls == 1
    assert server.started is True
    assert server.cancelled is False


@pytest.mark.asyncio
async def test_runtime_stdio_worker_failure_cancels_stdio_and_stops_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _LifecycleRuntimeDouble(worker_fails=True)
    server = _LifecycleStdioServer(runtime, return_normally=False)

    def create_server(_service: AssistantService) -> _LifecycleStdioServer:
        return server

    monkeypatch.setattr(mcp_server_module, "create_mcp_server", create_server)

    with pytest.raises(RuntimeWorkerError):
        await mcp_server_module.run_runtime_stdio_async(cast(AssistantRuntime, runtime))

    assert runtime.start_calls == 1
    assert runtime.wait_failed_calls == 1
    assert runtime.stop_calls == 1
    assert server.run_calls == 1
    assert server.started is True
    assert server.cancelled is True


@pytest.mark.asyncio
async def test_default_runtime_advances_mcp_job_across_independent_connections_with_one_budget(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    page = _empty_search_page()
    page_session = ScriptedPageSession((page,))
    connection_factory = RecordingConnectionFactory()
    runtime = create_runtime(
        config,
        dependencies=_runtime_dependencies(page_session, connection_factory),
    )
    observer: sqlite3.Connection | None = None
    await runtime.start()
    try:
        job_id = await _start_research(runtime)
        observer = initialize_database(config.paths.database_path)
        await _wait_until(
            lambda: (
                observer.execute(
                    "SELECT count(*) FROM search_page page JOIN query_variant query ON query.query_id = page.query_id "
                    "WHERE query.job_id = ?",
                    (job_id,),
                ).fetchone()[0]
                == 1
            )
        )

        assert len(connection_factory.connections) == 2
        assert connection_factory.connections[0] is not connection_factory.connections[1]
        assert connection_factory.paths == [config.paths.database_path, config.paths.database_path]
        assert page_session.calls == 1
        assert page.goto_calls[0][0] == SEARCH_PAGE_URL
        assert (
            observer.execute(
                "SELECT count(*) FROM budget_event WHERE job_id = ? AND navigation_kind = 'search'",
                (job_id,),
            ).fetchone()[0]
            == 1
        )
        assert (
            observer.execute(
                "SELECT outcome FROM budget_event WHERE job_id = ? AND navigation_kind = 'search'",
                (job_id,),
            ).fetchone()[0]
            == "completed"
        )
        job = ResearchRepository(observer).get_job(job_id)
        assert job is not None and job.state is not TaskState.QUEUED
    finally:
        await runtime.stop()
        if observer is not None:
            observer.close()


@pytest.mark.asyncio
async def test_runtime_activity_preserves_search_continuity_during_budget_wait(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    runtime = create_runtime(
        config,
        dependencies=_runtime_dependencies(ScriptedPageSession(()), RecordingConnectionFactory()),
    )
    try:
        job_id = await _start_research(runtime)
        connection = cast(sqlite3.Connection, runtime.__dict__["_service_connection"])
        connection.execute(
            """
            UPDATE research_job
            SET state = 'waiting_budget', blocked_from_state = 'collecting_search',
                resume_at = '2030-01-02T03:04:05.000Z'
            WHERE job_id = ?
            """,
            (job_id,),
        )

        search_wait = runtime.companion_activity()
        assert search_wait.waiting_search_jobs == 1
        assert search_wait.all_jobs_waiting_budget is True
        assert search_wait.can_release_waiting_platform is False

        connection.execute(
            "UPDATE research_job SET blocked_from_state = 'collecting_details' WHERE job_id = ?",
            (job_id,),
        )
        detail_wait = runtime.companion_activity()
        assert detail_wait.waiting_search_jobs == 0
        assert detail_wait.can_release_waiting_platform is True
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_runtime_wires_detail_platform_into_both_enrichers(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    runtime = create_runtime(
        config,
        dependencies=_runtime_dependencies(ScriptedPageSession(()), RecordingConnectionFactory()),
    )
    try:
        platform = runtime.__dict__["_platform"]
        service_enricher = runtime.service.__dict__["_enrichment_submitter"]
        pipeline = runtime.__dict__["_worker"].__dict__["_step_runner"]
        worker_enricher = pipeline.__dict__["_enricher"]

        assert service_enricher.__dict__["_detail_platform"] is platform
        assert worker_enricher.__dict__["_detail_platform"] is platform
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_concurrent_start_and_jobs_keep_one_worker_one_platform_call_and_no_double_budget(
    tmp_path: Path,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    blocking_page = _empty_search_page(block_navigation=True)
    session = ScriptedPageSession((blocking_page,))
    connections = RecordingConnectionFactory()
    runtime = create_runtime(config, dependencies=_runtime_dependencies(session, connections))
    observer = initialize_database(config.paths.database_path)
    baseline_tasks = set(asyncio.all_tasks())
    try:
        await asyncio.gather(runtime.start(), runtime.start())
        first_job = await _start_research(runtime, ORIGINAL_KEYWORD)
        second_job = await _start_research(runtime, "第二个离线关键词")
        await asyncio.wait_for(blocking_page.started.wait(), timeout=2)

        assert runtime.is_running is True
        assert session.calls == 1
        assert session.active_calls == session.max_active_calls == 1
        assert observer.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 1
        event = observer.execute("SELECT job_id, outcome FROM budget_event").fetchone()
        assert event is not None
        assert str(event["job_id"]) in {first_job, second_job}
        assert str(event["outcome"]) == "platform_called"

        await asyncio.gather(runtime.stop(), runtime.stop())
        assert blocking_page.cancelled is True
        assert blocking_page.borrow_closed is True
        assert blocking_page.listeners == []
        assert session.active_calls == 0
        assert runtime.is_running is False
        await asyncio.sleep(0)
        leaked = [task for task in asyncio.all_tasks() if task not in baseline_tasks and not task.done()]
        assert leaked == []
        assert observer.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 1
    finally:
        blocking_page.release.set()
        await runtime.stop()
        observer.close()


@pytest.mark.asyncio
async def test_idle_runtime_stop_is_idempotent_and_closes_connections_lease_and_tasks(
    tmp_path: Path,
) -> None:
    config: AppConfig = load_config({"LOCALAPPDATA": str(tmp_path)})
    session = ScriptedPageSession(())
    connections = RecordingConnectionFactory()
    runtime = create_runtime(config, dependencies=_runtime_dependencies(session, connections))
    observer = initialize_database(config.paths.database_path)
    baseline_tasks = set(asyncio.all_tasks())
    try:
        await runtime.start()
        await _wait_until(lambda: observer.execute("SELECT count(*) FROM worker_lease").fetchone()[0] == 1)
        await runtime.stop()
        await runtime.stop()

        assert runtime.is_running is False
        lease = observer.execute("SELECT heartbeat_at, expires_at FROM worker_lease").fetchone()
        assert lease is not None
        assert lease["heartbeat_at"] == lease["expires_at"]
        assert observer.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None
        for connection in connections.connections:
            with pytest.raises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
        await asyncio.sleep(0)
        leaked = [task for task in asyncio.all_tasks() if task not in baseline_tasks and not task.done()]
        assert leaked == []
    finally:
        await runtime.stop()
        observer.close()


@pytest.mark.asyncio
async def test_idle_runtime_stop_checkpoints_wal_for_readonly_doctor(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    runtime = create_runtime(
        config,
        dependencies=_runtime_dependencies(ScriptedPageSession(()), RecordingConnectionFactory()),
    )

    await runtime.start()
    await runtime.service.registry.invoke("xianyu_get_status", {})
    await runtime.stop()

    wal_path = config.paths.database_path.with_name(f"{config.paths.database_path.name}-wal")
    assert not wal_path.exists() or wal_path.stat().st_size == 0
    diagnosis = diagnose_database(config.paths.database_path)
    assert diagnosis.active_operation is False
    assert diagnosis.inflight_budget_count == 0


@pytest.mark.asyncio
async def test_runtime_stop_preserves_active_reader_when_wal_checkpoint_is_busy(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    runtime = create_runtime(
        config,
        dependencies=_runtime_dependencies(ScriptedPageSession(()), RecordingConnectionFactory()),
    )
    observer = initialize_database(config.paths.database_path)
    observer.execute("BEGIN")
    assert observer.execute("SELECT count(*) FROM worker_lease").fetchone()[0] == 0

    await runtime.start()
    await asyncio.sleep(0.05)
    await runtime.stop()

    wal_path = config.paths.database_path.with_name(f"{config.paths.database_path.name}-wal")
    assert observer.execute("SELECT count(*) FROM worker_lease").fetchone()[0] == 0
    assert wal_path.is_file() and wal_path.stat().st_size > 0
    observer.execute("ROLLBACK")
    observer.close()

    assert not wal_path.exists() or wal_path.stat().st_size == 0
    assert diagnose_database(config.paths.database_path).active_operation is False


@pytest.mark.asyncio
async def test_runtime_stop_retries_platform_close_after_database_cleanup(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    platform = FailOnceClosePlatform()
    connections = RecordingConnectionFactory()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, ScriptedPageSession(())),
            platform=cast(RuntimePlatform, platform),
            image_fetcher=NoNetworkImageFetcher(),
            connection_factory=connections,
            clock=MutableClock(NOW),
            poll_interval_seconds=0.001,
        ),
    )

    await runtime.start()
    with pytest.raises(RuntimeError, match="首次关闭失败"):
        await runtime.stop()

    assert platform.close_calls == 1
    assert platform.closed is False
    for connection in connections.connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    await runtime.stop()
    await runtime.stop()

    assert platform.close_calls == 2
    assert platform.closed is True
    assert runtime.is_running is False


@pytest.mark.asyncio
async def test_runtime_retries_shutdown_before_closing_active_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    platform = TrackingClosePlatform()
    connections = RecordingConnectionFactory()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, ScriptedPageSession(())),
            platform=cast(RuntimePlatform, platform),
            image_fetcher=NoNetworkImageFetcher(),
            connection_factory=connections,
            clock=MutableClock(NOW),
            poll_interval_seconds=0.001,
        ),
    )
    original_begin_shutdown = runtime.service.begin_shutdown
    shutdown_calls = 0

    async def fail_once_before_shutdown() -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1
        if shutdown_calls == 1:
            raise RuntimeError("服务排空首次失败。")
        await original_begin_shutdown()

    monkeypatch.setattr(runtime.service, "begin_shutdown", fail_once_before_shutdown)
    await runtime.start()

    with pytest.raises(RuntimeError, match="服务排空首次失败"):
        await runtime.stop()

    assert platform.close_calls == 0
    assert shutdown_calls == 1
    assert all(connection.execute("SELECT 1").fetchone()[0] == 1 for connection in connections.connections)
    status = await runtime.service.registry.invoke("xianyu_get_status", {})
    assert isinstance(status, dict)

    await runtime.stop()
    await runtime.stop()

    assert shutdown_calls == 2
    assert platform.close_calls == 1
    for connection in connections.connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


@pytest.mark.asyncio
async def test_repeated_stop_cancellation_cannot_cancel_shared_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    platform = TrackingClosePlatform()
    connections = RecordingConnectionFactory()
    runtime = create_runtime(
        config,
        dependencies=RuntimeDependencies(
            page_session=cast(PageSession, ScriptedPageSession(())),
            platform=cast(RuntimePlatform, platform),
            image_fetcher=NoNetworkImageFetcher(),
            connection_factory=connections,
            clock=MutableClock(NOW),
            poll_interval_seconds=0.001,
        ),
    )
    original_begin_shutdown = runtime.service.begin_shutdown
    shutdown_started = asyncio.Event()
    release_shutdown = asyncio.Event()

    async def blocked_shutdown() -> None:
        shutdown_started.set()
        await release_shutdown.wait()
        await original_begin_shutdown()

    monkeypatch.setattr(runtime.service, "begin_shutdown", blocked_shutdown)
    await runtime.start()
    cancelled_stop = asyncio.create_task(runtime.stop())
    await shutdown_started.wait()
    concurrent_stop = asyncio.create_task(runtime.stop())
    await asyncio.sleep(0)

    cancelled_stop.cancel()
    await asyncio.sleep(0)
    cancelled_stop.cancel()
    await asyncio.sleep(0)

    assert cancelled_stop.done() is False
    assert concurrent_stop.done() is False
    assert platform.close_calls == 0
    assert all(connection.execute("SELECT 1").fetchone()[0] == 1 for connection in connections.connections)

    release_shutdown.set()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_stop
    await concurrent_stop

    assert platform.close_calls == 1
    for connection in connections.connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
