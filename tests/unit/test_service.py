from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from xianyu_shopping_assistant import service as service_module
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.storage import initialize_database

NOW = datetime(2026, 7, 14, 8, 0, tzinfo=UTC)
_merge_public_metrics = cast(Any, service_module)._merge_public_metrics
_candidate_detail_signals = cast(Any, service_module)._candidate_detail_signals
_candidate_list_excerpt = cast(Any, service_module)._candidate_list_excerpt


def test_candidate_detail_signals_preserve_accessory_and_uncertain_defects() -> None:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("CREATE TABLE signals(detail_signals_json TEXT NOT NULL)")
        payload = {
            "defect_flags": [{"term": "磕碰", "evidence": "机身有磕碰"}],
            "accessory_defect_flags": [{"term": "掉漆", "evidence": "键盘有掉漆"}],
            "uncertain_defect_flags": [{"term": "划痕", "evidence": "上面有划痕"}],
        }
        connection.execute(
            "INSERT INTO signals(detail_signals_json) VALUES (?)",
            (json.dumps(payload, ensure_ascii=False),),
        )
        row = connection.execute("SELECT detail_signals_json FROM signals").fetchone()

        signals = _candidate_detail_signals(row)

        assert [flag.term for flag in signals.defect_flags] == ["磕碰"]
        assert [flag.term for flag in signals.accessory_defect_flags] == ["掉漆"]
        assert [flag.term for flag in signals.uncertain_defect_flags] == ["划痕"]
    finally:
        connection.close()


def test_public_credit_aliases_conflict_across_detail_and_seller_sources() -> None:
    metrics, evidence = _merge_public_metrics(
        detail_metrics={"zhima_level": "极好"},
        detail_collected_at=NOW,
        profile_metrics={"seller_credit_level": "一般", "item_count": 12},
        profile_collected_at=NOW + timedelta(minutes=1),
    )

    assert metrics == {"item_count": 12}
    credit = evidence["public_credit_level"]
    assert credit.effective_value is None
    assert credit.conflict is True
    assert [(source.source, source.source_key, source.value) for source in credit.sources] == [
        ("detail", "zhima_level", "极好"),
        ("seller", "seller_credit_level", "一般"),
    ]


def test_public_credit_aliases_with_equivalent_levels_merge_to_one_effective_metric() -> None:
    metrics, evidence = _merge_public_metrics(
        detail_metrics={"zhima_level": "芝麻信用：极好"},
        detail_collected_at=NOW,
        profile_metrics={"sellerCreditLevel": "极好信用"},
        profile_collected_at=NOW + timedelta(minutes=1),
    )

    assert metrics == {"public_credit_level": "极好"}
    credit = evidence["public_credit_level"]
    assert credit.effective_value == "极好"
    assert credit.conflict is False
    assert [(source.source_key, source.value) for source in credit.sources] == [
        ("zhima_level", "芝麻信用：极好"),
        ("sellerCreditLevel", "极好信用"),
    ]


def test_single_public_credit_source_is_normalized_without_absorbing_buyer_credit() -> None:
    metrics, evidence = _merge_public_metrics(
        detail_metrics={
            "credit_level": "良好",
            "buyer_credit_level": "较差",
            "verified": True,
        },
        detail_collected_at=NOW,
        profile_metrics={},
        profile_collected_at=None,
    )

    assert metrics == {
        "buyer_credit_level": "较差",
        "public_credit_level": "良好",
        "verified": True,
    }
    credit = evidence["public_credit_level"]
    assert credit.effective_value == "良好"
    assert credit.conflict is False
    assert [(source.source, source.source_key, source.value) for source in credit.sources] == [
        ("detail", "credit_level", "良好")
    ]
    assert evidence["buyer_credit_level"].effective_value == "较差"
    assert evidence["buyer_credit_level"].conflict is False


def test_unrecognized_supported_credit_alias_remains_auditable_and_cannot_qualify() -> None:
    metrics, evidence = _merge_public_metrics(
        detail_metrics={"zhima_level": "极好"},
        detail_collected_at=NOW,
        profile_metrics={"seller_credit_level": "S3"},
        profile_collected_at=NOW + timedelta(minutes=1),
    )

    assert metrics == {}
    credit = evidence["public_credit_level"]
    assert credit.effective_value is None
    assert credit.conflict is True
    assert [(source.source_key, source.value) for source in credit.sources] == [
        ("zhima_level", "极好"),
        ("seller_credit_level", "S3"),
    ]


