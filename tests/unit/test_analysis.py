from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from xianyu_shopping_assistant.analysis import (
    AnalysisPersistenceError,
    AnalysisStateError,
    CandidateAnalysis,
    EvidenceSource,
    EvidenceValue,
    ResearchAnalyzer,
    ResearchReport,
    calculate_price_statistics,
    select_candidate_frontier,
)
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import WorkerLeaseRepository

NOW = datetime(2026, 7, 11, 16, 0, tzinfo=UTC)
COLLECTED_FROM = NOW - timedelta(hours=4)
COLLECTED_TO = NOW - timedelta(minutes=30)


def _assert_close(actual: float | None, expected: float) -> None:
    assert actual is not None
    tolerance = max(1e-12, abs(expected) * 1e-6)
    assert abs(actual - expected) <= tolerance, f"{actual!r} 不接近 {expected!r}"


@dataclass(frozen=True, slots=True)
class CandidateSeed:
    item_id: str
    title: str
    price_cents: int
    description: str
    condition_text: str | None
    seller_id: str
    region: str = "杭州"


@dataclass(slots=True)
class AnalysisContext:
    connection: sqlite3.Connection
    database_path: Path
    repository: ResearchRepository
    analyzer: ResearchAnalyzer
    job_id: str


BASE_CANDIDATES = (
    CandidateSeed(
        item_id="item-low",
        title="小米 7S Pro 12+256 急出",
        price_cents=10_000,
        description="便宜急出。",
        condition_text=None,
        seller_id="seller-low",
    ),
    CandidateSeed(
        item_id="item-market-900",
        title="小米 7S Pro 12+256 正常使用",
        price_cents=90_000,
        description="正常使用，功能无异常，外观有轻微痕迹。",
        condition_text="9 成新",
        seller_id="seller-market-900",
    ),
    CandidateSeed(
        item_id="item-balanced",
        title="小米 7S Pro 12+256 自用平板",
        price_cents=100_000,
        description="个人自用，无拆无修，屏幕和触控功能正常，购买凭证与包装齐全。",
        condition_text="95 新",
        seller_id="seller-balanced",
    ),
    CandidateSeed(
        item_id="item-market-a",
        title="小米 7S Pro 12+256 平板本体",
        price_cents=110_000,
        description="自用平板，功能正常，边框有轻微使用痕迹。",
        condition_text="9 成新",
        seller_id="seller-market-a",
    ),
    CandidateSeed(
        item_id="item-market-b",
        title="小米 7S Pro 12+256 含包装",
        price_cents=120_000,
        description="机器功能正常，包装在，具体外观以图片为准。",
        condition_text="9 成新",
        seller_id="seller-market-b",
    ),
    CandidateSeed(
        item_id="item-market-c",
        title="小米 7S Pro 12+256 一手自用",
        price_cents=130_000,
        description="一手自用，正常使用，无维修记录。",
        condition_text="95 新",
        seller_id="seller-market-c",
    ),
    CandidateSeed(
        item_id="item-market-d",
        title="小米 7S Pro 12+256 带原盒",
        price_cents=140_000,
        description="功能正常，带原盒，成色见图片。",
        condition_text="95 新",
        seller_id="seller-market-d",
    ),
    CandidateSeed(
        item_id="item-market-e",
        title="小米 7S Pro 12+256 无拆修",
        price_cents=150_000,
        description="无拆无修，账号已退出，支持当面检查。",
        condition_text="95 新",
        seller_id="seller-market-e",
    ),
    CandidateSeed(
        item_id="item-market-f",
        title="小米 7S Pro 12+256 配件齐",
        price_cents=160_000,
        description="配件和购买记录齐全，机器功能正常。",
        condition_text="99 新",
        seller_id="seller-market-f",
    ),
)


@pytest.fixture
def analysis_context(tmp_path: Path) -> Iterator[AnalysisContext]:
    database_path = tmp_path / "analysis.sqlite3"
    connection = initialize_database(database_path)
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        yield AnalysisContext(
            connection=connection,
            database_path=database_path,
            repository=repository,
            analyzer=ResearchAnalyzer(connection),
            job_id=job_id,
        )
    finally:
        connection.close()


def test_finalize_computes_market_quartiles_and_persists_stable_ranking(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)

    assert _value(report.state) == TaskState.COMPLETED.value
    assert report.collected_from == COLLECTED_FROM
    assert report.collected_to == COLLECTED_TO
    assert report.cache_reused is False
    assert report.analysis_version == CURRENT_ANALYSIS_VERSION == 3
    assert report.price_statistics.sample_size == 9
    _assert_close(report.price_statistics.minimum, 100.0)
    _assert_close(report.price_statistics.q1, 1_000.0)
    _assert_close(report.price_statistics.median, 1_200.0)
    _assert_close(report.price_statistics.q3, 1_400.0)
    _assert_close(report.price_statistics.maximum, 1_600.0)

    persisted = context.connection.execute(
        """
        SELECT item_id, score, rank_position
        FROM research_item
        WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
        ORDER BY rank_position
        """,
        (context.job_id,),
    ).fetchall()
    assert [int(row["rank_position"]) for row in persisted] == list(range(1, 10))
    assert all(row["score"] is not None for row in persisted)
    assert [str(row["item_id"]) for row in persisted] == [candidate.item_id for candidate in report.top_candidates]
    excluded = context.connection.execute(
        """
        SELECT score, rank_position FROM research_item
        WHERE job_id = ? AND item_id = 'item-excluded'
        """,
        (context.job_id,),
    ).fetchone()
    assert excluded is not None and excluded["score"] is None and excluded["rank_position"] is None

    job = context.repository.get_job(context.job_id)
    assert job is not None
    assert job.state is TaskState.COMPLETED
    assert job.analysis_version == CURRENT_ANALYSIS_VERSION
    assert job.analysis_revision == job.revision
    assert job.finished_at == NOW
    assert job.coverage_state == "complete"


def test_price_statistics_uses_deterministic_linear_quartiles_for_five_samples() -> None:
    statistics = calculate_price_statistics((10_000, 100_000, 110_000, 120_000, 130_000))

    assert statistics.sample_size == 5
    _assert_close(statistics.minimum, 100.0)
    _assert_close(statistics.q1, 1_000.0)
    _assert_close(statistics.median, 1_100.0)
    _assert_close(statistics.q3, 1_200.0)
    _assert_close(statistics.maximum, 1_300.0)


