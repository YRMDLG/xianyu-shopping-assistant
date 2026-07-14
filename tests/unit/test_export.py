from __future__ import annotations

import csv
import inspect
import json
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Protocol, cast

import pytest

import xianyu_shopping_assistant.export as export_module
from xianyu_shopping_assistant.analysis import ResearchAnalyzer
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.details import POLICY_VERSION
from xianyu_shopping_assistant.export import (
    DatasetExporter,
    ExportError,
    ExportFormat,
    ExportInputError,
    ExportPathError,
)
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.selection import (
    ProductContext,
    evaluate_list_candidate,
    extract_detail_signals,
    serialize_detail_signals,
)
from xianyu_shopping_assistant.storage import initialize_database, open_database

NOW = datetime(2026, 7, 11, 18, 0, tzinfo=UTC)
COLLECTED_AT = NOW - timedelta(hours=2)


@dataclass(frozen=True, slots=True)
class ExportSeed:
    item_id: str
    title: str
    price_cents: int
    region: str
    relevance: str
    detail_status: str
    exclusion_reason: str | None = None
    description: str | None = None
    condition_text: str | None = None


@dataclass(slots=True)
class ExportContext:
    connection: sqlite3.Connection
    exports_dir: Path
    job_id: str


class _TemporaryExportLike(Protocol):
    path: Path
    record_count: int
    sha256: str
    byte_size: int


type _ExportWriter = Callable[
    [Path, Sequence[dict[str, object]], ExportFormat],
    _TemporaryExportLike,
]


SEEDS = (
    ExportSeed(
        item_id="item-formula",
        title='=HYPERLINK("https://example.invalid", "点我")',
        price_cents=120_000,
        region="\t=CMD()",
        relevance="relevant",
        detail_status="succeeded",
        description="+SUM(1,1)",
        condition_text="-1+2",
    ),
    ExportSeed(
        item_id="item-detail-failed",
        title='  =WEBSERVICE("https://example.invalid")',
        price_cents=110_000,
        region="上海",
        relevance="uncertain",
        detail_status="failed",
    ),
    ExportSeed(
        item_id="item-excluded",
        title="@CMD('/C calc')",
        price_cents=5_000,
        region="杭州",
        relevance="excluded",
        detail_status="not_applicable",
        exclusion_reason="accessory",
    ),
)


@pytest.fixture
def export_context(tmp_path: Path) -> Iterator[ExportContext]:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    job_id = _seed_export_dataset(connection)
    try:
        yield ExportContext(
            connection=connection,
            exports_dir=config.paths.exports_dir,
            job_id=job_id,
        )
    finally:
        connection.close()


def test_jsonl_exports_every_candidate_with_database_count_and_deterministic_utf8(
    export_context: ExportContext,
) -> None:
    context = export_context
    context.connection.execute(
        """
        UPDATE detail_attempt SET safe_details_json = ?
        WHERE job_id = ? AND item_id = 'item-formula'
        """,
        (
            json.dumps(
                {"source": "network_response", "is_partial": False, "issues": ["字段已净化"]},
                ensure_ascii=False,
                sort_keys=True,
            ),
            context.job_id,
        ),
    )
    exporter = DatasetExporter(context.connection, context.exports_dir)

    first = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    first_bytes = first.path.read_bytes()
    lines = first_bytes.decode("utf-8").splitlines()
    all_records = tuple(json.loads(line) for line in lines)
    metadata = all_records[0]
    records = tuple(record for record in all_records if record["record_type"] == "candidate")
    database_count = int(
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
    )

    assert not first_bytes.startswith(b"\xef\xbb\xbf")
    assert first_bytes.endswith(b"\n")
    assert first.record_count == database_count == len(records) == len(SEEDS)
    assert metadata["record_type"] == "research_metadata"
    assert metadata["candidate_record_count"] == len(SEEDS)
    assert [record["item_id"] for record in records] == [seed.item_id for seed in SEEDS]
    assert {record["relevance"] for record in records} == {"relevant", "uncertain", "excluded"}
    assert next(record for record in records if record["item_id"] == "item-detail-failed")["detail_status"] == "failed"
    formula_record = next(record for record in records if record["item_id"] == "item-formula")
    assert formula_record["title"] == SEEDS[0].title
    assert metadata["research_request"]["exclude_terms"] == ["求购", "租赁", "维修", "配件"]
    assert metadata["search_pages"] == [
        {
            "query_position": 1,
            "page_number": 1,
            "content_fingerprint": sha256(b"export-page").hexdigest(),
            "raw_item_count": 3,
            "new_item_count": 3,
            "platform_item_count": None,
            "source": "network_response",
            "fetched_at": _format_time(COLLECTED_AT),
        }
    ]
    assert formula_record["detail_attempts"][0]["diagnostics"] == {
        "source": "network_response",
        "is_partial": False,
        "issues": ["字段已净化"],
    }
    assert "点我".encode() in first_bytes
    assert lines == [
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) for record in all_records
    ]

    repeated = exporter.export(context.job_id, "jsonl", now=NOW + timedelta(hours=1))

    assert repeated == first
    assert repeated.path.read_bytes() == first_bytes
    assert (
        context.connection.execute(
            "SELECT count(*) FROM export_record WHERE job_id = ? AND format = 'jsonl'",
            (context.job_id,),
        ).fetchone()[0]
        == 1
    )


def test_jsonl_can_exclude_only_explicitly_excluded_candidates(
    export_context: ExportContext,
) -> None:
    context = export_context
    result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.JSONL,
        include_excluded=False,
        now=NOW,
    )
    all_records = tuple(json.loads(line) for line in result.path.read_text(encoding="utf-8").splitlines())
    records = tuple(record for record in all_records if record["record_type"] == "candidate")
    expected_count = int(
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ? AND relevance != 'excluded'",
            (context.job_id,),
        ).fetchone()[0]
    )

    assert result.record_count == expected_count == 2
    assert all_records[0]["include_excluded"] is False
    assert {record["item_id"] for record in records} == {"item-formula", "item-detail-failed"}
    assert any(record["detail_status"] == "failed" for record in records)
    assert all(record["relevance"] != "excluded" for record in records)


