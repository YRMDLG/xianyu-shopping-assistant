from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from typing import Final, cast
from urllib.parse import parse_qs, urlsplit

from xianyu_shopping_assistant.config import normalize_allowed_image_url
from xianyu_shopping_assistant.models import StopReason, TaskState

MAX_SEARCH_PAGES: Final = 200
MAX_ITEMS_PER_PAGE: Final = 200
_CONTENT_FINGERPRINT_VERSION: Final = 2
_ITEM_SNAPSHOT_POLICY: Final = "identified_items_v1"
_MAX_ITEM_ID_LENGTH: Final = 128
_MAX_TITLE_LENGTH: Final = 1000
_MAX_REGION_LENGTH: Final = 200
_MAX_URL_LENGTH: Final = 4096
_PRICE_NUMBER = re.compile(r"^(\d+(?:\.\d{1,2})?)(万)?$")
_ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class SearchError(RuntimeError):
    """表示搜索响应、分页状态或搜索检查点无法安全处理。"""


class SearchParseError(SearchError):
    """表示输入不是受支持的结构化搜索数据。"""


class SearchStateError(SearchError):
    """表示分页状态已经停止或数据库检查点不一致。"""


class SearchContinuityError(SearchError):
    """表示恢复导航无法与已提交搜索页形成可证明的连续链。"""


class SearchPersistenceError(SearchError):
    """表示搜索页无法原子写入本地数据库。"""


class SearchSource(StrEnum):
    """搜索列表的可信采集来源。"""

    NETWORK_RESPONSE = "network_response"
    DOM_FALLBACK = "dom_fallback"


@dataclass(frozen=True, slots=True)
class ParsedSearchItem:
    """从列表页提取的最小商品快照。"""

    item_id: str
    title: str | None
    price_cents: int | None
    original_price_cents: int | None
    region: str | None
    thumbnail_url: str | None
    raw_position: int
    first_position: int
    list_snapshot: dict[str, object]

    @property
    def content_hash(self) -> str:
        """返回原始列表证据的稳定 SHA-256。"""
        return canonical_payload_fingerprint(self.list_snapshot)


@dataclass(frozen=True, slots=True)
class ParsedSearchPage:
    """一个已经结构化、可用于持久化的搜索页。"""

    source: SearchSource
    items: tuple[ParsedSearchItem, ...]
    raw_entries: tuple[object, ...]
    raw_item_count: int
    raw_entries_truncated: bool
    platform_item_count: int | None
    cursor_in: str | None
    cursor_out: str | None
    page_number_evidence: int | None
    has_more: bool | None
    fingerprint: str
    issues: tuple[str, ...] = ()
    fatal_issues: tuple[str, ...] = ()

    @property
    def pagination_safe(self) -> bool:
        """表示分页结构足以决定是否继续访问下一页。"""
        return not self.fatal_issues

    @property
    def is_partial(self) -> bool:
        """表示该页存在字段降级、来源降级或结构缺口。"""
        return bool(self.issues or self.fatal_issues)

    @property
    def snapshot(self) -> dict[str, object]:
        """返回写入 search_page 的结构化证据。"""
        return {
            "content_fingerprint_version": _CONTENT_FINGERPRINT_VERSION,
            "item_snapshot_policy": _ITEM_SNAPSHOT_POLICY,
            "source": self.source.value,
            "raw_entries": list(self.raw_entries),
            "items": [
                {
                    "item_id": item.item_id,
                    "title": item.title,
                    "price_cents": item.price_cents,
                    "original_price_cents": item.original_price_cents,
                    "region": item.region,
                    "thumbnail_url": item.thumbnail_url,
                    "raw_position": item.raw_position,
                    "first_position": item.first_position,
                    "list_snapshot": item.list_snapshot,
                }
                for item in self.items
            ],
            "raw_item_count": self.raw_item_count,
            "raw_entries_truncated": self.raw_entries_truncated,
            "platform_item_count": self.platform_item_count,
            "cursor_in": self.cursor_in,
            "cursor_out": self.cursor_out,
            "page_number_evidence": self.page_number_evidence,
            "has_more": self.has_more,
            "pagination_safe": self.pagination_safe,
            "is_partial": self.is_partial,
            "issues": list(self.issues),
            "fatal_issues": list(self.fatal_issues),
        }


@dataclass(frozen=True, slots=True)
class SearchPaginationState:
    """可从数据库完整重建的单关键词安全分页状态。"""

    page_count: int = 0
    raw_item_count: int = 0
    seen_item_ids: frozenset[str] = frozenset()
    seen_fingerprints: frozenset[str] = frozenset()
    seen_cursors: frozenset[str] = frozenset()
    consecutive_pages_without_new_items: int = 0
    platform_item_count: int | None = None
    next_cursor: str | None = None
    has_gaps: bool = False
    stopped: bool = False

    @classmethod
    def initial(cls) -> SearchPaginationState:
        """创建尚未读取任何页面的初始状态。"""
        return cls()


@dataclass(frozen=True, slots=True)
class SearchPageContinuityProof:
    """从已提交搜索页恢复出的只读连续性证明。"""

    page_number: int
    cursor_in: str | None
    cursor_out: str | None
    content_fingerprint: str
    page_number_evidence: int | None
    has_more: bool | None
    platform_item_count: int | None


@dataclass(frozen=True, slots=True)
class PaginationDecision:
    """接收一页后形成的唯一后续动作。"""

    state: SearchPaginationState
    new_items: tuple[ParsedSearchItem, ...]
    should_continue: bool
    stop_reason: StopReason | None
    coverage_state: str


@dataclass(frozen=True, slots=True)
class SearchPageCommit:
    """一次原子搜索页检查点的提交结果。"""

    page_id: int
    page_number: int
    job_revision: int
    query_revision: int
    decision: PaginationDecision


@dataclass(frozen=True, slots=True)
class _StoredSearchPageIdentity:
    fingerprint: str
    ordered_items: tuple[tuple[str, int, int], ...]
    complete_items: tuple[tuple[str, int], ...]


def canonical_payload_fingerprint(payload: object) -> str:
    """对 JSON 兼容对象生成不受字典键顺序影响的稳定指纹。"""
    serialized = _canonical_json(payload)
    return sha256(serialized.encode("utf-8")).hexdigest()