def test_price_statistics_type7_interpolates_non_integer_indexes() -> None:
    statistics = calculate_price_statistics((10_000, 20_000, 30_000, 100_000))

    _assert_close(statistics.q1, 175.0)
    _assert_close(statistics.median, 250.0)
    _assert_close(statistics.q3, 475.0)


def test_anomalously_low_price_is_labeled_and_never_becomes_best_automatically(
    analysis_context: AnalysisContext,
) -> None:
    report = _finalize(
        analysis_context.connection,
        analysis_context.analyzer,
        analysis_context.job_id,
        now=NOW,
    )
    candidates = {candidate.item_id: candidate for candidate in report.top_candidates}
    low = candidates["item-low"]
    winner = report.top_candidates[0]

    assert "price_low_outlier" in low.risk_labels
    _assert_close(low.price_percentile, 0.0)
    assert winner.item_id != low.item_id
    assert winner.score > low.score
    assert [candidate.item_id for candidate in report.top_candidates].index(low.item_id) > 0


def test_frontier_without_structured_preferences_rotates_score_price_and_uncertain_lanes(
    analysis_context: AnalysisContext,
) -> None:
    _finalize(analysis_context.connection, analysis_context.analyzer, analysis_context.job_id, now=NOW)
    ranked = analysis_context.analyzer.get_ranked_candidates(analysis_context.job_id)
    assert ranked is not None
    base = ranked[0]

    def candidate(
        item_id: str,
        *,
        rank: int,
        score: float,
        price_cents: int,
        relevance: str = "relevant",
    ) -> CandidateAnalysis:
        evidence = dict(base.evidence)
        evidence["relevance"] = EvidenceValue(relevance, EvidenceSource.DERIVED)
        return replace(
            base,
            item_id=item_id,
            price_cents=price_cents,
            preference_match_ratio=None,
            score=score,
            rank_position=rank,
            evidence=evidence,
            risk_labels=(),
        )

    synthetic = (
        candidate("score-first", rank=1, score=100.0, price_cents=120_000),
        candidate("score-second", rank=2, score=99.0, price_cents=125_000),
        candidate("score-third", rank=3, score=98.0, price_cents=130_000),
        candidate("price-lane", rank=8, score=40.0, price_cents=90_000),
        candidate("uncertain-lane", rank=9, score=30.0, price_cents=115_000, relevance="uncertain"),
    )

    frontier = select_candidate_frontier(synthetic, limit=3)

    assert [item.item_id for item in frontier] == ["score-first", "price-lane", "uncertain-lane"]
    assert len({item.item_id for item in frontier}) == 3


def test_fully_matched_preferences_do_not_bypass_low_price_score_cap(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "preference-low-price.sqlite3")
    repository = ResearchRepository(connection)
    request = ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        max_price_cents=20_000,
        region="杭州",
        include_terms=("急出",),
    )
    job_id = _seed_market(connection, repository, request=request)
    try:
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        low = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-low")
        preference = next(component for component in low.score_components if component.name == "requirement_match")

        assert preference.raw_value == 12.0
        assert low.evidence["preference_match_ratio"].value == 1.0
        assert "price_low_outlier" in low.risk_labels
        assert low.score <= 55.0
        assert low.evidence["score_cap"].value == 55.0
    finally:
        connection.close()


def test_zero_price_is_not_comparable_and_does_not_block_the_market_report(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    context.connection.execute(
        "UPDATE item_detail SET price_cents = 0 WHERE job_id = ? AND item_id = 'item-low'",
        (context.job_id,),
    )
    context.connection.commit()

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)
    zero = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-low")

    assert report.price_statistics.sample_size == 8
    assert zero.price_cents == 0
    assert zero.price_percentile is None
    assert "price_not_comparable" in zero.risk_labels
    assert "price_low_outlier" not in zero.risk_labels
    assert report.top_candidates[0].item_id != zero.item_id


def test_uncertain_candidate_is_ranked_against_relevant_price_pool_only(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    context.connection.execute(
        "UPDATE research_item SET relevance = 'uncertain' WHERE job_id = ? AND item_id = 'item-low'",
        (context.job_id,),
    )
    context.connection.commit()

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)
    uncertain = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-low")

    assert report.price_statistics.sample_size == 8
    _assert_close(report.price_statistics.minimum, 900.0)
    _assert_close(uncertain.price_percentile, 0.0)
    assert "price_low_outlier" in uncertain.risk_labels
    assert report.top_candidates[0].item_id != uncertain.item_id


def test_small_price_sample_stays_neutral_and_never_labels_low_outlier(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    connection = context.connection
    excluded_ids = tuple(candidate.item_id for candidate in BASE_CANDIDATES[5:])
    placeholders = ",".join("?" for _ in excluded_ids)
    connection.execute(
        f"""
        UPDATE research_item
        SET relevance = 'excluded', exclusion_reason = 'test_sample_reduction'
        WHERE job_id = ? AND item_id IN ({placeholders})
        """,
        (context.job_id, *excluded_ids),
    )
    connection.execute(
        """
        UPDATE query_variant SET relevant_item_count = 0, revision = revision + 1
        WHERE job_id = ? AND position = 2
        """,
        (context.job_id,),
    )
    connection.execute(
        "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
        (context.job_id,),
    )
    connection.commit()

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)

    assert report.price_statistics.sample_size == 5
    assert len(report.top_candidates) == 5
    assert all("price_sample_insufficient" in candidate.risk_labels for candidate in report.top_candidates)
    assert all("price_low_outlier" not in candidate.risk_labels for candidate in report.top_candidates)
    price_components = tuple(
        next(component for component in candidate.score_components if "price" in component.name)
        for candidate in report.top_candidates
    )
    assert len({component.value for component in price_components}) == 1


