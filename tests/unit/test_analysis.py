from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest

import xianyu_shopping_assistant.analysis as analysis_module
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
from xianyu_shopping_assistant.details import POLICY_VERSION
from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.repository import ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.search import ParsedSearchItem
from xianyu_shopping_assistant.selection import (
    ProductContext,
    SelectionProfile,
    evaluate_list_candidate,
    extract_detail_signals,
    serialize_detail_signals,
)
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


def test_candidate_rows_left_join_uses_job_scoped_snapshot_index(
    analysis_context: AnalysisContext,
) -> None:
    statements: list[str] = []
    analysis_context.connection.set_trace_callback(statements.append)
    try:
        rows = cast(
            tuple[sqlite3.Row, ...],
            cast(Any, analysis_module)._candidate_rows(analysis_context.connection, analysis_context.job_id),
        )
    finally:
        analysis_context.connection.set_trace_callback(None)

    assert rows
    snapshot_queries = tuple(
        statement for statement in statements if "WITH latest_item_snapshot_evidence AS" in statement
    )
    assert len(snapshot_queries) == 1
    statement = snapshot_queries[0]
    assert "LEFT JOIN latest_item_snapshot_evidence snapshot" in statement
    details = tuple(
        str(row["detail"]) for row in analysis_context.connection.execute("EXPLAIN QUERY PLAN " + statement)
    )
    assert (
        sum("SEARCH snapshot USING INDEX item_snapshot_job_item_latest (job_id=?)" in detail for detail in details) >= 2
    )
    assert not any("SCAN snapshot USING INDEX item_snapshot_job_item_latest" in detail for detail in details)
    assert not any("json_tree" in detail or "SCAN node VIRTUAL TABLE" in detail for detail in details)


def test_finalize_computes_market_quartiles_and_persists_stable_ranking(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)

    assert _value(report.state) == TaskState.COMPLETED.value
    assert report.collected_from == COLLECTED_FROM
    assert report.collected_to == COLLECTED_TO
    assert report.cache_reused is False
    assert report.analysis_version == CURRENT_ANALYSIS_VERSION == 6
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


def test_hard_budget_filters_ranking_but_not_complete_market_price_baseline(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "hard-budget-market.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        selection_profile=SelectionProfile.from_explicit(max_price_cents=125_000),
    )
    try:
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)

        assert {candidate.item_id for candidate in report.top_candidates} == {
            "item-low",
            "item-market-900",
            "item-balanced",
            "item-market-a",
            "item-market-b",
        }
        excluded_scores = tuple(
            tuple(row)
            for row in connection.execute(
                """
                SELECT score, rank_position FROM research_item
                WHERE job_id = ? AND item_id IN (
                    'item-market-c', 'item-market-d', 'item-market-e', 'item-market-f'
                )
                ORDER BY item_id
                """,
                (job_id,),
            )
        )
        assert excluded_scores == ((None, None),) * 4
        assert report.price_statistics.sample_size == 9
        _assert_close(report.price_statistics.median, 1_200.0)
        _assert_close(report.price_statistics.maximum, 1_600.0)
        balanced = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        assert balanced.evidence["price_sample_size"].value == 9
    finally:
        connection.close()