def restore_query_probe_page(
    parsed_snapshot: Mapping[str, object],
    *,
    expected_content_fingerprint: str,
) -> ParsedSearchPage:
    """验真并从预览的原始条目重建第一页，拒绝信任派生商品字段。"""
    if re.fullmatch(r"[0-9a-f]{64}", expected_content_fingerprint) is None:
        raise SearchStateError("关键词预览内容指纹无效。")
    try:
        normalized = _normalize_json_value(parsed_snapshot)
    except SearchParseError:
        raise SearchStateError("关键词预览快照包含无效 JSON 数据。") from None
    if not isinstance(normalized, dict):
        raise SearchStateError("关键词预览快照不是结构化对象。")
    snapshot = cast(dict[str, object], normalized)
    if canonical_payload_fingerprint(snapshot) != expected_content_fingerprint:
        raise SearchStateError("关键词预览快照与内容指纹不一致。")

    if snapshot.get("content_fingerprint_version") != _CONTENT_FINGERPRINT_VERSION:
        raise SearchStateError("关键词预览快照包含不支持的内容指纹版本。")
    if snapshot.get("item_snapshot_policy") != _ITEM_SNAPSHOT_POLICY:
        raise SearchStateError("关键词预览快照包含不支持的商品快照策略。")
    try:
        source = SearchSource(str(snapshot.get("source")))
    except ValueError:
        raise SearchStateError("关键词预览快照包含无效来源。") from None

    raw_item_count = snapshot.get("raw_item_count")
    raw_entries_truncated = snapshot.get("raw_entries_truncated")
    raw_entries = snapshot.get("raw_entries")
    if type(raw_item_count) is not int or raw_item_count < 0:
        raise SearchStateError("关键词预览快照包含无效原始计数。")
    if type(raw_entries_truncated) is not bool or raw_entries_truncated is not (raw_item_count > MAX_ITEMS_PER_PAGE):
        raise SearchStateError("关键词预览快照包含无效截断状态。")
    if not isinstance(raw_entries, list):
        raise SearchStateError("关键词预览快照与原始条目数量不一致。")
    stored_raw_entries = cast(list[object], raw_entries)
    if len(stored_raw_entries) != min(raw_item_count, MAX_ITEMS_PER_PAGE):
        raise SearchStateError("关键词预览快照与原始条目数量不一致。")

    reconstructed_items: list[ParsedSearchItem] = []
    seen_on_page: dict[str, int] = {}
    item_parser = _parse_network_item if source is SearchSource.NETWORK_RESPONSE else _parse_dom_item
    try:
        for position, raw_entry in enumerate(stored_raw_entries, start=1):
            item, _ = item_parser(raw_entry, position)
            if item is None:
                continue
            existing_index = seen_on_page.get(item.item_id)
            if existing_index is not None:
                existing = reconstructed_items[existing_index]
                if _item_completeness(item) > _item_completeness(existing):
                    reconstructed_items[existing_index] = replace(item, first_position=existing.first_position)
                continue
            seen_on_page[item.item_id] = len(reconstructed_items)
            reconstructed_items.append(item)
    except SearchParseError:
        raise SearchStateError("关键词预览快照无法从原始条目重建商品。") from None

    expected_items = [
        {
            "item_id": item.item_id,
            "title": item.title,
            "price_cents": item.price_cents,
            "original_price_cents": item.original_price_cents,
            "region": item.region,
            "thumbnail_url": item.thumbnail_url,
            "raw_position": item.raw_position,
            "first_position": item.first_position,
            "list_snapshot": item.list_snapshot,
        }
        for item in reconstructed_items
    ]
    if snapshot.get("items") != expected_items:
        raise SearchStateError("关键词预览的派生商品与原始条目不一致。")

    cursor_in = snapshot.get("cursor_in")
    cursor_out = snapshot.get("cursor_out")
    if cursor_in is not None:
        raise SearchStateError("关键词预览只能保存第一页。")
    if cursor_out is not None and not isinstance(cursor_out, str):
        raise SearchStateError("关键词预览快照包含无效输出游标。")
    _validate_cursor(cursor_out, "输出游标")
    page_number_evidence = snapshot.get("page_number_evidence")
    if page_number_evidence is not None and (type(page_number_evidence) is not int or page_number_evidence != 1):
        raise SearchStateError("关键词预览快照不是第一页证据。")
    has_more = snapshot.get("has_more")
    if type(has_more) is not bool and has_more is not None:
        raise SearchStateError("关键词预览快照包含无效分页状态。")
    platform_item_count = snapshot.get("platform_item_count")
    if platform_item_count is not None and (type(platform_item_count) is not int or platform_item_count < 0):
        raise SearchStateError("关键词预览快照包含无效平台计数。")

    issues = _snapshot_issue_tuple(snapshot.get("issues"), "降级原因")
    fatal_issues = _snapshot_issue_tuple(snapshot.get("fatal_issues"), "致命原因")
    if any(issue not in issues for issue in fatal_issues):
        raise SearchStateError("关键词预览快照的致命原因未包含在全部问题中。")
    if snapshot.get("pagination_safe") is not (not fatal_issues):
        raise SearchStateError("关键词预览快照的分页安全状态不一致。")
    if snapshot.get("is_partial") is not bool(issues or fatal_issues):
        raise SearchStateError("关键词预览快照的覆盖状态不一致。")

    fingerprint = _search_page_content_fingerprint(
        source=source,
        raw_item_count=raw_item_count,
        raw_entries_truncated=raw_entries_truncated,
        items=reconstructed_items,
    )
    return ParsedSearchPage(
        source=source,
        items=tuple(reconstructed_items),
        raw_entries=tuple(stored_raw_entries),
        raw_item_count=raw_item_count,
        raw_entries_truncated=raw_entries_truncated,
        platform_item_count=platform_item_count,
        cursor_in=None,
        cursor_out=cursor_out,
        page_number_evidence=page_number_evidence,
        has_more=has_more,
        fingerprint=fingerprint,
        issues=issues,
        fatal_issues=fatal_issues,
    )


def parse_search_page(
    network_payload: object | None,
    dom_payload: object | None,
    *,
    cursor_in: str | None,
) -> ParsedSearchPage:
    """优先解析页面自身响应，响应不可用时使用受控 DOM 快照。"""
    _validate_cursor(cursor_in, "输入游标")
    network = _as_mapping(network_payload)
    dom = _as_mapping(dom_payload)
    issues: list[str] = []
    fatal_issues: list[str] = []

    network_data = None if network is None else _as_mapping(network.get("data"))
    network_entries_available = network_data is not None and isinstance(
        network_data.get("resultList"),
        list,
    )
    dom_entries_available = dom is not None and isinstance(dom.get("items"), list)
    if network_entries_available or network_payload is not None and not dom_entries_available:
        source = SearchSource.NETWORK_RESPONSE
        raw_entries = _network_entries(network_data, fatal_issues)
        metadata = _network_metadata(network_data, dom, issues, fatal_issues)
        item_parser = _parse_network_item
    else:
        source = SearchSource.DOM_FALLBACK
        issues.append(
            "network_payload_unavailable_dom_fallback"
            if network_payload is None
            else "network_payload_invalid_dom_fallback"
        )
        raw_entries = _dom_entries(dom, fatal_issues)
        metadata = _dom_metadata(dom, fatal_issues)
        item_parser = _parse_dom_item

    raw_item_count = len(raw_entries)
    raw_entries_truncated = raw_item_count > MAX_ITEMS_PER_PAGE
    if raw_entries_truncated:
        fatal_issues.append("search_item_page_too_large")
        raw_entries = raw_entries[:MAX_ITEMS_PER_PAGE]

    normalized_raw_entries: list[object] = []
    parsed_items: list[ParsedSearchItem] = []
    seen_on_page: dict[str, int] = {}
    for position, raw_item in enumerate(raw_entries, start=1):
        try:
            normalized_raw_entries.append(_normalize_json_value(raw_item))
        except SearchParseError:
            fatal_issues.append(f"item_{position}_raw_snapshot_invalid")
            normalized_raw_entries.append({"invalid_entry_position": position})
            continue
        item, item_issues = item_parser(raw_item, position)
        issues.extend(item_issues)
        if item is None:
            continue
        existing_index = seen_on_page.get(item.item_id)
        if existing_index is not None:
            existing = parsed_items[existing_index]
            if _item_completeness(item) > _item_completeness(existing):
                parsed_items[existing_index] = replace(
                    item,
                    first_position=existing.first_position,
                )
            continue
        seen_on_page[item.item_id] = len(parsed_items)
        parsed_items.append(item)

    has_more, cursor_out, platform_item_count = metadata
    if source is SearchSource.NETWORK_RESPONSE and has_more is False:
        _append_network_terminal_dom_contradictions(
            dom,
            network_raw_item_count=raw_item_count,
            network_item_ids=frozenset(item.item_id for item in parsed_items),
            network_platform_item_count=platform_item_count,
            fatal_issues=fatal_issues,
        )
    page_number_evidence = _dom_page_number(dom, fatal_issues)
    if has_more is True and cursor_out is None and page_number_evidence is None:
        fatal_issues.append("cursorless_page_number_evidence_missing")
    fingerprint = _search_page_content_fingerprint(
        source=source,
        raw_item_count=raw_item_count,
        raw_entries_truncated=raw_entries_truncated,
        items=parsed_items,
    )
    return ParsedSearchPage(
        source=source,
        items=tuple(parsed_items),
        raw_entries=tuple(normalized_raw_entries),
        raw_item_count=raw_item_count,
        raw_entries_truncated=raw_entries_truncated,
        platform_item_count=platform_item_count,
        cursor_in=cursor_in,
        cursor_out=cursor_out,
        page_number_evidence=page_number_evidence,
        has_more=has_more,
        fingerprint=fingerprint,
        issues=_deduplicate((*issues, *fatal_issues)),
        fatal_issues=_deduplicate(fatal_issues),
    )