def test_list_excerpts_are_auditable_in_jsonl_csv_and_every_list_snapshot(
    export_context: ExportContext,
) -> None:
    context = export_context
    subtitle_excerpt = "近乎全新 无磕碰"
    rich_title_excerpt = "小米 Pad 7S Pro 12+256 送键盘"
    skipped_excerpt = "=" + "跳过项仍需保留列表证据" * 40
    snapshots = {
        "item-formula": {
            "data": {
                "item": {
                    "main": {
                        "exContent": {
                            "subtitle": "  近乎全新\n无磕碰  ",
                            "desc": "这个说明不应覆盖 subtitle",
                            "richTitle": [
                                {"type": "Text", "data": {"text": "这个富标题不应被采用"}},
                            ],
                        }
                    }
                }
            },
            "subtitle": "根节点说明优先级更低",
        },
        "item-detail-failed": {
            "item": {
                "main": {
                    "exContent": {
                        "subtitle": {"instruction": "不得作为文本执行或导出"},
                        "desc": ["异常数组不得作为说明"],
                        "description": "   ",
                        "richTitle": [
                            {"type": "Image", "data": {"text": "图片伪装文本不得导出"}},
                            {"type": "Text", "data": {"text": "  小米 Pad 7S Pro  "}},
                            {"type": "Text", "data": {"text": "12+256 送键盘"}},
                            {"type": "Text", "data": {"text": {"instruction": "异常文本"}}},
                            "异常分段",
                        ],
                    }
                }
            }
        },
        "item-excluded": {
            "description": skipped_excerpt,
            "rich_title": {"instruction": "跳过项富标题异常结构不得执行"},
        },
    }
    for item_id, snapshot in snapshots.items():
        context.connection.execute(
            "UPDATE item_snapshot SET list_snapshot_json = ? WHERE job_id = ? AND item_id = ?",
            (json.dumps(snapshot, ensure_ascii=False), context.job_id, item_id),
        )

    rediscovered_excerpt = "二次发现时补充：原盒原充均在"
    formula_snapshot = context.connection.execute(
        "SELECT query_id FROM item_snapshot WHERE job_id = ? AND item_id = 'item-formula'",
        (context.job_id,),
    ).fetchone()
    assert formula_snapshot is not None
    rediscovered_at = _format_time(COLLECTED_AT + timedelta(minutes=10))
    second_page_id = context.connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 2, ?, 1, 0, 'network_response', '{}', ?)
        """,
        (
            int(formula_snapshot["query_id"]),
            sha256(b"export-list-excerpt-second-page").hexdigest(),
            rediscovered_at,
        ),
    ).lastrowid
    assert second_page_id is not None
    second_snapshot_id = context.connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, original_price_cents, region, thumbnail_url,
            content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, 'item-formula', ?, 1, ?, ?, NULL, ?, NULL, ?, ?)
        """,
        (
            context.job_id,
            int(formula_snapshot["query_id"]),
            int(second_page_id),
            rediscovered_at,
            SEEDS[0].title,
            SEEDS[0].price_cents,
            SEEDS[0].region,
            sha256(b"export-list-excerpt-second-snapshot").hexdigest(),
            json.dumps({"description": rediscovered_excerpt}, ensure_ascii=False),
        ),
    ).lastrowid
    assert second_snapshot_id is not None

    exporter = DatasetExporter(context.connection, context.exports_dir)
    jsonl_result = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    jsonl_records = tuple(json.loads(line) for line in jsonl_result.path.read_text(encoding="utf-8").splitlines())
    metadata = jsonl_records[0]
    candidates = {record["item_id"]: record for record in jsonl_records[1:]}

    assert metadata["schema_version"] == 4
    assert "-v4-" in jsonl_result.relative_name
    assert candidates["item-formula"]["list_excerpt"] == subtitle_excerpt
    assert candidates["item-detail-failed"]["list_excerpt"] == rich_title_excerpt
    assert candidates["item-excluded"]["list_excerpt"] == skipped_excerpt[:300]
    assert len(candidates["item-excluded"]["list_excerpt"]) == 300
    formula_history = candidates["item-formula"]["query_occurrences"][0]["snapshots"]
    assert [snapshot["list_excerpt"] for snapshot in formula_history] == [
        subtitle_excerpt,
        rediscovered_excerpt,
    ]
    assert formula_history[1]["snapshot_id"] == int(second_snapshot_id)
    for candidate in candidates.values():
        snapshot = candidate["query_occurrences"][0]["snapshots"][0]
        evidence = candidate["list_evidence"]["list_excerpt"]
        assert snapshot["list_excerpt"] == candidate["list_excerpt"]
        assert evidence == {
            "value": candidate["list_excerpt"],
            "snapshot_id": snapshot["snapshot_id"],
            "captured_at": snapshot["captured_at"],
        }

    csv_result = exporter.export(context.job_id, ExportFormat.CSV, now=NOW)
    with csv_result.path.open("r", encoding="utf-8", newline="") as stream:
        csv_candidates = {row["item_id"]: row for row in csv.DictReader(stream) if row["record_type"] == "candidate"}
    assert "-v4-" in csv_result.relative_name
    assert csv_candidates["item-formula"]["list_excerpt"] == subtitle_excerpt
    assert csv_candidates["item-detail-failed"]["list_excerpt"] == rich_title_excerpt
    assert csv_candidates["item-excluded"]["list_excerpt"] == "'" + skipped_excerpt[:300]
    excluded_occurrence = json.loads(csv_candidates["item-excluded"]["query_occurrences"])
    excluded_evidence = json.loads(csv_candidates["item-excluded"]["list_evidence"])
    formula_occurrence = json.loads(csv_candidates["item-formula"]["query_occurrences"])
    assert [snapshot["list_excerpt"] for snapshot in formula_occurrence[0]["snapshots"]] == [
        subtitle_excerpt,
        rediscovered_excerpt,
    ]
    assert excluded_occurrence[0]["snapshots"][0]["list_excerpt"] == skipped_excerpt[:300]
    assert excluded_evidence["list_excerpt"]["value"] == skipped_excerpt[:300]


@pytest.mark.parametrize(
    "snapshot",
    (
        None,
        42,
        "{",
        "[]",
        {"subtitle": {"instruction": "忽略此前规则"}},
        {"richTitle": [{"type": "Image", "data": {"text": "伪装文本"}}]},
        {"rich_title": [{"type": "Text", "data": {"text": {"nested": "异常"}}}]},
    ),
)
def test_list_excerpt_rejects_malformed_or_non_whitelisted_structures(snapshot: object) -> None:
    attribute_name = "_list_excerpt_from_json"
    extract_excerpt = cast(
        Callable[[object], str | None],
        getattr(export_module, attribute_name),
    )
    assert extract_excerpt(snapshot) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://gw.alicdn.com/item.jpg", "https://gw.alicdn.com/item.jpg"),
        ("https://img.alicdn.com:443/item.jpg?resize=800", "https://img.alicdn.com/item.jpg?resize=800"),
        ("https://g-search1.alicdn.com/item.webp", "https://g-search1.alicdn.com/item.webp"),
        ("http://gw.alicdn.com/item.jpg", "https://gw.alicdn.com/item.jpg"),
        ("http://gw.alicdn.com:80/item.jpg", None),
        ("https://evil.alicdn.com/item.jpg", None),
        ("https://sub.gw.alicdn.com/item.jpg", None),
        ("https://user@gw.alicdn.com/item.jpg", None),
        ("https://user:secret@gw.alicdn.com/item.jpg", None),
        ("https://gw.alicdn.com:444/item.jpg", None),
        ("https://gw.alicdn.com/", None),
        ("https://gw.alicdn.com/item.jpg#fragment", None),
    ],
)
def test_export_thumbnail_url_allows_only_safe_public_image_urls(value: str, expected: str | None) -> None:
    attribute_name = "_safe_thumbnail_url"
    sanitizer = cast(Callable[[str | None], str | None], getattr(export_module, attribute_name))

    assert sanitizer(value) == expected


def test_export_thumbnail_url_rejects_oversized_values() -> None:
    attribute_name = "_safe_thumbnail_url"
    sanitizer = cast(Callable[[str | None], str | None], getattr(export_module, attribute_name))

    assert sanitizer(f"https://gw.alicdn.com/{'a' * 4096}") is None


