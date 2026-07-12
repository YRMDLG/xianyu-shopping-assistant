from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.models import StopReason, TaskState
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.search import (
    PaginationDecision,
    SearchContinuityError,
    SearchPageContinuityProof,
    SearchPaginationState,
    SearchPersistenceError,
    advance_search_pagination,
    canonical_payload_fingerprint,
    commit_search_page_checkpoint,
    parse_search_page,
    restore_search_continuity_proofs,
    restore_search_pagination_state,
    validate_search_continuity_page,
)
from xianyu_shopping_assistant.storage import initialize_database


@pytest.fixture
def search_database(
    tmp_path: Path,
) -> Iterator[tuple[sqlite3.Connection, str, int, int, int]]:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    repository = ResearchRepository(connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="小米7sPRO12+256"),
        now=datetime(2026, 7, 11, 8, 0, tzinfo=UTC),
    ).job
    collecting = repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        coverage_state="collecting",
        now=datetime(2026, 7, 11, 8, 0, tzinfo=UTC),
    )
    query = repository.get_query_checkpoints(created.job_id)[0]
    try:
        yield connection, created.job_id, query.query_id, collecting.revision, query.revision
    finally:
        connection.close()


def _network_payload(
    items: Sequence[Mapping[str, object]],
    *,
    cursor: str | None,
    has_more: bool,
    total_count: int,
) -> dict[str, object]:
    return {
        "data": {
            "resultList": [dict(item) for item in items],
            "nextCursor": cursor,
            "hasMore": has_more,
            "totalCount": total_count,
        }
    }


def _dom_payload(
    items: Sequence[Mapping[str, object]],
    *,
    cursor: str | None,
    has_more: bool,
    total_count: int,
) -> dict[str, object]:
    return {
        "items": [dict(item) for item in items],
        "next_cursor": cursor,
        "has_more": has_more,
        "platform_item_count": total_count,
    }


def test_network_response_is_primary_and_preserves_normalized_items() -> None:
    network_item = {
        "item_id": "item-network",
        "title": "小米 7S Pro 12+256",
        "price_cents": 159900,
        "original_price_cents": 229900,
        "region": "杭州",
        "thumbnail_url": "https://gw.alicdn.com/example.jpg",
        "seller_text": "商品文本仅作为数据",
    }
    network_payload = _network_payload(
        [network_item],
        cursor="network-cursor-2",
        has_more=True,
        total_count=20,
    )
    dom_payload = _dom_payload(
        [{"item_id": "item-dom", "title": "不应选择 DOM"}],
        cursor="dom-cursor-2",
        has_more=True,
        total_count=10,
    )

    page = parse_search_page(
        network_payload,
        dom_payload,
        cursor_in="network-cursor-1",
    )

    assert page.source == "network_response"
    assert page.cursor_in == "network-cursor-1"
    assert page.cursor_out == "network-cursor-2"
    assert page.has_more is True
    assert page.platform_item_count == 20
    assert page.raw_item_count == 1
    assert page.is_partial is False
    assert page.pagination_safe is True
    assert page.issues == ()
    assert len(page.fingerprint) == 64
    assert [item.item_id for item in page.items] == ["item-network"]
    item = page.items[0]
    assert (
        item.title,
        item.price_cents,
        item.original_price_cents,
        item.region,
        item.thumbnail_url,
    ) == (
        "小米 7S Pro 12+256",
        159900,
        229900,
        "杭州",
        "https://gw.alicdn.com/example.jpg",
    )
    assert item.list_snapshot == network_item