def test_every_score_component_is_backed_by_named_evidence(
    analysis_context: AnalysisContext,
) -> None:
    report = _finalize(
        analysis_context.connection,
        analysis_context.analyzer,
        analysis_context.job_id,
        now=NOW,
    )
    balanced = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")

    assert balanced.evidence["price_cents"].value == 100_000
    assert _value(balanced.evidence["price_cents"].source) == "detail"
    assert balanced.description_completeness is not None
    assert balanced.seller_signal is not None
    assert balanced.score_components
    _assert_close(sum(component.value for component in balanced.score_components), balanced.score)
    assert len({component.name for component in balanced.score_components}) == len(balanced.score_components)

    allowed_sources = {"list", "detail", "seller", "derived"}
    assert {_value(evidence.source) for evidence in balanced.evidence.values()} <= allowed_sources
    assert "detail" in {_value(evidence.source) for evidence in balanced.evidence.values()}
    assert "seller" in {_value(evidence.source) for evidence in balanced.evidence.values()}
    for component in balanced.score_components:
        assert component.name
        assert component.evidence_keys
        assert set(component.evidence_keys) <= set(balanced.evidence)
        assert {_value(balanced.evidence[key].source) for key in component.evidence_keys} <= {
            "list",
            "detail",
            "derived",
        }


