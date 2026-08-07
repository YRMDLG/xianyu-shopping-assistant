from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Final, Protocol, cast
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit

from xianyu_shopping_assistant.collector import ItemDetailCapture, SearchPageCapture
from xianyu_shopping_assistant.enrichment import SellerProfileCapture
from xianyu_shopping_assistant.logging import log_event
from xianyu_shopping_assistant.safety import (
    ChallengeMarker,
    NavigationResponse,
    ResponseEvidence,
    classify_risk,
    extract_known_business_codes,
    login_route_from_url,
)
from xianyu_shopping_assistant.search import SearchContinuityError, SearchPageContinuityProof
from xianyu_shopping_assistant.session import Page, Request, Response, detect_visible_challenge

_WEB_HOST: Final = "www.goofish.com"
_API_HOST: Final = "h5api.m.goofish.com"
_SEARCH_PATH: Final = "/search"
_DETAIL_PATH: Final = "/item"
_SELLER_PATH: Final = "/personal"
_SEARCH_API_PATH: Final = "/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/"
_DETAIL_API_PATH: Final = "/h5/mtop.taobao.idle.pc.detail/1.0/"
_SELLER_API_PATH: Final = "/h5/mtop.idle.web.user.page.head/1.0/"
_MAX_PLATFORM_JSON_BYTES: Final = 8 * 1024 * 1024
_MAX_REQUEST_IDENTITY_BYTES: Final = 64 * 1024
_NATURAL_RESPONSE_WAIT_SECONDS: Final = 10.0
_CHALLENGE_POLL_SECONDS: Final = 0.05
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SELLER_PROFILE_EVIDENCE_KEYS: Final = frozenset(
    {
        "nick",
        "displayName",
        "display_name",
        "uniqueName",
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
_NEXT_PAGE_SELECTOR: Final = (
    "button[class*='search-pagination-arrow-container']:has([class*='search-pagination-arrow-right']):not([disabled])"
)
_NEXT_PAGE_ACTIVATION_SCRIPT: Final = "(button) => button.click()"

_SEARCH_DOM_SCRIPT: Final = r"""
({ expectedPage }) => {
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  const bounded = (value, maxLength) => Array.from(clean(value)).slice(0, maxLength).join('');
  const cards = Array.from(document.querySelectorAll('a[href*="/item?id="]')).slice(0, 200);
  const items = cards.map((card) => {
    const href = card.href || card.getAttribute('href') || '';
    let itemId = '';
    try { itemId = new URL(href, location.href).searchParams.get('id') || ''; } catch (_) {}
    const priceRoot = card.querySelector('[class*="price-wrap"]');
    const price = clean(
      (priceRoot?.querySelector('[class*="number"]')?.textContent || '')
      + (priceRoot?.querySelector('[class*="decimal"]')?.textContent || '')
    );
    const originalNode = card.querySelector(
      '[class*="price-desc"] [title], [class*="price-desc"] [style*="line-through"]'
    );
    const image = card.querySelector('img[src]');
    const briefNode = card.querySelector(
      '[class*="row2-wrap"], [class*="item-desc"], [class*="item-description"]'
    );
    const description = bounded(briefNode?.innerText, 300);
    return {
      item_id: itemId,
      title: clean(card.querySelector('[class*="row1-wrap-title"], [class*="main-title"]')?.textContent),
      price: price,
      original_price: clean(originalNode?.getAttribute('title') || originalNode?.textContent),
      region: clean(card.querySelector('[class*="row4-wrap-seller"] [class*="seller-text"]')?.textContent),
      thumbnail_url: image?.src || null,
      description: description || null,
      url: href,
    };
  }).filter((item) => item.item_id && item.title);
  const active = document.querySelector(
    '[aria-current="page"], [class*="pagination"] [class*="active"], '
    + '[class*="pagination"] [class*="current"]'
  );
  const pageNumber = Number.parseInt(clean(active?.textContent), 10);
  const next = document.querySelector(
    'button[class*="search-pagination-arrow-container"]:has([class*="search-pagination-arrow-right"])'
  );
  const countNode = document.querySelector('[class*="search-result"] [class*="total"]');
  const countMatch = clean(countNode?.textContent).match(/\d+/);
  const empty = Boolean(document.querySelector(
    '[class*="search-empty"], [class*="empty-container"], [data-testid="search-empty"]'
  ));
  return {
    items,
    current_page: Number.isInteger(pageNumber) && pageNumber > 0 ? pageNumber : expectedPage === 1 ? 1 : null,
    next_page_available: Boolean(next && !next.disabled),
    platform_item_count: countMatch ? Number.parseInt(countMatch[0], 10) : null,
    empty: empty && items.length === 0,
  };
}
"""

_DETAIL_DOM_SCRIPT: Final = r"""
({ expectedItemId }) => {
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  const identifier = (value) => {
    const text = clean(value);
    return /^[A-Za-z0-9_-]{1,128}$/.test(text) ? text : '';
  };
  const collectStructuredIds = () => {
    const found = new Set();
    const scripts = Array.from(document.querySelectorAll(
      'script[type="application/ld+json"], script#__NEXT_DATA__, script[type="application/json"][data-page]'
    )).slice(0, 16);
    for (const script of scripts) {
      let value;
      try { value = JSON.parse(script.textContent || ''); } catch (_) { continue; }
      const candidates = [
        value?.data?.itemDO,
        value?.data?.item,
        value?.itemDO,
        value?.item,
        value?.props?.pageProps?.data?.itemDO,
        value?.props?.pageProps?.data?.item,
        value?.props?.pageProps?.itemDO,
        value?.props?.pageProps?.item,
      ];
      for (const node of candidates) {
        if (node === null || typeof node !== 'object' || Array.isArray(node)) continue;
        for (const key of ['itemId', 'item_id']) {
          if (!(key in node)) continue;
          const id = identifier(node[key]);
          if (!id) return null;
          found.add(id);
        }
      }
    }
    return found;
  };
  const cents = (value) => {
    const matched = clean(value).replace(/[¥￥,]/g, '').match(/\d+(?:\.\d{1,2})?/);
    return matched ? Math.round(Number.parseFloat(matched[0]) * 100) : null;
  };
  const root = document.querySelector(
    '[class*="item-detail"], [class*="detail-container"], main'
  );
  if (!root) return null;
  const primaryIds = new Set();
  const rawRootId = root.getAttribute('data-item-id') || root.getAttribute('data-itemid');
  if (rawRootId) {
    const rootId = identifier(rawRootId);
    if (!rootId) return null;
    primaryIds.add(rootId);
  }
  const canonical = document.querySelector('link[rel="canonical"][href]');
  if (canonical) {
    try {
      const url = new URL(canonical.href);
      const ids = url.searchParams.getAll('id');
      if (
        url.protocol !== 'https:' || url.hostname !== 'www.goofish.com'
        || url.username || url.password || (url.port && url.port !== '443') || url.hash
        || !['/item', '/item/'].includes(url.pathname) || ids.length !== 1
      ) return null;
      const id = identifier(ids[0]);
      if (!id) return null;
      primaryIds.add(id);
    } catch (_) { return null; }
  }
  let identityIds = primaryIds;
  if (identityIds.size === 0) {
    identityIds = collectStructuredIds();
    if (identityIds === null) return null;
  }
  if (identityIds.size !== 1) return null;
  const [pageItemId] = identityIds;
  if (pageItemId !== expectedItemId) return null;
  const title = clean(root.querySelector('h1, [class*="item-title"], [class*="main-title"]')?.textContent);
  const description = clean(root.querySelector('[class*="desc"], [class*="description"]')?.textContent);
  const priceText = clean(root.querySelector('[class*="price"]')?.textContent);
  if (!title && !description && !priceText) return null;
  const sellerLink = root.querySelector('a[href*="/personal?userId="]');
  let sellerId = '';
  try { sellerId = new URL(sellerLink?.href || '', document.baseURI).searchParams.get('userId') || ''; } catch (_) {}
  const availabilityStatus = (() => {
    const availableStatusTexts = new Set(['在售', '售卖中']);
    const unavailableStatusTexts = new Set(['已售出', '已下架', '交易成功', '已删除']);
    const secondaryContentSelector = (
      '[class*="recommend"], [class*="related"], [class*="guess"], [data-testid="recommendation"]'
    );
    const statusSelectors = [
      '[data-testid="item-status"]',
      '[data-testid="sale-status"]',
      '[data-item-status]',
      '[class*="item-status"]',
      '[class*="sale-status"]',
    ];
    const statusTexts = new Set(statusSelectors
      .flatMap((selector) => Array.from(root.querySelectorAll(selector)))
      .filter((node) => !node.closest(secondaryContentSelector))
      .map((node) => clean(node.textContent))
      .filter(Boolean));
    const hasAvailableStatus = Array.from(statusTexts).some((text) => availableStatusTexts.has(text));
    const hasUnavailableStatus = Array.from(statusTexts).some((text) => unavailableStatusTexts.has(text));
    if (hasAvailableStatus && hasUnavailableStatus) return 'unknown';
    if (hasUnavailableStatus) return 'unavailable';
    if (hasAvailableStatus) return 'available';

    const exactCtaTexts = new Set(['我想要', '立即购买']);
    const isDisabledAction = (node) => Boolean(
      ('disabled' in node && node.disabled)
      || node.matches(':disabled, [disabled], [aria-disabled="true"], [data-disabled="true"]')
      || node.closest('fieldset:disabled, [aria-disabled="true"], [data-disabled="true"]')
    );
    const isVisibleAction = (node) => {
      if (!node.isConnected || node.hidden || node.getClientRects().length === 0) return false;
      const style = window.getComputedStyle(node);
      return style.display !== 'none' && style.visibility !== 'hidden';
    };
    const actionNodes = Array.from(root.querySelectorAll('button, a[href], [role="button"]')).slice(0, 100);
    const hasEnabledExactCta = actionNodes.some((node) => (
      exactCtaTexts.has(clean(node.textContent))
      && !node.closest(secondaryContentSelector)
      && !isDisabledAction(node)
      && isVisibleAction(node)
    ));
    return hasEnabledExactCta ? 'available' : 'unknown';
  })();
  const gallerySelectors = [
    '[data-testid="item-gallery"]',
    '[data-testid="image-gallery"]',
    '[class*="item-gallery"]',
    '[class*="detail-gallery"]',
    '[class*="image-gallery"]',
    '[class*="item-image-list"]',
    '[class*="detail-image-list"]',
    '[class*="image-viewer"]',
  ];
  const galleryRoots = gallerySelectors
    .flatMap((selector) => Array.from(root.querySelectorAll(selector)))
    .slice(0, 8);
  const imageNodes = galleryRoots.flatMap((galleryRoot) =>
    Array.from(galleryRoot.querySelectorAll('img[src], img[data-src]'))
  );
  const allowedImageHosts = new Set(['gw.alicdn.com', 'img.alicdn.com', 'g-search1.alicdn.com']);
  const safeImageUrl = (value) => {
    try {
      const url = new URL(value, document.baseURI);
      return url.protocol === 'https:' && allowedImageHosts.has(url.hostname.toLowerCase())
        && !url.username && !url.password && (!url.port || url.port === '443')
        && Boolean(url.pathname) && !url.hash;
    } catch (_) { return false; }
  };
  const imageUrls = Array.from(new Set(imageNodes
    .filter((node) => !node.closest(
      '[class*="avatar"], [class*="seller"], [class*="recommend"], '
      + '[class*="related"], [class*="guess"]'
    ))
    .map((node) => node.currentSrc || node.src || node.getAttribute('data-src') || '')
    .filter((url) => safeImageUrl(url))))
    .slice(0, 30);
  return {
    item_id: pageItemId,
    title: title || null,
    description: description || null,
    price_cents: cents(priceText),
    original_price_cents: cents(root.querySelector('[class*="original-price"]')?.textContent),
    condition_text: clean(root.querySelector('[class*="condition"]')?.textContent) || null,
    published_at: clean(root.querySelector('time, [class*="publish-time"]')?.textContent) || null,
    availability_status: availabilityStatus,
    interaction_metrics: {},
    image_urls: imageUrls,
    seller: sellerId ? {
      seller_id: sellerId,
      display_name: clean(sellerLink?.textContent) || null,
      public_metrics: {},
    } : null,
  };
}
"""

_SELLER_DOM_SCRIPT: Final = r"""
({ expectedSellerId }) => {
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  const identifier = (value) => {
    const text = clean(value);
    return /^[A-Za-z0-9_-]{1,128}$/.test(text) ? text : '';
  };
  const collectStructuredIds = () => {
    const found = new Set();
    const scripts = Array.from(document.querySelectorAll(
      'script[type="application/ld+json"], script#__NEXT_DATA__, script[type="application/json"][data-page]'
    )).slice(0, 16);
    for (const script of scripts) {
      let value;
      try { value = JSON.parse(script.textContent || ''); } catch (_) { continue; }
      const candidates = [
        value?.data?.module?.base,
        value?.data?.userDO,
        value?.data?.user,
        value?.data?.sellerDO,
        value?.data?.seller,
        value?.props?.pageProps?.data?.module?.base,
        value?.props?.pageProps?.data?.userDO,
        value?.props?.pageProps?.data?.user,
      ];
      for (const node of candidates) {
        if (node === null || typeof node !== 'object' || Array.isArray(node)) continue;
        for (const key of ['sellerId', 'seller_id', 'userId', 'user_id']) {
          if (!(key in node)) continue;
          const id = identifier(node[key]);
          if (!id) return null;
          found.add(id);
        }
      }
    }
    return found;
  };
  const root = document.querySelector(
    '[class*="personal-header"], [class*="user-header"], [class*="profile-header"], main'
  );
  if (!root) return null;
  const primaryIds = new Set();
  const rawRootId = root.getAttribute('data-seller-id') || root.getAttribute('data-sellerid')
    || root.getAttribute('data-user-id') || root.getAttribute('data-userid');
  if (rawRootId) {
    const rootId = identifier(rawRootId);
    if (!rootId) return null;
    primaryIds.add(rootId);
  }
  const canonical = document.querySelector('link[rel="canonical"][href]');
  if (canonical) {
    try {
      const url = new URL(canonical.href);
      const ids = url.searchParams.getAll('userId');
      if (
        url.protocol !== 'https:' || url.hostname !== 'www.goofish.com'
        || url.username || url.password || (url.port && url.port !== '443') || url.hash
        || !['/personal', '/personal/'].includes(url.pathname) || ids.length !== 1
      ) return null;
      const id = identifier(ids[0]);
      if (!id) return null;
      primaryIds.add(id);
    } catch (_) { return null; }
  }
  let identityIds = primaryIds;
  if (identityIds.size === 0) {
    identityIds = collectStructuredIds();
    if (identityIds === null) return null;
  }
  if (identityIds.size !== 1) return null;
  const [pageSellerId] = identityIds;
  if (pageSellerId !== expectedSellerId) return null;
  const displayName = clean(root.querySelector(
    '[class*="user-name"], [class*="nick"], h1'
  )?.textContent);
  if (!displayName) return null;
  return { seller_id: pageSellerId, display_name: displayName, public_metrics: {} };
}
"""


class PlatformError(RuntimeError):
    """表示公开网页适配器无法形成安全、结构化结果。"""


class PlatformInputError(PlatformError, ValueError):
    """表示平台适配器输入不符合固定只读边界。"""


class PlatformIdentityError(PlatformError):
    """表示页面最终地址没有绑定到请求中的关键词或公开 ID。"""


class PlatformContinuityError(PlatformError, SearchContinuityError):
    """表示搜索页面上下文无法证明与持久分页连续。"""


class PageSession(Protocol):
    """外层已经完成预算授权后，串行借用认证页面的窄端口。"""

    async def run_authenticated[T](
        self,
        operation: Callable[[Page], Awaitable[T]],
        *,
        discard_when: Callable[[T], bool] | None = None,
    ) -> T: ...


class GoofishPagePlatform:
    """仅导航公开网页并捕捉页面自然响应及受控 DOM 降级证据。"""

    def __init__(self, page_session: PageSession) -> None:
        self._page_session = page_session
        self._operation_lock = asyncio.Lock()
        self._search_keyword: str | None = None
        self._search_page_number = 0
        self._search_cursor: str | None = None
        self._search_page_identity: int | None = None

    async def fetch_search_page(
        self,
        *,
        keyword: str,
        page_number: int,
        cursor: str | None,
        continuity_proofs: tuple[SearchPageContinuityProof, ...] = (),
    ) -> NavigationResponse[SearchPageCapture]:
        """首次打开关键词页，之后每次授权只点击一次下一页。"""
        normalized_keyword = _validate_keyword(keyword)
        if type(page_number) is not int or not 1 <= page_number <= 200:
            raise PlatformInputError("搜索页码必须在 1 到 200 之间。")
        if cursor is not None and not 1 <= len(cursor) <= 512:
            raise PlatformInputError("搜索游标无效。")
        proofs = _validate_search_continuity_proofs(
            continuity_proofs,
            requested_page_number=page_number,
            requested_cursor=cursor,
        )
        in_memory_predecessor = (
            self._search_keyword == normalized_keyword
            and self._search_page_number == page_number - 1
            and self._search_cursor == cursor
        )
        if page_number > 1 and not in_memory_predecessor and not proofs:
            raise PlatformContinuityError("搜索页面上下文已丢失，禁止暗中重放或跳页。")

        async with self._operation_lock:
            target_url = f"https://{_WEB_HOST}{_SEARCH_PATH}?{urlencode({'q': normalized_keyword})}"
            page_identity: int | None = None

            async def operation(page: Page) -> NavigationResponse[SearchPageCapture]:
                nonlocal page_identity
                page_identity = id(page)
                continuity_page_number: int | None = None
                if page_number == 1:
                    document, response, payload, dom, visible_challenge = await self._goto_capture(
                        page,
                        target_url=target_url,
                        api_path=_SEARCH_API_PATH,
                        dom_script=_SEARCH_DOM_SCRIPT,
                        dom_argument={"expectedPage": page_number},
                        response_identity=_is_search_payload,
                        request_identity=lambda candidate: _search_request_matches(
                            candidate,
                            keyword=normalized_keyword,
                            page_number=page_number,
                            cursor=cursor,
                        ),
                    )
                elif (
                    self._search_keyword == normalized_keyword
                    and self._search_page_number == page_number - 1
                    and self._search_cursor == cursor
                    and self._search_page_identity == page_identity
                ):
                    document, response, payload, dom, visible_challenge = await self._next_search_capture(
                        page,
                        dom_argument={"expectedPage": page_number},
                        request_identity=lambda candidate: _search_request_matches(
                            candidate,
                            keyword=normalized_keyword,
                            page_number=page_number,
                            cursor=cursor,
                        ),
                    )
                else:
                    proof = self._next_search_recovery_proof(
                        normalized_keyword,
                        proofs,
                        page_identity=page_identity,
                    )
                    continuity_page_number = proof.page_number
                    if proof.page_number == 1:
                        document, response, payload, dom, visible_challenge = await self._goto_capture(
                            page,
                            target_url=target_url,
                            api_path=_SEARCH_API_PATH,
                            dom_script=_SEARCH_DOM_SCRIPT,
                            dom_argument={"expectedPage": proof.page_number},
                            response_identity=_is_search_payload,
                            request_identity=lambda candidate: _search_request_matches(
                                candidate,
                                keyword=normalized_keyword,
                                page_number=proof.page_number,
                                cursor=proof.cursor_in,
                            ),
                        )
                    else:
                        document, response, payload, dom, visible_challenge = await self._next_search_capture(
                            page,
                            dom_argument={"expectedPage": proof.page_number},
                            request_identity=lambda candidate: _search_request_matches(
                                candidate,
                                keyword=normalized_keyword,
                                page_number=proof.page_number,
                                cursor=proof.cursor_in,
                            ),
                        )
                evidence = await _build_evidence(
                    page,
                    document=document,
                    response=response,
                    payload=payload,
                    visible_challenge=visible_challenge,
                )
                if classify_risk(evidence) is None:
                    _validate_search_final_url(page.url, normalized_keyword)
                else:
                    payload = None
                    dom = None
                return NavigationResponse(
                    value=SearchPageCapture(
                        network_payload=payload,
                        dom_payload=dom,
                        continuity_page_number=continuity_page_number,
                    ),
                    evidence=evidence,
                )

            result = await self._page_session.run_authenticated(
                operation,
                discard_when=_navigation_has_risk,
            )
            if classify_risk(result.evidence) is None:
                captured_page_number = result.value.continuity_page_number or page_number
                self._search_keyword = normalized_keyword
                self._search_page_number = captured_page_number
                self._search_cursor = _next_cursor(result.value.network_payload, result.value.dom_payload)
                self._search_page_identity = page_identity
            return result

    def _next_search_recovery_proof(
        self,
        keyword: str,
        proofs: tuple[SearchPageContinuityProof, ...],
        *,
        page_identity: int,
    ) -> SearchPageContinuityProof:
        if not proofs:
            raise PlatformContinuityError("专用页面已经重建，且缺少已持久化的连续性证明。")
        if (
            self._search_keyword == keyword
            and self._search_page_identity == page_identity
            and 1 <= self._search_page_number < len(proofs)
        ):
            current = proofs[self._search_page_number - 1]
            if self._search_cursor == current.cursor_out:
                return proofs[self._search_page_number]
        return proofs[0]

    async def fetch_item_detail(
        self,
        *,
        item_id: str,
    ) -> NavigationResponse[ItemDetailCapture]:
        """打开一个已由搜索结果约束的公开商品详情页。"""
        normalized_id = _validate_identifier(item_id, "商品 ID")
        target_url = f"https://{_WEB_HOST}{_DETAIL_PATH}?{urlencode({'id': normalized_id})}"
        async with self._operation_lock:

            async def operation(page: Page) -> NavigationResponse[ItemDetailCapture]:
                document, response, payload, dom, visible_challenge = await self._goto_capture(
                    page,
                    target_url=target_url,
                    api_path=_DETAIL_API_PATH,
                    dom_script=_DETAIL_DOM_SCRIPT,
                    dom_argument={"expectedItemId": normalized_id},
                    response_identity=lambda payload: _detail_payload_matches_identifier(payload, normalized_id),
                    request_identity=lambda candidate: _id_request_matches(
                        candidate,
                        normalized_id,
                        keys=frozenset({"itemId", "item_id"}),
                    ),
                )
                evidence = await _build_evidence(
                    page,
                    document=document,
                    response=response,
                    payload=payload,
                    visible_challenge=visible_challenge,
                )
                if classify_risk(evidence) is None:
                    _validate_id_final_url(page.url, path=_DETAIL_PATH, key="id", expected=normalized_id)
                else:
                    payload = None
                    dom = None
                return NavigationResponse(
                    value=ItemDetailCapture(network_payload=payload, dom_payload=dom),
                    evidence=evidence,
                )

            try:
                return await self._page_session.run_authenticated(
                    operation,
                    discard_when=_navigation_has_risk,
                )
            finally:
                self._clear_search_context()

    async def fetch_seller_profile(
        self,
        seller_id: str,
    ) -> NavigationResponse[SellerProfileCapture]:
        """只打开卖家公开主页首屏，不滚动或遍历历史内容。"""
        normalized_id = _validate_identifier(seller_id, "卖家 ID")
        target_url = f"https://{_WEB_HOST}{_SELLER_PATH}?{urlencode({'userId': normalized_id})}"
        async with self._operation_lock:

            async def operation(page: Page) -> NavigationResponse[SellerProfileCapture]:
                document, response, payload, dom, visible_challenge = await self._goto_capture(
                    page,
                    target_url=target_url,
                    api_path=_SELLER_API_PATH,
                    dom_script=_SELLER_DOM_SCRIPT,
                    dom_argument={"expectedSellerId": normalized_id},
                    response_identity=lambda payload: _seller_payload_matches_identifier(payload, normalized_id),
                    request_identity=lambda candidate: _id_request_matches(
                        candidate,
                        normalized_id,
                        keys=frozenset({"sellerId", "seller_id", "userId", "user_id"}),
                    ),
                )
                evidence = await _build_evidence(
                    page,
                    document=document,
                    response=response,
                    payload=payload,
                    visible_challenge=visible_challenge,
                )
                if classify_risk(evidence) is None:
                    _validate_id_final_url(page.url, path=_SELLER_PATH, key="userId", expected=normalized_id)
                else:
                    payload = None
                    dom = None
                return NavigationResponse(
                    value=SellerProfileCapture(
                        final_url=page.url,
                        network_payload=payload,
                        dom_payload=dom,
                    ),
                    evidence=evidence,
                )

            try:
                return await self._page_session.run_authenticated(
                    operation,
                    discard_when=_navigation_has_risk,
                )
            finally:
                self._clear_search_context()

    async def aclose(self) -> None:
        """关闭生产页面会话；离线端口没有关闭能力时保持幂等。"""
        close = getattr(self._page_session, "aclose", None)
        if callable(close):
            await cast(Callable[[], Awaitable[None]], close)()

    async def release_idle_page(self) -> None:
        """在预算等待期间释放页面会话，并丢弃只属于旧页面的连续性缓存。"""
        async with self._operation_lock:
            self._clear_search_context()
            release = getattr(self._page_session, "release_idle_page", None)
            if callable(release):
                await cast(Callable[[], Awaitable[None]], release)()

    def _clear_search_context(self) -> None:
        self._search_keyword = None
        self._search_page_number = 0
        self._search_cursor = None
        self._search_page_identity = None

    async def _goto_capture(
        self,
        page: Page,
        *,
        target_url: str,
        api_path: str,
        dom_script: str,
        dom_argument: Mapping[str, object],
        response_identity: Callable[[object], bool],
        request_identity: Callable[[Request], bool],
    ) -> tuple[Response | None, Response | None, object | None, object | None, ChallengeMarker | None]:
        responses: list[Response] = []
        risk_responses: list[Response] = []
        payload_cache: dict[int, object | None] = {}
        document_risks: list[Response] = []
        response_seen = asyncio.Event()
        page_risk_seen = asyncio.Event()
        visible_challenges: list[ChallengeMarker] = []
        action_target_requests: set[int] = set()
        identity_requests: set[int] = set()
        action_started = False

        def observe_request(request: Request) -> None:
            if not action_started or not _is_target_api_request(request, api_path=api_path):
                return
            request_id = id(request)
            action_target_requests.add(request_id)
            if request_identity(request):
                identity_requests.add(request_id)

        def observe(response: Response) -> None:
            if not action_started:
                return
            if _is_target_document_risk(response, page=page):
                document_risks.append(response)
                page_risk_seen.set()
            elif (
                _is_target_api_response(response, page=page, api_path=api_path)
                and id(response.request) in action_target_requests
            ):
                risk_responses.append(response)
                if id(response.request) in identity_requests:
                    responses.append(response)
                response_seen.set()

        page.on("request", observe_request)
        page.on("response", observe)
        challenge_task = asyncio.create_task(_monitor_visible_challenge(page, page_risk_seen, visible_challenges))
        try:
            action_started = True
            document = await page.goto(target_url, wait_until="domcontentloaded")
            risk_document = _first_risk_document(document_risks, document)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            response, payload, response_risk = await _wait_for_selected_response(
                page,
                response_seen=response_seen,
                page_risk_seen=page_risk_seen,
                responses=responses,
                risk_responses=risk_responses,
                payload_cache=payload_cache,
                identity=response_identity,
            )
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            visible_challenge = _first_visible_challenge(visible_challenges)
            if visible_challenge is not None:
                return document, None, None, None, visible_challenge
            if response_risk:
                return document, response, payload, None, None
            dom = await _read_dom_payload(page, dom_script, dom_argument)
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            visible_challenge = _first_visible_challenge(visible_challenges)
            if visible_challenge is not None:
                return document, None, None, None, visible_challenge
            final_response, final_payload, final_matched, final_risk = await _select_action_response(
                risk_responses,
                responses,
                response_identity,
                payload_cache,
            )
            if final_matched:
                response, payload = final_response, final_payload
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            visible_challenge = _first_visible_challenge(visible_challenges)
            if visible_challenge is not None:
                return document, None, None, None, visible_challenge
            if final_risk:
                return document, response, payload, None, None
            return document, response, payload, dom, None
        finally:
            await _cancel_task(challenge_task)
            page.remove_listener("request", observe_request)
            page.remove_listener("response", observe)

    async def _next_search_capture(
        self,
        page: Page,
        *,
        dom_argument: Mapping[str, object],
        request_identity: Callable[[Request], bool],
    ) -> tuple[Response | None, Response | None, object | None, object | None, ChallengeMarker | None]:
        responses: list[Response] = []
        risk_responses: list[Response] = []
        payload_cache: dict[int, object | None] = {}
        document_risks: list[Response] = []
        response_seen = asyncio.Event()
        page_risk_seen = asyncio.Event()
        visible_challenges: list[ChallengeMarker] = []
        action_target_requests: set[int] = set()
        identity_requests: set[int] = set()
        action_started = False
        stage = "next_button_lookup"

        def observe_request(request: Request) -> None:
            if not action_started or not _is_target_api_request(request, api_path=_SEARCH_API_PATH):
                return
            request_id = id(request)
            action_target_requests.add(request_id)
            if request_identity(request):
                identity_requests.add(request_id)

        def observe(response: Response) -> None:
            if not action_started:
                return
            if _is_target_document_risk(response, page=page):
                document_risks.append(response)
                page_risk_seen.set()
            elif (
                _is_target_api_response(
                    response,
                    page=page,
                    api_path=_SEARCH_API_PATH,
                )
                and id(response.request) in action_target_requests
            ):
                risk_responses.append(response)
                if id(response.request) in identity_requests:
                    responses.append(response)
                response_seen.set()

        page.on("request", observe_request)
        page.on("response", observe)
        challenge_task = asyncio.create_task(_monitor_visible_challenge(page, page_risk_seen, visible_challenges))
        try:
            next_buttons = page.locator(_NEXT_PAGE_SELECTOR)
            next_button_count = await next_buttons.count()
            if next_button_count != 1:
                raise PlatformContinuityError("搜索页缺少唯一可用的下一页按钮。")
            next_button = next_buttons.first
            stage = "next_button_preflight"
            if not await next_button.is_visible() or not await next_button.is_enabled():
                raise PlatformContinuityError("搜索页下一页按钮当前不可安全激活。")
            visible_challenge = await detect_visible_challenge(page)
            if visible_challenge is not None:
                visible_challenges.append(visible_challenge)
                page_risk_seen.set()
                return None, None, None, None, visible_challenge
            action_started = True
            stage = "next_button_activation"
            await next_button.evaluate(_NEXT_PAGE_ACTIVATION_SCRIPT)
            stage = "risk_after_click"
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            stage = "response_selection"
            response, payload, response_risk = await _wait_for_selected_response(
                page,
                response_seen=response_seen,
                page_risk_seen=page_risk_seen,
                responses=responses,
                risk_responses=risk_responses,
                payload_cache=payload_cache,
                identity=_is_search_payload,
            )
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            visible_challenge = _first_visible_challenge(visible_challenges)
            if visible_challenge is not None:
                return None, None, None, None, visible_challenge
            if response_risk:
                return None, response, payload, None, None
            stage = "dom_read"
            dom = await _read_dom_payload(page, _SEARCH_DOM_SCRIPT, dom_argument)
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            visible_challenge = _first_visible_challenge(visible_challenges)
            if visible_challenge is not None:
                return None, None, None, None, visible_challenge
            stage = "final_response_selection"
            final_response, final_payload, final_matched, final_risk = await _select_action_response(
                risk_responses,
                responses,
                _is_search_payload,
                payload_cache,
            )
            if final_matched:
                response, payload = final_response, final_payload
            risk_document = _first_risk_document(document_risks, None)
            if risk_document is not None:
                return risk_document, None, None, None, _first_visible_challenge(visible_challenges)
            visible_challenge = _first_visible_challenge(visible_challenges)
            if visible_challenge is not None:
                return None, None, None, None, visible_challenge
            if final_risk:
                return None, response, payload, None, None
            log_event(
                logging.getLogger("xianyu_shopping_assistant.companion"),
                logging.INFO,
                "搜索下一页动作已完成。",
                stage="completed",
                target_request_seen=bool(action_target_requests),
                identity_request_seen=bool(identity_requests),
                target_api_result_seen=bool(risk_responses),
                identity_api_result_seen=bool(responses),
                network_payload_bound=payload is not None,
                dom_payload_available=dom is not None,
            )
            return None, response, payload, dom, None
        except Exception as error:
            log_event(
                logging.getLogger("xianyu_shopping_assistant.companion"),
                logging.WARNING,
                "搜索下一页动作失败。",
                stage=stage,
                error_type=type(error).__name__,
                target_request_seen=bool(action_target_requests),
                identity_request_seen=bool(identity_requests),
                target_api_result_seen=bool(risk_responses),
                identity_api_result_seen=bool(responses),
                page_risk_seen=page_risk_seen.is_set(),
            )
            raise
        finally:
            await _cancel_task(challenge_task)
            page.remove_listener("request", observe_request)
            page.remove_listener("response", observe)


async def _read_target_payload(response: Response | None) -> object | None:
    if response is None or response.status in {403, 429}:
        return None
    try:
        headers = response.headers
    except Exception:
        headers = {}
    content_length = next(
        (value for key, value in headers.items() if key.casefold() == "content-length"),
        None,
    )
    if isinstance(content_length, str):
        stripped_length = content_length.strip()
        if stripped_length.isascii() and stripped_length.isdigit() and int(stripped_length) > _MAX_PLATFORM_JSON_BYTES:
            return None
    try:
        body = await response.body()
    except Exception:
        return None
    if not body or len(body) > _MAX_PLATFORM_JSON_BYTES:
        return None
    try:
        payload = cast(object, json.loads(body.decode("utf-8")))
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, OverflowError):
        return None
    return payload if len(encoded) <= _MAX_PLATFORM_JSON_BYTES else None


async def _wait_for_selected_response(
    page: Page,
    *,
    response_seen: asyncio.Event,
    page_risk_seen: asyncio.Event,
    responses: list[Response],
    risk_responses: list[Response],
    payload_cache: dict[int, object | None],
    identity: Callable[[object], bool],
) -> tuple[Response | None, object | None, bool]:
    can_wait = callable(getattr(page, "wait_for_timeout", None))
    deadline = asyncio.get_running_loop().time() + _NATURAL_RESPONSE_WAIT_SECONDS
    while True:
        if page_risk_seen.is_set():
            return None, None, False
        observed_count = len(risk_responses)
        response, payload, matched, risk = await _select_action_response(
            risk_responses,
            responses,
            identity,
            payload_cache,
        )
        if matched or not can_wait:
            return response, payload, risk
        response_seen.clear()
        if len(risk_responses) != observed_count:
            continue
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return response, payload, risk
        response_task = asyncio.create_task(response_seen.wait())
        risk_task = asyncio.create_task(page_risk_seen.wait())
        try:
            done, _ = await asyncio.wait(
                {response_task, risk_task},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (response_task, risk_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(response_task, risk_task, return_exceptions=True)
        if risk_task in done and page_risk_seen.is_set():
            return None, None, False
        if response_task not in done or not response_seen.is_set():
            return response, payload, risk


async def _select_action_response(
    risk_responses: list[Response],
    responses: list[Response],
    identity: Callable[[object], bool],
    payload_cache: dict[int, object | None],
) -> tuple[Response | None, object | None, bool, bool]:
    risk_response, risk_payload, risk_matched = await _select_target_risk_response(
        risk_responses,
        payload_cache,
    )
    if risk_matched:
        return risk_response, risk_payload, True, True
    response, payload, matched = await _select_target_response(responses, identity, payload_cache)
    return response, payload, matched, False


async def _select_target_risk_response(
    responses: list[Response],
    payload_cache: dict[int, object | None],
) -> tuple[Response | None, object | None, bool]:
    for response in responses:
        if response.status in {403, 429}:
            return response, None, True
    for response in responses:
        payload = await _read_cached_target_payload(response, payload_cache)
        root = cast(Mapping[str, object], payload) if isinstance(payload, dict) else None
        if root is not None and extract_known_business_codes(root.get("ret")):
            return response, cast(object, payload), True
    return None, None, False


async def _select_target_response(
    responses: list[Response],
    identity: Callable[[object], bool],
    payload_cache: dict[int, object | None],
) -> tuple[Response | None, object | None, bool]:
    parsed: list[tuple[Response, object | None]] = []
    for response in responses:
        payload = await _read_cached_target_payload(response, payload_cache)
        parsed.append((response, payload))
    for response, payload in parsed:
        if payload is not None and identity(payload):
            return response, payload, True
    return (responses[-1], None, False) if responses else (None, None, False)


async def _read_cached_target_payload(
    response: Response,
    payload_cache: dict[int, object | None],
) -> object | None:
    response_id = id(response)
    if response_id not in payload_cache:
        payload_cache[response_id] = await _read_target_payload(response)
    return payload_cache[response_id]


async def _monitor_visible_challenge(
    page: Page,
    page_risk_seen: asyncio.Event,
    visible_challenges: list[ChallengeMarker],
) -> None:
    """轮询已知可见挑战控件，并用独立风险事件立即唤醒自然响应等待。"""
    while not page_risk_seen.is_set():
        marker = await detect_visible_challenge(page)
        if marker is not None:
            visible_challenges.append(marker)
            page_risk_seen.set()
            return
        await asyncio.sleep(_CHALLENGE_POLL_SECONDS)


async def _cancel_task(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _first_visible_challenge(observed: list[ChallengeMarker]) -> ChallengeMarker | None:
    return observed[0] if observed else None


async def _read_dom_payload(
    page: Page,
    script: str,
    argument: Mapping[str, object],
) -> object | None:
    try:
        payload = cast(object, await page.evaluate(script, dict(argument)))
        if payload is None:
            return None
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except Exception:
        return None
    return payload if len(encoded) <= _MAX_PLATFORM_JSON_BYTES else None


async def _build_evidence(
    page: Page,
    *,
    document: Response | None,
    response: Response | None,
    payload: object | None,
    visible_challenge: ChallengeMarker | None,
) -> ResponseEvidence:
    document_status = None if document is None else document.status
    response_status = None if response is None else response.status
    if document_status in {403, 429}:
        target_status = document_status
    elif response_status in {403, 429}:
        target_status = response_status
    else:
        target_status = response_status if response_status is not None else document_status
    root = cast(Mapping[str, object], payload) if isinstance(payload, dict) else None
    final_visible_challenge = visible_challenge
    if final_visible_challenge is None:
        final_visible_challenge = await detect_visible_challenge(page)
    return ResponseEvidence(
        http_status=target_status,
        visible_challenge=final_visible_challenge,
        login_route=login_route_from_url(page.url),
        business_codes=extract_known_business_codes(None if root is None else root.get("ret")),
    )


def _is_target_api_response(response: Response, *, page: Page, api_path: str) -> bool:
    request = response.request
    return response.frame == page.main_frame and _is_target_api_request(request, api_path=api_path)


def _is_target_api_request(request: Request, *, api_path: str) -> bool:
    if request.resource_type not in {"xhr", "fetch"} or request.method != "POST":
        return False
    try:
        parsed = urlsplit(request.url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and (parsed.hostname or "").lower() == _API_HOST
        and port in {None, 443}
        and parsed.path.lower() == api_path
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
    )


def _is_target_document_risk(response: Response, *, page: Page) -> bool:
    return (
        response.frame == page.main_frame
        and response.request.resource_type == "document"
        and response.status in {403, 429}
    )


def _first_risk_document(
    observed: list[Response],
    direct: Response | None,
) -> Response | None:
    for response in (*observed, direct):
        if response is not None and response.status in {403, 429}:
            return response
    return None


def _search_request_matches(
    request: Request,
    *,
    keyword: str,
    page_number: int,
    cursor: str | None,
) -> bool:
    for payload in _request_identity_payloads(request):
        keywords = _collect_named_scalars(
            payload,
            frozenset({"q", "keyword", "query", "searchKeyword", "search_keyword"}),
        )
        pages = _collect_named_scalars(
            payload,
            frozenset({"page", "pageNum", "pageNumber", "page_num", "page_number"}),
        )
        cursors = _collect_named_scalars(
            payload,
            frozenset({"cursor", "nextCursor", "next_cursor"}),
        )
        cursor_matches = not cursors or cursor is not None and cursors == {cursor}
        if keywords == {keyword} and pages == {str(page_number)} and cursor_matches:
            return True
    return False


def _validate_search_continuity_proofs(
    proofs: tuple[SearchPageContinuityProof, ...],
    *,
    requested_page_number: int,
    requested_cursor: str | None,
) -> tuple[SearchPageContinuityProof, ...]:
    if not proofs:
        return ()
    if requested_page_number == 1 or len(proofs) != requested_page_number - 1:
        raise PlatformContinuityError("搜索连续性证明没有完整覆盖全部已提交页。")

    previous_cursor: str | None = None
    for expected_page_number, proof in enumerate(proofs, start=1):
        if type(proof) is not SearchPageContinuityProof or proof.page_number != expected_page_number:
            raise PlatformContinuityError("搜索连续性证明存在页码孔洞。")
        if proof.cursor_in != previous_cursor:
            raise PlatformContinuityError("搜索连续性证明的游标链不连续。")
        if proof.has_more is not True:
            raise PlatformContinuityError("搜索连续性证明包含已经自然结束的页面。")
        if _SHA256.fullmatch(proof.content_fingerprint) is None:
            raise PlatformContinuityError("搜索连续性证明的内容指纹无效。")
        if proof.page_number_evidence is not None and proof.page_number_evidence != proof.page_number:
            raise PlatformContinuityError("搜索连续性证明的 DOM 页码不一致。")
        previous_cursor = proof.cursor_out
    if previous_cursor != requested_cursor:
        raise PlatformContinuityError("搜索连续性证明没有连接到请求的下一页游标。")
    return proofs


def _id_request_matches(
    request: Request,
    expected: str,
    *,
    keys: frozenset[str],
) -> bool:
    return any(_collect_named_scalars(payload, keys) == {expected} for payload in _request_identity_payloads(request))


def _request_identity_payloads(request: Request) -> tuple[object, ...]:
    candidates: list[object] = []
    try:
        post_json = cast(object, request.post_data_json)
    except Exception:
        post_json = None
    if isinstance(post_json, (dict, list)):
        candidates.append(cast(object, post_json))

    try:
        post_data = request.post_data
    except Exception:
        post_data = None
    if isinstance(post_data, str):
        candidates.extend(_decode_request_text(post_data))

    try:
        query = parse_qs(urlsplit(request.url).query, keep_blank_values=True)
    except ValueError:
        query = {}
    for key in ("data", "requestData", "request_data"):
        for raw_value in query.get(key, ()):  # type: ignore[union-attr]
            candidates.extend(_decode_request_text(raw_value))
    return tuple(candidates[:8])


def _decode_request_text(value: str) -> tuple[object, ...]:
    if not value or len(value.encode("utf-8", errors="ignore")) > _MAX_REQUEST_IDENTITY_BYTES:
        return ()
    decoded: list[object] = []
    try:
        parsed = cast(object, json.loads(value))
    except (json.JSONDecodeError, TypeError, ValueError):
        parsed = None
    if isinstance(parsed, (dict, list)):
        decoded.append(cast(object, parsed))
    form = parse_qs(value, keep_blank_values=True)
    for key in ("data", "requestData", "request_data"):
        for nested in form.get(key, ()):
            if nested == value:
                continue
            try:
                nested_value = cast(object, json.loads(nested))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if isinstance(nested_value, (dict, list)):
                decoded.append(cast(object, nested_value))
    return tuple(decoded[:4])


def _validate_search_final_url(url: str, keyword: str) -> None:
    parsed, query = _validated_web_url(url, _SEARCH_PATH)
    if parsed.fragment or query.get("q") != [keyword]:
        raise PlatformIdentityError("搜索页最终地址未绑定到请求关键词。")


def _validate_id_final_url(url: str, *, path: str, key: str, expected: str) -> None:
    parsed, query = _validated_web_url(url, path)
    if parsed.fragment or query.get(key) != [expected]:
        raise PlatformIdentityError("页面最终地址未绑定到请求中的公开 ID。")


def _validated_web_url(url: str, expected_path: str) -> tuple[SplitResult, dict[str, list[str]]]:
    if not 1 <= len(url) <= 4096:
        raise PlatformIdentityError("页面最终地址无效。")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise PlatformIdentityError("页面最终地址无法安全解析。") from None
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower() != _WEB_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.path.rstrip("/") != expected_path
    ):
        raise PlatformIdentityError("页面最终地址未通过 HTTPS、主机和路径校验。")
    return parsed, parse_qs(parsed.query, keep_blank_values=True)


def _next_cursor(network_payload: object | None, dom_payload: object | None) -> str | None:
    network = cast(Mapping[str, object], network_payload) if isinstance(network_payload, dict) else None
    data = None if network is None else network.get("data")
    if isinstance(data, dict):
        cursor = cast(Mapping[str, object], data).get("nextCursor")
        if isinstance(cursor, str) and 1 <= len(cursor) <= 512:
            return cursor
    dom = cast(Mapping[str, object], dom_payload) if isinstance(dom_payload, dict) else None
    cursor = None if dom is None else dom.get("next_cursor")
    return cursor if isinstance(cursor, str) and 1 <= len(cursor) <= 512 else None


def _is_search_payload(payload: object) -> bool:
    root = cast(Mapping[str, object], payload) if isinstance(payload, dict) else None
    data = None if root is None else root.get("data")
    return isinstance(data, dict) and isinstance(cast(Mapping[str, object], data).get("resultList"), list)


def _detail_payload_matches_identifier(payload: object, expected: str) -> bool:
    root = cast(Mapping[str, object], payload) if isinstance(payload, dict) else None
    data_value = None if root is None else root.get("data")
    data = cast(Mapping[str, object], data_value) if isinstance(data_value, dict) else None
    if data is None:
        return False
    return _authoritative_nodes_match_identifier(
        (data.get("itemDO"), data.get("item")),
        expected,
        keys=("itemId", "item_id"),
        allow_missing=False,
    )


def _seller_payload_matches_identifier(payload: object, expected: str) -> bool:
    root = cast(Mapping[str, object], payload) if isinstance(payload, dict) else None
    data_value = None if root is None else root.get("data")
    data = cast(Mapping[str, object], data_value) if isinstance(data_value, dict) else None
    if data is None:
        return False
    module_value = data.get("module")
    module = cast(Mapping[str, object], module_value) if isinstance(module_value, dict) else None
    nodes = (
        None if module is None else module.get("base"),
        data.get("userDO"),
        data.get("user"),
        data.get("sellerDO"),
        data.get("seller"),
        data.get("profile"),
    )
    if not _authoritative_nodes_match_identifier(
        nodes,
        expected,
        keys=("sellerId", "seller_id", "userId", "user_id"),
        allow_missing=True,
    ):
        return False
    for value in nodes:
        node = cast(Mapping[str, object], value) if isinstance(value, dict) else None
        if node is not None and _SELLER_PROFILE_EVIDENCE_KEYS.intersection(node):
            return True
    tabs_value = None if module is None else module.get("tabs")
    tabs = cast(Mapping[str, object], tabs_value) if isinstance(tabs_value, dict) else None
    if tabs is None:
        return False
    for value in (tabs.get("item"), tabs.get("rate")):
        tab = cast(Mapping[str, object], value) if isinstance(value, dict) else None
        number = None if tab is None else tab.get("number")
        if type(number) is int and number >= 0:
            return True
    return False


def _authoritative_nodes_match_identifier(
    nodes: tuple[object | None, ...],
    expected: str,
    *,
    keys: tuple[str, ...],
    allow_missing: bool,
) -> bool:
    found: set[str] = set()
    for value in nodes:
        if not isinstance(value, dict):
            continue
        node = cast(Mapping[str, object], value)
        for key in keys:
            if key not in node:
                continue
            identifier = node[key]
            if not isinstance(identifier, (str, int)) or isinstance(identifier, bool):
                return False
            normalized = str(identifier)
            if _IDENTIFIER.fullmatch(normalized) is None:
                return False
            found.add(normalized)
    return (not found and allow_missing) or found == {expected}


def _collect_named_scalars(payload: object, keys: frozenset[str]) -> set[str]:
    found: set[str] = set()
    queue: list[tuple[object, int]] = [(payload, 0)]
    visited = 0
    while queue and visited < 256:
        value, depth = queue.pop(0)
        visited += 1
        if depth > 8:
            continue
        if isinstance(value, dict):
            mapping = cast(Mapping[str, object], value)
            for key, child in mapping.items():
                if key in keys and isinstance(child, (str, int)) and not isinstance(child, bool):
                    found.add(str(child))
                elif isinstance(child, (dict, list)):
                    queue.append((cast(object, child), depth + 1))
        elif isinstance(value, list):
            queue.extend((child, depth + 1) for child in cast(list[object], value[:64]))
    return found


def _navigation_has_risk[T](response: NavigationResponse[T]) -> bool:
    return classify_risk(response.evidence) is not None


def _validate_keyword(keyword: str) -> str:
    if not keyword.strip() or len(keyword) > 120:
        raise PlatformInputError("搜索关键词必须是 1 到 120 个字符的非空文本。")
    if any(ord(character) < 32 or ord(character) == 127 for character in keyword):
        raise PlatformInputError("搜索关键词不能包含控制字符。")
    return keyword


def _validate_identifier(value: str, label: str) -> str:
    if _IDENTIFIER.fullmatch(value) is None:
        raise PlatformInputError(f"{label}格式无效。")
    return value