def test_dom_fallback_is_structured_and_marks_degraded_coverage() -> None:
    dom_payload = _dom_payload(
        [
            {
                "item_id": "dom-item",
                "title": "DOM 商品",
                "price_cents": 88000,
                "original_price_cents": None,
                "region": "上海",
                "thumbnail_url": None,
            }
        ],
        cursor=None,
        has_more=False,
        total_count=1,
    )

    page = parse_search_page(None, dom_payload, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.source == "dom_fallback"
    assert [item.item_id for item in page.items] == ["dom-item"]
    assert page.pagination_safe is True
    assert page.is_partial is True
    assert page.issues
    assert decision.should_continue is False
    assert decision.stop_reason is StopReason.NATURAL_END
    assert decision.coverage_state == "partial"


def test_optional_type_errors_degrade_stably_and_invalid_ids_are_skipped() -> None:
    payload = _network_payload(
        [
            {
                "item_id": "typed-item",
                "title": 7,
                "price_cents": True,
                "original_price_cents": -1,
                "region": ["杭州"],
                "thumbnail_url": 9,
            },
            {"item_id": 123, "title": "没有字符串 ID"},
            {
                "item_id": "valid-item",
                "title": "字段正常",
                "price_cents": 10000,
                "original_price_cents": 12000,
                "region": None,
                "thumbnail_url": None,
            },
        ],
        cursor=None,
        has_more=False,
        total_count=2,
    )

    page = parse_search_page(payload, None, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.raw_item_count == 3
    assert len(page.raw_entries) == 3
    assert page.raw_entries[1] == {"item_id": 123, "title": "没有字符串 ID"}
    assert [item.item_id for item in page.items] == ["typed-item", "valid-item"]
    degraded = page.items[0]
    assert degraded.title is None
    assert degraded.price_cents is None
    assert degraded.original_price_cents is None
    assert degraded.region is None
    assert degraded.thumbnail_url is None
    assert degraded.list_snapshot["title"] == 7
    assert degraded.list_snapshot["price_cents"] is True
    assert page.pagination_safe is True
    assert page.is_partial is True
    assert len(page.issues) >= 6
    assert decision.stop_reason is StopReason.NATURAL_END
    assert decision.coverage_state == "partial"


def test_fingerprint_is_canonical_across_mapping_key_order() -> None:
    first = {
        "data": {
            "resultList": [
                {
                    "item_id": "stable-item",
                    "meta": {"b": 2, "a": 1},
                    "title": "稳定指纹",
                }
            ],
            "nextCursor": "cursor-2",
            "hasMore": True,
            "totalCount": 10,
        },
        "code": 0,
    }
    reordered = {
        "code": 0,
        "data": {
            "totalCount": 10,
            "hasMore": True,
            "nextCursor": "cursor-2",
            "resultList": [
                {
                    "title": "稳定指纹",
                    "meta": {"a": 1, "b": 2},
                    "item_id": "stable-item",
                }
            ],
        },
    }

    first_fingerprint = canonical_payload_fingerprint(first)
    second_fingerprint = canonical_payload_fingerprint(reordered)
    first_page = parse_search_page(first, None, cursor_in=None)
    second_page = parse_search_page(reordered, None, cursor_in=None)

    assert first_fingerprint == second_fingerprint
    assert len(first_fingerprint) == 64
    assert first_page.fingerprint == second_page.fingerprint == first_fingerprint


def test_same_page_duplicate_ids_keep_first_position_and_raw_count() -> None:
    raw_items = [
        {"item_id": "item-1", "title": "首次 item-1", "price_cents": 10000},
        {"item_id": "item-2", "title": "item-2", "price_cents": 20000},
        {"item_id": "item-1", "title": "重复 item-1", "price_cents": 99999},
    ]
    payload = _network_payload(
        raw_items,
        cursor=None,
        has_more=False,
        total_count=2,
    )

    page = parse_search_page(payload, None, cursor_in=None)

    assert page.raw_item_count == 3
    assert [item.item_id for item in page.items] == ["item-1", "item-2"]
    assert page.items[0].title == "首次 item-1"
    assert page.items[0].price_cents == 10000
    assert page.raw_entries == tuple(raw_items)
    assert page.is_partial is False


def test_same_page_duplicate_prefers_more_complete_list_evidence() -> None:
    page = parse_search_page(
        _network_payload(
            [
                {"item_id": "item-1"},
                {
                    "item_id": "item-1",
                    "title": "补全后的商品",
                    "price_cents": 123400,
                    "region": "杭州",
                },
            ],
            cursor=None,
            has_more=False,
            total_count=1,
        ),
        None,
        cursor_in=None,
    )

    assert len(page.items) == 1
    assert page.items[0].raw_position == 2
    assert page.items[0].first_position == 1
    assert (page.items[0].title, page.items[0].price_cents, page.items[0].region) == (
        "补全后的商品",
        123400,
        "杭州",
    )


def test_oversized_page_keeps_original_count_and_reports_snapshot_truncation() -> None:
    raw_items = [{"item_id": f"item-{index}"} for index in range(201)]
    page = parse_search_page(
        _network_payload(raw_items, cursor=None, has_more=False, total_count=201),
        None,
        cursor_in=None,
    )
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.raw_item_count == 201
    assert len(page.raw_entries) == 200
    assert page.raw_entries_truncated is True
    assert page.pagination_safe is False
    assert decision.stop_reason is StopReason.PARSE_ERROR
    assert decision.coverage_state == "partial"


def test_real_nested_network_item_shape_is_parsed_without_private_request_fields() -> None:
    raw_item = {
        "data": {
            "item": {
                "main": {
                    "exContent": {
                        "itemId": "nested-item",
                        "title": "小米 7S Pro 12+256",
                        "price": [{"text": "1599"}, {"text": ".00"}],
                        "oriPrice": "2299",
                        "area": "杭州",
                        "picUrl": "https://gw.alicdn.com/nested.jpg",
                    },
                    "targetUrl": "https://www.goofish.com/item?id=nested-item",
                }
            }
        }
    }
    page = parse_search_page(
        {"data": {"resultList": [raw_item]}},
        {"next_page_available": False},
        cursor_in=None,
    )
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.pagination_safe is True
    assert page.is_partial is True
    assert page.platform_item_count is None
    assert decision.stop_reason is StopReason.NATURAL_END
    assert decision.coverage_state == "partial"
    assert len(page.items) == 1
    item = page.items[0]
    assert (item.item_id, item.title, item.price_cents, item.original_price_cents) == (
        "nested-item",
        "小米 7S Pro 12+256",
        159900,
        229900,
    )
    assert item.list_snapshot == raw_item


@pytest.mark.parametrize(
    "payload",
    [
        _network_payload(
            [{"item_id": "item-1"}, {"item_id": "item-2"}],
            cursor=None,
            has_more=False,
            total_count=2,
        ),
        {"data": {"resultList": [], "emptyPage": True}},
    ],
)
def test_natural_end_requires_consistent_metadata_or_explicit_empty_marker(
    payload: Mapping[str, object],
) -> None:
    page = parse_search_page(payload, None, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.pagination_safe is True
    assert decision.should_continue is False
    assert decision.stop_reason is StopReason.NATURAL_END
    assert decision.coverage_state == "complete"


@pytest.mark.parametrize("duplicate_kind", ["fingerprint", "cursor"])
def test_duplicate_page_or_cursor_stops_with_partial_coverage(duplicate_kind: str) -> None:
    first_page = parse_search_page(
        _network_payload(
            [{"item_id": "item-1"}],
            cursor="cursor-2",
            has_more=True,
            total_count=10,
        ),
        None,
        cursor_in=None,
    )
    first = advance_search_pagination(SearchPaginationState.initial(), first_page)
    assert first.should_continue is True
    if duplicate_kind == "fingerprint":
        second_page = parse_search_page(
            _network_payload(
                [{"item_id": "item-1"}],
                cursor="cursor-2",
                has_more=True,
                total_count=10,
            ),
            None,
            cursor_in="cursor-2",
        )
    else:
        second_page = parse_search_page(
            _network_payload(
                [{"item_id": "item-2"}],
                cursor="cursor-2",
                has_more=True,
                total_count=10,
            ),
            None,
            cursor_in="cursor-2",
        )

    second = advance_search_pagination(first.state, second_page)

    assert second.should_continue is False
    assert second.stop_reason is StopReason.DUPLICATE_PAGE
    assert second.coverage_state == "partial"
    assert second.state.page_count == 2


def test_two_consecutive_pages_without_new_items_stop_partial() -> None:
    state = SearchPaginationState.initial()
    decisions: list[PaginationDecision] = []
    for cursor_in, cursor_out in (
        (None, "cursor-2"),
        ("cursor-2", "cursor-3"),
        ("cursor-3", "cursor-4"),
    ):
        page = parse_search_page(
            _network_payload(
                [{"item_id": "same-item"}],
                cursor=cursor_out,
                has_more=True,
                total_count=10,
            ),
            None,
            cursor_in=cursor_in,
        )
        decision = advance_search_pagination(state, page)
        decisions.append(decision)
        state = decision.state

    assert [len(decision.new_items) for decision in decisions] == [1, 0, 0]
    assert decisions[1].should_continue is True
    assert decisions[1].state.consecutive_pages_without_new_items == 1
    assert decisions[2].should_continue is False
    assert decisions[2].stop_reason is StopReason.TWO_PAGES_WITHOUT_NEW_ITEMS
    assert decisions[2].coverage_state == "partial"
    assert decisions[2].state.consecutive_pages_without_new_items == 2


def test_page_cap_stops_at_200_with_partial_coverage() -> None:
    state = SearchPaginationState.initial()
    final_decision = None
    for page_number in range(1, 201):
        is_last_page = page_number == 200
        cursor_in = None if page_number == 1 else f"cursor-{page_number}"
        page = parse_search_page(
            _network_payload(
                [{"item_id": f"item-{page_number}"}],
                cursor=None if is_last_page else f"cursor-{page_number + 1}",
                has_more=not is_last_page,
                total_count=200,
            ),
            None,
            cursor_in=cursor_in,
        )
        final_decision = advance_search_pagination(state, page)
        state = final_decision.state
        if page_number < 200:
            assert final_decision.should_continue is True

    assert final_decision is not None
    assert final_decision.should_continue is False
    assert final_decision.stop_reason is StopReason.PAGE_CAP
    assert final_decision.coverage_state == "partial"
    assert final_decision.state.page_count == 200
    assert len(final_decision.state.seen_item_ids) == 200


def test_explicit_empty_marker_rejects_contradictory_pagination_metadata() -> None:
    page = parse_search_page(
        {
            "data": {
                "resultList": [],
                "emptyPage": True,
                "hasMore": True,
                "nextCursor": "cursor-2",
                "totalCount": 99,
            }
        },
        None,
        cursor_in=None,
    )
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.pagination_safe is False
    assert decision.stop_reason is StopReason.PARSE_ERROR
    assert decision.coverage_state == "partial"

    cross_source_page = parse_search_page(
        {"data": {"resultList": [], "emptyPage": True}},
        {
            "items": [{"item_id": "dom-item", "title": "DOM 仍有商品"}],
            "next_page_available": True,
            "page_number": 1,
        },
        cursor_in=None,
    )
    cross_source_decision = advance_search_pagination(
        SearchPaginationState.initial(),
        cross_source_page,
    )
    assert cross_source_page.pagination_safe is False
    assert cross_source_decision.stop_reason is StopReason.PARSE_ERROR


@pytest.mark.parametrize(
    ("network_payload", "dom_payload"),
    [
        (
            _network_payload(
                [{"item_id": "network-item"}],
                cursor=None,
                has_more=False,
                total_count=1,
            ),
            {
                "items": [{"item_id": "network-item"}],
                "next_page_available": True,
                "platform_item_count": 1,
                "page_number": 1,
            },
        ),
        (
            _network_payload([], cursor=None, has_more=False, total_count=0),
            {
                "items": [{"item_id": "dom-only-item"}],
                "next_page_available": False,
                "platform_item_count": 0,
                "page_number": 1,
            },
        ),
        (
            _network_payload(
                [{"item_id": "network-item"}],
                cursor=None,
                has_more=False,
                total_count=1,
            ),
            {
                "items": [{"item_id": "different-dom-item"}],
                "next_page_available": False,
                "platform_item_count": 1,
                "page_number": 1,
            },
        ),
        (
            _network_payload(
                [{"item_id": "network-item"}],
                cursor=None,
                has_more=False,
                total_count=1,
            ),
            {
                "items": [{"item_id": "network-item"}, {"item_id": "extra-dom-item"}],
                "next_page_available": False,
                "platform_item_count": 1,
                "page_number": 1,
            },
        ),
    ],
)
def test_all_network_terminal_pages_reject_conflicting_dom_evidence(
    network_payload: Mapping[str, object],
    dom_payload: Mapping[str, object],
) -> None:
    page = parse_search_page(network_payload, dom_payload, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.pagination_safe is False
    assert decision.stop_reason is StopReason.PARSE_ERROR
    assert decision.coverage_state == "partial"


def test_invalid_network_item_list_falls_back_to_complete_dom_items() -> None:
    page = parse_search_page(
        {"data": {"unexpected": []}},
        _dom_payload(
            [{"item_id": "dom-fallback-item", "title": "DOM 降级商品", "price_cents": 88000}],
            cursor=None,
            has_more=False,
            total_count=1,
        ),
        cursor_in=None,
    )

    assert page.source == "dom_fallback"
    assert page.pagination_safe is True
    assert page.is_partial is True
    assert [item.item_id for item in page.items] == ["dom-fallback-item"]


@pytest.mark.parametrize(
    "payload",
    [
        _network_payload(
            [{"item_id": "item-1"}, {"item_id": "item-2"}],
            cursor="cursor-2",
            has_more=True,
            total_count=1,
        ),
        _network_payload(
            [{"item_id": "item-1"}, {"item_id": "item-2"}],
            cursor=None,
            has_more=False,
            total_count=10,
        ),
    ],
)
def test_platform_count_contradictions_stop_with_parse_error(
    payload: Mapping[str, object],
) -> None:
    page = parse_search_page(payload, None, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert decision.should_continue is False
    assert decision.stop_reason is StopReason.PARSE_ERROR
    assert decision.coverage_state == "partial"


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"hasMore": False, "nextCursor": None, "totalCount": 0}},
        {"data": {"resultList": [{"item_id": "item-1"}], "totalCount": 1}},
        {"data": "不是结构化对象"},
    ],
)
def test_missing_required_structure_or_pagination_metadata_is_partial_parse_error(
    payload: Mapping[str, object],
) -> None:
    page = parse_search_page(payload, None, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.pagination_safe is False
    assert page.is_partial is True
    assert page.issues
    assert decision.should_continue is False
    assert decision.stop_reason is StopReason.PARSE_ERROR
    assert decision.coverage_state == "partial"


@pytest.mark.parametrize(
    ("payload", "dom_payload", "should_continue", "expected_stop"),
    [
        (
            {"data": {"resultList": [{"item_id": "item-1"}], "hasMore": True, "totalCount": 10}},
            {"page_number": 1},
            True,
            None,
        ),
        (
            {"data": {"resultList": [{"item_id": "item-1"}], "hasMore": False, "nextCursor": None}},
            None,
            False,
            StopReason.NATURAL_END,
        ),
    ],
)
def test_cursor_and_platform_count_are_optional_pagination_evidence(
    payload: Mapping[str, object],
    dom_payload: Mapping[str, object] | None,
    should_continue: bool,
    expected_stop: StopReason | None,
) -> None:
    page = parse_search_page(payload, dom_payload, cursor_in=None)
    decision = advance_search_pagination(SearchPaginationState.initial(), page)

    assert page.pagination_safe is True
    assert decision.should_continue is should_continue
    assert decision.stop_reason is expected_stop


def test_two_search_pages_are_atomically_persisted_and_restored(
    search_database: tuple[sqlite3.Connection, str, int, int, int],
) -> None:
    connection, job_id, query_id, job_revision, query_revision = search_database
    first_time = datetime(2026, 7, 11, 8, 1, tzinfo=UTC)
    second_time = first_time + timedelta(minutes=1)
    first_page = parse_search_page(
        _network_payload(
            [
                {"item_id": "item-1", "title": "完整商品", "price_cents": 120000},
                {"item_id": "item-2"},
            ],
            cursor="cursor-2",
            has_more=True,
            total_count=3,
        ),
        None,
        cursor_in=None,
    )

    first_commit = commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=job_revision,
        expected_query_revision=query_revision,
        page=first_page,
        observed_at=first_time,
    )

    resumed = restore_search_pagination_state(connection, query_id)
    assert resumed.page_count == 1
    assert resumed.raw_item_count == 2
    assert resumed.seen_item_ids == frozenset({"item-1", "item-2"})
    assert resumed.next_cursor == "cursor-2"
    assert resumed.stopped is False
    assert connection.execute("SELECT count(*) FROM item_snapshot").fetchone()[0] == 1
    continuity_proofs = restore_search_continuity_proofs(connection, query_id)
    assert continuity_proofs == (
        SearchPageContinuityProof(
            page_number=1,
            cursor_in=None,
            cursor_out="cursor-2",
            content_fingerprint=first_page.fingerprint,
            page_number_evidence=None,
            has_more=True,
            platform_item_count=3,
        ),
    )
    validate_search_continuity_page(first_page, continuity_proofs[0])

    second_page = parse_search_page(
        _network_payload(
            [
                {"item_id": "item-2", "title": "第二页补全", "price_cents": 130000},
                {"item_id": "item-3", "title": "新增商品", "price_cents": 140000},
            ],
            cursor=None,
            has_more=False,
            total_count=3,
        ),
        None,
        cursor_in="cursor-2",
    )
    second_commit = commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=first_commit.job_revision,
        expected_query_revision=first_commit.query_revision,
        page=second_page,
        observed_at=second_time,
    )

    assert second_commit.decision.stop_reason is StopReason.NATURAL_END
    assert second_commit.decision.coverage_state == "complete"
    assert [
        tuple(row)
        for row in connection.execute(
            """
            SELECT page_number, raw_item_count, new_item_count,
                   json_array_length(parsed_snapshot_json, '$.raw_entries')
            FROM search_page ORDER BY page_number
            """
        )
    ] == [(1, 2, 2, 2), (2, 2, 1, 2)]
    assert connection.execute("SELECT count(*) FROM catalog_item").fetchone()[0] == 3
    assert connection.execute("SELECT count(*) FROM item_snapshot").fetchone()[0] == 3
    assert connection.execute("SELECT count(*) FROM query_item").fetchone()[0] == 3

    assert connection.execute("SELECT count(*) FROM research_item").fetchone()[0] == 3
    query = connection.execute(
        """
        SELECT state, coverage_state, page_count, raw_item_count,
               unique_item_count, relevant_item_count, stop_reason, revision
        FROM query_variant WHERE query_id = ?
        """,
        (query_id,),
    ).fetchone()
    assert query is not None
    assert tuple(query) == ("completed", "complete", 2, 4, 3, 0, "natural_end", 2)
    item_two = connection.execute(
        "SELECT first_seen_at, last_seen_at FROM catalog_item WHERE item_id = 'item-2'"
    ).fetchone()
    assert item_two is not None
    assert tuple(item_two) == (
        first_time.isoformat(timespec="milliseconds"),
        second_time.isoformat(timespec="milliseconds"),
    )
    item_two_query = connection.execute(
        """
        SELECT first_page_id, first_position, discovered_at, last_seen_at
        FROM query_item WHERE query_id = ? AND item_id = 'item-2'
        """,
        (query_id,),
    ).fetchone()
    assert item_two_query is not None
    assert tuple(item_two_query) == (
        first_commit.page_id,
        2,
        first_time.isoformat(timespec="milliseconds"),
        second_time.isoformat(timespec="milliseconds"),
    )
    final_state = restore_search_pagination_state(connection, query_id)
    assert final_state.stopped is True
    assert final_state.next_cursor is None
    assert final_state.page_count == 2