@pytest.mark.parametrize(
    (
        "initial_status",
        "refreshed_status",
        "attempt_status",
        "expected_in_report",
        "expected_unknown_risk",
    ),
    [
        ("unknown", "available", "succeeded", True, False),
        ("available", "unavailable", "succeeded", False, False),
        ("unknown", "available", "transient_failure", True, True),
    ],
    ids=("refresh-available", "refresh-unavailable", "failed-refresh-falls-back"),
)
def test_final_ranking_uses_only_latest_succeeded_availability_refresh(
    analysis_context: AnalysisContext,
    initial_status: str,
    refreshed_status: str,
    attempt_status: str,
    expected_in_report: bool,
    expected_unknown_risk: bool,
) -> None:
    context = analysis_context
    context.connection.execute(
        """
        UPDATE item_detail SET availability_status = ?
        WHERE job_id = ? AND item_id = 'item-balanced'
        """,
        (initial_status, context.job_id),
    )
    _insert_refresh_evidence(
        context.connection,
        job_id=context.job_id,
        item_id="item-balanced",
        checked_at=NOW - timedelta(minutes=5),
        availability_status=refreshed_status,
        attempt_status=attempt_status,
    )
    context.connection.commit()

    report = _finalize(context.connection, context.analyzer, context.job_id, now=NOW)

    candidate = next(
        (candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced"),
        None,
    )
    assert (candidate is not None) is expected_in_report
    if candidate is not None:
        assert ("availability_unknown" in candidate.risk_labels) is expected_unknown_risk
    persisted = context.connection.execute(
        """
        SELECT score, rank_position FROM research_item
        WHERE job_id = ? AND item_id = 'item-balanced'
        """,
        (context.job_id,),
    ).fetchone()
    assert persisted is not None
    assert (persisted["score"] is not None) is expected_in_report
    assert (persisted["rank_position"] is not None) is expected_in_report


@pytest.mark.parametrize(
    ("column", "tampered_value"),
    [
        (
            "selection_evidence_json",
            json.dumps(
                {
                    "profile_hash": "0" * 64,
                    "profile_revision": 1,
                    "classification_policy_version": POLICY_VERSION,
                    "selected": True,
                    "priority": 100,
                    "reason": "relevant",
                    "evidence": [],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        ),
        ("selection_evidence_json", "{}"),
        ("detail_signals_json", "{}"),
        ("detail_signals_json", json.dumps({"profile_hash": "0" * 64})),
    ],
)
def test_malformed_hard_eligibility_evidence_aborts_analysis_instead_of_shrinking_report(
    analysis_context: AnalysisContext,
    column: str,
    tampered_value: str,
) -> None:
    context = analysis_context
    context.connection.execute(
        f"UPDATE research_item SET {column} = ? WHERE job_id = ? AND item_id = 'item-balanced'",
        (tampered_value, context.job_id),
    )
    context.connection.commit()

    with pytest.raises(AnalysisPersistenceError, match="硬资格证据不完整"):
        _finalize(context.connection, context.analyzer, context.job_id, now=NOW)

    assert (
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ? AND score IS NOT NULL",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )


def test_provisional_candidates_rank_only_current_successes_without_persisting_analysis(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    context.connection.execute(
        """
        UPDATE research_item SET detail_status = 'pending'
        WHERE job_id = ? AND item_id NOT IN ('item-low', 'item-balanced')
        """,
        (context.job_id,),
    )
    context.connection.execute(
        """
        UPDATE research_job
        SET state = ?, updated_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (TaskState.COLLECTING_DETAILS.value, _format_time(NOW), context.job_id),
    )
    context.connection.commit()
    job_before = tuple(
        context.connection.execute(
            """
            SELECT state, revision, analysis_version, analysis_revision, finished_at
            FROM research_job WHERE job_id = ?
            """,
            (context.job_id,),
        ).fetchone()
        or ()
    )
    ranking_before = tuple(
        tuple(row)
        for row in context.connection.execute(
            "SELECT item_id, score, rank_position FROM research_item WHERE job_id = ? ORDER BY item_id",
            (context.job_id,),
        )
    )
    scan_before = tuple(
        tuple(row)
        for row in context.connection.execute(
            "SELECT * FROM candidate_scan WHERE job_id = ?",
            (context.job_id,),
        )
    )
    enrichment_before = tuple(
        tuple(row)
        for row in context.connection.execute(
            "SELECT * FROM candidate_enrichment WHERE job_id = ? ORDER BY item_id",
            (context.job_id,),
        )
    )
    total_changes_before = context.connection.total_changes
    statements: list[str] = []
    context.connection.set_trace_callback(statements.append)
    try:
        candidates = context.analyzer.get_provisional_candidates(context.job_id)
    finally:
        context.connection.set_trace_callback(None)

    assert {candidate.item_id for candidate in candidates} == {"item-low", "item-balanced"}
    assert tuple(candidate.rank_position for candidate in candidates) == (1, 2)
    assert all(candidate.score > 0 for candidate in candidates)
    assert context.connection.total_changes == total_changes_before
    assert [
        statement.strip().upper() for statement in statements if statement.strip().upper() in {"BEGIN", "COMMIT"}
    ] == [
        "BEGIN",
        "COMMIT",
    ]
    assert not any(
        statement.lstrip().upper().startswith(("INSERT ", "UPDATE ", "DELETE ", "REPLACE ")) for statement in statements
    )
    assert (
        tuple(
            context.connection.execute(
                """
            SELECT state, revision, analysis_version, analysis_revision, finished_at
            FROM research_job WHERE job_id = ?
            """,
                (context.job_id,),
            ).fetchone()
            or ()
        )
        == job_before
    )
    assert (
        tuple(
            tuple(row)
            for row in context.connection.execute(
                "SELECT item_id, score, rank_position FROM research_item WHERE job_id = ? ORDER BY item_id",
                (context.job_id,),
            )
        )
        == ranking_before
    )
    assert (
        tuple(
            tuple(row)
            for row in context.connection.execute(
                "SELECT * FROM candidate_scan WHERE job_id = ?",
                (context.job_id,),
            )
        )
        == scan_before
    )
    assert (
        tuple(
            tuple(row)
            for row in context.connection.execute(
                "SELECT * FROM candidate_enrichment WHERE job_id = ? ORDER BY item_id",
                (context.job_id,),
            )
        )
        == enrichment_before
    )


def test_provisional_candidates_reuse_existing_transaction(analysis_context: AnalysisContext) -> None:
    context = analysis_context
    context.connection.execute("BEGIN")
    statements: list[str] = []
    context.connection.set_trace_callback(statements.append)
    try:
        candidates = context.analyzer.get_provisional_candidates(context.job_id)

        assert candidates
        assert context.connection.in_transaction is True
        assert not any(statement.strip().upper() in {"BEGIN", "COMMIT", "ROLLBACK"} for statement in statements)
    finally:
        context.connection.set_trace_callback(None)
        context.connection.rollback()


def test_provisional_candidates_return_empty_when_no_detail_has_succeeded(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "empty-provisional-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="小米7sPRO12+256"),
        now=COLLECTED_FROM,
    ).job
    try:
        total_changes_before = connection.total_changes

        candidates = ResearchAnalyzer(connection).get_provisional_candidates(job.job_id)

        assert candidates == ()
        assert connection.total_changes == total_changes_before
    finally:
        connection.close()


def test_provisional_candidates_reject_incomplete_current_profile_evidence(
    analysis_context: AnalysisContext,
) -> None:
    context = analysis_context
    context.connection.execute(
        """
        UPDATE research_item SET detail_signals_json = '{}'
        WHERE job_id = ? AND item_id = 'item-balanced'
        """,
        (context.job_id,),
    )
    context.connection.commit()
    total_changes_before = context.connection.total_changes

    with pytest.raises(AnalysisPersistenceError, match="硬资格证据不完整"):
        context.analyzer.get_provisional_candidates(context.job_id)

    assert context.connection.total_changes == total_changes_before
    marker = context.connection.execute(
        "SELECT revision, analysis_version, analysis_revision FROM research_job WHERE job_id = ?",
        (context.job_id,),
    ).fetchone()
    assert marker is not None and tuple(marker)[1:] == (0, 0)
    assert (
        context.connection.execute(
            "SELECT count(*) FROM research_item WHERE job_id = ? AND (score IS NOT NULL OR rank_position IS NOT NULL)",
            (context.job_id,),
        ).fetchone()[0]
        == 0
    )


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
    job_id = _seed_market(
        connection,
        repository,
        request=request,
        selection_profile=SelectionProfile.from_explicit(gift_terms=("键盘",)),
    )
    try:
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        low = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-low")
        preference = next(component for component in low.score_components if component.name == "requirement_match")
        gift = next(component for component in low.score_components if component.name == "included_gifts")

        assert preference.raw_value == 12.0
        assert gift.raw_value == gift.value == 0.0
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
        rediscovery = connection.execute(
            """
            SELECT query.query_id, page.page_id
            FROM query_variant query
            JOIN search_page page ON page.query_id = query.query_id
            WHERE query.job_id = ? AND query.position = 2 AND page.page_number = 1
            """,
            (job_id,),
        ).fetchone()
        assert rediscovery is not None
        rediscovered_at = _format_time(COLLECTED_FROM + timedelta(minutes=21))
        connection.execute(
            """
            INSERT INTO query_item(
                query_id, job_id, item_id, first_page_id, first_position,
                discovered_at, last_seen_at
            ) VALUES (?, ?, 'item-balanced', ?, 5, ?, ?)
            """,
            (int(rediscovery["query_id"]), job_id, int(rediscovery["page_id"]), rediscovered_at, rediscovered_at),
        )
        connection.execute(
            """
            INSERT INTO item_snapshot(
                job_id, query_id, page_id, item_id, captured_at, list_position,
                title, price_cents, region, thumbnail_url, content_hash, list_snapshot_json
            ) VALUES (?, ?, ?, 'item-balanced', ?, 5, NULL, NULL, NULL, NULL, ?, '{}')
            """,
            (
                job_id,
                int(rediscovery["query_id"]),
                int(rediscovery["page_id"]),
                rediscovered_at,
                sha256(b"partial:item-balanced").hexdigest(),
            ),
        )
        connection.commit()
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        persisted_request = repository.get_research_request(job_id)
        balanced = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        market_a = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-market-a")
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
        assert all(candidate.item_id != "item-market-c" for candidate in report.top_candidates)
        market_c = connection.execute(
            "SELECT score, rank_position FROM research_item WHERE job_id = ? AND item_id = 'item-market-c'",
            (job_id,),
        ).fetchone()
        assert market_c is not None and tuple(market_c) == (None, None)
        assert report.price_statistics.sample_size == 9
        _assert_close(report.price_statistics.maximum, 1_600.0)
    finally:
        connection.close()


def test_updated_selection_profile_locally_rescores_persisted_condition_and_gift_signals(
    tmp_path: Path,
) -> None:
    connection = initialize_database(tmp_path / "updated-profile-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    profile = SelectionProfile.from_explicit(
        condition_terms=("95 新", "近乎全新"),
        gift_terms=("键盘", "触控笔", "保护壳", "钢化膜"),
    )
    try:
        identity_before = tuple(
            connection.execute(
                """
                SELECT normalized_request_hash, requirement_json
                FROM research_job WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        )
        connection.execute(
            """
            UPDATE item_detail
            SET condition_text = '近乎全新，95 新',
                description = '近乎全新，95 新；送键盘，键盘一起送；触控笔加 100 元；保护壳另售；钢化膜可能赠送。'
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        )
        connection.execute(
            """
            UPDATE research_item SET score = 1.0, rank_position = 99
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        )
        connection.execute(
            """
            UPDATE research_job
            SET state = 'collecting_details', revision = revision + 1
            WHERE job_id = ?
            """,
            (job_id,),
        )
        connection.commit()

        profile_record = repository.update_selection_profile(
            job_id,
            profile,
            now=NOW - timedelta(minutes=5),
        )

        assert (
            tuple(
                connection.execute(
                    """
                SELECT normalized_request_hash, requirement_json
                FROM research_job WHERE job_id = ?
                """,
                    (job_id,),
                ).fetchone()
            )
            == identity_before
        )
        assert repository.get_research_request(job_id).condition_terms == ()
        assert profile_record.profile == profile
        assert (
            connection.execute(
                "SELECT count(*) FROM research_item WHERE job_id = ? AND score IS NOT NULL",
                (job_id,),
            ).fetchone()[0]
            == 0
        )
        persisted_signals = json.loads(
            str(
                connection.execute(
                    "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'",
                    (job_id,),
                ).fetchone()[0]
            )
        )
        assert persisted_signals["profile_hash"] == profile_record.profile_hash
        assert persisted_signals["profile_revision"] == profile_record.revision
        assert {flag["term"] for flag in persisted_signals["condition_flags"]} == {"95 新", "近乎全新"}
        assert {claim["disposition"] for claim in persisted_signals["gift_claims"]} == {
            "add_on",
            "included",
            "separate",
            "uncertain",
        }

        connection.execute(
            """
            UPDATE research_job
            SET state = 'enriching', coverage_state = 'complete', revision = revision + 1
            WHERE job_id = ?
            """,
            (job_id,),
        )
        connection.commit()
        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        balanced = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        one_condition = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-market-c")
        balanced_condition = next(
            component for component in balanced.score_components if component.name == "requirement_match"
        )
        one_condition_component = next(
            component for component in one_condition.score_components if component.name == "requirement_match"
        )
        gift_component = next(
            component for component in balanced.score_components if component.name == "included_gifts"
        )

        assert balanced.evidence["preference_condition_matches"].value == ["95 新", "近乎全新"]
        assert balanced_condition.raw_value == one_condition_component.raw_value == 12.0
        assert balanced.evidence["selection_profile_included_gift_terms"].value == ["键盘"]
        assert gift_component.raw_value == 1.5
        assert "付费、单卖或不确定" in gift_component.reason
        _assert_close(sum(component.value for component in balanced.score_components), balanced.score)
        persisted_score = connection.execute(
            "SELECT score, rank_position FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'",
            (job_id,),
        ).fetchone()
        assert persisted_score is not None
        _assert_close(float(persisted_score["score"]), balanced.score)
        assert int(persisted_score["rank_position"]) == balanced.rank_position
    finally:
        connection.close()


def test_conflicting_gift_dispositions_keep_all_evidence_without_bonus(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "conflicting-gift-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        selection_profile=SelectionProfile.from_explicit(gift_terms=("键盘",)),
    )
    try:
        connection.execute(
            """
            UPDATE item_detail
            SET description = '机器功能正常；送键盘；键盘加 100 元可带。'
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        )
        _recompute_candidate_detail_signals(connection, job_id=job_id, item_id="item-balanced")
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(item for item in report.top_candidates if item.item_id == "item-balanced")
        gift = next(component for component in candidate.score_components if component.name == "included_gifts")
        claims = cast(list[dict[str, str]], candidate.evidence["selection_profile_gift_claims"].value)

        assert {(claim["term"], claim["disposition"]) for claim in claims} == {
            ("键盘", "included"),
            ("键盘", "add_on"),
        }
        assert candidate.evidence["selection_profile_included_gift_terms"].value == []
        assert gift.raw_value == gift.value == 0.0
        _assert_close(sum(component.value for component in candidate.score_components), candidate.score)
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
        _recompute_candidate_detail_signals(connection, job_id=job_id, item_id="item-balanced")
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


def test_pending_availability_refresh_cannot_be_bypassed(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "pending-availability-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        connection.execute(
            """
            UPDATE candidate_enrichment
            SET availability_requested = 1, availability_status = 'pending'
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        )
        connection.commit()

        with pytest.raises(AnalysisStateError, match="尚未全部终结"):
            _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)

        current = repository.get_job(job_id)
        assert current is not None and current.state is TaskState.ENRICHING
        assert current.finished_at is None
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_bound_empty_shortlist_finishes_with_scoreable_market_and_zero_navigation(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "bound-empty-shortlist-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        connection.execute("DELETE FROM candidate_enrichment WHERE job_id = ?", (job_id,))
        item_ids = tuple(
            str(row["item_id"])
            for row in connection.execute(
                "SELECT item_id FROM research_item WHERE job_id = ? ORDER BY item_id",
                (job_id,),
            )
        )
        timestamp = _format_time(NOW - timedelta(minutes=30))
        current = repository.get_job(job_id)
        assert current is not None
        connection.execute(
            """
            INSERT INTO candidate_scan(
                job_id, snapshot_revision, expected_total, processed_unique,
                page_count, complete, started_at, updated_at, completed_at,
                shortlist_bound_at
            ) VALUES (?, ?, ?, ?, 1, 1, ?, ?, ?, ?)
            """,
            (
                job_id,
                current.revision,
                len(item_ids),
                len(item_ids),
                timestamp,
                timestamp,
                timestamp,
                timestamp,
            ),
        )
        for ordinal, item_id in enumerate(item_ids, start=1):
            connection.execute(
                """
                INSERT INTO candidate_scan_item(job_id, item_id, ordinal, returned_at)
                VALUES (?, ?, ?, ?)
                """,
                (job_id, item_id, ordinal, timestamp),
            )
        connection.commit()
        navigation_before = int(
            connection.execute(
                "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
                (job_id,),
            ).fetchone()[0]
        )
        fence = WorkerLeaseRepository(connection).acquire_or_takeover("empty-shortlist-analysis", now=NOW).fence

        await ResearchAnalyzer(connection).run_step(current, worker_fence=fence, now=NOW)

        completed = repository.get_job(job_id)
        assert completed is not None and completed.state is TaskState.COMPLETED
        assert completed.finished_at is not None
        assert (
            int(
                connection.execute(
                    "SELECT count(*) FROM budget_event WHERE job_id = ? AND platform_called_at IS NOT NULL",
                    (job_id,),
                ).fetchone()[0]
            )
            == navigation_before
        )
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_refresh_checked_at_extends_collection_window_and_finished_at(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "refresh-window-analysis.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    checked_at = NOW + timedelta(minutes=5)
    try:
        _insert_refresh_evidence(connection, job_id=job_id, item_id="item-balanced", checked_at=checked_at)
        connection.commit()
        job = repository.get_job(job_id)
        assert job is not None
        fence = WorkerLeaseRepository(connection).acquire_or_takeover("refresh-window-analysis", now=NOW).fence

        await ResearchAnalyzer(connection).run_step(job, worker_fence=fence, now=NOW)

        completed = repository.get_job(job_id)
        report = ResearchAnalyzer(connection).get_report(job_id)
        assert completed is not None and completed.finished_at is not None
        assert completed.finished_at >= checked_at
        assert report is not None and report.collected_to >= checked_at
    finally:
        connection.close()


def test_successful_refresh_price_above_budget_is_unranked_but_remains_in_market_statistics(
    tmp_path: Path,
) -> None:
    connection = initialize_database(tmp_path / "refresh-price-above-budget.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        selection_profile=SelectionProfile.from_explicit(max_price_cents=250_000),
    )
    try:
        connection.execute(
            """
            UPDATE item_detail SET title = '初次详情标题', price_cents = 240000
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        )
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title="涨价后标题",
            price_cents=300_000,
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)

        assert report.price_statistics.maximum == 3000
        assert "item-balanced" not in {candidate.item_id for candidate in report.top_candidates}
        assert report.counts.scored_items == int(
            connection.execute(
                """
                SELECT count(*) FROM research_item
                WHERE job_id = ? AND score IS NOT NULL AND rank_position IS NOT NULL
                """,
                (job_id,),
            ).fetchone()[0]
        )
        persisted = connection.execute(
            "SELECT score, rank_position FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'",
            (job_id,),
        ).fetchone()
        assert persisted is not None and tuple(persisted) == (None, None)
        exported_candidate = next(
            candidate
            for candidate in repository.list_candidates(job_id, order_by="stable").items
            if candidate.item_id == "item-balanced"
        )
        assert exported_candidate.title == "涨价后标题"
        assert exported_candidate.price_cents == 300_000
    finally:
        connection.close()


def test_successful_refresh_accessory_title_recomputes_selection_before_final_ranking(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "refresh-accessory-reclassification.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title="小米 7S Pro 键盘保护套配件单出，不含平板",
        )
        connection.commit()
        before = repository.get_job(job_id)
        assert before is not None

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)

        assert "item-balanced" not in {candidate.item_id for candidate in report.top_candidates}
        persisted = connection.execute(
            """
            SELECT relevance, exclusion_reason, detail_selected, score, rank_position
            FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        ).fetchone()
        assert persisted is not None
        assert persisted["relevance"] == "excluded"
        assert persisted["exclusion_reason"] == "detail_user_exclude_term"
        assert persisted["detail_selected"] == 0
        assert persisted["score"] is None and persisted["rank_position"] is None
        finalized = repository.get_job(job_id)
        assert finalized is not None and finalized.revision == before.revision + 1
        ResearchAnalyzer(connection).finalize(job_id, now=NOW + timedelta(minutes=1))
        assert repository.get_job(job_id) == finalized
    finally:
        connection.close()


def test_successful_refresh_defect_title_recomputes_hard_eligibility_and_signals(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "refresh-defect-signals.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        selection_profile=SelectionProfile.from_explicit(defect_terms=("磕碰",)),
    )
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title="小米 7S Pro 12+256 边框有磕碰",
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)

        assert "item-balanced" not in {candidate.item_id for candidate in report.top_candidates}
        persisted = connection.execute(
            """
            SELECT detail_selected, detail_selection_reason, detail_signals_json, score, rank_position
            FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        ).fetchone()
        assert persisted is not None
        signals = json.loads(str(persisted["detail_signals_json"]))
        assert {flag["term"] for flag in signals["defect_flags"]} == {"磕碰"}
        assert persisted["detail_selected"] == 0
        assert persisted["detail_selection_reason"] == "explicit_defect"
        assert persisted["score"] is None and persisted["rank_position"] is None
    finally:
        connection.close()


def test_successful_refresh_gift_title_recomputes_included_gift_score(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "refresh-gift-signals.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        selection_profile=SelectionProfile.from_explicit(gift_terms=("键盘",)),
    )
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title="小米 7S Pro 12+256 送键盘",
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        gift_component = next(
            component for component in candidate.score_components if component.name == "included_gifts"
        )
        signals = json.loads(
            str(
                connection.execute(
                    "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'",
                    (job_id,),
                ).fetchone()[0]
            )
        )

        assert candidate.evidence["selection_profile_included_gift_terms"].value == ["键盘"]
        assert gift_component.raw_value == 1.5
        assert [(claim["term"], claim["disposition"]) for claim in signals["gift_claims"]] == [("键盘", "included")]
    finally:
        connection.close()


def test_successful_refresh_zero_price_is_effective_instead_of_falling_back(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "refresh-zero-price.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title="刷新后零元标题",
            price_cents=0,
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")
        listed = next(
            item
            for item in repository.list_candidates(job_id, order_by="price_asc").items
            if item.item_id == "item-balanced"
        )

        assert candidate.title == "刷新后零元标题"
        assert candidate.price_cents == 0
        assert candidate.price_percentile is None
        assert candidate.evidence["initial_detail_price_cents"].value == 100_000
        assert candidate.evidence["refresh_price_applied"].value is True
        assert listed.price_cents == 0
    finally:
        connection.close()


def test_latest_successful_refresh_drives_ranking_and_newer_failed_snapshot_cannot_override(
    tmp_path: Path,
) -> None:
    connection = initialize_database(tmp_path / "latest-successful-refresh.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        selection_profile=SelectionProfile.from_explicit(
            max_price_cents=250_000,
            defect_terms=("磕碰",),
        ),
    )
    try:
        connection.execute(
            """
            UPDATE item_detail SET title = '初次 2600 标题', price_cents = 260000
            WHERE job_id = ? AND item_id = 'item-balanced'
            """,
            (job_id,),
        )
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title="成功降价标题，无磕碰",
            price_cents=230_000,
        )
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=6),
            attempt_status="permanent_failure",
            attempt_number=2,
            title="失败快照边框有磕碰，不得生效",
            price_cents=900_000,
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")

        assert candidate.title == "成功降价标题，无磕碰"
        assert candidate.price_cents == 230_000
        assert candidate.evidence["initial_detail_title"].value == "初次 2600 标题"
        assert candidate.evidence["initial_detail_price_cents"].value == 260_000
        assert candidate.evidence["refresh_title_applied"].value is True
        assert candidate.evidence["refresh_price_applied"].value is True
        assert candidate.price_percentile is not None
        assert candidate.preference_match_ratio is None
        persisted_signals = json.loads(
            str(
                connection.execute(
                    "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'",
                    (job_id,),
                ).fetchone()[0]
            )
        )
        assert persisted_signals["defect_flags"] == []
        persisted = connection.execute(
            "SELECT score, rank_position FROM research_item WHERE job_id = ? AND item_id = 'item-balanced'",
            (job_id,),
        ).fetchone()
        assert persisted is not None and persisted["score"] is not None and persisted["rank_position"] is not None
    finally:
        connection.close()


def test_failed_refresh_snapshot_without_success_falls_back_to_initial_detail_values(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "failed-refresh-fallback.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            attempt_status="permanent_failure",
            title="失败快照不得生效",
            price_cents=900_000,
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")

        assert candidate.title == "小米 7S Pro 12+256 自用平板"
        assert candidate.price_cents == 100_000
        assert candidate.evidence["refresh_title_applied"].value is False
        assert candidate.evidence["refresh_price_applied"].value is False
    finally:
        connection.close()


def test_successful_refresh_with_null_title_and_price_keeps_initial_display_values(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "null-refresh-values.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(connection, repository)
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=NOW + timedelta(minutes=5),
            title=None,
            price_cents=None,
        )
        connection.commit()

        report = _finalize(connection, ResearchAnalyzer(connection), job_id, now=NOW)
        candidate = next(candidate for candidate in report.top_candidates if candidate.item_id == "item-balanced")

        assert candidate.title == "小米 7S Pro 12+256 自用平板"
        assert candidate.price_cents == 100_000
        assert candidate.evidence["refresh_title_applied"].value is False
        assert candidate.evidence["refresh_price_applied"].value is False
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("source_state", "source_coverage_state", "source_conclusion", "include_detail_failure"),
    [
        (TaskState.COMPLETED, "complete", "修复前列表与详情覆盖完整。", False),
        (TaskState.PARTIAL, "partial", "修复前仍有一个详情缺口，保持部分覆盖。", True),
    ],
)
def test_terminal_enrichment_repair_restores_source_terminal_metadata_and_closes_ledger(
    tmp_path: Path,
    source_state: TaskState,
    source_coverage_state: str,
    source_conclusion: str,
    include_detail_failure: bool,
) -> None:
    connection = initialize_database(tmp_path / f"repair-finalize-{source_state.value}.sqlite3")
    repository = ResearchRepository(connection)
    job_id = _seed_market(
        connection,
        repository,
        include_detail_failure=include_detail_failure,
    )
    repair_key = "terminal-evidence-parse-invalid-legacy-http-v1"
    source_finished_at = COLLECTED_TO
    checked_at = NOW + timedelta(minutes=5)
    try:
        _insert_refresh_evidence(
            connection,
            job_id=job_id,
            item_id="item-balanced",
            checked_at=checked_at,
        )
        current = repository.get_job(job_id)
        assert current is not None and current.state is TaskState.ENRICHING
        connection.execute(
            """
            INSERT INTO terminal_enrichment_repair(
                job_id, repair_key, source_state, source_finished_at,
                source_coverage_state, source_coverage_conclusion,
                source_revision, source_analysis_version, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                repair_key,
                source_state.value,
                _format_time(source_finished_at),
                source_coverage_state,
                source_conclusion,
                max(0, current.revision - 1),
                CURRENT_ANALYSIS_VERSION,
                _format_time(NOW - timedelta(minutes=1)),
            ),
        )
        connection.execute(
            """
            INSERT INTO terminal_enrichment_repair_target(
                job_id, repair_key, kind, item_id, image_id,
                original_status, original_reason_code, source_url_sha256
            ) VALUES (?, ?, 'availability', 'item-balanced', NULL,
                      'unknown', 'availability_status_invalid', NULL)
            """,
            (job_id, repair_key),
        )
        connection.commit()

        report = _finalize(
            connection,
            ResearchAnalyzer(connection),
            job_id,
            now=NOW,
        )

        terminal = repository.get_job(job_id)
        repair = connection.execute(
            """
            SELECT outcome, closed_at FROM terminal_enrichment_repair
            WHERE job_id = ? AND repair_key = ?
            """,
            (job_id, repair_key),
        ).fetchone()
        assert terminal is not None and repair is not None
        assert terminal.state is source_state
        assert terminal.coverage_state == source_coverage_state
        assert terminal.coverage_conclusion == source_conclusion
        assert terminal.finished_at is not None
        assert terminal.finished_at >= checked_at
        assert terminal.finished_at > source_finished_at
        assert terminal.analysis_version == CURRENT_ANALYSIS_VERSION
        assert terminal.analysis_revision == terminal.revision
        assert str(repair["outcome"]) == "completed"
        assert datetime.fromisoformat(str(repair["closed_at"]).replace("Z", "+00:00")) == terminal.finished_at
        assert report.state is source_state
        assert report.coverage_conclusion == source_conclusion
        assert report.collected_to >= checked_at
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


@pytest.mark.asyncio
async def test_nonempty_unscoreable_market_cannot_finish_before_candidate_scan(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "unscoreable-without-scan-analysis.sqlite3")
    repository = ResearchRepository(connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="小米7sPRO12+256"),
        now=COLLECTED_FROM,
    ).job
    query = repository.get_query_checkpoints(created.job_id)[0]
    timestamp = _format_time(COLLECTED_FROM)
    try:
        _set_query_checkpoint(
            connection,
            query_id=query.query_id,
            pages=1,
            raw_items=1,
            unique_items=1,
            relevant_items=0,
        )
        connection.execute(
            "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('excluded-only', ?, ?)",
            (timestamp, timestamp),
        )
        connection.execute(
            """
            INSERT INTO research_item(
                job_id, item_id, first_query_id, relevance, exclusion_reason,
                detail_status, detail_selected, detail_selection_reason,
                first_seen_at, last_seen_at
            ) VALUES (?, 'excluded-only', ?, 'excluded', 'wrong_model',
                      'not_applicable', 0, 'relevance_excluded', ?, ?)
            """,
            (created.job_id, query.query_id, timestamp, timestamp),
        )
        connection.execute(
            """
            UPDATE research_job
            SET state = 'enriching', coverage_state = 'complete', started_at = ?,
                updated_at = ?, coverage_conclusion = ?, revision = revision + 1
            WHERE job_id = ?
            """,
            (
                timestamp,
                _format_time(COLLECTED_TO),
                "列表存在候选，但没有可评分详情。",
                created.job_id,
            ),
        )
        connection.commit()
        job = repository.get_job(created.job_id)
        assert job is not None and job.state is TaskState.ENRICHING
        fence = (
            WorkerLeaseRepository(connection)
            .acquire_or_takeover(
                "unscoreable-analysis-worker",
                now=NOW,
            )
            .fence
        )
        analyzer = ResearchAnalyzer(connection)

        await analyzer.run_step(job, worker_fence=fence, now=NOW)

        current = repository.get_job(created.job_id)
        assert current is not None and current.state is TaskState.ENRICHING
        assert current.revision == job.revision
        assert current.finished_at is None
        assert analyzer.get_report(created.job_id) is None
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
    selection_profile: SelectionProfile | None = None,
) -> str:
    research_request = request or ResearchRequest(
        original_keyword="小米7sPRO12+256",
        alias_keyword="小米 7S Pro 12+256",
        exclude_terms=("配件", "求购", "维修", "租赁"),
    )
    job = repository.create_or_reuse_job(
        research_request,
        selection_profile=selection_profile,
        now=COLLECTED_FROM,
    ).job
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
    repository = ResearchRepository(connection)
    profile_record = repository.get_selection_profile(job_id)
    assert profile_record is not None
    request = repository.get_research_request(job_id)
    product_context = ProductContext.from_keywords(request.original_keyword, request.alias_keyword)
    selection = evaluate_list_candidate(
        ParsedSearchItem(
            item_id=candidate.item_id,
            title=candidate.title,
            price_cents=candidate.price_cents,
            original_price_cents=None,
            region=candidate.region,
            thumbnail_url=f"https://gw.alicdn.com/{candidate.item_id}.jpg",
            raw_position=position,
            first_position=position,
            list_snapshot={"item_id": candidate.item_id, "title": candidate.title},
        ),
        "relevant",
        profile_record.profile,
        product_context=product_context,
    )
    signals = extract_detail_signals(
        candidate.title,
        candidate.description,
        candidate.condition_text,
        None,
        profile_record.profile,
        product_context=product_context,
    )
    serialized_signals = serialize_detail_signals(
        signals,
        profile=profile_record.profile,
        profile_revision=profile_record.revision,
        profile_source=profile_record.source,
        calculation_source="detail_capture",
        computed_at=_format_time(detail_time),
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
            json.dumps(serialized_signals, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            job_id,
            candidate.item_id,
        ),
    )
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


def _insert_refresh_evidence(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    item_id: str,
    checked_at: datetime,
    availability_status: str = "available",
    attempt_status: str = "succeeded",
    attempt_number: int = 1,
    title: str | None = "刷新后的在售状态",
    price_cents: int | None = 100_000,
) -> None:
    enrichment_status = "succeeded" if attempt_status == "succeeded" else "failed"
    connection.execute(
        """
        UPDATE candidate_enrichment
        SET availability_requested = 1, availability_status = ?, updated_at = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (enrichment_status, _format_time(checked_at), job_id, item_id),
    )
    budget_event_id = _insert_budget_event(
        connection,
        job_id=job_id,
        reservation_id=f"refresh-{item_id}-{attempt_number}",
        kind="detail",
        outcome="completed" if attempt_status == "succeeded" else "failed",
        occurred_at=checked_at,
    )
    attempt = connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            item_id,
            budget_event_id,
            attempt_number,
            attempt_status,
            _format_time(checked_at),
            _format_time(checked_at),
            _format_time(checked_at),
        ),
    )
    assert attempt.lastrowid is not None
    connection.execute(
        """
        INSERT INTO shortlist_refresh_snapshot(
            refresh_attempt_id, job_id, item_id, availability_status,
            checked_at, title, price_cents, source, refresh_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'network_response', ?)
        """,
        (
            int(attempt.lastrowid),
            job_id,
            item_id,
            availability_status,
            _format_time(checked_at),
            title,
            price_cents,
            json.dumps({"availability_status": availability_status}, separators=(",", ":")),
        ),
    )


def _recompute_candidate_detail_signals(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    item_id: str,
) -> None:
    repository = ResearchRepository(connection)
    profile_record = repository.get_selection_profile(job_id)
    assert profile_record is not None
    request = repository.get_research_request(job_id)
    detail = connection.execute(
        """
        SELECT title, description, condition_text
        FROM item_detail WHERE job_id = ? AND item_id = ?
        """,
        (job_id, item_id),
    ).fetchone()
    assert detail is not None
    signals = extract_detail_signals(
        str(detail["title"]),
        str(detail["description"]),
        None if detail["condition_text"] is None else str(detail["condition_text"]),
        None,
        profile_record.profile,
        product_context=ProductContext.from_keywords(request.original_keyword, request.alias_keyword),
    )
    payload = serialize_detail_signals(
        signals,
        profile=profile_record.profile,
        profile_revision=profile_record.revision,
        profile_source=profile_record.source,
        calculation_source="local_profile_recompute",
        computed_at=_format_time(NOW),
    )
    connection.execute(
        """
        UPDATE research_item SET detail_signals_json = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            job_id,
            item_id,
        ),
    )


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