def test_structured_preferences_add_deterministic_evidence_and_ranking(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "preference-analysis.sqlite3")
    requirement = "预算 900 至 1250 元，只看杭州、95 新，优先无拆无修且包装齐全。"
    request = ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        requirement=requirement,
        min_price_cents=90_000,
        max_price_cents=125_000,
        region="杭州",
        condition_terms=("95 新",),
        include_terms=("无拆无修", "包装"),
    )
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository, request=request)
    try:
        connection.execute(
            "UPDATE item_snapshot SET region = '上海' WHERE job_id = ? AND item_id = 'item-market-a'",
            (job_id,),
        )
        connection.commit()
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        persisted_request = repository.get_research_request(job_id)
        balanced = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        market_a = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-market-a")
        market_c = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-market-c")
        preference = next(component for component in balanced.score_components if component.name == "requirement_match")
        weaker_preference = next(
            component for component in market_a.score_components if component.name == "requirement_match"
        )

        assert balanced.evidence["preference_price_match"].value is True
        assert balanced.evidence["preference_region_match"].value is True
        assert balanced.evidence["preference_condition_matches"].value == ["95 新"]
        assert balanced.evidence["preference_include_matches"].value == list(persisted_request.include_terms)
        assert balanced.evidence["preference_match_ratio"].value == 1.0
        assert balanced.evidence["user_requirement"].value == persisted_request.requirement
        summary = balanced.evidence["requirement_detail_summary"].value
        assert isinstance(summary, str)
        assert all(fragment in summary for fragment in ("1000", "杭州", "95 新", "无拆无修"))
        assert preference.value > weaker_preference.value
        assert balanced.rank_position < market_a.rank_position
        assert "requirement_match" not in balanced.risk_labels
        assert market_a.evidence["preference_region_match"].value is False
        assert market_a.evidence["preference_condition_matches"].value == []
        assert market_a.evidence["preference_include_matches"].value == []
        assert "preference_mismatch" in market_a.risk_labels
        assert "region_preference_mismatch" in market_a.risk_labels
        assert market_c.evidence["preference_price_match"].value is False
        assert "price_preference_mismatch" in market_c.risk_labels
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("condition_text", "description"),
    [
        ("没有达到 95 新", "没有原盒，只有裸机。"),
        ("不含 95 新成色说明", "不含原盒和配件。"),
        ("95 新已经丢失", "原盒已经丢失。"),
        ("无 95 新", "无原盒，只有裸机。"),
        ("未发现任何 95 新证据", "没有发现任何原盒。"),
        ("不保证没有 95 新争议", "不保证没有原盒。"),
        ("95 新情况不确定", "是否有原盒不确定。"),
        ("95 新：有无未知", "原盒情况不确定。"),
        ("可能有 95 新说明", "不能确认有原盒。"),
        ("95 新并不存在", "原盒并不存在。"),
        ("95 新也没有", "原盒也没有。"),
        ("95 新都没有", "原盒都没有。"),
        ("95 新已无", "原盒已无。"),
        ("95 新明确不存在", "原盒明确不存在。"),
        ("95 新确定没有", "原盒确定没有。"),
        ("不能保证完全没有 95 新争议", "不能保证完全没有原盒。"),
        ("不能百分百保证没有 95 新争议", "不能百分百保证没有原盒。"),
        ("无法完全确认没有 95 新争议", "无法完全确认没有原盒。"),
        ("可能真的没有 95 新说明", "可能真的没有原盒。"),
        ("也许确实没有 95 新说明", "也许确实没有原盒。"),
    ],
)
def test_negated_structured_preferences_are_traceable_mismatches(
    tmp_path: Path,
    condition_text: str,
    description: str,
) -> None:
    connection = initialize_database(tmp_path / "negated-preference-analysis.sqlite3")
    repository = ResearchRepository(connection)
    request = ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        condition_terms=("95 新",),
        include_terms=("原盒",),
    )
    job_id = _seed_market(connection, repository, request=request)
    try:
        connection.execute(
            """
            UPDATE item_detail
            SET condition_text = ?, description = ?
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (condition_text, description, job_id),
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        preference = next(
            component for component in candidate.score_components if component.name == "requirement_match"
        )

        assert candidate.evidence["preference_condition_matches"].value == []
        assert candidate.evidence["preference_include_matches"].value == []
        assert candidate.evidence["preference_match_ratio"].value == 0.0
        assert preference.raw_value == 0.0
        assert "preference_mismatch" in candidate.risk_labels
        assert "condition_preference_mismatch" in candidate.risk_labels
        assert "include_preference_mismatch" in candidate.risk_labels
    finally:
        connection.close()


@pytest.mark.parametrize(
    "description",
    [
        "不是没有原盒，包装仍在。",
        "原盒明确存在，包装仍在。",
        "原盒确定有，包装仍在。",
        "原盒保证在，包装仍在。",
        "原盒没有丢失，包装仍在。",
        "原盒没有缺失，包装仍在。",
    ],
)
def test_explicit_structured_preference_is_treated_as_present(
    tmp_path: Path,
    description: str,
) -> None:
    connection = initialize_database(tmp_path / "double-negated-preference-analysis.sqlite3")
    repository = ResearchRepository(connection)
    request = ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        include_terms=("原盒",),
    )
    job_id = _seed_market(connection, repository, request=request)
    try:
        connection.execute(
            """
            UPDATE item_detail SET description = ?
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (description, job_id),
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")

        assert candidate.evidence["preference_include_matches"].value == ["原盒"]
        assert candidate.evidence["preference_match_ratio"].value == 1.0
    finally:
        connection.close()


def test_free_form_requirement_is_exposed_without_guessing_a_score(tmp_path: Path) -> None:
    baseline = initialize_database(tmp_path / "requirement-baseline.sqlite3")
    requested = initialize_database(tmp_path / "requirement-requested.sqlite3")
    baseline_job = _seed_market(baseline, ResearchRepository(baseline))
    requirement = "我希望卖家靠谱，机器不要有暗病，最好适合长期使用。"
    requested_job = _seed_market(
        requested,
        ResearchRepository(requested),
        request=ResearchRequest(
            original_keyword="小米7sPRO12+256",
            alias_keyword="小米 7S Pro 12+256",
            requirement=requirement,
        ),
    )
    try:
        baseline_report = _finalize(baseline, ResearchAnalyzer(baseline), baseline_job, now=NOW)
        requested_report = _finalize(requested, ResearchAnalyzer(requested), requested_job, now=NOW)
        assert {candidate.item_id: candidate.score for candidate in requested_report.top_candidates} == {
            candidate.item_id: candidate.score for candidate in baseline_report.top_candidates
        }
        candidate = requested_report.top_candidates[0]
        persisted_requirement = ResearchRepository(requested).get_research_request(requested_job).requirement
        assert candidate.evidence["user_requirement"].value == persisted_requirement
        summary = candidate.evidence["requirement_detail_summary"].value
        assert isinstance(summary, str) and candidate.description[:20] in summary
        assert all(component.name != "requirement_match" for component in candidate.score_components)
    finally:
        baseline.close()
        requested.close()


def test_seller_and_image_failures_remain_visible_in_candidates_and_warnings(
    analysis_context: AnalysisContext,
) -> None:
    report = _finalize(
        analysis_context.connection,
        analysis_context.analyzer,
        analysis_context.job_id,
        now=NOW,
    )
    low = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-low")

    assert "seller_enrichment_failed" in low.risk_labels
    assert "image_enrichment_failed" in low.risk_labels
    assert any("卖家" in warning and "1" in warning for warning in report.warnings)
    assert any("图片" in warning and "1" in warning for warning in report.warnings)
    assert report.counts.sellers_attempted == 2
    assert report.counts.sellers_succeeded == 1
    _assert_close(report.seller_success_rate, 0.5)
    assert _value(report.state) == TaskState.COMPLETED.value


def test_image_success_rate_uses_each_requested_image_and_exposes_partial_failure(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    detail = context.connection.execute(
        "SELECT detail_id FROM item_detail WHERE job_id = ? AND item_id = 'item-balanced'",
        (context.job_id,),
    ).fetchone()
    assert detail is not None
    for position in range(2, 6):
        context.connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, rejection_reason, collected_at
            ) VALUES (?, ?, 'item-balanced', ?, ?, 'gw.alicdn.com',
                      'failed', 'image_fetch_failed', ?)
            """,
            (
                int(detail["detail_id"]),
                context.job_id,
                position,
                f"https://gw.alicdn.com/item-balanced-{position}.jpg",
                _format_time(COLLECTED_TO),
            ),
        )
    context.connection.commit()

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)
    balanced = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")

    assert report.counts.images_attempted == 6
    assert report.counts.images_succeeded == 1
    _assert_close(report.image_success_rate, 1 / 6)
    assert "image_enrichment_partial" in balanced.risk_labels
    assert any("图片" in warning and "5" in warning for warning in report.warnings)


def test_shortlist_only_seller_and_image_evidence_never_changes_total_score(
    tmp_path: Path,
) -> None:
    baseline = initialize_database(tmp_path / "score-baseline.sqlite3")
    changed = initialize_database(tmp_path / "score-changed.sqlite3")
    baseline_job = _seed_market(baseline, ResearchRepository(baseline))
    changed_job = _seed_market(changed, ResearchRepository(changed))
    try:
        changed.execute(
            """
            UPDATE seller_snapshot
            SET public_metrics_json = '{"seller_credit_level":"一般","verified":false,"rating_count":0}'
            WHERE job_id = ? AND seller_id = 'seller-balanced'
            """,
            (changed_job,),
        )
        changed.execute(
            """
            UPDATE item_image
            SET status = 'failed', rejection_reason = 'image_fetch_failed'
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (changed_job,),
        )
        changed.execute(
            """
            UPDATE candidate_enrichment SET image_status = 'failed'
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (changed_job,),
        )
        changed.commit()

        baseline_report = _finalize(baseline, ResearchAnalyzer(baseline), baseline_job, now=NOW)
        changed_report = _finalize(changed, ResearchAnalyzer(changed), changed_job, now=NOW)

        baseline_scores = {candidate.item_id: candidate.score for candidate in baseline_report.top_candidates}
        changed_scores = {candidate.item_id: candidate.score for candidate in changed_report.top_candidates}
        assert changed_scores == baseline_scores
        changed_balanced = next(
            candidate for candidate in changed_report.top_candidates if candidate.item_id == "item-balanced"
        )
        baseline_balanced = next(
            candidate for candidate in baseline_report.top_candidates if candidate.item_id == "item-balanced"
        )
        assert "image_enrichment_failed" in changed_balanced.risk_labels
        assert "image_enrichment_failed" not in baseline_balanced.risk_labels
    finally:
        baseline.close()
        changed.close()


def test_report_exposes_query_coverage_counts_and_detail_failures(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "partial-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository, include_detail_failure=True)
    try:
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)

        assert _value(report.state) == TaskState.PARTIAL.value
        assert report.counts.raw_items == 11
        assert report.counts.unique_items == 11
        assert report.counts.relevant_items == 9
        assert report.counts.uncertain_items == 1
        assert report.counts.excluded_items == 1
        assert report.counts.details_attempted == 10
        assert report.counts.details_succeeded == 9
        _assert_close(report.detail_success_rate, 9 / 10)
        assert report.price_statistics.sample_size == 9
        assert len(report.queries) == 2
        assert report.queries[0].keyword == "小米7sPRO12+256"
        assert report.queries[0].pages == 2
        assert report.queries[0].raw_items == 6
        assert report.queries[1].raw_items == 5
        assert all(_value(query.coverage) == "complete" for query in report.queries)
        assert "详情" in report.coverage_conclusion
        assert any("详情" in warning and "1" in warning for warning in report.warnings)

        current = repository.get_job(job_id)
        assert current is not None
        assert current.state is TaskState.PARTIAL
        assert current.coverage_state == "partial"
    finally:
        connection.close()


def test_finalize_is_idempotent_and_report_rebuilds_after_database_reopen(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    first = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)
    first_revision = context.repository.get_job(context.job_id)
    assert first_revision is not None
    persisted_before = tuple(
        tuple(row)
        for row in context.connection.execute(
            """
            SELECT item_id, score, rank_position FROM research_item
            WHERE job_id = ? ORDER BY item_id
            """,
            (context.job_id,),
        )
    )

    second = _finalize(
        context.connection,
        context.analyzer,
        context.job_id,
        now=NOW + timedelta(hours=1),
    )

    second_revision = context.repository.get_job(context.job_id)
    assert second_revision is not None
    assert second == first
    assert second_revision.revision == first_revision.revision
    assert (
        tuple(
            tuple(row)
            for row in context.connection.execute(
                """
            SELECT item_id, score, rank_position FROM research_item
            WHERE job_id = ? ORDER BY item_id
            """,
                (context.job_id,),
            )
        )
        == persisted_before
    )
    assert context.analyzer.get_report(context.job_id) == first

    reopened = initialize_database(context.database_path)
    try:
        assert ResearchAnalyzer(reopened).get_report(context.job_id) == first
    finally:
        reopened.close()


def test_tampered_rank_is_invalidated_and_rebuilt_from_transparent_order(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    first = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)
    first_revision = context.repository.get_job(context.job_id)
    assert first_revision is not None
    first_two = first.top_candidates[:2]
    context.connection.execute(
        """
        UPDATE research_item
        SET rank_position = CASE item_id WHEN ? THEN 2 WHEN ? THEN 1 ELSE rank_position END
        WHERE job_id = ? AND item_id IN (?, ?)
        """,
        (
            first_two[0].item_id,
            first_two[1].item_id,
            context.job_id,
            first_two[0].item_id,
            first_two[1].item_id,
        ),
    )
    context.connection.commit()

    assert context.analyzer.get_report(context.job_id) is None

    rebuilt = _finalize(
        context.connection,
        context.analyzer,
        context.job_id,
        now=NOW + timedelta(hours=1),
    )
    rebuilt_revision = context.repository.get_job(context.job_id)
    assert rebuilt_revision is not None
    assert [candidate.item_id for candidate in rebuilt.top_candidates] == [
        candidate.item_id for candidate in first.top_candidates
    ]
    assert rebuilt_revision.revision == first_revision.revision + 1


def test_missing_detail_evidence_invalidates_report_and_cannot_be_silently_repaired(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    _finalize(context.connection, context.analyzer, context.job_id, now=NOW)
    before = context.repository.get_job(context.job_id)
    assert before is not None
    context.connection.execute(
        "DELETE FROM item_detail WHERE job_id = ? AND item_id = 'item-balanced'",
        (context.job_id,),
    )
    context.connection.commit()

    assert context.analyzer.get_report(context.job_id) is None
    with pytest.raises(AnalysisPersistenceError, match="详情成功标记"):
        context.analyzer.finalize(context.job_id, now=NOW + timedelta(hours=1))
    after = context.repository.get_job(context.job_id)
    assert after is not None and after.revision == before.revision


def test_terminal_partial_worker_crash_can_receive_first_report_without_state_rewrite(
    tmp_path: Path,
) -> None:
    connection = initialize_database(tmp_path / "crash-partial.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository, terminal_worker_crash=True)
    try:
        before = repository.get_job(job_id)
        assert before is not None and before.state is TaskState.PARTIAL
        assert (
            connection.execute(
                """
            SELECT count(*) FROM research_item
            WHERE job_id = ? AND relevance IN ('relevant', 'uncertain') AND score IS NULL
            """,
                (job_id,),
            ).fetchone()[0]
            == 9
        )

        analyzer = ResearchAnalyzer(connection)
        report = _finalize(connection, analyzer, job_id, now=NOW + timedelta(hours=2))

        after = repository.get_job(job_id)
        assert after is not None
        assert after.state is TaskState.PARTIAL
        assert after.finished_at == before.finished_at
        assert after.coverage_conclusion == before.coverage_conclusion
        assert report.coverage_conclusion == before.coverage_conclusion
        assert "禁止自动重放" in report.coverage_conclusion
        assert _value(report.state) == TaskState.PARTIAL.value
        assert (
            connection.execute(
                """
            SELECT count(*) FROM research_item
            WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
              AND score IS NOT NULL AND rank_position IS NOT NULL
            """,
                (job_id,),
            ).fetchone()[0]
            == 9
        )
        assert analyzer.get_report(job_id) == report
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_worker_step_finalizes_complete_evidence_with_current_fence(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "worker-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        job = repository.get_job(job_id)
        assert job is not None and job.state is TaskState.ENRICHING
        fence = (
            WorkerLeaseRepository(connection)
            .acquire_or_takeover(
                "analysis-worker",
                now=NOW,
            )
            .fence
        )

        await ResearchAnalyzer(connection).run_step(job, worker_fence=fence, now=NOW)

        completed = repository.get_job(job_id)
        assert completed is not None and completed.state is TaskState.COMPLETED
        assert completed.analysis_version > 0
        assert completed.analysis_revision == completed.revision
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_awaiting_shortlist_is_scored_before_selection_and_then_stays_idle(
    tmp_path: Path,
) -> None:
    connection = initialize_database(tmp_path / "pre-shortlist-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        connection.execute(
            """
            UPDATE research_job
            SET state = 'awaiting_shortlist', revision = revision + 1
            WHERE job_id = ?
            """,
            (job_id,),
        )
        connection.commit()
        before = repository.get_job(job_id)
        assert before is not None and before.state is TaskState.AWAITING_SHORTLIST
        analyzer = ResearchAnalyzer(connection)
        with pytest.raises(AnalysisStateError, match="worker fence"):
            analyzer.ensure_scored(job_id, now=NOW)
        fence = (
            WorkerLeaseRepository(connection)
            .acquire_or_takeover(
                "analysis-worker",
                now=NOW,
            )
            .fence
        )
        await analyzer.run_step(before, worker_fence=fence, now=NOW)

        scored = repository.get_job(job_id)
        assert scored is not None and scored.state is TaskState.AWAITING_SHORTLIST
        assert scored.analysis_version > 0
        assert scored.analysis_revision == scored.revision
        assert connection.execute(
            """
            SELECT count(*) FROM research_item
            WHERE job_id = ? AND relevance IN ('relevant', 'uncertain')
              AND score IS NOT NULL AND rank_position IS NOT NULL
            """,
            (job_id,),
        ).fetchone()[0] == len(BASE_CANDIDATES)
        assert analyzer.get_report(job_id) is None

        await analyzer.run_step(scored, worker_fence=fence, now=NOW)
        repeated = repository.get_job(job_id)
        assert repeated is not None and repeated.revision == scored.revision
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_empty_market_finishes_without_shortlist_or_enrichment_rows(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "empty-analysis.sqlite3")
    repository = ResearchRepository(connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="小米7sPRO12+256"),
        now=COLLECTED_FROM,
    ).job
    query = repository.get_query_checkpoints(created.job_id)[0]
    try:
        _set_query_checkpoint(
            connection,
            query_id=query.query_id,
            pages=0,
            raw_items=0,
            unique_items=0,
            relevant_items=0,
        )
        connection.execute(
            """
            UPDATE research_job
            SET state = 'enriching', coverage_state = 'complete', started_at = ?,
                updated_at = ?, coverage_conclusion = ?, revision = revision + 1
            WHERE job_id = ?
            """,
            (
                _format_time(COLLECTED_FROM),
                _format_time(COLLECTED_TO),
                "关键词自然结束，未发现可进入详情的候选。",
                created.job_id,
            ),
        )
        connection.commit()
        job = repository.get_job(created.job_id)
        assert job is not None and job.state is TaskState.ENRICHING
        fence = (
            WorkerLeaseRepository(connection)
            .acquire_or_takeover(
                "analysis-worker",
                now=NOW,
            )
            .fence
        )
        analyzer = ResearchAnalyzer(connection)

        await analyzer.run_step(job, worker_fence=fence, now=NOW)

        report = analyzer.get_report(created.job_id)
        assert report is not None and report.state is TaskState.COMPLETED
        assert report.counts.unique_items == 0
        assert report.counts.scored_items == 0
        assert report.price_statistics.sample_size == 0
        assert report.top_candidates == ()
    finally:
        connection.close()


def test_pending_evidence_and_live_worker_lease_cannot_be_bypassed(tmp_path: Path) -> None:
    pending = initialize_database(tmp_path / "pending-analysis.sqlite3")
    pending_repository = ResearchRepository(pending)
    pending_job_id = _seed_market(pending, pending_repository)
    try:
        pending.execute(
            """
            UPDATE candidate_enrichment SET image_status = 'pending'
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (pending_job_id,),
        )
        pending.commit()

        with pytest.raises(AnalysisStateError, match="尚未全部终结"):
            _finalize(pending, ResearchAnalyzer(pending), pending_job_id, now=NOW)

        marker = pending.execute(
            "SELECT analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
            (pending_job_id,),
        ).fetchone()
        assert marker is not None and tuple(marker) == (0, 0)
        assert (
            pending.execute(
                "SELECT count(*) FROM research_item WHERE job_id = ? AND score IS NOT NULL",
                (pending_job_id,),
            ).fetchone()[0]
            == 0
        )
    finally:
        pending.close()

    leased = initialize_database(tmp_path / "leased-analysis.sqlite3")
    leased_repository = ResearchRepository(leased)
    leased_job_id = _seed_market(leased, leased_repository)
    try:
        WorkerLeaseRepository(leased).acquire_or_takeover("analysis-worker", now=NOW)

        with pytest.raises(AnalysisStateError, match="worker fence"):
            ResearchAnalyzer(leased).finalize(leased_job_id, now=NOW)

        marker = leased.execute(
            "SELECT analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
            (leased_job_id,),
        ).fetchone()
        assert marker is not None and tuple(marker) == (0, 0)
    finally:
        leased.close()