def test_candidate_display_keeps_complete_list_context_after_partial_snapshot(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "service-snapshot.sqlite3")
    try:
        repository = ResearchRepository(connection)
        job = repository.create_or_reuse_job(
            ResearchRequest(original_keyword="小米pad7S Pro 12+256"),
            now=NOW,
        ).job
        query_id = repository.get_query_checkpoints(job.job_id)[0].query_id
        page_ids: list[int] = []
        for page_number in (1, 2):
            page_id = connection.execute(
                """
                INSERT INTO search_page(
                    query_id, page_number, content_fingerprint, raw_item_count,
                    new_item_count, source, parsed_snapshot_json, fetched_at
                ) VALUES (?, ?, ?, 1, 1, 'network_response', '{}', ?)
                """,
                (
                    query_id,
                    page_number,
                    f"{page_number:064x}",
                    (NOW + timedelta(minutes=page_number)).isoformat(timespec="milliseconds"),
                ),
            ).lastrowid
            assert page_id is not None
            page_ids.append(int(page_id))
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('service-item', ?, ?)",
            (NOW.isoformat(timespec="milliseconds"), (NOW + timedelta(minutes=2)).isoformat(timespec="milliseconds")),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, 'service-item', ?, 'relevant', 'pending', ?, ?)
            """,
            (
                job.job_id,
                query_id,
                NOW.isoformat(timespec="milliseconds"),
                (NOW + timedelta(minutes=2)).isoformat(timespec="milliseconds"),
            ),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, region, thumbnail_url, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, 'service-item', ?, 1, '完整列表标题', 230000, '杭州',
                      'https://gw.alicdn.com/service.webp', ?, ?)
            """,
            (
                job.job_id,
                query_id,
                page_ids[0],
                (NOW + timedelta(minutes=1)).isoformat(timespec="milliseconds"),
                "a" * 64,
                json.dumps(
                    {"data": {"item": {"main": {"exContent": {"desc": "早期完整说明"}}}}},
                    ensure_ascii=False,
                ),
            ),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, 'service-item', ?, 1, NULL, NULL, ?, '{}')
            """,
            (
                job.job_id,
                query_id,
                page_ids[1],
                (NOW + timedelta(minutes=2)).isoformat(timespec="milliseconds"),
                "b" * 64,
            ),
        )
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('service-item-2', ?, ?)",
            (NOW.isoformat(timespec="milliseconds"), (NOW + timedelta(minutes=2)).isoformat(timespec="milliseconds")),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, 'service-item-2', ?, 'relevant', 'pending', ?, ?)
            """,
            (
                job.job_id,
                query_id,
                NOW.isoformat(timespec="milliseconds"),
                (NOW + timedelta(minutes=2)).isoformat(timespec="milliseconds"),
            ),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, 'service-item-2', ?, 2, '第二件商品', 240000, ?, '{}')
            """,
            (
                job.job_id,
                query_id,
                page_ids[0],
                (NOW + timedelta(minutes=1)).isoformat(timespec="milliseconds"),
                "c" * 64,
            ),
        )

        service = object.__new__(service_module.AssistantService)
        cast(Any, service)._connection = connection
        display = cast(Any, service)._candidate_display(job.job_id, ("service-item-2", "service-item"))
        row = display["service-item"]

        assert set(display) == {"service-item", "service-item-2"}
        assert (str(row["compact_title"]), int(row["compact_price_cents"])) == ("完整列表标题", 230_000)
        assert str(row["compact_region"]) == "杭州"
        assert str(row["compact_thumbnail_url"]) == "https://gw.alicdn.com/service.webp"
        assert _candidate_list_excerpt(row) == "早期完整说明"
        assert (
            str(display["service-item-2"]["compact_title"]),
            int(display["service-item-2"]["compact_price_cents"]),
        ) == ("第二件商品", 240_000)
    finally:
        connection.close()