def advance_search_pagination(
    state: SearchPaginationState,
    page: ParsedSearchPage,
) -> PaginationDecision:
    """按固定优先级接收一页，并给出覆盖状态与停止原因。"""
    if state.stopped:
        raise SearchStateError("搜索分页已经停止，禁止继续接收页面。")
    if state.page_count >= MAX_SEARCH_PAGES:
        raise SearchStateError("搜索页数状态已经达到安全上限。")

    new_items = tuple(item for item in page.items if item.item_id not in state.seen_item_ids)
    combined_item_ids = state.seen_item_ids | frozenset(item.item_id for item in page.items)
    page_count = state.page_count + 1
    no_new_pages = state.consecutive_pages_without_new_items + 1 if not new_items else 0
    has_gaps = state.has_gaps or page.is_partial
    next_platform_count = _merge_platform_count(state.platform_item_count, page.platform_item_count)
    cursor_chain_invalid = page.cursor_in is not None if state.page_count == 0 else page.cursor_in != state.next_cursor
    platform_count_invalid = page.platform_item_count is not None and (
        page.platform_item_count < len(combined_item_ids)
        or (state.platform_item_count is not None and page.platform_item_count < state.platform_item_count)
    )
    terminal_count_invalid = (
        page.has_more is False and next_platform_count is not None and next_platform_count != len(combined_item_ids)
    )
    repeated_page = page.fingerprint in state.seen_fingerprints
    repeated_cursor = page.cursor_out is not None and page.cursor_out in state.seen_cursors

    stop_reason: StopReason | None = None
    coverage_state = "collecting"
    if cursor_chain_invalid:
        stop_reason = StopReason.PARSE_ERROR
        coverage_state = "partial"
        has_gaps = True
    elif repeated_page or repeated_cursor:
        stop_reason = StopReason.DUPLICATE_PAGE
        coverage_state = "partial"
        has_gaps = True
    elif not page.pagination_safe or platform_count_invalid or terminal_count_invalid:
        stop_reason = StopReason.PARSE_ERROR
        coverage_state = "partial"
        has_gaps = True
    elif page_count >= MAX_SEARCH_PAGES:
        stop_reason = StopReason.PAGE_CAP
        coverage_state = "partial"
        has_gaps = True
    elif page.has_more is False:
        stop_reason = StopReason.NATURAL_END
        coverage_state = "partial" if has_gaps else "complete"
    elif no_new_pages >= 2:
        stop_reason = StopReason.TWO_PAGES_WITHOUT_NEW_ITEMS
        coverage_state = "partial"
        has_gaps = True
    elif has_gaps:
        coverage_state = "partial"

    stopped = stop_reason is not None
    next_state = SearchPaginationState(
        page_count=page_count,
        raw_item_count=state.raw_item_count + page.raw_item_count,
        seen_item_ids=combined_item_ids,
        seen_fingerprints=state.seen_fingerprints | {page.fingerprint},
        seen_cursors=(state.seen_cursors if page.cursor_out is None else state.seen_cursors | {page.cursor_out}),
        consecutive_pages_without_new_items=no_new_pages,
        platform_item_count=next_platform_count,
        next_cursor=page.cursor_out if not stopped else None,
        has_gaps=has_gaps,
        stopped=stopped,
    )
    return PaginationDecision(
        state=next_state,
        new_items=new_items,
        should_continue=not stopped,
        stop_reason=stop_reason,
        coverage_state=coverage_state,
    )


def apply_search_page_checkpoint(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    expected_job_revision: int,
    expected_query_revision: int,
    page: ParsedSearchPage,
    observed_at: datetime | None = None,
) -> SearchPageCommit:
    """在调用方已开启的事务内原子写入一页及全部关联检查点。"""
    if not connection.in_transaction:
        raise SearchPersistenceError("搜索页检查点必须加入已经开启的安全事务。")
    _validate_checkpoint_identity(job_id, query_id, expected_job_revision, expected_query_revision)
    timestamp = _format_time(observed_at)
    job = connection.execute(
        "SELECT state, cancel_requested, revision FROM research_job WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    query = connection.execute(
        "SELECT job_id, state, revision FROM query_variant WHERE query_id = ?",
        (query_id,),
    ).fetchone()
    if job is None or query is None or str(query[0]) != job_id:
        raise SearchPersistenceError("搜索任务或关键词检查点不存在。")
    if (
        TaskState(str(job[0])) is not TaskState.COLLECTING_SEARCH
        or bool(job[1])
        or int(job[2]) != expected_job_revision
    ):
        raise SearchPersistenceError("研究任务状态已变化，禁止提交旧搜索页。")
    if str(query[1]) not in {"pending", "collecting"} or int(query[2]) != expected_query_revision:
        raise SearchPersistenceError("关键词检查点已变化，禁止提交旧搜索页。")

    state = restore_search_pagination_state(connection, query_id)
    expected_cursor = None if state.page_count == 0 else state.next_cursor
    if (expected_cursor is not None or page.cursor_in is not None) and page.cursor_in != expected_cursor:
        raise SearchPersistenceError("搜索页输入游标与持久检查点不一致，禁止重放或跳页。")
    expected_page_number = state.page_count + 1
    if page.page_number_evidence is not None and page.page_number_evidence != expected_page_number:
        raise SearchPersistenceError("DOM 当前页码与数据库期待页码不一致。")
    if state.page_count > 0 and expected_cursor is None and page.page_number_evidence is None:
        raise SearchPersistenceError("无游标搜索页缺少连续 DOM 页码证据，禁止跨重启错页续写。")
    decision = advance_search_pagination(state, page)
    page_number = decision.state.page_count
    page_cursor = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, cursor_in, cursor_out, content_fingerprint,
            raw_item_count, new_item_count, platform_item_count, source,
            parsed_snapshot_json, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            query_id,
            page_number,
            page.cursor_in,
            page.cursor_out,
            page.fingerprint,
            page.raw_item_count,
            len(decision.new_items),
            page.platform_item_count,
            page.source.value,
            _canonical_json(page.snapshot),
            timestamp,
        ),
    )
    page_id = page_cursor.lastrowid
    if page_id is None:
        raise SearchPersistenceError("搜索页未生成本地标识。")

    for item in page.items:
        _persist_search_item(
            connection,
            job_id=job_id,
            query_id=query_id,
            page_id=page_id,
            item=item,
            observed_at=timestamp,
        )

    unique_count = int(
        connection.execute(
            "SELECT count(*) FROM query_item WHERE query_id = ?",
            (query_id,),
        ).fetchone()[0]
    )
    relevant_count = int(
        connection.execute(
            """
            SELECT count(*)
            FROM query_item qi
            JOIN research_item ri ON ri.job_id = qi.job_id AND ri.item_id = qi.item_id
            WHERE qi.query_id = ? AND ri.relevance = 'relevant'
            """,
            (query_id,),
        ).fetchone()[0]
    )
    query_state = (
        "completed"
        if decision.stop_reason is StopReason.NATURAL_END and decision.coverage_state == "complete"
        else "partial"
        if decision.stop_reason is not None
        else "collecting"
    )
    finished_at = timestamp if decision.stop_reason is not None else None
    query_cursor = connection.execute(
        """
        UPDATE query_variant
        SET state = ?, coverage_state = ?, page_count = ?, raw_item_count = ?,
            unique_item_count = ?, relevant_item_count = ?, stop_reason = ?,
            started_at = COALESCE(started_at, ?), finished_at = ?, revision = revision + 1
        WHERE query_id = ? AND job_id = ? AND revision = ?
        """,
        (
            query_state,
            decision.coverage_state,
            page_number,
            decision.state.raw_item_count,
            unique_count,
            relevant_count,
            None if decision.stop_reason is None else decision.stop_reason.value,
            timestamp,
            finished_at,
            query_id,
            job_id,
            expected_query_revision,
        ),
    )
    if query_cursor.rowcount != 1:
        raise SearchPersistenceError("关键词检查点已变化，搜索页写入已取消。")
    job_cursor = connection.execute(
        """
        UPDATE research_job
        SET updated_at = ?, revision = revision + 1
        WHERE job_id = ? AND state = 'collecting_search'
          AND cancel_requested = 0 AND revision = ?
        """,
        (timestamp, job_id, expected_job_revision),
    )
    if job_cursor.rowcount != 1:
        raise SearchPersistenceError("研究任务状态已变化，搜索页写入已取消。")
    return SearchPageCommit(
        page_id=int(page_id),
        page_number=page_number,
        job_revision=expected_job_revision + 1,
        query_revision=expected_query_revision + 1,
        decision=decision,
    )


