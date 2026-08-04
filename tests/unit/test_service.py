from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from xianyu_shopping_assistant import service as service_module
from xianyu_shopping_assistant.calibration import CalibrationSample, evaluate_keyword_sample
from xianyu_shopping_assistant.models import ToolError
from xianyu_shopping_assistant.repository import QueryProbeRecord, ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.service import AssistantService
from xianyu_shopping_assistant.session import LoginOpenResult, LoginState
from xianyu_shopping_assistant.storage import initialize_database

NOW = datetime(2026, 7, 14, 8, 0, tzinfo=UTC)
_merge_public_metrics = cast(Any, service_module)._merge_public_metrics
_candidate_detail_signals = cast(Any, service_module)._candidate_detail_signals
_candidate_list_excerpt = cast(Any, service_module)._candidate_list_excerpt


class _SavedLoginSession:
    def status(self) -> LoginState:
        return LoginState.SAVED

    async def open_login(self, *, confirm: bool) -> LoginOpenResult:
        return LoginOpenResult(opened=False, state=LoginState.SAVED, message="已经登录。")


class _AcceptingPreviewSubmitter:
    def __init__(self, repository: ResearchRepository) -> None:
        self._repository = repository
        self.calls: list[tuple[str, str]] = []

    async def run_query_probe(self, draft_id: str, keyword: str) -> QueryProbeRecord:
        self.calls.append((draft_id, keyword))
        draft = self._repository.get_research_draft(draft_id)
        assert draft is not None
        probe = self._repository.begin_query_probe(draft_id, keyword, now=NOW)
        samples = tuple(
            CalibrationSample(
                item_id=f"memory-{index}",
                title="三星 DDR4 3200 16GB SO-DIMM 笔记本内存 1.2V Non-ECC",
            )
            for index in range(3)
        )
        decision = evaluate_keyword_sample(keyword, draft.purchase_goal, samples)
        return self._repository.complete_query_probe(
            probe.probe_id,
            decision,
            source="network_response",
            parsed_snapshot={"items": [{"item_id": sample.item_id, "title": sample.title} for sample in samples]},
            fetched_at=NOW,
            now=NOW,
        )


def _purchase_goal_payload(*, total_budget_max: int = 600) -> dict[str, object]:
    return {
        "component_type": "memory",
        "target_quantity": 2,
        "total_budget_max": total_budget_max,
        "hard_constraints": [
            {"key": "memory.generation", "operator": "equals", "value": "DDR4"},
            {"key": "memory.form_factor", "operator": "equals", "value": "SO-DIMM"},
            {"key": "memory.capacity_gb", "operator": "equals", "value": 16, "unit": "GB"},
            {
                "key": "memory.jedec_speed_mt_s",
                "operator": "equals",
                "value": 3200,
                "unit": "MT/s",
            },
            {"key": "memory.voltage_v", "operator": "equals", "value": 1.2, "unit": "V"},
            {"key": "memory.ecc", "operator": "equals", "value": False},
        ],
        "preferences": [
            {
                "key": "memory.device_width",
                "desired_value": "x8",
                "strength": "normal",
                "max_premium": 20,
            }
        ],
    }


def _device_profile_payload() -> dict[str, object]:
    return {
        "confirm": True,
        "profile_id": "fa506iv-memory",
        "display_name": "FA506IV 内存",
        "device_model": "ASUS FA506IV",
        "component_type": "memory",
        "attributes": [
            {"key": "memory.generation", "value": "DDR4"},
            {"key": "memory.form_factor", "value": "SO-DIMM"},
            {"key": "memory.jedec_speed_mt_s", "value": 3200, "unit": "MT/s"},
            {"key": "memory.voltage_v", "value": 1.2, "unit": "V"},
            {"key": "memory.ecc", "value": False},
        ],
    }


def _service_with_preview(tmp_path: Path) -> tuple[AssistantService, sqlite3.Connection, _AcceptingPreviewSubmitter]:
    runtime_root = tmp_path / "XianyuShoppingAssistant"
    exports_dir = runtime_root / "exports"
    images_dir = runtime_root / "images"
    exports_dir.mkdir(parents=True)
    images_dir.mkdir()
    connection = initialize_database(runtime_root / "service-v02.sqlite3")
    repository = ResearchRepository(connection)
    preview = _AcceptingPreviewSubmitter(repository)
    service = AssistantService(
        connection,
        _SavedLoginSession(),
        exports_dir=exports_dir,
        images_dir=images_dir,
        preview_submitter=preview,
    )
    return service, connection, preview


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