@pytest.mark.parametrize("drift", ["fingerprint", "cursor", "dom_page"])
def test_search_continuity_proof_rejects_content_cursor_and_dom_page_drift(drift: str) -> None:
    base_payload = _network_payload(
        [{"item_id": "item-1", "title": "原始商品", "price_cents": 120000}],
        cursor="cursor-2",
        has_more=True,
        total_count=3,
    )
    original = parse_search_page(base_payload, {"current_page": 1}, cursor_in=None)
    proof = SearchPageContinuityProof(
        page_number=1,
        cursor_in=None,
        cursor_out=original.cursor_out,
        content_fingerprint=original.fingerprint,
        page_number_evidence=original.page_number_evidence,
        has_more=original.has_more,
        platform_item_count=original.platform_item_count,
    )

    if drift == "fingerprint":
        payload = _network_payload(
            [{"item_id": "item-1", "title": "内容已经漂移", "price_cents": 120000}],
            cursor="cursor-2",
            has_more=True,
            total_count=3,
        )
        page = parse_search_page(payload, {"current_page": 1}, cursor_in=None)
    elif drift == "cursor":
        payload = _network_payload(
            [{"item_id": "item-1", "title": "原始商品", "price_cents": 120000}],
            cursor="changed-cursor",
            has_more=True,
            total_count=3,
        )
        page = parse_search_page(payload, {"current_page": 1}, cursor_in=None)
    else:
        page = parse_search_page(base_payload, {"current_page": 2}, cursor_in=None)

    with pytest.raises(SearchContinuityError):
        validate_search_continuity_page(page, proof)