def commit_search_page_checkpoint(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    expected_job_revision: int,
    expected_query_revision: int,
    page: ParsedSearchPage,
    observed_at: datetime | None = None,
) -> SearchPageCommit:
    """为本地调用开启事务并提交一页；生产导航应使用 apply 版本。"""
    if connection.in_transaction:
        raise SearchPersistenceError("本地搜索页提交前数据库不能处于其他事务中。")
    try:
        connection.execute("BEGIN IMMEDIATE")
        result = apply_search_page_checkpoint(
            connection,
            job_id=job_id,
            query_id=query_id,
            expected_job_revision=expected_job_revision,
            expected_query_revision=expected_query_revision,
            page=page,
            observed_at=observed_at,
        )
        connection.commit()
        return result
    except SearchError:
        connection.rollback()
        raise
    except sqlite3.Error:
        connection.rollback()
        raise SearchPersistenceError("搜索页本地事务失败，全部变更已回滚。") from None
    except Exception:
        connection.rollback()
        raise


def restore_search_pagination_state(
    connection: sqlite3.Connection,
    query_id: int,
) -> SearchPaginationState:
    """从已提交页面和商品关联重建下一次搜索所需的完整状态。"""
    if type(query_id) is not int or query_id <= 0:
        raise SearchStateError("关键词检查点 ID 无效。")
    query = connection.execute(
        """
        SELECT state, coverage_state, page_count, raw_item_count,
               unique_item_count, relevant_item_count, stop_reason
        FROM query_variant WHERE query_id = ?
        """,
        (query_id,),
    ).fetchone()
    if query is None:
        raise SearchStateError("关键词检查点不存在。")
    rows = tuple(
        connection.execute(
            """
            SELECT page_id, query_id, page_number, cursor_in, cursor_out, content_fingerprint,
                   raw_item_count, new_item_count, platform_item_count,
                   source, parsed_snapshot_json
            FROM search_page WHERE query_id = ? ORDER BY page_number
            """,
            (query_id,),
        )
    )
    expected_page_count = int(query[2])
    if len(rows) != expected_page_count or [int(row["page_number"]) for row in rows] != list(
        range(1, expected_page_count + 1)
    ):
        raise SearchStateError("搜索页检查点存在页码孔洞。")
    if sum(int(row["raw_item_count"]) for row in rows) != int(query[3]):
        raise SearchStateError("搜索页原始计数与关键词检查点不一致。")

    stored_identities = tuple(_restore_stored_search_page_identity(connection, row) for row in rows)
    seen_fingerprints: set[str] = set()
    seen_cursors: set[str] = set()
    duplicate_pages: list[int] = []
    for row, identity in zip(rows, stored_identities, strict=True):
        cursor_out = None if row["cursor_out"] is None else str(row["cursor_out"])
        if identity.fingerprint in seen_fingerprints or (cursor_out is not None and cursor_out in seen_cursors):
            duplicate_pages.append(int(row["page_number"]))
        seen_fingerprints.add(identity.fingerprint)
        if cursor_out is not None:
            seen_cursors.add(cursor_out)

    query_state = str(query[0])
    coverage_state = str(query[1])
    stop_reason = None if query[6] is None else str(query[6])
    allows_terminal_duplicate = (
        duplicate_pages == [expected_page_count]
        and query_state == "partial"
        and coverage_state == "partial"
        and stop_reason == StopReason.DUPLICATE_PAGE.value
    )
    if duplicate_pages and not allows_terminal_duplicate:
        raise SearchStateError("搜索历史包含与停止状态不一致的重复页或重复游标。")
    if not duplicate_pages and stop_reason == StopReason.DUPLICATE_PAGE.value:
        raise SearchStateError("重复页停止状态缺少最终页重复证据。")

    seen_item_ids = frozenset(
        str(row[0])
        for row in connection.execute(
            "SELECT item_id FROM query_item WHERE query_id = ?",
            (query_id,),
        )
    )
    relevant_count = int(
        connection.execute(
            """
            SELECT count(*)
            FROM query_item qi
            JOIN research_item ri ON ri.job_id = qi.job_id AND ri.item_id = qi.item_id
            WHERE qi.query_id = ? AND ri.relevance = 'relevant'
            """,
            (query_id,),
        ).fetchone()[0]
    )
    if len(seen_item_ids) != int(query[4]) or relevant_count != int(query[5]):
        raise SearchStateError("搜索商品关联与关键词累计计数不一致。")

    previous_cursor: str | None = None
    has_gaps = str(query[1]) == "partial"
    for row in rows:
        cursor_in = None if row["cursor_in"] is None else str(row["cursor_in"])
        if cursor_in != previous_cursor:
            raise SearchStateError("搜索页游标链存在孔洞。")
        previous_cursor = None if row["cursor_out"] is None else str(row["cursor_out"])

    consecutive_no_new = 0
    for row in reversed(rows):
        if int(row["new_item_count"]) != 0:
            break
        consecutive_no_new += 1
    platform_counts = [int(row["platform_item_count"]) for row in rows if row["platform_item_count"] is not None]
    return SearchPaginationState(
        page_count=expected_page_count,
        raw_item_count=int(query[3]),
        seen_item_ids=seen_item_ids,
        seen_fingerprints=frozenset(seen_fingerprints),
        seen_cursors=frozenset(seen_cursors),
        consecutive_pages_without_new_items=consecutive_no_new,
        platform_item_count=max(platform_counts, default=None),
        next_cursor=previous_cursor if query_state in {"pending", "collecting"} else None,
        has_gaps=has_gaps,
        stopped=query_state in {"completed", "partial"},
    )


def restore_search_continuity_proofs(
    connection: sqlite3.Connection,
    query_id: int,
) -> tuple[SearchPageContinuityProof, ...]:
    """读取已提交页的连续性证明，并拒绝不一致的持久快照。"""
    state = restore_search_pagination_state(connection, query_id)
    rows = tuple(
        connection.execute(
            """
            SELECT page_id, query_id, page_number, cursor_in, cursor_out, content_fingerprint,
                   raw_item_count, new_item_count, platform_item_count, source,
                   parsed_snapshot_json
            FROM search_page WHERE query_id = ? ORDER BY page_number
            """,
            (query_id,),
        )
    )
    if len(rows) != state.page_count:
        raise SearchStateError("搜索连续性证明数量与关键词检查点不一致。")

    proofs: list[SearchPageContinuityProof] = []
    for row in rows:
        snapshot = _decode_stored_search_page_snapshot(row["parsed_snapshot_json"])
        identity = _restore_stored_search_page_identity(connection, row, snapshot=snapshot)
        page_number = int(row["page_number"])
        cursor_in = None if row["cursor_in"] is None else str(row["cursor_in"])
        cursor_out = None if row["cursor_out"] is None else str(row["cursor_out"])
        if snapshot.get("cursor_in") != cursor_in or snapshot.get("cursor_out") != cursor_out:
            raise SearchStateError("搜索页连续性快照与已提交游标链不一致。")

        raw_page_evidence = snapshot.get("page_number_evidence")
        if raw_page_evidence is None:
            page_number_evidence = None
        elif type(raw_page_evidence) is int and raw_page_evidence > 0:
            page_number_evidence = raw_page_evidence
        else:
            raise SearchStateError("搜索页连续性快照包含无效页码证据。")
        if page_number_evidence is not None and page_number_evidence != page_number:
            raise SearchStateError("搜索页连续性快照页码与已提交页码不一致。")

        raw_has_more = snapshot.get("has_more")
        if raw_has_more is not None and type(raw_has_more) is not bool:
            raise SearchStateError("搜索页连续性快照包含无效分页状态。")
        raw_platform_count = snapshot.get("platform_item_count")
        if raw_platform_count is not None and (type(raw_platform_count) is not int or raw_platform_count < 0):
            raise SearchStateError("搜索页连续性快照包含无效平台计数。")
        stored_platform_count = None if row["platform_item_count"] is None else int(row["platform_item_count"])
        if raw_platform_count != stored_platform_count:
            raise SearchStateError("搜索页连续性快照与已提交平台计数不一致。")

        proofs.append(
            SearchPageContinuityProof(
                page_number=page_number,
                cursor_in=cursor_in,
                cursor_out=cursor_out,
                content_fingerprint=identity.fingerprint,
                page_number_evidence=page_number_evidence,
                has_more=raw_has_more,
                platform_item_count=stored_platform_count,
            )
        )
    return tuple(proofs)