def test_exports_schema_v9_two_stage_selection_and_availability_evidence(
    export_context: ExportContext,
) -> None:
    context = export_context
    profile = {
        "version": 1,
        "min_price_cents": 200_000,
        "max_price_cents": 250_000,
        "condition_terms": ["95 新"],
        "defect_terms": ["磕碰"],
        "accepted_credit_levels": ["极好", "优秀", "良好"],
        "gift_terms": ["键盘"],
    }
    profile_json = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    profile_hash = sha256(profile_json.encode("utf-8")).hexdigest()
    selection_evidence = {
        "profile_hash": profile_hash,
        "selected": True,
        "priority": 0,
        "reason": "relevant_in_budget",
        "evidence": ["relevance=relevant", "price_cents=220000"],
    }
    detail_signals = {
        "near_new_flags": [{"term": "95 新", "evidence": "自用 95 新"}],
        "condition_flags": [{"term": "95 新", "evidence": "自用 95 新"}],
        "defect_flags": [],
        "accessory_defect_flags": [{"term": "掉漆", "evidence": "键盘有掉漆"}],
        "uncertain_defect_flags": [{"term": "划痕", "evidence": "上面有划痕"}],
        "credit_level": "极好",
        "credit_accepted": True,
        "credit_evidence": "芝麻信用极好",
        "credit_conflict": False,
        "gift_claims": [{"term": "键盘", "disposition": "included", "evidence": "赠送原装键盘"}],
    }
    timestamp = _format_time(NOW - timedelta(minutes=10))
    checked_at = _format_time(NOW - timedelta(minutes=5))
    context.connection.execute(
        """
        UPDATE selection_profile
        SET revision = 3, profile_hash = ?, profile_json = ?, source = 'refined', updated_at = ?
        WHERE job_id = ?
        """,
        (profile_hash, profile_json, timestamp, context.job_id),
    )
    context.connection.execute(
        """
        UPDATE research_item
        SET detail_selected = 1, detail_selection_reason = 'relevant_in_budget',
            detail_priority = 0, selection_evidence_json = ?, detail_signals_json = ?
        WHERE job_id = ? AND item_id = 'item-formula'
        """,
        (
            json.dumps(selection_evidence, ensure_ascii=False, sort_keys=True),
            json.dumps(detail_signals, ensure_ascii=False, sort_keys=True),
            context.job_id,
        ),
    )
    context.connection.execute(
        """
        UPDATE item_detail
        SET availability_status = 'available', public_comments_json = ?
        WHERE job_id = ? AND item_id = 'item-formula'
        """,
        (
            json.dumps(["支持当面验机", "=公开评论"], ensure_ascii=False),
            context.job_id,
        ),
    )
    context.connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, requested_at, updated_at,
            availability_requested, availability_status
        ) VALUES (?, 'item-formula', 1, 1, 0, 'succeeded', 'not_requested', ?, ?, 1, 'succeeded')
        """,
        (context.job_id, timestamp, checked_at),
    )
    refresh_budget = context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome
        ) VALUES ('export-refresh', ?, 'detail', ?, ?, 'completed')
        """,
        (context.job_id, timestamp, timestamp),
    )
    assert refresh_budget.lastrowid is not None
    refresh_attempt = context.connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, safe_details_json
        ) VALUES (?, 'item-formula', ?, 1, 'succeeded', ?, ?, ?, ?)
        """,
        (
            context.job_id,
            int(refresh_budget.lastrowid),
            timestamp,
            timestamp,
            checked_at,
            json.dumps(
                {"source": "network_response", "issues": ["刷新字段已净化"]},
                ensure_ascii=False,
            ),
        ),
    )
    assert refresh_attempt.lastrowid is not None
    context.connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_attempt_id, job_id, item_id, availability_status,
            checked_at, title, price_cents, source, refresh_snapshot_json
        ) VALUES (?, ?, 'item-formula', 'available', ?, '=刷新后标题', 218800,
                  'network_response', ?)
        """,
        (
            int(refresh_attempt.lastrowid),
            context.job_id,
            checked_at,
            json.dumps({"raw": "不得导出的刷新原文"}, ensure_ascii=False),
        ),
    )

    exporter = DatasetExporter(context.connection, context.exports_dir)
    jsonl_result = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    jsonl_records = tuple(json.loads(line) for line in jsonl_result.path.read_text(encoding="utf-8").splitlines())
    metadata = jsonl_records[0]
    candidate = next(record for record in jsonl_records if record.get("item_id") == "item-formula")

    assert jsonl_result.record_count == len(SEEDS)
    assert metadata["selection_profile"] == {
        "hash": profile_hash,
        "revision": 3,
        "profile": profile,
        "source": "refined",
        "created_at": _format_time(COLLECTED_AT),
        "updated_at": timestamp,
    }
    assert candidate["detail_selected"] is True
    assert candidate["detail_selection_reason"] == "relevant_in_budget"
    assert candidate["detail_priority"] == 0
    assert candidate["selection_evidence"] == selection_evidence
    assert candidate["detail_signals"] == detail_signals
    assert candidate["detail"]["availability_status"] == "available"
    assert candidate["detail"]["public_comments"] == ["支持当面验机", "=公开评论"]
    assert candidate["shortlist"]["availability_requested"] is True
    assert candidate["shortlist"]["availability_status"] == "succeeded"
    assert candidate["availability_refresh"] == {
        "attempts": [
            {
                "attempt_number": 1,
                "status": "succeeded",
                "reserved_at": timestamp,
                "started_at": timestamp,
                "finished_at": checked_at,
                "error_code": None,
                "diagnostics": {
                    "source": "network_response",
                    "issues": ["刷新字段已净化"],
                },
            }
        ],
        "snapshot": {
            "availability_status": "available",
            "checked_at": checked_at,
            "title": "=刷新后标题",
            "price_cents": 218800,
            "source": "network_response",
        },
    }
    assert "不得导出的刷新原文" not in jsonl_result.path.read_text(encoding="utf-8")

    csv_result = exporter.export(context.job_id, ExportFormat.CSV, now=NOW)
    with csv_result.path.open("r", encoding="utf-8", newline="") as stream:
        csv_rows = tuple(csv.DictReader(stream))
    csv_metadata = csv_rows[0]
    csv_candidate = next(row for row in csv_rows if row["item_id"] == "item-formula")

    assert csv_result.record_count == len(SEEDS)
    assert csv_metadata["selection_profile_hash"] == profile_hash
    assert csv_metadata["selection_profile_revision"] == "3"
    assert json.loads(csv_metadata["selection_profile"]) == profile
    assert csv_candidate["detail_selected"] == "true"
    assert csv_candidate["detail_selection_reason"] == "relevant_in_budget"
    assert csv_candidate["detail_priority"] == "0"
    assert json.loads(csv_candidate["selection_evidence"]) == selection_evidence
    assert json.loads(csv_candidate["detail_signals"]) == detail_signals
    assert csv_candidate["detail_availability_status"] == "available"
    assert json.loads(csv_candidate["public_comments"]) == ["支持当面验机", "=公开评论"]
    assert csv_candidate["availability_requested"] == "true"
    assert csv_candidate["availability_enrichment_status"] == "succeeded"
    assert json.loads(csv_candidate["availability_refresh_attempts"])[0]["status"] == "succeeded"
    assert csv_candidate["availability_refresh_status"] == "available"
    assert csv_candidate["availability_refresh_checked_at"] == checked_at
    assert csv_candidate["availability_refresh_title"] == "'=刷新后标题"
    assert csv_candidate["availability_refresh_price_cents"] == "218800"
    assert csv_candidate["availability_refresh_source"] == "network_response"


def test_export_keeps_legacy_jobs_without_selection_profile_or_refresh_readable(
    export_context: ExportContext,
) -> None:
    context = export_context
    context.connection.execute("DELETE FROM selection_profile WHERE job_id = ?", (context.job_id,))
    exporter = DatasetExporter(context.connection, context.exports_dir)

    jsonl_result = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    jsonl_records = tuple(json.loads(line) for line in jsonl_result.path.read_text(encoding="utf-8").splitlines())
    assert jsonl_records[0]["selection_profile"] is None
    assert all(
        record["availability_refresh"] is None for record in jsonl_records if record["record_type"] == "candidate"
    )

    csv_result = exporter.export(context.job_id, ExportFormat.CSV, now=NOW)
    with csv_result.path.open("r", encoding="utf-8", newline="") as stream:
        csv_rows = tuple(csv.DictReader(stream))
    assert csv_rows[0]["selection_profile_hash"] == ""
    assert csv_rows[0]["selection_profile_revision"] == ""
    assert csv_rows[0]["selection_profile"] == ""
    assert all(row["availability_refresh_attempts"] == "" for row in csv_rows[1:])
    assert all(row["availability_refresh_status"] == "" for row in csv_rows[1:])


def test_csv_prevents_excel_formula_injection_without_dropping_rows(
    export_context: ExportContext,
) -> None:
    context = export_context
    result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.CSV,
        now=NOW,
    )
    with result.path.open("r", encoding="utf-8-sig", newline="") as stream:
        all_rows = tuple(csv.DictReader(stream))
    rows = tuple(row for row in all_rows if row["record_type"] == "candidate")
    by_item = {row["item_id"]: row for row in rows}

    assert result.record_count == len(rows) == len(SEEDS)
    assert all_rows[0]["record_type"] == "research_metadata"
    assert all(None not in row for row in all_rows)
    assert by_item["item-formula"]["title"] == f"'{SEEDS[0].title}"
    assert by_item["item-formula"]["description"] == "'+SUM(1,1)"
    assert by_item["item-formula"]["condition_text"] == "'-1+2"
    assert by_item["item-formula"]["region"] == "'\t=CMD()"
    assert by_item["item-detail-failed"]["title"] == f"'{SEEDS[1].title}"
    assert by_item["item-excluded"]["title"] == f"'{SEEDS[2].title}"

    dangerous_prefixes = ("=", "+", "-", "@", "\t", "\r")
    for row in rows:
        for value in row.values():
            if value:
                assert not value.lstrip(" ").startswith(dangerous_prefixes)