def test_duplicate_item_persists_selected_snapshot_and_first_position_separately(
    search_database: tuple[sqlite3.Connection, str, int, int, int],
) -> None:
    connection, job_id, query_id, job_revision, query_revision = search_database
    page = parse_search_page(
        _network_payload(
            [
                {"item_id": "duplicate-item"},
                {"item_id": "duplicate-item", "title": "完整证据", "price_cents": 99000},
            ],
            cursor=None,
            has_more=False,
            total_count=1,
        ),
        None,
        cursor_in=None,
    )
    commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=job_revision,
        expected_query_revision=query_revision,
        page=page,
        observed_at=datetime(2026, 7, 11, 8, 3, tzinfo=UTC),
    )

    snapshot_position = connection.execute(
        "SELECT list_position FROM item_snapshot WHERE item_id = 'duplicate-item'"
    ).fetchone()
    first_position = connection.execute(
        "SELECT first_position FROM query_item WHERE item_id = 'duplicate-item'"
    ).fetchone()
    assert snapshot_position is not None and int(snapshot_position[0]) == 2
    assert first_position is not None and int(first_position[0]) == 1


def test_search_page_failure_rolls_back_page_items_and_revisions(
    search_database: tuple[sqlite3.Connection, str, int, int, int],
) -> None:
    connection, job_id, query_id, job_revision, query_revision = search_database
    connection.execute(
        """
        CREATE TRIGGER test_abort_search_query_update
        BEFORE UPDATE OF page_count ON query_variant
        WHEN NEW.page_count > OLD.page_count
        BEGIN
            SELECT RAISE(ABORT, '测试搜索检查点回滚');
        END
        """
    )
    page = parse_search_page(
        _network_payload(
            [{"item_id": "rollback-item", "title": "不得残留", "price_cents": 10000}],
            cursor="cursor-2",
            has_more=True,
            total_count=2,
        ),
        None,
        cursor_in=None,
    )

    with pytest.raises(SearchPersistenceError, match="全部变更已回滚"):
        commit_search_page_checkpoint(
            connection,
            job_id=job_id,
            query_id=query_id,
            expected_job_revision=job_revision,
            expected_query_revision=query_revision,
            page=page,
            observed_at=datetime(2026, 7, 11, 8, 1, tzinfo=UTC),
        )

    for table in ("search_page", "catalog_item", "item_snapshot", "query_item", "research_item"):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    query_revision_row = connection.execute(
        "SELECT revision, page_count FROM query_variant WHERE query_id = ?",
        (query_id,),
    ).fetchone()
    assert query_revision_row is not None
    assert tuple(query_revision_row) == (query_revision, 0)
    assert (
        connection.execute(
            "SELECT revision FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        == job_revision
    )


def test_committed_page_replay_is_rejected_before_any_new_write(
    search_database: tuple[sqlite3.Connection, str, int, int, int],
) -> None:
    connection, job_id, query_id, job_revision, query_revision = search_database
    page = parse_search_page(
        _network_payload(
            [{"item_id": "stable-item", "title": "已提交", "price_cents": 10000}],
            cursor="cursor-2",
            has_more=True,
            total_count=2,
        ),
        None,
        cursor_in=None,
    )
    committed = commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=job_revision,
        expected_query_revision=query_revision,
        page=page,
        observed_at=datetime(2026, 7, 11, 8, 1, tzinfo=UTC),
    )

    with pytest.raises(SearchPersistenceError, match="禁止重放或跳页"):
        commit_search_page_checkpoint(
            connection,
            job_id=job_id,
            query_id=query_id,
            expected_job_revision=committed.job_revision,
            expected_query_revision=committed.query_revision,
            page=page,
            observed_at=datetime(2026, 7, 11, 8, 2, tzinfo=UTC),
        )

    assert connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM item_snapshot").fetchone()[0] == 1
    assert (
        connection.execute(
            "SELECT revision FROM query_variant WHERE query_id = ?",
            (query_id,),
        ).fetchone()[0]
        == committed.query_revision
    )
    assert (
        connection.execute(
            "SELECT revision FROM research_job WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        == committed.job_revision
    )


def test_cursorless_replay_requires_next_dom_page_number_before_write(
    search_database: tuple[sqlite3.Connection, str, int, int, int],
) -> None:
    connection, job_id, query_id, job_revision, query_revision = search_database
    first_page = parse_search_page(
        {"data": {"resultList": [{"item_id": "cursorless-item"}], "hasMore": True}},
        {"page_number": 1},
        cursor_in=None,
    )
    committed = commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=job_revision,
        expected_query_revision=query_revision,
        page=first_page,
        observed_at=datetime(2026, 7, 11, 8, 1, tzinfo=UTC),
    )

    with pytest.raises(SearchPersistenceError, match="DOM 当前页码"):
        commit_search_page_checkpoint(
            connection,
            job_id=job_id,
            query_id=query_id,
            expected_job_revision=committed.job_revision,
            expected_query_revision=committed.query_revision,
            page=first_page,
            observed_at=datetime(2026, 7, 11, 8, 2, tzinfo=UTC),
        )

    assert connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 1
    checkpoint_row = connection.execute(
        "SELECT revision, page_count FROM query_variant WHERE query_id = ?",
        (query_id,),
    ).fetchone()
    assert checkpoint_row is not None
    assert tuple(checkpoint_row) == (committed.query_revision, 1)