def _seed_market(
    connection: sqlite3.Connection,
    repository: ResearchRepository,
    *,
    include_detail_failure: bool = False,
    terminal_worker_crash: bool = False,
    request: ResearchRequest | None = None,
) -> str:
    research_request = request or ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        exclude_terms=("配件", "求购", "维修", "租赁"),
    )
    job = repository.create_or_reuse_job(research_request, now=COLLECTED_FROM).job
    queries = repository.get_query_checkpoints(job.job_id)
    assert len(queries) == 2

    query_one_pages = (
        _insert_search_page(
            connection,
            query_id=queries[0].query_id,
            page_number=1,
            raw_items=3,
            new_items=3,
            fetched_at=COLLECTED_FROM,
        ),
        _insert_search_page(
            connection,
            query_id=queries[0].query_id,
            page_number=2,
            raw_items=3,
            new_items=3,
            fetched_at=COLLECTED_FROM + timedelta(minutes=10),
        ),
    )
    query_two_page = _insert_search_page(
        connection,
        query_id=queries[1].query_id,
        page_number=1,
        raw_items=5 if include_detail_failure else 4,
        new_items=5 if include_detail_failure else 4,
        fetched_at=COLLECTED_FROM + timedelta(minutes=20),
    )
    _set_query_checkpoint(
        connection,
        query_id=queries[0].query_id,
        pages=2,
        raw_items=6,
        unique_items=6,
        relevant_items=5,
    )
    _set_query_checkpoint(
        connection,
        query_id=queries[1].query_id,
        pages=1,
        raw_items=5 if include_detail_failure else 4,
        unique_items=5 if include_detail_failure else 4,
        relevant_items=4,
    )

    placements = (
        (BASE_CANDIDATES[0], queries[0].query_id, query_one_pages[0], 1),
        (BASE_CANDIDATES[1], queries[0].query_id, query_one_pages[0], 2),
        (BASE_CANDIDATES[2], queries[0].query_id, query_one_pages[0], 3),
        (BASE_CANDIDATES[3], queries[0].query_id, query_one_pages[1], 1),
        (BASE_CANDIDATES[4], queries[0].query_id, query_one_pages[1], 2),
        (BASE_CANDIDATES[5], queries[1].query_id, query_two_page, 1),
        (BASE_CANDIDATES[6], queries[1].query_id, query_two_page, 2),
        (BASE_CANDIDATES[7], queries[1].query_id, query_two_page, 3),
        (BASE_CANDIDATES[8], queries[1].query_id, query_two_page, 4),
    )
    for sequence, (candidate, query_id, page_id, position) in enumerate(placements, start=1):
        _insert_candidate(
            connection,
            job_id=job.job_id,
            query_id=query_id,
            page_id=page_id,
            position=position,
            candidate=candidate,
            sequence=sequence,
        )
    _insert_excluded_candidate(
        connection,
        job_id=job.job_id,
        query_id=queries[0].query_id,
        page_id=query_one_pages[1],
        position=3,
    )
    if include_detail_failure:
        _insert_failed_detail_candidate(
            connection,
            job_id=job.job_id,
            query_id=queries[1].query_id,
            page_id=query_two_page,
            position=5,
        )

    _insert_enrichment_evidence(
        connection,
        job_id=job.job_id,
        terminal_worker_crash=terminal_worker_crash,
    )
    coverage_state = "partial" if include_detail_failure or terminal_worker_crash else "complete"
    if terminal_worker_crash:
        state = TaskState.PARTIAL.value
        conclusion = "卖家平台调用后进程中断，结果未知且禁止自动重放。"
    else:
        state = TaskState.ENRICHING.value
        conclusion = (
            "列表覆盖完整，但共有 1 个候选详情未能形成结构化证据。"
            if include_detail_failure
            else "两个关键词均自然翻页结束，列表与详情覆盖完整。"
        )
    connection.execute(
        """
        UPDATE research_job
        SET state = ?, coverage_state = ?, started_at = ?, updated_at = ?,
            finished_at = ?, coverage_conclusion = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (
            state,
            coverage_state,
            _format_time(COLLECTED_FROM),
            _format_time(COLLECTED_TO),
            _format_time(COLLECTED_TO) if terminal_worker_crash else None,
            conclusion,
            job.job_id,
        ),
    )
    connection.commit()
    return job.job_id


def _insert_search_page(
    connection: sqlite3.Connection,
    *,
    query_id: int,
    page_number: int,
    raw_items: int,
    new_items: int,
    fetched_at: datetime,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, platform_item_count, source,
            parsed_snapshot_json, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'network_response', '{}', ?)
        """,
        (
            query_id,
            page_number,
            sha256(f"{query_id}:{page_number}".encode()).hexdigest(),
            raw_items,
            new_items,
            raw_items,
            _format_time(fetched_at),
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _set_query_checkpoint(
    connection: sqlite3.Connection,
    *,
    query_id: int,
    pages: int,
    raw_items: int,
    unique_items: int,
    relevant_items: int,
) -> None:
    connection.execute(
        """
        UPDATE query_variant
        SET state = 'completed', coverage_state = 'complete', page_count = ?,
            raw_item_count = ?, unique_item_count = ?, relevant_item_count = ?,
            stop_reason = 'natural_end', started_at = ?, finished_at = ?, revision = revision + 1
        WHERE query_id = ?
        """,
        (
            pages,
            raw_items,
            unique_items,
            relevant_items,
            _format_time(COLLECTED_FROM),
            _format_time(COLLECTED_FROM + timedelta(minutes=20)),
            query_id,
        ),
    )


def _insert_candidate(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    position: int,
    candidate: CandidateSeed,
    sequence: int,
) -> None:
    observed_at = COLLECTED_FROM + timedelta(minutes=sequence)
    _insert_list_candidate(
        connection,
        job_id=job_id,
        query_id=query_id,
        page_id=page_id,
        position=position,
        item_id=candidate.item_id,
        title=candidate.title,
        price_cents=candidate.price_cents,
        region=candidate.region,
        relevance="relevant",
        detail_status="succeeded",
        observed_at=observed_at,
    )
    connection.execute(
        """
        INSERT INTO seller(seller_id, first_seen_at, last_seen_at)
        VALUES (?, ?, ?)
        """,
        (candidate.seller_id, _format_time(observed_at), _format_time(COLLECTED_TO)),
    )
    budget_id = _insert_budget_event(
        connection,
        job_id=job_id,
        reservation_id=f"detail-{candidate.item_id}",
        kind="detail",
        outcome="completed",
        occurred_at=NOW - timedelta(hours=3),
    )
    detail_time = NOW - timedelta(hours=2) + timedelta(minutes=sequence)
    attempt = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (
            job_id,
            candidate.item_id,
            budget_id,
            _format_time(detail_time),
            _format_time(detail_time),
            _format_time(detail_time),
        ),
    )
    assert attempt.lastrowid is not None
    detail = connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, seller_id, collected_at, title,
            price_cents, original_price_cents, description, condition_text,
            published_at, interaction_metrics_json, detail_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
        """,
        (
            job_id,
            candidate.item_id,
            int(attempt.lastrowid),
            candidate.seller_id,
            _format_time(detail_time),
            candidate.title,
            candidate.price_cents,
            candidate.price_cents + 30_000,
            candidate.description,
            candidate.condition_text,
            _format_time(NOW - timedelta(days=1, minutes=sequence)),
            json.dumps(
                {"view_count": 100 + sequence, "want_count": 5 + sequence},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        ),
    )
    assert detail.lastrowid is not None
    status = (
        "failed"
        if candidate.item_id == "item-low"
        else "cached"
        if candidate.item_id == "item-balanced"
        else "metadata_only"
    )
    _insert_image(
        connection,
        detail_id=int(detail.lastrowid),
        job_id=job_id,
        item_id=candidate.item_id,
        status=status,
    )


def _insert_list_candidate(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    position: int,
    item_id: str,
    title: str,
    price_cents: int,
    region: str,
    relevance: str,
    detail_status: str,
    observed_at: datetime,
) -> None:
    timestamp = _format_time(observed_at)
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO query_item(
            query_id, job_id, item_id, first_page_id, first_position,
            discovered_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (query_id, job_id, item_id, page_id, position, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO item_snapshot(
            job_id, query_id, page_id, item_id, captured_at, list_position,
            title, price_cents, region, thumbnail_url, content_hash, list_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
        """,
        (
            job_id,
            query_id,
            page_id,
            item_id,
            timestamp,
            position,
            title,
            price_cents,
            region,
            f"https://gw.alicdn.com/{item_id}.jpg",
            sha256(f"snapshot:{item_id}".encode()).hexdigest(),
        ),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (job_id, item_id, query_id, relevance, detail_status, timestamp, timestamp),
    )