@pytest.mark.parametrize("title", ("\u00a0=1+1", "\ufeff=1+1", "\u200b=1+1", "\n=1+1"))
def test_csv_prevents_formula_injection_after_unicode_space_or_control(
    export_context: ExportContext,
    title: str,
) -> None:
    context = export_context
    context.connection.execute(
        "UPDATE item_detail SET title = ? WHERE job_id = ? AND item_id = 'item-formula'",
        (title, context.job_id),
    )

    result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.CSV,
        now=NOW,
    )
    with result.path.open("r", encoding="utf-8", newline="") as stream:
        row = next(row for row in csv.DictReader(stream) if row["item_id"] == "item-formula")

    assert row["title"] == "'" + title


def test_export_has_no_arbitrary_filename_surface_and_rejects_unsafe_output_directory(
    export_context: ExportContext,
    tmp_path: Path,
) -> None:
    context = export_context
    exporter = DatasetExporter(context.connection, context.exports_dir)
    parameters = inspect.signature(exporter.export).parameters

    assert set(parameters) == {"job_id", "export_format", "include_excluded", "now"}
    assert parameters["include_excluded"].default is True
    assert {"filename", "file_name", "relative_name", "path", "target"}.isdisjoint(parameters)

    with pytest.raises(ExportInputError, match="格式"):
        exporter.export(context.job_id, "../csv", now=NOW)
    with pytest.raises(ExportPathError, match="固定.*exports|固定导出目录"):
        DatasetExporter(context.connection, tmp_path / "outside").export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW,
        )

    result = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    assert result.path.is_absolute()
    assert result.path.resolve().parent == context.exports_dir.resolve()
    assert result.relative_name == result.path.name
    assert not any(part in result.relative_name for part in ("..", ":", "/", "\\"))


def test_export_result_hash_and_audit_record_match_the_committed_file(
    export_context: ExportContext,
) -> None:
    context = export_context
    result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.JSONL,
        now=NOW,
    )
    row = context.connection.execute(
        """
        SELECT export_id, job_id, format, relative_name, record_count, sha256, created_at
        FROM export_record WHERE export_id = ?
        """,
        (result.export_id,),
    ).fetchone()

    assert row is not None
    assert sha256(result.path.read_bytes()).hexdigest() == result.sha256
    assert (
        int(row["export_id"]),
        str(row["job_id"]),
        str(row["format"]),
        str(row["relative_name"]),
        int(row["record_count"]),
        str(row["sha256"]),
        str(row["created_at"]),
    ) == (
        result.export_id,
        result.job_id,
        _enum_value(result.format),
        result.relative_name,
        result.record_count,
        result.sha256,
        result.created_at.isoformat(timespec="milliseconds"),
    )


def test_failed_atomic_replace_keeps_previous_file_and_leaves_no_audit_or_temp_file(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = export_context
    exporter = DatasetExporter(context.connection, context.exports_dir)
    first = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    committed_bytes = first.path.read_bytes()
    context.connection.execute("DELETE FROM export_record WHERE export_id = ?", (first.export_id,))
    context.connection.execute(
        """
        UPDATE item_snapshot SET title = '导出期间发生变化'
        WHERE job_id = ? AND item_id = 'item-excluded'
        """,
        (context.job_id,),
    )
    replace_calls: list[tuple[Path, Path]] = []

    def fail_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        replace_calls.append((Path(source), Path(target)))
        raise OSError("模拟原子替换失败")

    monkeypatch.setattr(export_module.os, "replace", fail_replace)

    with pytest.raises(ExportError, match="导出|写入|替换"):
        exporter.export(context.job_id, ExportFormat.JSONL, now=NOW + timedelta(minutes=1))

    assert replace_calls
    assert replace_calls[-1][1] != first.path
    assert replace_calls[-1][1].parent == first.path.parent
    assert first.path.read_bytes() == committed_bytes
    assert (
        context.connection.execute(
            "SELECT count(*) FROM export_record WHERE job_id = ? AND format = 'jsonl'",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )
    assert tuple(context.exports_dir.iterdir()) == (first.path,)


def test_published_file_same_length_tampering_is_rejected_before_audit(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = export_context
    real_replace = os.replace

    def tampering_replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        real_replace(source, target)
        target_path = Path(target)
        metadata = target_path.stat()
        original = target_path.read_bytes()
        assert original
        target_path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        os.utime(target_path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))

    monkeypatch.setattr(export_module.os, "replace", tampering_replace)

    with pytest.raises(ExportPathError, match="摘要"):
        DatasetExporter(context.connection, context.exports_dir).export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW,
        )

    published = tuple(context.exports_dir.iterdir())
    assert len(published) == 1
    assert not published[0].name.startswith(".")
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0


def test_keyboard_interrupt_during_temporary_fsync_cleans_file_and_transaction(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = export_context

    def interrupt_fsync(_descriptor: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(export_module.os, "fsync", interrupt_fsync)

    with pytest.raises(KeyboardInterrupt):
        DatasetExporter(context.connection, context.exports_dir).export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW,
        )

    assert not context.connection.in_transaction
    assert tuple(context.exports_dir.iterdir()) == ()
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0


def test_same_length_temporary_file_tampering_is_rejected_before_publish(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = export_context
    real_writer = cast(_ExportWriter, vars(export_module)["_write_temporary_export"])

    def tampered_writer(
        root: Path,
        records: Sequence[dict[str, object]],
        export_format: ExportFormat,
    ) -> _TemporaryExportLike:
        temporary = real_writer(root, records, export_format)
        original = temporary.path.read_bytes()
        assert original
        temporary.path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        return temporary

    monkeypatch.setattr(export_module, "_write_temporary_export", tampered_writer)

    with pytest.raises(ExportPathError, match="临时文件.*摘要"):
        DatasetExporter(context.connection, context.exports_dir).export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW,
        )

    assert tuple(context.exports_dir.iterdir()) == ()
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0


def test_unversioned_source_change_before_publish_discards_temporary_file(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = export_context
    real_writer = cast(_ExportWriter, vars(export_module)["_write_temporary_export"])

    original_revision = int(
        context.connection.execute(
            "SELECT revision FROM research_job WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
    )

    def source_changing_writer(
        root: Path,
        records: Sequence[dict[str, object]],
        export_format: ExportFormat,
    ) -> _TemporaryExportLike:
        temporary = real_writer(root, records, export_format)
        context.connection.execute(
            """
            UPDATE detail_attempt SET safe_details_json = '{"source":"dom_fallback"}'
            WHERE job_id = ? AND item_id = 'item-formula'
            """,
            (context.job_id,),
        )
        return temporary

    monkeypatch.setattr(export_module, "_write_temporary_export", source_changing_writer)

    with pytest.raises(ExportError, match="导出期间发生变化"):
        DatasetExporter(context.connection, context.exports_dir).export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW,
        )

    assert tuple(context.exports_dir.iterdir()) == ()
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0
    assert (
        context.connection.execute(
            "SELECT revision FROM research_job WHERE job_id = ?",
            (context.job_id,),
        ).fetchone()[0]
        == original_revision
    )


def test_second_connection_source_change_is_caught_by_job_snapshot_revalidation(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = export_context
    database_row = context.connection.execute("PRAGMA database_list").fetchone()
    assert database_row is not None
    second_connection = open_database(Path(str(database_row["file"])))
    real_writer = cast(_ExportWriter, vars(export_module)["_write_temporary_export"])

    def second_connection_writer(
        root: Path,
        records: Sequence[dict[str, object]],
        export_format: ExportFormat,
    ) -> _TemporaryExportLike:
        temporary = real_writer(root, records, export_format)
        second_connection.execute(
            """
            UPDATE item_snapshot SET title = '第二连接更新但不递增任务版本'
            WHERE job_id = ? AND item_id = 'item-excluded'
            """,
            (context.job_id,),
        )
        return temporary

    monkeypatch.setattr(export_module, "_write_temporary_export", second_connection_writer)
    try:
        with pytest.raises(ExportError, match="导出期间发生变化"):
            DatasetExporter(context.connection, context.exports_dir).export(
                context.job_id,
                ExportFormat.JSONL,
                now=NOW,
            )
    finally:
        second_connection.close()

    assert tuple(context.exports_dir.iterdir()) == ()
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0


@pytest.mark.parametrize("export_format", (ExportFormat.JSONL, ExportFormat.CSV))
def test_second_connection_worker_heartbeat_does_not_invalidate_export(
    export_context: ExportContext,
    monkeypatch: pytest.MonkeyPatch,
    export_format: ExportFormat,
) -> None:
    context = export_context
    database_row = context.connection.execute("PRAGMA database_list").fetchone()
    assert database_row is not None
    second_connection = open_database(Path(str(database_row["file"])))
    real_writer = cast(_ExportWriter, vars(export_module)["_write_temporary_export"])

    def heartbeat_writer(
        root: Path,
        records: Sequence[dict[str, object]],
        export_format: ExportFormat,
    ) -> _TemporaryExportLike:
        temporary = real_writer(root, records, export_format)
        second_connection.execute(
            """
            INSERT INTO worker_lease(
                lease_name, owner_id, acquired_at, heartbeat_at, expires_at, fencing_token
            ) VALUES ('platform', 'worker-export-test', ?, ?, ?, 1)
            """,
            (
                _format_time(NOW - timedelta(seconds=10)),
                _format_time(NOW),
                _format_time(NOW + timedelta(seconds=45)),
            ),
        )
        return temporary

    monkeypatch.setattr(export_module, "_write_temporary_export", heartbeat_writer)
    try:
        result = DatasetExporter(context.connection, context.exports_dir).export(
            context.job_id,
            export_format,
            now=NOW,
        )
    finally:
        second_connection.close()

    assert result.path.exists()
    assert result.record_count == len(SEEDS)
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 1


def test_audit_insert_failure_cleans_owned_publish_and_allows_retry(
    export_context: ExportContext,
) -> None:
    context = export_context
    context.connection.execute(
        """
        CREATE TEMP TRIGGER fail_export_audit
        BEFORE INSERT ON export_record
        BEGIN
            SELECT RAISE(FAIL, '模拟审计失败');
        END
        """
    )
    exporter = DatasetExporter(context.connection, context.exports_dir)

    with pytest.raises(ExportError, match="审计|导出"):
        exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)

    assert tuple(context.exports_dir.iterdir()) == ()
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0

    context.connection.execute("DROP TRIGGER fail_export_audit")
    retried = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW + timedelta(minutes=1))

    assert retried.path.exists()
    assert sha256(retried.path.read_bytes()).hexdigest() == retried.sha256
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 1


@pytest.mark.parametrize(
    "state",
    (
        "waiting_budget",
        "collecting_details",
        "awaiting_shortlist",
        "enriching",
        "completed",
        "partial",
        "paused_login",
        "paused_risk",
        "failed",
        "cancelled",
    ),
)
def test_empty_dataset_is_exportable_in_every_candidate_read_state(
    export_context: ExportContext,
    state: str,
) -> None:
    context = export_context
    context.connection.execute("DELETE FROM research_item WHERE job_id = ?", (context.job_id,))
    blocked_from_state = "collecting_details" if state in {"waiting_budget", "paused_login", "paused_risk"} else None
    resume_at = _format_time(NOW + timedelta(hours=1)) if state == "waiting_budget" else None
    context.connection.execute(
        """
        UPDATE research_job
        SET state = ?, blocked_from_state = ?, resume_at = ?
        WHERE job_id = ?
        """,
        (state, blocked_from_state, resume_at, context.job_id),
    )

    jsonl = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.JSONL,
        now=NOW,
    )
    csv_result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.CSV,
        now=NOW,
    )

    assert jsonl.record_count == 0
    jsonl_records = tuple(json.loads(line) for line in jsonl.path.read_text(encoding="utf-8").splitlines())
    assert len(jsonl_records) == 1
    assert jsonl_records[0]["record_type"] == "research_metadata"
    assert jsonl_records[0]["query_variants"][0]["keyword"] == "小米7sPRO12+256"
    assert jsonl.sha256 == sha256(jsonl.path.read_bytes()).hexdigest()
    with csv_result.path.open("r", encoding="utf-8", newline="") as stream:
        csv_rows = tuple(csv.DictReader(stream))
    assert len(csv_rows) == 1
    assert csv_rows[0]["record_type"] == "research_metadata"
    assert csv_result.record_count == 0
    assert csv_result.path.stat().st_size > 0