def test_duplicate_terminal_page_is_saved_as_partial_evidence(
    search_database: tuple[sqlite3.Connection, str, int, int, int],
) -> None:
    connection, job_id, query_id, job_revision, query_revision = search_database
    payload = _network_payload(
        [{"item_id": "same-item", "title": "重复页", "price_cents": 10000}],
        cursor="cursor-2",
        has_more=True,
        total_count=2,
    )
    first = commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=job_revision,
        expected_query_revision=query_revision,
        page=parse_search_page(payload, None, cursor_in=None),
        observed_at=datetime(2026, 7, 11, 8, 1, tzinfo=UTC),
    )
    duplicate = commit_search_page_checkpoint(
        connection,
        job_id=job_id,
        query_id=query_id,
        expected_job_revision=first.job_revision,
        expected_query_revision=first.query_revision,
        page=parse_search_page(payload, None, cursor_in="cursor-2"),
        observed_at=datetime(2026, 7, 11, 8, 2, tzinfo=UTC),
    )

    assert duplicate.decision.stop_reason is StopReason.DUPLICATE_PAGE
    assert duplicate.decision.coverage_state == "partial"
    assert connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 2
    query = connection.execute(
        "SELECT state, coverage_state, stop_reason FROM query_variant WHERE query_id = ?",
        (query_id,),
    ).fetchone()
    assert query is not None
    assert tuple(query) == ("partial", "partial", "duplicate_page")
    restored = restore_search_pagination_state(connection, query_id)
    assert restored.stopped is True
    assert restored.page_count == 2