def validate_search_continuity_page(
    page: ParsedSearchPage,
    proof: SearchPageContinuityProof,
) -> None:
    """证明一次恢复导航仍指向此前提交的同一搜索页。"""
    if not page.pagination_safe:
        raise SearchContinuityError("恢复页缺少安全分页证据。")
    if page.cursor_in != proof.cursor_in or page.cursor_out != proof.cursor_out:
        raise SearchContinuityError("恢复页游标与已提交证明不一致。")
    if page.fingerprint != proof.content_fingerprint:
        raise SearchContinuityError("恢复页内容指纹与已提交证明不一致。")
    if page.has_more != proof.has_more or page.platform_item_count != proof.platform_item_count:
        raise SearchContinuityError("恢复页分页元数据与已提交证明不一致。")
    if page.page_number_evidence is not None and page.page_number_evidence != proof.page_number:
        raise SearchContinuityError("恢复页当前页码与已提交页码不一致。")
    if proof.page_number_evidence is not None and page.page_number_evidence != proof.page_number_evidence:
        raise SearchContinuityError("恢复页缺少此前已提交的 DOM 页码证据。")


def _network_entries(
    data: Mapping[str, object] | None,
    fatal_issues: list[str],
) -> list[object]:
    if data is None:
        fatal_issues.append("network_data_missing")
        return []
    entries = data.get("resultList")
    if not isinstance(entries, list):
        fatal_issues.append("search_item_list_missing")
        return []
    return list(cast(list[object], entries))


def _dom_entries(
    dom: Mapping[str, object] | None,
    fatal_issues: list[str],
) -> list[object]:
    if dom is None:
        fatal_issues.append("dom_payload_missing")
        return []
    entries = dom.get("items")
    if not isinstance(entries, list):
        fatal_issues.append("search_item_list_missing")
        return []
    return list(cast(list[object], entries))


def _network_metadata(
    data: Mapping[str, object] | None,
    dom: Mapping[str, object] | None,
    issues: list[str],
    fatal_issues: list[str],
) -> tuple[bool | None, str | None, int | None]:
    if data is None:
        fatal_issues.append("network_data_missing")
        return None, None, None
    empty_marker = data.get("emptyPage")
    if empty_marker is True:
        entries = data.get("resultList")
        if isinstance(entries, list) and not entries:
            if "hasMore" in data and data.get("hasMore") is not False:
                fatal_issues.append("network_empty_marker_has_more_contradiction")
            if "nextCursor" in data and data.get("nextCursor") is not None:
                fatal_issues.append("network_empty_marker_cursor_contradiction")
            if "totalCount" in data and (type(data.get("totalCount")) is not int or data.get("totalCount") != 0):
                fatal_issues.append("network_empty_marker_count_contradiction")
            _append_dom_empty_contradictions(dom, fatal_issues)
            return False, None, 0
        fatal_issues.append("network_empty_marker_contradiction")
    elif "emptyPage" in data and type(empty_marker) is not bool:
        fatal_issues.append("network_empty_marker_invalid")

    dom_metadata = _dom_metadata(dom, []) if dom is not None else (None, None, None)
    has_more = _metadata_bool(
        data,
        "hasMore",
        fallback=dom_metadata[0],
        fallback_issue="network_has_more_dom_fallback",
        missing_issue="network_has_more_missing",
        issues=issues,
        fatal_issues=fatal_issues,
    )
    cursor = _metadata_cursor(
        data,
        "nextCursor",
        fallback=dom_metadata[1],
        fallback_issue="network_next_cursor_dom_fallback",
        issues=issues,
        fatal_issues=fatal_issues,
    )
    platform_count = _metadata_int(
        data,
        "totalCount",
        fallback=dom_metadata[2],
        fallback_issue="network_platform_count_dom_fallback",
        issues=issues,
        fatal_issues=fatal_issues,
    )
    _validate_pagination_metadata(has_more, cursor, fatal_issues)
    return has_more, cursor, platform_count


def _dom_metadata(
    dom: Mapping[str, object] | None,
    fatal_issues: list[str],
) -> tuple[bool | None, str | None, int | None]:
    if dom is None:
        return None, None, None
    if dom.get("empty") is True:
        entries = dom.get("items")
        if isinstance(entries, list) and not entries:
            if (
                "has_more" in dom
                and dom.get("has_more") is not False
                or "next_page_available" in dom
                and dom.get("next_page_available") is not False
            ):
                fatal_issues.append("dom_empty_marker_has_more_contradiction")
            if "next_cursor" in dom and dom.get("next_cursor") is not None:
                fatal_issues.append("dom_empty_marker_cursor_contradiction")
            if "platform_item_count" in dom and (
                type(dom.get("platform_item_count")) is not int or dom.get("platform_item_count") != 0
            ):
                fatal_issues.append("dom_empty_marker_count_contradiction")
            return False, None, 0
        fatal_issues.append("dom_empty_marker_contradiction")
    has_more_key = "has_more" if "has_more" in dom else "next_page_available"
    has_more = _strict_bool_value(dom, has_more_key, "dom_has_more", fatal_issues)
    cursor = _strict_cursor_value(dom, "next_cursor", "dom_next_cursor", fatal_issues)
    platform_count = _strict_int_value(
        dom,
        "platform_item_count",
        "dom_platform_item_count",
        fatal_issues,
    )
    _validate_pagination_metadata(has_more, cursor, fatal_issues)
    return has_more, cursor, platform_count


def _append_dom_empty_contradictions(
    dom: Mapping[str, object] | None,
    fatal_issues: list[str],
) -> None:
    if dom is None:
        return
    entries = dom.get("items")
    if isinstance(entries, list) and entries:
        fatal_issues.append("network_empty_marker_dom_items_contradiction")
    for key in ("has_more", "next_page_available"):
        if key in dom and (type(dom[key]) is not bool or dom[key] is not False):
            fatal_issues.append("network_empty_marker_dom_has_more_contradiction")
    if "next_cursor" in dom and dom.get("next_cursor") is not None:
        fatal_issues.append("network_empty_marker_dom_cursor_contradiction")
    if "platform_item_count" in dom and (
        type(dom.get("platform_item_count")) is not int or dom.get("platform_item_count") != 0
    ):
        fatal_issues.append("network_empty_marker_dom_count_contradiction")