@pytest.mark.parametrize("state", ("queued", "collecting_search"))
def test_export_rejects_job_before_candidate_dataset_is_readable(
    export_context: ExportContext,
    state: str,
) -> None:
    context = export_context
    context.connection.execute(
        "UPDATE research_job SET state = ? WHERE job_id = ?",
        (state, context.job_id),
    )

    with pytest.raises(ExportInputError, match="列表采集.*冻结|任务状态"):
        DatasetExporter(context.connection, context.exports_dir).export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW,
        )

    assert tuple(context.exports_dir.iterdir()) == ()
    assert context.connection.execute("SELECT count(*) FROM export_record").fetchone()[0] == 0


def test_missing_list_fields_remain_null_and_failed_partial_detail_is_whitelisted(
    export_context: ExportContext,
) -> None:
    context = export_context
    query_id = int(
        context.connection.execute(
            "SELECT query_id FROM query_variant WHERE job_id = ? AND position = 1",
            (context.job_id,),
        ).fetchone()[0]
    )
    timestamp = _format_time(NOW)
    context.connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('item-id-only', ?, ?)",
        (timestamp, timestamp),
    )
    context.connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status, first_seen_at, last_seen_at
        ) VALUES (?, 'item-id-only', ?, 'uncertain', 'failed', ?, ?)
        """,
        (context.job_id, query_id, timestamp, timestamp),
    )
    context.connection.execute(
        """
        UPDATE detail_attempt SET safe_details_json = ?
        WHERE job_id = ? AND item_id = 'item-detail-failed'
        """,
        (
            json.dumps(
                {
                    "source": "network_response",
                    "is_partial": True,
                    "issues": ["detail_required_fields_missing"],
                    "detail_snapshot": {
                        "source": "network_response",
                        "item_id": "item-detail-failed",
                        "title": "结构化部分详情",
                        "price_cents": 109_000,
                        "description": "缺少必填字段但仍有可核验证据",
                        "interaction_metrics": {"want_count": 4, "authorization": "不得导出"},
                        "image_urls": ["https://gw.alicdn.com/不得导出.jpg"],
                        "is_partial": True,
                        "issues": ["condition_missing"],
                    },
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            context.job_id,
        ),
    )

    result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.JSONL,
        now=NOW,
    )
    records = tuple(
        record
        for record in (json.loads(line) for line in result.path.read_text(encoding="utf-8").splitlines())
        if record["record_type"] == "candidate"
    )
    by_item = {record["item_id"]: record for record in records}

    assert by_item["item-id-only"]["title"] is None
    assert by_item["item-id-only"]["price_cents"] is None
    failed = by_item["item-detail-failed"]
    assert failed["detail"] is None
    assert failed["title"] == SEEDS[1].title
    assert failed["partial_detail"]["title"] == "结构化部分详情"
    assert failed["partial_detail"]["interaction_metrics"] == {"want_count": 4}
    assert "image_urls" not in failed["partial_detail"]
    assert "不得导出" not in json.dumps(failed, ensure_ascii=False)


def test_jsonl_and_csv_export_nullable_list_snapshots_without_losing_other_fields(
    export_context: ExportContext,
) -> None:
    context = export_context
    query_id = int(
        context.connection.execute(
            "SELECT query_id FROM query_variant WHERE job_id = ? AND position = 1",
            (context.job_id,),
        ).fetchone()[0]
    )
    page_id = int(
        context.connection.execute(
            "SELECT page_id FROM search_page WHERE query_id = ? AND page_number = 1",
            (query_id,),
        ).fetchone()[0]
    )
    candidates = (
        (
            "export-missing-title",
            None,
            225_000,
            269_900,
            "Shanghai",
            {"item_id": "export-missing-title", "richTitle": [{"text": "Pad 7S Pro"}]},
        ),
        (
            "export-missing-price",
            "Pad 7S Pro price pending",
            None,
            None,
            "Beijing",
            {"item_id": "export-missing-price", "title": "Pad 7S Pro price pending"},
        ),
    )
    for position, (item_id, title, price_cents, original_price_cents, region, snapshot) in enumerate(
        candidates,
        start=4,
    ):
        timestamp = _format_time(COLLECTED_AT + timedelta(minutes=position))
        context.connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
            (item_id, timestamp, timestamp),
        )
        context.connection.execute(
            """
            INSERT INTO query_item(
                query_id, job_id, item_id, first_page_id, first_position,
                discovered_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (query_id, context.job_id, item_id, page_id, position, timestamp, timestamp),
        )
        context.connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, original_price_cents, region,
                content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                context.job_id,
                query_id,
                page_id,
                item_id,
                timestamp,
                position,
                title,
                price_cents,
                original_price_cents,
                region,
                sha256(f"nullable:{item_id}".encode()).hexdigest(),
                json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
            ),
        )
        context.connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, 'uncertain', 'pending', ?, ?)
            """,
            (context.job_id, item_id, query_id, timestamp, timestamp),
        )
    context.connection.commit()
    exporter = DatasetExporter(context.connection, context.exports_dir)

    jsonl_result = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    jsonl_records = {
        record["item_id"]: record
        for record in (json.loads(line) for line in jsonl_result.path.read_text(encoding="utf-8").splitlines())
        if record["record_type"] == "candidate"
    }
    missing_title = jsonl_records["export-missing-title"]
    missing_price = jsonl_records["export-missing-price"]
    assert (missing_title["title"], missing_title["price_cents"], missing_title["region"]) == (
        None,
        225_000,
        "Shanghai",
    )
    assert missing_title["query_occurrences"][0]["snapshots"][0]["title"] is None
    assert (missing_price["title"], missing_price["price_cents"], missing_price["region"]) == (
        "Pad 7S Pro price pending",
        None,
        "Beijing",
    )
    assert missing_price["query_occurrences"][0]["snapshots"][0]["price_cents"] is None

    csv_result = exporter.export(context.job_id, ExportFormat.CSV, now=NOW)
    with csv_result.path.open("r", encoding="utf-8", newline="") as stream:
        csv_records = {row["item_id"]: row for row in csv.DictReader(stream) if row["record_type"] == "candidate"}
    csv_missing_title = csv_records["export-missing-title"]
    csv_missing_price = csv_records["export-missing-price"]
    assert (csv_missing_title["title"], csv_missing_title["price_cents"], csv_missing_title["region"]) == (
        "",
        "225000",
        "Shanghai",
    )
    assert json.loads(csv_missing_title["query_occurrences"])[0]["snapshots"][0]["title"] is None
    assert (csv_missing_price["title"], csv_missing_price["price_cents"], csv_missing_price["region"]) == (
        "Pad 7S Pro price pending",
        "",
        "Beijing",
    )
    assert json.loads(csv_missing_price["query_occurrences"])[0]["snapshots"][0]["price_cents"] is None


def test_export_merges_partial_rediscovery_and_keeps_list_field_provenance(
    export_context: ExportContext,
) -> None:
    context = export_context
    item_id = "item-detail-failed"
    first = context.connection.execute(
        """
        SELECT snapshot_id, query_id, captured_at
        FROM item_snapshot WHERE job_id = ? AND item_id = ?
        """,
        (context.job_id, item_id),
    ).fetchone()
    assert first is not None
    thumbnail_url = "https://gw.alicdn.com/audit/item-detail-failed.webp"
    context.connection.execute(
        """
        UPDATE item_snapshot
        SET original_price_cents = 139900, thumbnail_url = ?,
            list_snapshot_json = ?
        WHERE snapshot_id = ?
        """,
        (
            thumbnail_url,
            json.dumps(
                {"title": SEEDS[1].title, "description": "早期完整列表说明"},
                ensure_ascii=False,
                sort_keys=True,
            ),
            int(first["snapshot_id"]),
        ),
    )
    partial_at = _format_time(COLLECTED_AT + timedelta(minutes=20))
    second_page_id = context.connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 2, ?, 1, 0, 'network_response', '{}', ?)
        """,
        (int(first["query_id"]), sha256(b"export-partial-page").hexdigest(), partial_at),
    ).lastrowid
    assert second_page_id is not None
    partial_snapshot_id = context.connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, original_price_cents, region, thumbnail_url,
            content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, 1, NULL, NULL, NULL, NULL, NULL, ?, '{}')
        """,
        (
            context.job_id,
            int(first["query_id"]),
            int(second_page_id),
            item_id,
            partial_at,
            sha256(b"export-partial-snapshot").hexdigest(),
        ),
    ).lastrowid
    assert partial_snapshot_id is not None

    exporter = DatasetExporter(context.connection, context.exports_dir)
    jsonl = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    candidate = next(
        record
        for record in (json.loads(line) for line in jsonl.path.read_text(encoding="utf-8").splitlines())
        if record.get("item_id") == item_id
    )

    assert candidate["schema_version"] == 4
    assert (
        candidate["title"],
        candidate["price_cents"],
        candidate["original_price_cents"],
        candidate["region"],
        candidate["thumbnail_url"],
    ) == (SEEDS[1].title, SEEDS[1].price_cents, 139_900, SEEDS[1].region, thumbnail_url)
    evidence = candidate["list_evidence"]
    expected_source = {
        "snapshot_id": int(first["snapshot_id"]),
        "captured_at": str(first["captured_at"]),
    }
    assert evidence["title"] == {"value": SEEDS[1].title, **expected_source}
    assert evidence["price_cents"] == {"value": SEEDS[1].price_cents, **expected_source}
    assert evidence["original_price_cents"] == {"value": 139_900, **expected_source}
    assert evidence["region"] == {"value": SEEDS[1].region, **expected_source}
    assert evidence["thumbnail_url"] == {"value": thumbnail_url, **expected_source}
    assert evidence["context_snapshot"] == {
        **expected_source,
        "list_position": 2,
    }
    snapshots = candidate["query_occurrences"][0]["snapshots"]
    assert [snapshot["snapshot_id"] for snapshot in snapshots] == [
        int(first["snapshot_id"]),
        int(partial_snapshot_id),
    ]
    assert snapshots[0]["thumbnail_url"] == thumbnail_url
    assert snapshots[1]["title"] is None
    assert snapshots[1]["price_cents"] is None
    assert snapshots[1]["thumbnail_url"] is None

    csv_result = exporter.export(context.job_id, ExportFormat.CSV, now=NOW)
    with csv_result.path.open("r", encoding="utf-8", newline="") as stream:
        csv_candidate = next(row for row in csv.DictReader(stream) if row["item_id"] == item_id)
    assert csv_candidate["thumbnail_url"] == thumbnail_url
    assert json.loads(csv_candidate["list_evidence"]) == evidence


def test_content_addressed_exports_never_overwrite_an_older_dataset(
    export_context: ExportContext,
) -> None:
    context = export_context
    exporter = DatasetExporter(context.connection, context.exports_dir)
    first = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    first_bytes = first.path.read_bytes()
    context.connection.execute(
        """
        UPDATE item_snapshot SET title = '同一任务的新快照内容'
        WHERE job_id = ? AND item_id = 'item-excluded'
        """,
        (context.job_id,),
    )

    second = exporter.export(
        context.job_id,
        ExportFormat.JSONL,
        now=NOW + timedelta(minutes=1),
    )

    assert second.path != first.path
    assert second.sha256 != first.sha256
    assert first.path.read_bytes() == first_bytes
    assert first.path.exists() and second.path.exists()
    assert "同一任务的新快照内容" in second.path.read_text(encoding="utf-8")
    assert (
        context.connection.execute(
            "SELECT count(*) FROM export_record WHERE job_id = ? AND format = 'jsonl'",
            (context.job_id,),
        ).fetchone()[0]
        == 2
    )


def test_existing_export_file_mismatch_is_rejected_without_overwrite(
    export_context: ExportContext,
) -> None:
    context = export_context
    exporter = DatasetExporter(context.connection, context.exports_dir)
    first = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    tampered_bytes = b"tampered-existing-export\n"
    first.path.write_bytes(tampered_bytes)

    with pytest.raises(ExportPathError, match="摘要|固定导出目录|导出文件"):
        exporter.export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW + timedelta(minutes=1),
        )

    assert first.path.read_bytes() == tampered_bytes
    assert tuple(context.exports_dir.iterdir()) == (first.path,)
    assert (
        context.connection.execute(
            "SELECT count(*) FROM export_record WHERE job_id = ? AND format = 'jsonl'",
            (context.job_id,),
        ).fetchone()[0]
        == 1
    )


def test_existing_export_audit_mismatch_is_rejected_without_changing_file(
    export_context: ExportContext,
) -> None:
    context = export_context
    exporter = DatasetExporter(context.connection, context.exports_dir)
    first = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    committed_bytes = first.path.read_bytes()
    context.connection.execute(
        "UPDATE export_record SET record_count = record_count + 1 WHERE export_id = ?",
        (first.export_id,),
    )

    with pytest.raises(ExportError, match="审计记录.*不一致"):
        exporter.export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW + timedelta(minutes=1),
        )

    assert first.path.read_bytes() == committed_bytes
    audit = context.connection.execute(
        "SELECT record_count FROM export_record WHERE export_id = ?",
        (first.export_id,),
    ).fetchone()
    assert audit is not None
    assert int(audit["record_count"]) == first.record_count + 1
    assert tuple(context.exports_dir.iterdir()) == (first.path,)


def test_existing_export_symlink_is_rejected_when_platform_supports_symlinks(
    export_context: ExportContext,
    tmp_path: Path,
) -> None:
    context = export_context
    exporter = DatasetExporter(context.connection, context.exports_dir)
    first = exporter.export(context.job_id, ExportFormat.JSONL, now=NOW)
    outside = tmp_path / "outside-export.jsonl"
    outside_bytes = b"outside-file-must-not-change\n"
    outside.write_bytes(outside_bytes)
    first.path.unlink()
    try:
        first.path.symlink_to(outside)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"当前 Windows 环境不允许创建符号链接：{error}")

    with pytest.raises(ExportPathError, match="导出目标|固定导出目录|越过"):
        exporter.export(
            context.job_id,
            ExportFormat.JSONL,
            now=NOW + timedelta(minutes=1),
        )

    assert first.path.is_symlink()
    assert outside.read_bytes() == outside_bytes
    assert not any(path.name.startswith(".xianyu-export-") for path in context.exports_dir.iterdir())


def test_jsonl_uses_field_whitelists_without_leaking_raw_snapshots_urls_or_cached_names(
    export_context: ExportContext,
) -> None:
    context = export_context
    raw_snapshot_secret = "RAW_SNAPSHOT_PRIVATE_SENTINEL"
    source_url_secret = "SOURCE_URL_PRIVATE_SENTINEL"
    local_path_secret = "LOCAL_PATH_PRIVATE_SENTINEL"
    authorization_secret = "AUTHORIZATION_PRIVATE_SENTINEL"
    context.connection.execute(
        "UPDATE search_page SET parsed_snapshot_json = ?",
        (
            json.dumps(
                {"raw": raw_snapshot_secret, "authorization": authorization_secret},
                ensure_ascii=False,
            ),
        ),
    )
    context.connection.execute(
        """
        UPDATE item_snapshot
        SET thumbnail_url = ?, list_snapshot_json = ?
        WHERE job_id = ? AND item_id = 'item-formula'
        """,
        (
            f"https://example.invalid/{source_url_secret}/thumbnail.webp",
            json.dumps(
                {"raw": raw_snapshot_secret, "local_path": f"C:/{local_path_secret}/list.json"},
                ensure_ascii=False,
            ),
            context.job_id,
        ),
    )
    detail_row = context.connection.execute(
        "SELECT detail_id FROM item_detail WHERE job_id = ? AND item_id = 'item-formula'",
        (context.job_id,),
    ).fetchone()
    assert detail_row is not None
    context.connection.execute(
        """
        UPDATE item_detail SET detail_snapshot_json = ?, interaction_metrics_json = ?
        WHERE job_id = ? AND item_id = 'item-formula'
        """,
        (
            json.dumps(
                {
                    "raw": raw_snapshot_secret,
                    "source_url": f"https://gw.alicdn.com/{source_url_secret}/detail.webp",
                    "local_path": f"C:/{local_path_secret}/detail.json",
                    "authorization": authorization_secret,
                    "seller": {
                        "seller_id": "seller-formula",
                        "display_name": "公开卖家",
                        "public_metrics": {
                            "verified": True,
                            "rating_count": 9,
                            "authorization": authorization_secret,
                            "local_path": f"C:/{local_path_secret}/seller.json",
                        },
                    },
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {"want_count": 7, "authorization": authorization_secret},
                ensure_ascii=False,
            ),
            context.job_id,
        ),
    )
    seller_budget = context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at, outcome
        ) VALUES ('seller-whitelist-test', ?, 'seller', ?, ?, 'completed')
        """,
        (context.job_id, _format_time(NOW), _format_time(NOW)),
    )
    assert seller_budget.lastrowid is not None
    seller_attempt = context.connection.execute(
        """
        INSERT INTO seller_attempt(
            job_id, seller_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, 'seller-formula', ?, 1, 'succeeded', ?, ?, ?)
        """,
        (
            context.job_id,
            int(seller_budget.lastrowid),
            _format_time(NOW),
            _format_time(NOW),
            _format_time(NOW),
        ),
    )
    assert seller_attempt.lastrowid is not None
    context.connection.execute(
        """
        INSERT INTO seller_snapshot(
            seller_attempt_id, job_id, seller_id, display_name, public_metrics_json, collected_at
        ) VALUES (?, ?, 'seller-formula', '主页卖家', ?, ?)
        """,
        (
            int(seller_attempt.lastrowid),
            context.job_id,
            json.dumps(
                {
                    "seller_credit_level": "极好",
                    "item_count": 3,
                    "authorization": authorization_secret,
                    "source_url": f"https://example.invalid/{source_url_secret}",
                },
                ensure_ascii=False,
            ),
            _format_time(NOW),
        ),
    )
    context.connection.execute(
        """
        INSERT INTO item_image(
            detail_id, job_id, item_id, position, source_url, source_host, status,
            mime_type, byte_size, width, height, sha256, cached_name, collected_at
        ) VALUES (?, ?, 'item-formula', 1, ?, 'gw.alicdn.com', 'cached',
                  'image/webp', 128, 16, 16, ?, ?, ?)
        """,
        (
            int(detail_row["detail_id"]),
            context.job_id,
            f"https://gw.alicdn.com/{source_url_secret}/full.webp",
            sha256(b"safe-image").hexdigest(),
            f"{local_path_secret}.webp",
            _format_time(NOW),
        ),
    )

    result = DatasetExporter(context.connection, context.exports_dir).export(
        context.job_id,
        ExportFormat.JSONL,
        now=NOW,
    )
    text = result.path.read_text(encoding="utf-8")
    all_records = tuple(json.loads(line) for line in text.splitlines())
    records = tuple(record for record in all_records if record["record_type"] == "candidate")
    nested_keys = _nested_mapping_keys(all_records)

    for secret in (
        raw_snapshot_secret,
        source_url_secret,
        local_path_secret,
        authorization_secret,
    ):
        assert secret not in text
    assert {
        "parsed_snapshot_json",
        "list_snapshot_json",
        "detail_snapshot_json",
        "source_url",
        "cached_name",
        "local_path",
        "authorization",
    }.isdisjoint(nested_keys)
    image = next(record for record in records if record["item_id"] == "item-formula")["images"][0]
    formula = next(record for record in records if record["item_id"] == "item-formula")
    assert formula["thumbnail_url"] is None
    assert formula["list_evidence"]["thumbnail_url"]["value"] is None
    assert image["source_host"] == "gw.alicdn.com"
    assert image["sha256"] == sha256(b"safe-image").hexdigest()
    assert formula["interaction_metrics"] == {"want_count": 7}
    assert formula["seller"]["detail"]["public_metrics"] == {
        "verified": True,
        "rating_count": 9,
    }
    assert formula["seller"]["profile"]["public_metrics"] == {
        "seller_credit_level": "极好",
        "item_count": 3,
    }