def test_reopened_database_restores_cursorless_dom_pagination(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    first_connection = initialize_database(config.paths.database_path)
    repository = ResearchRepository(first_connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="小米7sPRO12+256"),
        now=datetime(2026, 7, 11, 9, 0, tzinfo=UTC),
    ).job
    collecting = repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        coverage_state="collecting",
        now=datetime(2026, 7, 11, 9, 0, tzinfo=UTC),
    )
    query = repository.get_query_checkpoints(created.job_id)[0]
    first_page = parse_search_page(
        {"data": {"resultList": [{"item_id": "restart-1", "title": "第一页", "price_cents": 10000}]}},
        {"next_page_available": True, "page_number": 1},
        cursor_in=None,
    )
    first = commit_search_page_checkpoint(
        first_connection,
        job_id=created.job_id,
        query_id=query.query_id,
        expected_job_revision=collecting.revision,
        expected_query_revision=query.revision,
        page=first_page,
        observed_at=datetime(2026, 7, 11, 9, 1, tzinfo=UTC),
    )
    first_connection.close()

    reopened = initialize_database(config.paths.database_path)
    try:
        restored = restore_search_pagination_state(reopened, query.query_id)
        assert restored.page_count == 1
        assert restored.raw_item_count == 1
        assert restored.seen_item_ids == frozenset({"restart-1"})
        assert restored.seen_fingerprints == frozenset({first_page.fingerprint})
        assert restored.seen_cursors == frozenset()
        assert restored.consecutive_pages_without_new_items == 0
        assert restored.platform_item_count is None
        assert restored.next_cursor is None
        assert restored.has_gaps is True
        assert restored.stopped is False
        assert (
            reopened.execute(
                "SELECT coverage_state FROM query_variant WHERE query_id = ?",
                (query.query_id,),
            ).fetchone()[0]
            == "partial"
        )

        second = commit_search_page_checkpoint(
            reopened,
            job_id=created.job_id,
            query_id=query.query_id,
            expected_job_revision=first.job_revision,
            expected_query_revision=first.query_revision,
            page=parse_search_page(
                {"data": {"resultList": [{"item_id": "restart-2", "title": "第二页", "price_cents": 20000}]}},
                {"next_page_available": False, "page_number": 2},
                cursor_in=None,
            ),
            observed_at=datetime(2026, 7, 11, 9, 2, tzinfo=UTC),
        )
        assert second.decision.stop_reason is StopReason.NATURAL_END
        assert second.decision.coverage_state == "partial"
        assert reopened.execute("SELECT count(*) FROM search_page").fetchone()[0] == 2
    finally:
        reopened.close()