def _append_network_terminal_dom_contradictions(
    dom: Mapping[str, object] | None,
    *,
    network_raw_item_count: int,
    network_item_ids: frozenset[str],
    network_platform_item_count: int | None,
    fatal_issues: list[str],
) -> None:
    if dom is None:
        return
    entries = dom.get("items")
    if isinstance(entries, list):
        dom_entries = cast(list[object], entries)
        dom_item_ids = frozenset(
            item.item_id
            for position, raw_item in enumerate(dom_entries, start=1)
            if (item := _parse_dom_item(raw_item, position)[0]) is not None
        )
        if network_item_ids != dom_item_ids or (
            not network_item_ids and not dom_item_ids and network_raw_item_count != len(dom_entries)
        ):
            fatal_issues.append("network_terminal_dom_items_contradiction")
    for key in ("has_more", "next_page_available"):
        if key in dom and (type(dom[key]) is not bool or dom[key] is not False):
            fatal_issues.append("network_terminal_dom_has_more_contradiction")
    if "next_cursor" in dom and dom.get("next_cursor") is not None:
        fatal_issues.append("network_terminal_dom_cursor_contradiction")
    dom_count = dom.get("platform_item_count")
    if (
        network_platform_item_count is not None
        and dom_count is not None
        and (type(dom_count) is not int or dom_count != network_platform_item_count)
    ):
        fatal_issues.append("network_terminal_dom_count_contradiction")


def _dom_page_number(
    dom: Mapping[str, object] | None,
    fatal_issues: list[str],
) -> int | None:
    if dom is None:
        return None
    key = "page_number" if "page_number" in dom else "current_page"
    if key not in dom:
        return None
    value = dom[key]
    if type(value) is not int or not 1 <= value <= MAX_SEARCH_PAGES:
        fatal_issues.append("dom_page_number_invalid")
        return None
    return value


def _parse_network_item(
    raw_item: object,
    position: int,
) -> tuple[ParsedSearchItem | None, tuple[str, ...]]:
    item = _as_mapping(raw_item)
    if item is None:
        return None, (f"item_{position}_structure_invalid",)
    if "item_id" in item or "itemId" in item:
        return _build_item_from_mapping(item, position)
    data = _as_mapping(item.get("data"))
    item_node = None if data is None else _as_mapping(data.get("item"))
    main = None if item_node is None else _as_mapping(item_node.get("main"))
    content = None if main is None else _as_mapping(main.get("exContent"))
    if content is None:
        return None, (f"item_{position}_structure_invalid",)
    item_id = content.get("itemId")
    if item_id is None and main is not None:
        item_id = _item_id_from_url(main.get("targetUrl"))
    return _build_item(
        raw_item=item,
        item_id=item_id,
        title=(content.get("title"), "title" in content),
        price=(content.get("price"), "price" in content, False),
        original_price=(content.get("oriPrice"), "oriPrice" in content, False),
        region=(content.get("area"), "area" in content),
        thumbnail_url=(content.get("picUrl"), "picUrl" in content),
        raw_position=position,
    )


def _parse_dom_item(
    raw_item: object,
    position: int,
) -> tuple[ParsedSearchItem | None, tuple[str, ...]]:
    item = _as_mapping(raw_item)
    if item is None:
        return None, (f"item_{position}_structure_invalid",)
    return _build_item_from_mapping(item, position, allow_url_id=True)


def _build_item_from_mapping(
    item: Mapping[str, object],
    position: int,
    *,
    allow_url_id: bool = False,
) -> tuple[ParsedSearchItem | None, tuple[str, ...]]:
    item_id = item.get("item_id", item.get("itemId"))
    if item_id is None and allow_url_id:
        item_id = _item_id_from_url(item.get("url"))
    price_key = "price_cents" if "price_cents" in item else "price"
    original_price_key = (
        "original_price_cents"
        if "original_price_cents" in item
        else "original_price"
        if "original_price" in item
        else "oriPrice"
    )
    return _build_item(
        raw_item=item,
        item_id=item_id,
        title=(item.get("title"), "title" in item),
        price=(item.get(price_key), price_key in item, price_key == "price_cents"),
        original_price=(
            item.get(original_price_key),
            original_price_key in item,
            original_price_key == "original_price_cents",
        ),
        region=(item.get("region", item.get("location")), "region" in item or "location" in item),
        thumbnail_url=(
            item.get("thumbnail_url", item.get("pic_url")),
            "thumbnail_url" in item or "pic_url" in item,
        ),
        raw_position=position,
    )


def _build_item(
    *,
    raw_item: Mapping[str, object],
    item_id: object,
    title: tuple[object, bool],
    price: tuple[object, bool, bool],
    original_price: tuple[object, bool, bool],
    region: tuple[object, bool],
    thumbnail_url: tuple[object, bool],
    raw_position: int,
) -> tuple[ParsedSearchItem | None, tuple[str, ...]]:
    issues: list[str] = []
    normalized_id = _item_identifier(item_id)
    if normalized_id is None:
        return None, (f"item_{raw_position}_id_invalid",)
    normalized_title = _optional_item_text(
        title,
        _MAX_TITLE_LENGTH,
        f"item_{raw_position}_title_invalid",
        issues,
    )
    price_cents = _optional_price(
        price,
        f"item_{raw_position}_price_invalid",
        issues,
    )
    original_price_cents = _optional_price(
        original_price,
        f"item_{raw_position}_original_price_invalid",
        issues,
    )
    normalized_region = _optional_item_text(
        region,
        _MAX_REGION_LENGTH,
        f"item_{raw_position}_region_invalid",
        issues,
    )
    normalized_thumbnail = _optional_thumbnail_url(
        thumbnail_url,
        f"item_{raw_position}_thumbnail_invalid",
        f"item_{raw_position}_thumbnail_unsafe",
        issues,
    )
    snapshot = _normalize_json_value(raw_item)
    if not isinstance(snapshot, dict):
        raise SearchParseError("商品列表证据不是 JSON 对象。")
    return (
        ParsedSearchItem(
            item_id=normalized_id,
            title=normalized_title,
            price_cents=price_cents,
            original_price_cents=original_price_cents,
            region=normalized_region,
            thumbnail_url=normalized_thumbnail,
            raw_position=raw_position,
            first_position=raw_position,
            list_snapshot=cast(dict[str, object], snapshot),
        ),
        tuple(issues),
    )


def _item_completeness(item: ParsedSearchItem) -> tuple[int, int]:
    core_fields = int(item.title is not None) + int(item.price_cents is not None)
    all_fields = core_fields + sum(
        value is not None
        for value in (
            item.original_price_cents,
            item.region,
            item.thumbnail_url,
        )
    )
    return core_fields, all_fields