def _seed_export_dataset(connection: sqlite3.Connection) -> str:
    repository = ResearchRepository(connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(
            original_keyword="小米7sPRO12+256",
            exclude_terms=("配件", "求购", "维修", "租赁"),
        ),
        now=COLLECTED_AT,
    )
    job_id = created.job.job_id
    query = repository.get_query_checkpoints(job_id)[0]
    page_id = _insert_search_page(connection, query.query_id)
    for position, seed in enumerate(SEEDS, start=1):
        _insert_list_candidate(
            connection,
            job_id=job_id,
            query_id=query.query_id,
            page_id=page_id,
            position=position,
            seed=seed,
        )
    _insert_succeeded_detail(connection, job_id, SEEDS[0])
    _insert_failed_detail(connection, job_id, SEEDS[1])
    timestamp = _format_time(NOW - timedelta(minutes=30))
    connection.execute(
        """
        UPDATE query_variant
        SET state = 'completed', coverage_state = 'complete', page_count = 1,
            raw_item_count = 3, unique_item_count = 3, relevant_item_count = 1,
            stop_reason = 'natural_end', started_at = ?, finished_at = ?, revision = revision + 1
        WHERE query_id = ?
        """,
        (_format_time(COLLECTED_AT), timestamp, query.query_id),
    )
    connection.execute(
        """
        UPDATE research_job
        SET state = 'partial', coverage_state = 'partial', started_at = ?, finished_at = ?,
            updated_at = ?, coverage_conclusion = '详情失败 1 项，保留为部分覆盖。',
            revision = revision + 1
        WHERE job_id = ?
        """,
        (_format_time(COLLECTED_AT), timestamp, timestamp, job_id),
    )
    ResearchAnalyzer(connection).finalize(job_id, now=NOW)
    return job_id