def _insert_excluded_candidate(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    position: int,
) -> None:
    _insert_list_candidate(
        connection,
        job_id=job_id,
        query_id=query_id,
        page_id=page_id,
        position=position,
        item_id="item-excluded",
        title="小米 7S Pro 专用保护壳",
        price_cents=5_000,
        region="杭州",
        relevance="excluded",
        detail_status="not_applicable",
        observed_at=COLLECTED_FROM + timedelta(minutes=6),
    )
    connection.execute(
        """
        UPDATE research_item SET exclusion_reason = 'accessory'
        WHERE job_id = ? AND item_id = 'item-excluded'
        """,
        (job_id,),
    )


def _insert_failed_detail_candidate(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    page_id: int,
    position: int,
) -> None:
    item_id = "item-detail-failed"
    _insert_list_candidate(
        connection,
        job_id=job_id,
        query_id=query_id,
        page_id=page_id,
        position=position,
        item_id=item_id,
        title="小米平板 12+256，具体型号见详情",
        price_cents=105_000,
        region="苏州",
        relevance="uncertain",
        detail_status="failed",
        observed_at=COLLECTED_FROM + timedelta(minutes=7),
    )
    occurred_at = NOW - timedelta(hours=2, minutes=30)
    budget_id = _insert_budget_event(
        connection,
        job_id=job_id,
        reservation_id="detail-item-detail-failed",
        kind="detail",
        outcome="failed",
        occurred_at=occurred_at,
    )
    connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, ?, ?, 1, 'permanent_failure', ?, ?, ?, 'detail_fetch_failed')
        """,
        (
            job_id,
            item_id,
            budget_id,
            _format_time(occurred_at),
            _format_time(occurred_at),
            _format_time(occurred_at),
        ),
    )


def _insert_enrichment_evidence(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    terminal_worker_crash: bool,
) -> None:
    requested_at = NOW - timedelta(hours=1, minutes=30)
    for rank, item_id, seller_status, image_status in (
        (1, "item-low", "failed", "failed"),
        (2, "item-balanced", "succeeded", "succeeded"),
    ):
        connection.execute(
            """
            INSERT INTO candidate_enrichment(
                job_id, item_id, shortlist_rank, seller_requested, image_requested,
                seller_status, image_status, requested_at, updated_at
            ) VALUES (?, ?, ?, 1, 1, ?, ?, ?, ?)
            """,
            (
                job_id,
                item_id,
                rank,
                seller_status,
                image_status,
                _format_time(requested_at),
                _format_time(COLLECTED_TO),
            ),
        )

    _insert_seller_attempt(
        connection,
        job_id=job_id,
        seller_id="seller-low",
        succeeded=False,
        error_code=("worker_crash_after_platform_call" if terminal_worker_crash else "seller_profile_invalid"),
    )
    seller_attempt_id = _insert_seller_attempt(
        connection,
        job_id=job_id,
        seller_id="seller-balanced",
        succeeded=True,
        error_code=None,
    )
    connection.execute(
        """
        INSERT INTO seller_snapshot(
            seller_attempt_id, job_id, seller_id, display_name,
            public_metrics_json, collected_at
        ) VALUES (?, ?, 'seller-balanced', '可信自用卖家', ?, ?)
        """,
        (
            seller_attempt_id,
            job_id,
            json.dumps(
                {
                    "seller_credit_level": "极好",
                    "verified": True,
                    "rating_count": 42,
                    "reply_ratio_24h": 98,
                    "user_reg_day": 2200,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            _format_time(NOW - timedelta(hours=1)),
        ),
    )


def _insert_seller_attempt(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    seller_id: str,
    succeeded: bool,
    error_code: str | None,
) -> int:
    occurred_at = NOW - timedelta(hours=1)
    budget_id = _insert_budget_event(
        connection,
        job_id=job_id,
        reservation_id=f"seller-{seller_id}",
        kind="seller",
        outcome="completed" if succeeded else "failed",
        occurred_at=occurred_at,
    )
    cursor = connection.execute(
        """
        INSERT INTO seller_attempt(
            job_id, seller_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            seller_id,
            budget_id,
            "succeeded" if succeeded else "permanent_failure",
            _format_time(occurred_at),
            _format_time(occurred_at),
            _format_time(occurred_at),
            error_code,
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _insert_budget_event(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    reservation_id: str,
    kind: str,
    outcome: str,
    occurred_at: datetime,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            reservation_id,
            job_id,
            kind,
            _format_time(occurred_at),
            _format_time(occurred_at),
            outcome,
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _insert_image(
    connection: sqlite3.Connection,
    *,
    detail_id: int,
    job_id: str,
    item_id: str,
    status: str,
) -> None:
    source_url = f"https://gw.alicdn.com/{item_id}.jpg"
    common = (
        detail_id,
        job_id,
        item_id,
        source_url,
        _format_time(COLLECTED_TO),
    )
    if status == "cached":
        digest = sha256(item_id.encode()).hexdigest()
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, mime_type, byte_size, width, height, sha256,
                cached_name, collected_at
            ) VALUES (?, ?, ?, 1, ?, 'gw.alicdn.com', 'cached',
                      'image/jpeg', 128, 320, 180, ?, ?, ?)
            """,
            (*common[:4], digest, f"{digest}.jpg", common[4]),
        )
    elif status == "failed":
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, rejection_reason, collected_at
            ) VALUES (?, ?, ?, 1, ?, 'gw.alicdn.com', 'failed',
                      'image_fetch_failed', ?)
            """,
            common,
        )
    else:
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, collected_at
            ) VALUES (?, ?, ?, 1, ?, 'gw.alicdn.com', 'metadata_only', ?)
            """,
            common,
        )


def _finalize(
    connection: sqlite3.Connection,
    analyzer: ResearchAnalyzer,
    job_id: str,
    *,
    now: datetime,
) -> ResearchReport:
    job = ResearchRepository(connection).get_job(job_id)
    assert job is not None
    if job.state is TaskState.ENRICHING:
        fence = (
            WorkerLeaseRepository(connection)
            .acquire_or_takeover(
                "analysis-test-worker",
                now=now,
            )
            .fence
        )
        return analyzer.finalize(job_id, worker_fence=fence, now=now)
    return analyzer.finalize(job_id, now=now)


def _value(value: object) -> str:
    enum_value = getattr(value, "value", value)
    return str(enum_value)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