@pytest.mark.asyncio
async def test_device_profile_handlers_require_confirmation_and_return_versioned_profile(tmp_path: Path) -> None:
    service, connection, _preview = _service_with_preview(tmp_path)
    try:
        saved = await cast(Any, service)._handle_upsert_device_profile(_device_profile_payload())
        listed = await cast(Any, service)._handle_list_device_profiles({"component_type": "memory", "limit": 10})

        assert saved["profile_id"] == "fa506iv-memory"
        assert saved["revision"] == 1
        assert saved["attributes"][0]["key"] == "memory.ecc"
        assert listed == {"items": [saved], "total": 1, "truncated": False}

        rejected = _device_profile_payload()
        rejected["confirm"] = False
        with pytest.raises(ToolError):
            await cast(Any, service)._handle_upsert_device_profile(rejected)
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_preview_research_starts_v02_job_and_binds_purchase_goal_to_identity(tmp_path: Path) -> None:
    service, connection, preview = _service_with_preview(tmp_path)
    goal = _purchase_goal_payload()
    keyword = "DDR4 3200 16G 笔记本内存"
    try:
        preview_result = await cast(Any, service)._handle_preview_research(
            {
                "request_text": "给 FA506IV 买两条 16GB 内存，总预算 600 元",
                "keyword": keyword,
                "explicit_keyword": keyword,
                "purchase_goal": goal,
            }
        )
        draft_id = str(preview_result["calibration"]["draft_id"])
        start_request = {
            "original_keyword": keyword,
            "draft_id": draft_id,
            "purchase_goal": goal,
        }

        started = await cast(Any, service)._handle_start_research(start_request)
        replayed = await cast(Any, service)._handle_start_research(start_request)

        assert preview.calls == [(draft_id, keyword)]
        assert preview_result["current_probe"]["status"] == "accepted"
        assert started["v02"]["workflow_version"] == 2
        assert started["v02"]["calibration"]["state"] == "started"
        assert started["v02"]["purchase_goal"]["goal"]["target_quantity"] == 2
        assert replayed["job_id"] == started["job_id"]
        assert replayed["cache_reused"] is True
        assert ResearchRepository(connection).get_research_request(str(started["job_id"])) == ResearchRequest(
            original_keyword=keyword
        )

        changed_request = dict(start_request)
        changed_request["purchase_goal"] = _purchase_goal_payload(total_budget_max=500)
        with pytest.raises(ToolError):
            await cast(Any, service)._handle_start_research(changed_request)

        second_goal = _purchase_goal_payload(total_budget_max=500)
        second_preview = await cast(Any, service)._handle_preview_research(
            {
                "request_text": "给 FA506IV 买两条 16GB 内存，总预算 500 元",
                "keyword": keyword,
                "purchase_goal": second_goal,
            }
        )
        second_started = await cast(Any, service)._handle_start_research(
            {
                "original_keyword": keyword,
                "draft_id": second_preview["calibration"]["draft_id"],
                "purchase_goal": second_goal,
            }
        )
        assert second_started["job_id"] != started["job_id"]
        assert second_started["request_fingerprint"] != started["request_fingerprint"]
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_purchase_option_handler_returns_price_quantity_and_compatibility_evidence(tmp_path: Path) -> None:
    service, connection, _preview = _service_with_preview(tmp_path)
    goal = _purchase_goal_payload()
    keyword = "DDR4 3200 16G 笔记本内存"
    try:
        preview_result = await cast(Any, service)._handle_preview_research(
            {
                "request_text": "给 FA506IV 买两条 16GB 内存",
                "keyword": keyword,
                "purchase_goal": goal,
            }
        )
        started = await cast(Any, service)._handle_start_research(
            {
                "original_keyword": keyword,
                "draft_id": preview_result["calibration"]["draft_id"],
                "purchase_goal": goal,
            }
        )
        job_id = str(started["job_id"])
        job = ResearchRepository(connection).get_job(job_id)
        assert job is not None
        query_id = ResearchRepository(connection).get_query_checkpoints(job_id)[0].query_id
        timestamp = NOW.isoformat(timespec="milliseconds")
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('memory-offer', ?, ?)",
            (timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, detail_status,
                first_seen_at, last_seen_at
            ) VALUES (?, 'memory-offer', ?, 'relevant', 'succeeded', ?, ?)
            """,
            (job_id, query_id, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO normalized_offer(
                job_id, item_id, analysis_version, offer_kind,
                included_quantity_min, included_quantity_max, unit_price_cents,
                total_price_min_cents, total_price_max_cents, price_confidence,
                seller_id, part_number, evidence_json, updated_at
            ) VALUES (?, 'memory-offer', 1, 'explicit_bundle', 2, 2, 16000,
                      32000, 32000, 'explicit', 'seller-1', 'M471A2G43AB2-CWE', ?, ?)
            """,
            (job_id, json.dumps({"evidence": ["页面明确两条套装"]}, ensure_ascii=False), timestamp),
        )
        connection.execute(
            """
            INSERT INTO compatibility_evidence(
                job_id, item_id, attribute_key, value_json, source,
                confidence, evidence_text, collected_at
            ) VALUES (?, 'memory-offer', 'memory.generation', '"DDR4"', 'detail',
                      'explicit', '详情明确标注 DDR4', ?)
            """,
            (job_id, timestamp),
        )
        option_id = "a" * 32
        connection.execute(
            """
            INSERT INTO purchase_option(
                option_id, job_id, rank_position, option_kind, status, target_quantity,
                total_price_min_cents, total_price_max_cents, compatibility_status,
                pairing_confidence, score, analysis_revision, evidence_json, created_at, updated_at
            ) VALUES (?, ?, 1, 'explicit_bundle', 'complete', 2, 32000, 32000,
                      'pass', 'exact', 88.0, ?, ?, ?, ?)
            """,
            (
                option_id,
                job_id,
                job.revision,
                json.dumps({"evidence": ["同一套条完整料号一致"]}, ensure_ascii=False),
                timestamp,
                timestamp,
            ),
        )
        connection.execute(
            """
            INSERT INTO purchase_option_item(option_id, job_id, item_id, position, quantity)
            VALUES (?, ?, 'memory-offer', 1, 1)
            """,
            (option_id, job_id),
        )
        second_option_id = "b" * 32
        connection.execute(
            """
            INSERT INTO purchase_option(
                option_id, job_id, rank_position, option_kind, status, target_quantity,
                total_price_min_cents, total_price_max_cents, compatibility_status,
                pairing_confidence, score, analysis_revision, evidence_json, created_at, updated_at
            ) VALUES (?, ?, 2, 'same_listing_quantity', 'conditional', 2, 32000, 32000,
                      'unknown', 'likely', 70.0, ?, '{}', ?, ?)
            """,
            (second_option_id, job_id, job.revision, timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO purchase_option_item(option_id, job_id, item_id, position, quantity)
            VALUES (?, ?, 'memory-offer', 1, 1)
            """,
            (second_option_id, job_id),
        )
        connection.commit()

        first_page = await cast(Any, service)._handle_list_purchase_options(
            {"job_id": job_id, "limit": 1, "statuses": ["complete", "conditional"]}
        )
        second_page = await cast(Any, service)._handle_list_purchase_options(
            {
                "job_id": job_id,
                "cursor": first_page["next_cursor"],
                "limit": 1,
                "statuses": ["complete", "conditional"],
            }
        )

        assert first_page["total"] == 2
        assert first_page["has_more"] is True
        assert first_page["items"][0]["option_id"] == option_id
        assert first_page["items"][0]["total_price_min"] == 320
        assert first_page["price_basis"][0]["offer_kind"] == "explicit_bundle"
        assert first_page["quantity_evidence"][0]["contribution_min"] == 2
        assert first_page["compatibility_matrix"][0]["value"] == "DDR4"
        assert second_page["items"][0]["option_id"] == second_option_id
        assert second_page["has_more"] is False
    finally:
        connection.close()