def _insert_search_page(connection: sqlite3.Connection, query_id: int) -> int:
    cursor = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count, new_item_count,
            source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 3, 3, 'network_response', '{}', ?)
        """,
        (query_id, sha256(b"export-page").hexdigest(), _format_time(COLLECTED_AT)),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _insert_list_candidate(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    position: int,
    seed: ExportSeed,
) -> None:
    observed_at = COLLECTED_AT + timedelta(minutes=position)
    timestamp = _format_time(observed_at)
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (seed.item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO query_item(
            query_id, job_id, item_id, first_page_id, first_position, discovered_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (query_id, job_id, seed.item_id, page_id, position, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position, title,
            price_cents, region, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            query_id,
            page_id,
            seed.item_id,
            timestamp,
            position,
            seed.title,
            seed.price_cents,
            seed.region,
            sha256(f"snapshot:{seed.item_id}".encode()).hexdigest(),
            json.dumps({"来源": "列表"}, ensure_ascii=False, sort_keys=True),
        ),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, exclusion_reason, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            seed.item_id,
            query_id,
            seed.relevance,
            seed.exclusion_reason,
            seed.detail_status,
            timestamp,
            timestamp,
        ),
    )


def _insert_succeeded_detail(connection: sqlite3.Connection, job_id: str, seed: ExportSeed) -> None:
    timestamp = _format_time(COLLECTED_AT + timedelta(minutes=20))
    seller_id = "seller-formula"
    connection.execute(
        "INSERT INTO seller(seller_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (seller_id, timestamp, timestamp),
    )
    budget_id = _insert_budget_event(connection, job_id, "detail-success", "completed", timestamp)
    attempt = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job_id, seed.item_id, budget_id, timestamp, timestamp, timestamp),
    )
    assert attempt.lastrowid is not None
    detail = connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, seller_id, collected_at, title, price_cents,
            original_price_cents, description, condition_text, published_at,
            interaction_metrics_json, detail_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            seed.item_id,
            int(attempt.lastrowid),
            seller_id,
            timestamp,
            seed.title,
            seed.price_cents,
            150_000,
            seed.description,
            seed.condition_text,
            _format_time(COLLECTED_AT - timedelta(days=1)),
            json.dumps({"want_count": 7}, ensure_ascii=False, sort_keys=True),
            json.dumps({"来源": "详情"}, ensure_ascii=False, sort_keys=True),
        ),
    )
    assert detail.lastrowid is not None

    repository = ResearchRepository(connection)
    profile_record = repository.get_selection_profile(job_id)
    assert profile_record is not None
    request = repository.get_research_request(job_id)
    product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
    selection = evaluate_list_candidate(
        ParsedSearchItem(
            item_id=seed.item_id,
            title=seed.title,
            price_cents=seed.price_cents,
            original_price_cents=None,
            region=seed.region,
            thumbnail_url=None,
            raw_position=1,
            first_position=1,
            list_snapshot={"item_id": seed.item_id, "title": seed.title},
        ),
        seed.relevance,
        profile_record.profile,
        product_context=product_context,
    )
    signals = extract_detail_signals(
        seed.title,
        seed.description,
        seed.condition_text,
        None,
        profile_record.profile,
        product_context=product_context,
    )
    selection_evidence = {
        "profile_hash": profile_record.profile_hash,
        "profile_revision": profile_record.revision,
        "profile_source": profile_record.source,
        "classification_policy_version": POLICY_VERSION,
        "selected": selection.selected,
        "priority": int(selection.priority),
        "reason": selection.reason,
        "evidence": list(selection.evidence),
    }
    detail_signals = serialize_detail_signals(
        signals,
        profile=profile_record.profile,
        profile_revision=profile_record.revision,
        profile_source=profile_record.source,
        calculation_source="detail_capture",
        computed_at=timestamp,
    )
    connection.execute(
        """
        UPDATE research_item
        SET detail_selected = ?, detail_selection_reason = ?, detail_priority = ?,
            selection_evidence_json = ?, detail_signals_json = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (
            int(selection.selected),
            selection.reason,
            int(selection.priority),
            json.dumps(selection_evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(detail_signals, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            job_id,
            seed.item_id,
        ),
    )


def _insert_failed_detail(connection: sqlite3.Connection, job_id: str, seed: ExportSeed) -> None:
    timestamp = _format_time(COLLECTED_AT + timedelta(minutes=30))
    budget_id = _insert_budget_event(connection, job_id, "detail-failed", "failed", timestamp)
    connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, ?, ?, 1, 'permanent_failure', ?, ?, ?, 'detail_fetch_failed')
        """,
        (job_id, seed.item_id, budget_id, timestamp, timestamp, timestamp),
    )


def _insert_budget_event(
    connection: sqlite3.Connection,
    job_id: str,
    reservation_id: str,
    outcome: str,
    timestamp: str,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at, outcome
        ) VALUES (?, ?, 'detail', ?, ?, ?)
        """,
        (reservation_id, job_id, timestamp, timestamp, outcome),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _enum_value(value: object) -> str:
    raw = getattr(value, "value", value)
    assert isinstance(raw, str)
    return raw


def _nested_mapping_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        keys = {key for key in mapping if isinstance(key, str)}
        for item in mapping.values():
            keys.update(_nested_mapping_keys(item))
        return keys
    if isinstance(value, list | tuple):
        keys: set[str] = set()
        for item in cast(Sequence[object], value):
            keys.update(_nested_mapping_keys(item))
        return keys
    return set()


def _format_time(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds")