def _persist_search_item(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    item: ParsedSearchItem,
    observed_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at)
        VALUES (?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            first_seen_at = min(catalog_item.first_seen_at, excluded.first_seen_at),
            last_seen_at = max(catalog_item.last_seen_at, excluded.last_seen_at)
        """,
        (item.item_id, observed_at, observed_at),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, original_price_cents, region, thumbnail_url,
            content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            query_id,
            page_id,
            item.item_id,
            observed_at,
            item.raw_position,
            item.title,
            item.price_cents,
            item.original_price_cents,
            item.region,
            item.thumbnail_url,
            item.content_hash,
            _canonical_json(item.list_snapshot),
        ),
    )
    connection.execute(
        """
        INSERT INTO query_item(
            query_id, job_id, item_id, first_page_id, first_position,
            discovered_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(query_id, item_id) DO UPDATE SET
            last_seen_at = max(query_item.last_seen_at, excluded.last_seen_at)
        """,
        (
            query_id,
            job_id,
            item.item_id,
            page_id,
            item.first_position,
            observed_at,
            observed_at,
        ),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(job_id, item_id) DO UPDATE SET
            last_seen_at = max(research_item.last_seen_at, excluded.last_seen_at)
        """,
        (job_id, item.item_id, query_id, observed_at, observed_at),
    )


def _optional_price(
    field: tuple[object, bool, bool],
    issue: str,
    issues: list[str],
) -> int | None:
    value, present, already_cents = field
    if not present or value is None or value == "" or value == "暂无":
        return None
    if already_cents:
        if type(value) is int and value >= 0:
            return value
    else:
        parsed = _parse_price_cents(value)
        if parsed is not None:
            return parsed
    issues.append(issue)
    return None


def _parse_price_cents(value: object) -> int | None:
    if isinstance(value, list):
        parts: list[str] = []
        for part in cast(list[object], value):
            part_mapping = _as_mapping(part)
            if part_mapping is None or not isinstance(part_mapping.get("text"), str):
                return None
            parts.append(str(part_mapping["text"]))
        value = "".join(parts)
    if not isinstance(value, str):
        return None
    cleaned = (
        value.replace("当前价", "")
        .replace("￥", "")
        .replace("¥", "")
        .replace("元", "")
        .replace(",", "")
        .replace(" ", "")
        .strip()
    )
    match = _PRICE_NUMBER.fullmatch(cleaned)
    if match is None:
        return None
    try:
        amount = Decimal(match.group(1))
        if match.group(2) == "万":
            amount *= Decimal(10_000)
        cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        return None
    return cents if cents >= 0 else None


def _optional_item_text(
    field: tuple[object, bool],
    max_length: int,
    issue: str,
    issues: list[str],
) -> str | None:
    value, present = field
    if not present or value is None or value == "":
        return None
    normalized = _scalar_text(value, max_length)
    if normalized is None:
        issues.append(issue)
    return normalized


def _optional_thumbnail_url(
    field: tuple[object, bool],
    invalid_issue: str,
    unsafe_issue: str,
    issues: list[str],
) -> str | None:
    normalized = _optional_item_text(field, _MAX_URL_LENGTH, invalid_issue, issues)
    if normalized is None:
        return None
    safe_url = normalize_allowed_image_url(normalized)
    if safe_url is None:
        issues.append(unsafe_issue)
        return None
    return safe_url


def _item_identifier(value: object) -> str | None:
    if not isinstance(value, str) or _ITEM_ID.fullmatch(value) is None:
        return None
    return value


def _item_id_from_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_URL_LENGTH:
        return None
    try:
        values = parse_qs(urlsplit(value).query).get("id")
    except ValueError:
        return None
    return None if not values else _item_identifier(values[0])


def _metadata_bool(
    mapping: Mapping[str, object],
    key: str,
    *,
    fallback: bool | None,
    fallback_issue: str,
    missing_issue: str,
    issues: list[str],
    fatal_issues: list[str],
) -> bool | None:
    if key in mapping and type(mapping[key]) is bool:
        return cast(bool, mapping[key])
    if fallback is not None:
        issues.append(fallback_issue)
        return fallback
    fatal_issues.append(missing_issue if key not in mapping else f"{missing_issue}_invalid")
    return None


def _metadata_cursor(
    mapping: Mapping[str, object],
    key: str,
    *,
    fallback: str | None,
    fallback_issue: str,
    issues: list[str],
    fatal_issues: list[str],
) -> str | None:
    if key in mapping:
        value = mapping[key]
        if value is None:
            return None
        normalized = _scalar_text(value, _MAX_URL_LENGTH)
        if normalized is not None:
            return normalized
    if fallback is not None:
        issues.append(fallback_issue)
        return fallback
    if key in mapping:
        fatal_issues.append("network_next_cursor_invalid")
    return None


def _metadata_int(
    mapping: Mapping[str, object],
    key: str,
    *,
    fallback: int | None,
    fallback_issue: str,
    issues: list[str],
    fatal_issues: list[str],
) -> int | None:
    if key in mapping and type(mapping[key]) is int and cast(int, mapping[key]) >= 0:
        return cast(int, mapping[key])
    if fallback is not None:
        issues.append(fallback_issue)
        return fallback
    if key in mapping:
        fatal_issues.append("network_platform_count_invalid")
    return None


def _strict_bool_value(
    mapping: Mapping[str, object],
    key: str,
    label: str,
    fatal_issues: list[str],
) -> bool | None:
    if key not in mapping or type(mapping[key]) is not bool:
        fatal_issues.append(f"{label}_{'missing' if key not in mapping else 'invalid'}")
        return None
    return cast(bool, mapping[key])


def _strict_cursor_value(
    mapping: Mapping[str, object],
    key: str,
    label: str,
    fatal_issues: list[str],
) -> str | None:
    if key not in mapping:
        return None
    value = mapping[key]
    if value is None:
        return None
    normalized = _scalar_text(value, _MAX_URL_LENGTH)
    if normalized is None:
        fatal_issues.append(f"{label}_invalid")
    return normalized


def _strict_int_value(
    mapping: Mapping[str, object],
    key: str,
    label: str,
    fatal_issues: list[str],
) -> int | None:
    if key not in mapping:
        return None
    if type(mapping[key]) is not int or cast(int, mapping[key]) < 0:
        fatal_issues.append(f"{label}_invalid")
        return None
    return cast(int, mapping[key])


def _validate_pagination_metadata(
    has_more: bool | None,
    cursor: str | None,
    fatal_issues: list[str],
) -> None:
    if has_more is False and cursor is not None:
        fatal_issues.append("terminal_page_has_next_cursor")


def _validate_checkpoint_identity(
    job_id: str,
    query_id: int,
    expected_job_revision: int,
    expected_query_revision: int,
) -> None:
    if not job_id or len(job_id) != 32:
        raise SearchPersistenceError("研究任务 ID 无效。")
    values = (query_id, expected_job_revision, expected_query_revision)
    if any(type(value) is not int or value < 0 for value in values) or query_id <= 0:
        raise SearchPersistenceError("搜索检查点 ID 或 revision 无效。")


def _format_time(value: datetime | None) -> str:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise SearchPersistenceError("搜索页采集时间必须包含时区。")
    return current.astimezone(UTC).isoformat(timespec="milliseconds")


def _scalar_text(value: object, max_length: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not normalized or len(normalized) > max_length:
        return None
    return normalized


def _validate_cursor(value: str | None, label: str) -> None:
    if value is not None and _scalar_text(value, _MAX_URL_LENGTH) != value:
        raise SearchParseError(f"{label}为空、含首尾空白或长度超过限制。")


def _as_mapping(value: object) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    mapping = cast(Mapping[object, object], value)
    if not all(isinstance(key, str) for key in mapping):
        return None
    return cast(Mapping[str, object], mapping)


def _canonical_json(value: object) -> str:
    normalized = _normalize_json_value(value)
    try:
        return json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        raise SearchParseError("搜索数据包含不可规范化的值。") from None


def _normalize_json_value(value: object) -> object:
    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise SearchParseError("搜索数据包含非有限浮点数。")
        return value
    if isinstance(value, Mapping):
        normalized: dict[str, object] = {}
        mapping = cast(Mapping[object, object], value)
        for key, item in mapping.items():
            if not isinstance(key, str):
                raise SearchParseError("搜索数据对象包含非字符串键。")
            normalized[key] = _normalize_json_value(item)
        return normalized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_normalize_json_value(item) for item in cast(Sequence[object], value)]
    raise SearchParseError("搜索数据包含不支持的对象类型。")


def _search_page_content_fingerprint(
    *,
    source: SearchSource,
    raw_item_count: int,
    raw_entries_truncated: bool,
    items: Sequence[ParsedSearchItem],
) -> str:
    """只绑定稳定分页身份，排除每次请求都会变化的平台遥测字段。"""
    return _search_page_identity_fingerprint(
        source=source,
        raw_item_count=raw_item_count,
        raw_entries_truncated=raw_entries_truncated,
        ordered_items=tuple((item.item_id, item.first_position) for item in items),
    )


def _search_page_identity_fingerprint(
    *,
    source: SearchSource,
    raw_item_count: int,
    raw_entries_truncated: bool,
    ordered_items: Sequence[tuple[str, int]],
) -> str:
    return canonical_payload_fingerprint(
        {
            "source": source.value,
            "raw_item_count": raw_item_count,
            "raw_entries_truncated": raw_entries_truncated,
            "ordered_items": [
                {
                    "item_id": item_id,
                    "first_position": first_position,
                }
                for item_id, first_position in ordered_items
            ],
        }
    )


def _decode_stored_search_page_snapshot(raw_snapshot: object) -> Mapping[str, object]:
    try:
        decoded: object = json.loads(str(raw_snapshot))
    except (json.JSONDecodeError, TypeError, ValueError):
        raise SearchStateError("搜索页连续性快照不是有效 JSON。") from None
    if not isinstance(decoded, dict):
        raise SearchStateError("搜索页连续性快照不是结构化对象。")
    return cast(Mapping[str, object], decoded)


def _restore_stored_search_page_identity(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    snapshot: Mapping[str, object] | None = None,
) -> _StoredSearchPageIdentity:
    if snapshot is None:
        snapshot = _decode_stored_search_page_snapshot(row["parsed_snapshot_json"])

    has_version = "content_fingerprint_version" in snapshot
    if has_version:
        fingerprint_version = snapshot["content_fingerprint_version"]
        if type(fingerprint_version) is not int or fingerprint_version != _CONTENT_FINGERPRINT_VERSION:
            raise SearchStateError("搜索页连续性快照包含不支持的内容指纹版本。")

    raw_source = snapshot.get("source")
    if not isinstance(raw_source, str):
        raise SearchStateError("搜索页连续性快照包含无效来源。")
    try:
        source = SearchSource(raw_source)
    except ValueError:
        raise SearchStateError("搜索页连续性快照包含无效来源。") from None
    stored_source = row["source"]
    if not isinstance(stored_source, str) or source.value != stored_source:
        raise SearchStateError("搜索页连续性快照与已提交来源不一致。")

    expected_raw_item_count = int(row["raw_item_count"])
    raw_item_count = snapshot.get("raw_item_count")
    if type(raw_item_count) is not int or raw_item_count < 0 or raw_item_count != expected_raw_item_count:
        raise SearchStateError("搜索页连续性快照与已提交原始计数不一致。")
    raw_entries_truncated = snapshot.get("raw_entries_truncated")
    if type(raw_entries_truncated) is not bool or raw_entries_truncated is not (raw_item_count > MAX_ITEMS_PER_PAGE):
        raise SearchStateError("搜索页连续性快照包含无效截断状态。")

    raw_entries = snapshot.get("raw_entries")
    expected_entry_count = min(raw_item_count, MAX_ITEMS_PER_PAGE)
    if not isinstance(raw_entries, list):
        raise SearchStateError("搜索页连续性快照与原始条目数量不一致。")
    stored_raw_entries = cast(list[object], raw_entries)
    if len(stored_raw_entries) != expected_entry_count:
        raise SearchStateError("搜索页连续性快照与原始条目数量不一致。")
    item_parser = _parse_network_item if source is SearchSource.NETWORK_RESPONSE else _parse_dom_item
    reconstructed_items: list[ParsedSearchItem] = []
    seen_on_page: dict[str, int] = {}
    try:
        for position, raw_entry in enumerate(stored_raw_entries, start=1):
            item, _ = item_parser(raw_entry, position)
            if item is None:
                continue
            existing_index = seen_on_page.get(item.item_id)
            if existing_index is not None:
                existing = reconstructed_items[existing_index]
                if _item_completeness(item) > _item_completeness(existing):
                    reconstructed_items[existing_index] = replace(
                        item,
                        first_position=existing.first_position,
                    )
                continue
            seen_on_page[item.item_id] = len(reconstructed_items)
            reconstructed_items.append(item)
    except SearchParseError:
        raise SearchStateError("搜索页连续性快照无法重建商品身份。") from None

    raw_items = snapshot.get("items")
    if not isinstance(raw_items, list):
        raise SearchStateError("搜索页连续性快照缺少有序商品身份。")

    snapshot_items: list[tuple[str, int, int]] = []
    seen_item_ids: set[str] = set()
    for raw_item in cast(list[object], raw_items):
        item = _as_mapping(raw_item)
        item_id = None if item is None else _item_identifier(item.get("item_id"))
        first_position = None if item is None else item.get("first_position")
        raw_position = None if item is None else item.get("raw_position")
        if (
            item_id is None
            or item_id in seen_item_ids
            or type(first_position) is not int
            or type(raw_position) is not int
            or not 1 <= first_position <= raw_position <= expected_entry_count
        ):
            raise SearchStateError("搜索页连续性快照包含无效有序商品身份。")
        seen_item_ids.add(item_id)
        snapshot_items.append((item_id, first_position, raw_position))

    ordered_items = tuple((item.item_id, item.first_position, item.raw_position) for item in reconstructed_items)
    if tuple(snapshot_items) != ordered_items:
        raise SearchStateError("搜索页连续性快照与原始条目的有序商品身份不一致。")

    fingerprint = _search_page_identity_fingerprint(
        source=source,
        raw_item_count=raw_item_count,
        raw_entries_truncated=raw_entries_truncated,
        ordered_items=tuple((item_id, first_position) for item_id, first_position, _ in ordered_items),
    )
    if has_version and row["content_fingerprint"] != fingerprint:
        raise SearchStateError("搜索页内容指纹与 v2 连续性快照不一致。")

    page_id = int(row["page_id"])
    query_id = int(row["query_id"])
    item_snapshot_policy = snapshot.get("item_snapshot_policy")
    if item_snapshot_policy is not None and item_snapshot_policy != _ITEM_SNAPSHOT_POLICY:
        raise SearchStateError("搜索页连续性快照包含不支持的商品快照策略。")
    complete_items = tuple(
        sorted(
            (
                (item.item_id, item.raw_position)
                for item in reconstructed_items
                if item.title is not None and item.price_cents is not None
            ),
            key=lambda item: (item[1], item[0]),
        )
    )
    expected_snapshot_items = (
        tuple((item.item_id, item.raw_position) for item in reconstructed_items)
        if item_snapshot_policy == _ITEM_SNAPSHOT_POLICY
        else complete_items
    )
    stored_snapshot_items = tuple(
        (str(item_row["item_id"]), int(item_row["list_position"]))
        for item_row in connection.execute(
            """
            SELECT item_id, list_position
            FROM item_snapshot
            WHERE page_id = ? AND query_id = ?
            ORDER BY list_position, item_id
            """,
            (page_id, query_id),
        )
    )
    if stored_snapshot_items != expected_snapshot_items:
        raise SearchStateError("搜索页连续性快照与商品快照集合不一致。")

    query_items = {
        str(item_row["item_id"]): (int(item_row["first_page_id"]), int(item_row["first_position"]))
        for item_row in connection.execute(
            """
            SELECT item_id, first_page_id, first_position
            FROM query_item
            WHERE query_id = ?
            """,
            (query_id,),
        )
    }
    if any(item_id not in query_items for item_id, _, _ in ordered_items):
        raise SearchStateError("搜索页连续性快照存在缺失的关键词商品关联。")

    current_page_items = tuple(
        sorted(
            (
                (item_id, first_position)
                for item_id, first_position, _ in ordered_items
                if query_items[item_id][0] == page_id
            ),
            key=lambda item: (item[1], item[0]),
        )
    )
    stored_current_page_items = tuple(
        sorted(
            (
                (item_id, first_position)
                for item_id, (first_page_id, first_position) in query_items.items()
                if first_page_id == page_id
            ),
            key=lambda item: (item[1], item[0]),
        )
    )
    if current_page_items != stored_current_page_items:
        raise SearchStateError("搜索页连续性快照与当前页首次商品关联不一致。")
    if any(query_items[item_id][1] != first_position for item_id, first_position in current_page_items):
        raise SearchStateError("搜索页连续性快照与当前页首次商品位置不一致。")
    if len(current_page_items) != int(row["new_item_count"]):
        raise SearchStateError("搜索页当前页首次商品数与已提交计数不一致。")

    return _StoredSearchPageIdentity(
        fingerprint=fingerprint,
        ordered_items=ordered_items,
        complete_items=complete_items,
    )


def _merge_platform_count(current: int | None, incoming: int | None) -> int | None:
    if current is None:
        return incoming
    if incoming is None:
        return current
    return max(current, incoming)


def _deduplicate(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _snapshot_issue_tuple(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise SearchStateError(f"关键词预览快照包含无效{label}。")
    raw_issues = cast(list[object], value)
    if any(not isinstance(item, str) or not item for item in raw_issues):
        raise SearchStateError(f"关键词预览快照包含无效{label}。")
    issues = tuple(cast(str, item) for item in raw_issues)
    if len(set(issues)) != len(issues):
        raise SearchStateError(f"关键词预览快照包含重复{label}。")
    return issues
