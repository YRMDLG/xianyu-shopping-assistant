from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sqlite3
import struct
import zlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

import xianyu_shopping_assistant.enrichment as enrichment_module
from xianyu_shopping_assistant.analysis import ResearchAnalyzer
from xianyu_shopping_assistant.collector import ItemDetailCapture
from xianyu_shopping_assistant.enrichment import (
    CandidateScanIncompleteError,
    EnrichmentInputError,
    EnrichmentStateError,
    HttpxImageFetcher,
    ImageFetchCapture,
    ImageRejectedError,
    ImageRiskError,
    ImageStore,
    ResearchEnricher,
    ResearchPipeline,
    SellerProfileCapture,
    parse_seller_profile,
    sanitize_image_capture,
)
from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.repository import JobRecord, ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.safety import (
    NavigationKind,
    NavigationResponse,
    ProcessSafetyLatch,
    ResponseEvidence,
    RiskKind,
    RiskSignal,
    SafetyRepository,
)
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import WorkerFence, WorkerLeaseRepository

NOW = datetime(2026, 7, 11, 18, 0, tzinfo=UTC)
PLATFORM_STEP = timedelta(seconds=41)
ALLOWED_PUBLIC_METRICS = {
    "seller_credit_level",
    "buyer_credit_level",
    "item_count",
    "rating_count",
    "follower_count",
    "verified",
    "reply_ratio_24h",
    "reply_interval",
    "user_reg_day",
    "publish_city",
    "zhima_level",
}


@dataclass(slots=True)
class MutableClock:
    value: datetime

    def __call__(self) -> datetime:
        return self.value

    def advance(self) -> None:
        self.value += PLATFORM_STEP


class FakeSellerPlatform:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.captures: dict[str, SellerProfileCapture] = {}
        self.evidence: dict[str, ResponseEvidence] = {}
        self.failures: dict[str, Exception] = {}

    async def fetch_seller_profile(
        self,
        seller_id: str,
    ) -> NavigationResponse[SellerProfileCapture]:
        self.calls.append(seller_id)
        failure = self.failures.get(seller_id)
        if failure is not None:
            raise failure
        capture = self.captures.get(seller_id, _seller_capture(seller_id))
        return NavigationResponse(
            value=capture,
            evidence=self.evidence.get(seller_id, ResponseEvidence(http_status=200)),
        )


class FakeDetailPlatform:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch_item_detail(self, *, item_id: str) -> NavigationResponse[ItemDetailCapture]:
        self.calls.append(item_id)
        return NavigationResponse(
            value=ItemDetailCapture(
                network_payload={
                    "data": {
                        "item": {
                            "itemId": item_id,
                            "title": "小米 Pad 7S Pro 仍在售",
                            "price": "2300",
                            "availabilityStatus": "available",
                        }
                    }
                },
                dom_payload=None,
            ),
            evidence=ResponseEvidence(http_status=200),
        )


class FakeImageFetcher:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.captures: dict[str, ImageFetchCapture] = {}
        self.default_capture = _image_capture()

    async def fetch(self, source_url: str) -> ImageFetchCapture:
        self.calls.append(source_url)
        capture = self.captures.get(source_url)
        if capture is not None:
            return capture
        default = self.default_capture
        return ImageFetchCapture(
            status_code=default.status_code,
            final_url=source_url,
            content_type=default.content_type,
            content_length=default.content_length,
            body=default.body,
            redirect_url=default.redirect_url,
        )


class RecordingStepRunner:
    def __init__(self, *, event: str = "", events: list[str] | None = None) -> None:
        self.calls: list[TaskState] = []
        self._event = event
        self._events = events

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        del worker_fence, now
        self.calls.append(job.state)
        if self._events is not None:
            self._events.append(self._event)


class BlockingImageFetcher:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def fetch(self, source_url: str) -> ImageFetchCapture:
        self.started.set()
        await self.release.wait()
        default = _image_capture()
        return ImageFetchCapture(
            status_code=default.status_code,
            final_url=source_url,
            content_type=default.content_type,
            content_length=default.content_length,
            body=default.body,
        )


class TrackingAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self.chunks = chunks
        self.iterated = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.iterated = True
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


@dataclass(slots=True)
class EnrichmentContext:
    connection: sqlite3.Connection
    repository: ResearchRepository
    job: JobRecord
    clock: MutableClock
    fence: WorkerFence
    seller_platform: FakeSellerPlatform
    detail_platform: FakeDetailPlatform
    image_fetcher: FakeImageFetcher
    image_root: Path
    enricher: ResearchEnricher
    process_latch: ProcessSafetyLatch
    item_ids: tuple[str, ...]


@pytest.fixture
def enrichment_context(tmp_path: Path) -> Iterator[EnrichmentContext]:
    connection = initialize_database(tmp_path / "enrichment.sqlite3")
    repository = ResearchRepository(connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="小米7sPRO12+256"),
        now=NOW,
    ).job
    job = repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.AWAITING_SHORTLIST,
        coverage_state="complete",
        now=NOW,
    )
    query_id = repository.get_query_checkpoints(job.job_id)[0].query_id
    item_ids = tuple(f"item-{index:02d}" for index in range(1, 23))
    for index, item_id in enumerate(item_ids, start=1):
        seller_id = "seller-shared" if index <= 2 else f"seller-{index:02d}"
        _seed_candidate(
            connection,
            job_id=job.job_id,
            query_id=query_id,
            item_id=item_id,
            seller_id=seller_id,
            image_count=6,
            sequence=index,
        )
    connection.execute(
        """
        UPDATE query_variant
        SET state = 'completed', coverage_state = 'complete', page_count = 1,
            raw_item_count = ?, unique_item_count = ?, relevant_item_count = ?,
            stop_reason = 'natural_end', started_at = ?, finished_at = ?, revision = revision + 1
        WHERE query_id = ?
        """,
        (len(item_ids), len(item_ids), len(item_ids), NOW.isoformat(), NOW.isoformat(), query_id),
    )

    clock = MutableClock(NOW)
    fence = (
        WorkerLeaseRepository(connection)
        .acquire_or_takeover(
            "enrichment-test",
            now=clock.value,
        )
        .fence
    )
    job = ResearchAnalyzer(connection).score_snapshot(
        job.job_id,
        worker_fence=fence,
        now=clock.value,
        _expected_revision=job.revision,
    )
    candidate_page = repository.list_candidates(
        job.job_id,
        limit=50,
        relevance="all",
        order_by="stable",
    )
    scan = repository.record_candidate_scan_page(
        job.job_id,
        snapshot_revision=job.revision,
        expected_total=candidate_page.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in candidate_page.items),
        next_cursor=candidate_page.next_cursor,
        has_more=candidate_page.has_more,
        now=clock.value,
    )
    assert scan.complete is True
    seller_platform = FakeSellerPlatform()
    detail_platform = FakeDetailPlatform()
    image_fetcher = FakeImageFetcher()
    image_root = tmp_path / "images"
    process_latch = ProcessSafetyLatch()
    enricher = ResearchEnricher(
        connection,
        seller_platform,
        image_fetcher,
        ImageStore(image_root),
        detail_platform=detail_platform,
        clock=clock,
        login_available=lambda: True,
        process_latch=process_latch,
    )
    try:
        yield EnrichmentContext(
            connection=connection,
            repository=repository,
            job=job,
            clock=clock,
            fence=fence,
            seller_platform=seller_platform,
            detail_platform=detail_platform,
            image_fetcher=image_fetcher,
            image_root=image_root,
            enricher=enricher,
            process_latch=process_latch,
            item_ids=item_ids,
        )
    finally:
        connection.close()


def test_submit_shortlist_accepts_hard_limits_and_persists_order_atomically(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    sellers = context.item_ids[:20]
    images = context.item_ids[:10]

    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        now=context.clock.value,
    )

    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.ENRICHING
    assert current.revision == context.job.revision + 1
    rows = context.connection.execute(
        """
        SELECT item_id, shortlist_rank, seller_requested, image_requested,
               seller_status, image_status
        FROM candidate_enrichment
        WHERE job_id = ?
        ORDER BY shortlist_rank
        """,
        (context.job.job_id,),
    ).fetchall()
    assert [str(row["item_id"]) for row in rows] == list(sellers)
    assert [int(row["shortlist_rank"]) for row in rows] == list(range(1, 21))
    assert [int(row["image_requested"]) for row in rows] == [1] * 10 + [0] * 10
    assert all(int(row["seller_requested"]) == 1 for row in rows)
    assert all(str(row["seller_status"]) == "pending" for row in rows)
    assert [str(row["image_status"]) for row in rows] == ["pending"] * 10 + ["not_requested"] * 10
    scan = context.connection.execute(
        "SELECT complete, shortlist_bound_at FROM candidate_scan WHERE job_id = ?",
        (context.job.job_id,),
    ).fetchone()
    assert scan is not None
    assert bool(scan["complete"]) is True
    assert scan["shortlist_bound_at"] is not None


def test_submit_shortlist_accepts_ten_availability_candidates_and_persists_refresh_queue(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    sellers = context.item_ids[:10]

    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        availability_candidate_ids=sellers,
        now=context.clock.value,
    )

    rows = context.connection.execute(
        """
        SELECT item_id, availability_requested, availability_status
        FROM candidate_enrichment
        WHERE job_id = ?
        ORDER BY shortlist_rank
        """,
        (context.job.job_id,),
    ).fetchall()
    assert [str(row["item_id"]) for row in rows] == list(sellers)
    assert all(int(row["availability_requested"]) == 1 for row in rows)
    assert all(str(row["availability_status"]) == "pending" for row in rows)


@pytest.mark.asyncio
async def test_shortlist_refresh_uses_bound_detail_scope_and_commits_snapshot(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    submitted = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        availability_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    context.connection.execute(
        """
        UPDATE candidate_enrichment SET seller_status = 'succeeded'
        WHERE job_id = ? AND item_id = ?
        """,
        (submitted.job_id, item_id),
    )

    await context.enricher.run_step(
        submitted,
        worker_fence=context.fence,
        now=context.clock.value,
    )

    assert context.detail_platform.calls == [item_id]
    attempt = context.connection.execute(
        """
        SELECT attempt.status, event.navigation_kind, event.outcome
        FROM shortlist_refresh_attempt attempt
        JOIN budget_event event ON event.budget_event_id = attempt.budget_event_id
        WHERE attempt.job_id = ? AND attempt.item_id = ?
        """,
        (submitted.job_id, item_id),
    ).fetchone()
    snapshot = context.connection.execute(
        """
        SELECT availability_status, title, price_cents
        FROM shortlist_refresh_snapshot WHERE job_id = ? AND item_id = ?
        """,
        (submitted.job_id, item_id),
    ).fetchone()
    candidate = context.connection.execute(
        """
        SELECT availability_status FROM candidate_enrichment
        WHERE job_id = ? AND item_id = ?
        """,
        (submitted.job_id, item_id),
    ).fetchone()
    assert attempt is not None and tuple(attempt) == ("succeeded", "detail", "completed")
    assert snapshot is not None and tuple(snapshot) == (
        "available",
        "小米 Pad 7S Pro 仍在售",
        230_000,
    )
    assert candidate is not None and str(candidate["availability_status"]) == "succeeded"


@pytest.mark.parametrize(
    ("seller_indexes", "availability_indexes"),
    [
        (tuple(range(11)), tuple(range(11))),
        ((0,), (1,)),
    ],
    ids=("availability-over-limit", "availability-not-seller-subset"),
)
def test_submit_shortlist_rejects_invalid_availability_limit_or_relationship_without_mutation(
    enrichment_context: EnrichmentContext,
    seller_indexes: tuple[int, ...],
    availability_indexes: tuple[int, ...],
) -> None:
    context = enrichment_context

    with pytest.raises(ValueError):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=tuple(context.item_ids[index] for index in seller_indexes),
            availability_candidate_ids=tuple(context.item_ids[index] for index in availability_indexes),
            now=context.clock.value,
        )

    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.AWAITING_SHORTLIST
    assert current.revision == context.job.revision
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )


def test_submit_empty_shortlist_after_complete_scan_binds_and_converges_without_platform_calls(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context

    submitted = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(),
        image_candidate_ids=(),
        availability_candidate_ids=(),
        now=context.clock.value,
    )

    assert submitted.state is TaskState.ENRICHING
    scan = context.connection.execute(
        "SELECT complete, shortlist_bound_at FROM candidate_scan WHERE job_id = ?",
        (context.job.job_id,),
    ).fetchone()
    assert scan is not None and bool(scan["complete"]) is True
    assert scan["shortlist_bound_at"] is not None
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )
    assert context.enricher.evidence_complete(context.job.job_id) is True
    assert context.seller_platform.calls == []
    assert context.image_fetcher.calls == []

    before_repeat = context.repository.get_job(context.job.job_id)
    scan_before_repeat = tuple(scan)
    budget_before_repeat = int(
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
    )
    repeated = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(),
        image_candidate_ids=(),
        availability_candidate_ids=(),
        now=context.clock.value + timedelta(seconds=1),
    )

    assert before_repeat is not None
    assert repeated == before_repeat
    assert (
        tuple(
            context.connection.execute(
                "SELECT complete, shortlist_bound_at FROM candidate_scan WHERE job_id = ?",
                (context.job.job_id,),
            ).fetchone()
        )
        == scan_before_repeat
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == budget_before_repeat
    )
    with pytest.raises(ValueError, match="已经提交过不同的短名单"):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            now=context.clock.value + timedelta(seconds=2),
        )


def test_submit_shortlist_requires_complete_candidate_scan_and_rolls_back(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    context.connection.execute("DELETE FROM candidate_scan WHERE job_id = ?", (context.job.job_id,))
    context.connection.commit()

    with pytest.raises(CandidateScanIncompleteError, match="完整候选扫描尚未完成"):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            now=context.clock.value,
        )

    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )
    job = context.repository.get_job(context.job.job_id)
    assert job is not None and job.state is TaskState.AWAITING_SHORTLIST


def test_submit_shortlist_rejects_tampered_scan_members_and_snapshot_revision(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    context.connection.execute(
        "DELETE FROM candidate_scan_item WHERE job_id = ? AND item_id = ?",
        (context.job.job_id, context.item_ids[-1]),
    )
    context.connection.commit()
    with pytest.raises(EnrichmentStateError, match="扫描证明与当前候选集不一致"):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            now=context.clock.value,
        )

    context.connection.execute("DELETE FROM candidate_scan WHERE job_id = ?", (context.job.job_id,))
    context.connection.commit()
    page = context.repository.list_candidates(context.job.job_id, limit=50)
    context.repository.record_candidate_scan_page(
        context.job.job_id,
        snapshot_revision=context.job.revision,
        expected_total=page.total,
        cursor=None,
        item_ids=tuple(candidate.item_id for candidate in page.items),
        next_cursor=page.next_cursor,
        has_more=page.has_more,
        now=context.clock.value,
    )
    context.connection.execute(
        """
        UPDATE research_job
        SET revision = revision + 1, analysis_revision = analysis_revision + 1
        WHERE job_id = ?
        """,
        (context.job.job_id,),
    )
    context.connection.commit()
    with pytest.raises(EnrichmentStateError, match="扫描证明不属于当前评分快照"):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            now=context.clock.value,
        )


def test_submit_shortlist_rejects_race_before_market_scoring(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    context.connection.execute(
        """
        UPDATE research_job SET analysis_version = 0, analysis_revision = 0
        WHERE job_id = ?
        """,
        (context.job.job_id,),
    )

    with pytest.raises(EnrichmentStateError, match="评分尚未完成"):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            now=context.clock.value,
        )

    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )


def test_submit_shortlist_rejects_tampered_rank_even_with_current_marker(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    first_two = context.connection.execute(
        """
        SELECT item_id, rank_position FROM research_item
        WHERE job_id = ? AND rank_position IN (1, 2)
        ORDER BY rank_position
        """,
        (context.job.job_id,),
    ).fetchall()
    assert len(first_two) == 2
    context.connection.execute(
        """
        UPDATE research_item
        SET rank_position = CASE item_id WHEN ? THEN 2 WHEN ? THEN 1 ELSE rank_position END
        WHERE job_id = ? AND item_id IN (?, ?)
        """,
        (
            str(first_two[0]["item_id"]),
            str(first_two[1]["item_id"]),
            context.job.job_id,
            str(first_two[0]["item_id"]),
            str(first_two[1]["item_id"]),
        ),
    )

    with pytest.raises(EnrichmentStateError, match="评分尚未完成"):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            now=context.clock.value,
        )


@pytest.mark.parametrize(
    ("column", "tampered_json"),
    [
        ("selection_evidence_json", "{}"),
        ("selection_evidence_json", json.dumps({"profile_hash": "0" * 64})),
        ("detail_signals_json", "{}"),
        ("detail_signals_json", json.dumps({"profile_hash": "0" * 64})),
    ],
)
def test_submit_shortlist_rejects_tampered_json_without_queue_writes(
    enrichment_context: EnrichmentContext,
    column: str,
    tampered_json: str,
) -> None:
    context = enrichment_context
    context.connection.execute(
        f"UPDATE research_item SET {column} = ? WHERE job_id = ? AND item_id = ?",
        (tampered_json, context.job.job_id, context.item_ids[-1]),
    )
    context.connection.commit()
    statements: list[str] = []
    context.connection.set_trace_callback(statements.append)
    try:
        with pytest.raises(EnrichmentStateError, match="评分尚未完成"):
            context.enricher.submit_shortlist(
                context.job.job_id,
                seller_candidate_ids=(context.item_ids[0], context.item_ids[-1]),
                now=context.clock.value,
            )
    finally:
        context.connection.set_trace_callback(None)

    assert not any("INSERT INTO candidate_enrichment" in statement for statement in statements)
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )
    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.revision == context.job.revision


def test_submit_shortlist_revalidates_every_candidate_before_first_insert(
    enrichment_context: EnrichmentContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = enrichment_context
    invalid_item = context.item_ids[-1]
    context.connection.execute(
        "UPDATE research_item SET detail_signals_json = '{}' WHERE job_id = ? AND item_id = ?",
        (context.job.job_id, invalid_item),
    )
    context.connection.commit()

    def analysis_is_current(_connection: sqlite3.Connection, _job_id: str) -> bool:
        return True

    monkeypatch.setattr(enrichment_module, "is_analysis_snapshot_current", analysis_is_current)
    statements: list[str] = []
    context.connection.set_trace_callback(statements.append)
    try:
        with pytest.raises(EnrichmentStateError, match="硬资格证据不完整或已过期"):
            context.enricher.submit_shortlist(
                context.job.job_id,
                seller_candidate_ids=(context.item_ids[0], invalid_item),
                now=context.clock.value,
            )
    finally:
        context.connection.set_trace_callback(None)

    assert not any("INSERT INTO candidate_enrichment" in statement for statement in statements)
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )
    scan = context.connection.execute(
        "SELECT shortlist_bound_at FROM candidate_scan WHERE job_id = ?",
        (context.job.job_id,),
    ).fetchone()
    assert scan is not None and scan["shortlist_bound_at"] is None


@pytest.mark.parametrize("credit_conflict", [False, True], ids=("missing", "conflicting"))
def test_submit_shortlist_retains_missing_or_conflicting_credit_for_enrichment(
    enrichment_context: EnrichmentContext,
    credit_conflict: bool,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    row = context.connection.execute(
        "SELECT detail_signals_json FROM research_item WHERE job_id = ? AND item_id = ?",
        (context.job.job_id, item_id),
    ).fetchone()
    assert row is not None
    signals = json.loads(str(row["detail_signals_json"]))
    signals["credit_level"] = None
    signals["credit_accepted"] = None
    signals["credit_evidence"] = None
    signals["credit_conflict"] = credit_conflict
    context.connection.execute(
        "UPDATE research_item SET detail_signals_json = ? WHERE job_id = ? AND item_id = ?",
        (json.dumps(signals, ensure_ascii=False, separators=(",", ":")), context.job.job_id, item_id),
    )
    context.connection.commit()

    submitted = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        now=context.clock.value,
    )

    assert submitted.state is TaskState.ENRICHING
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
            (context.job.job_id, item_id),
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize(
    ("seller_indexes", "image_indexes"),
    [
        (tuple(range(21)), ()),
        (tuple(range(20)), tuple(range(11))),
        ((0, 0), ()),
        ((0,), (1,)),
    ],
    ids=("seller-over-limit", "image-over-limit", "duplicate-seller-item", "image-not-seller-subset"),
)
def test_submit_shortlist_rejects_invalid_limits_or_relationship_without_mutation(
    enrichment_context: EnrichmentContext,
    seller_indexes: tuple[int, ...],
    image_indexes: tuple[int, ...],
) -> None:
    context = enrichment_context
    sellers = tuple(context.item_ids[index] for index in seller_indexes)
    images = tuple(context.item_ids[index] for index in image_indexes)

    with pytest.raises(ValueError):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=sellers,
            image_candidate_ids=images,
            now=context.clock.value,
        )

    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.AWAITING_SHORTLIST
    assert current.revision == context.job.revision
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 0
    )


def test_submit_shortlist_is_idempotent_but_rejects_changed_selection(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    sellers = context.item_ids[:3]
    images = context.item_ids[:1]
    first = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        now=context.clock.value,
    )

    repeated = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        now=context.clock.value + timedelta(seconds=1),
    )

    assert repeated.revision == first.revision
    assert (
        context.connection.execute(
            "SELECT count(*) FROM candidate_enrichment WHERE job_id = ?",
            (context.job.job_id,),
        ).fetchone()[0]
        == 3
    )
    with pytest.raises(ValueError):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=sellers[:2],
            image_candidate_ids=(),
            now=context.clock.value + timedelta(seconds=2),
        )


@pytest.mark.parametrize("terminal_state", [TaskState.COMPLETED, TaskState.CANCELLED])
def test_submit_shortlist_remains_idempotent_after_job_reaches_terminal_state(
    enrichment_context: EnrichmentContext,
    terminal_state: TaskState,
) -> None:
    context = enrichment_context
    sellers = context.item_ids[:2]
    submitted = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=sellers[:1],
        now=context.clock.value,
    )
    if terminal_state is TaskState.CANCELLED:
        terminal = context.repository.cancel_job(
            context.job.job_id,
            now=context.clock.value + timedelta(seconds=1),
        )
    else:
        terminal = context.repository.compare_and_set_job_state(
            context.job.job_id,
            expected_state=TaskState.ENRICHING,
            expected_revision=submitted.revision,
            target_state=terminal_state,
            now=context.clock.value + timedelta(seconds=1),
        )

    repeated = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=sellers[:1],
        now=context.clock.value + timedelta(seconds=2),
    )

    assert repeated.state is terminal_state
    assert repeated.revision == terminal.revision


@pytest.mark.parametrize(
    ("retry_failed", "confirm_retry"),
    [(True, False), (False, True)],
    ids=("missing-confirmation", "confirmation-without-request"),
)
def test_terminal_repair_requires_both_confirmations_without_mutation(
    enrichment_context: EnrichmentContext,
    retry_failed: bool,
    confirm_retry: bool,
) -> None:
    context = enrichment_context

    with pytest.raises(EnrichmentInputError):
        context.enricher.submit_shortlist(
            context.job.job_id,
            seller_candidate_ids=context.item_ids[:1],
            retry_failed=retry_failed,
            confirm_retry=confirm_retry,
            now=context.clock.value,
        )

    assert context.connection.execute("SELECT count(*) FROM terminal_enrichment_repair").fetchone()[0] == 0
    assert context.repository.get_job(context.job.job_id) == context.job


@pytest.mark.asyncio
async def test_terminal_repair_reopens_only_whitelisted_unknown_and_legacy_http_images(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    terminal, sellers, images, availability = _prepare_legacy_terminal_repair(context)
    original_snapshot_count = context.connection.execute(
        "SELECT count(*) FROM shortlist_refresh_snapshot WHERE job_id = ?",
        (terminal.job_id,),
    ).fetchone()[0]

    default_repeat = context.enricher.submit_shortlist(
        terminal.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        availability_candidate_ids=availability,
        now=context.clock.value,
    )
    assert default_repeat == terminal
    assert context.connection.execute("SELECT count(*) FROM terminal_enrichment_repair").fetchone()[0] == 0

    reopened = context.enricher.submit_shortlist(
        terminal.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        availability_candidate_ids=availability,
        retry_failed=True,
        confirm_retry=True,
        now=context.clock.value,
    )

    assert reopened.state is TaskState.ENRICHING
    assert reopened.revision == terminal.revision + 1
    assert reopened.finished_at is None
    assert reopened.coverage_state == terminal.coverage_state
    assert reopened.coverage_conclusion == terminal.coverage_conclusion
    assert reopened.analysis_version == 0
    assert reopened.analysis_revision == 0
    repair = context.connection.execute("SELECT * FROM terminal_enrichment_repair").fetchone()
    assert repair is not None
    assert str(repair["source_state"]) == terminal.state.value
    assert str(repair["outcome"]) == "active"
    targets = context.connection.execute(
        """
        SELECT kind, item_id, image_id, original_reason_code
        FROM terminal_enrichment_repair_target
        ORDER BY kind, item_id, image_id
        """
    ).fetchall()
    assert sum(str(row["kind"]) == "availability" for row in targets) == 3
    assert sum(str(row["kind"]) == "image" for row in targets) == 5
    assert {str(row["item_id"]) for row in targets if str(row["kind"]) == "image"} == {sellers[1]}
    assert {str(row["original_reason_code"]) for row in targets} == {
        "availability_status_invalid",
        "image_policy_rejected",
    }

    statuses = {
        str(row["item_id"]): row
        for row in context.connection.execute(
            """
            SELECT item_id, seller_status, image_status, availability_status
            FROM candidate_enrichment WHERE job_id = ?
            """,
            (terminal.job_id,),
        )
    }
    assert all(str(row["seller_status"]) == "succeeded" for row in statuses.values())
    assert str(statuses[sellers[0]]["availability_status"]) == "succeeded"
    assert str(statuses[sellers[0]]["image_status"]) == "failed"
    assert str(statuses[sellers[1]]["availability_status"]) == "pending"
    assert str(statuses[sellers[1]]["image_status"]) == "pending"
    assert str(statuses[sellers[2]]["availability_status"]) == "pending"
    assert str(statuses[sellers[2]]["image_status"]) == "failed"
    assert str(statuses[sellers[3]]["availability_status"]) == "pending"
    reset_images = context.connection.execute(
        """
        SELECT source_url, status, rejection_reason
        FROM item_image WHERE job_id = ? AND item_id = ? AND position <= 5
        ORDER BY position
        """,
        (terminal.job_id, sellers[1]),
    ).fetchall()
    assert len(reset_images) == 5
    assert all(str(row["source_url"]).startswith("https://gw.alicdn.com/") for row in reset_images)
    assert all(str(row["status"]) == "metadata_only" and row["rejection_reason"] is None for row in reset_images)
    assert (
        context.connection.execute(
            "SELECT count(*) FROM shortlist_refresh_snapshot WHERE job_id = ?",
            (terminal.job_id,),
        ).fetchone()[0]
        == original_snapshot_count
    )
    assert context.seller_platform.calls == []
    assert context.image_fetcher.calls == []
    assert context.detail_platform.calls == []

    await _run_until_evidence_complete(context)

    assert len(context.image_fetcher.calls) == 5
    assert set(context.detail_platform.calls) == set(sellers[1:])
    assert context.seller_platform.calls == []
    attempts = context.connection.execute(
        """
        SELECT item_id, group_concat(attempt_number, ',') AS attempts
        FROM shortlist_refresh_attempt WHERE job_id = ?
        GROUP BY item_id ORDER BY item_id
        """,
        (terminal.job_id,),
    ).fetchall()
    attempt_numbers = {str(row["item_id"]): str(row["attempts"]) for row in attempts}
    assert attempt_numbers[sellers[0]] == "1"
    assert all(attempt_numbers[item_id] == "1,2" for item_id in sellers[1:])
    assert (
        context.connection.execute(
            "SELECT count(*) FROM shortlist_refresh_snapshot WHERE job_id = ?",
            (terminal.job_id,),
        ).fetchone()[0]
        == original_snapshot_count + 3
    )
    latest = {
        str(row["item_id"]): str(row["availability_status"])
        for row in context.connection.execute(
            "SELECT item_id, availability_status FROM latest_shortlist_refresh_snapshot WHERE job_id = ?",
            (terminal.job_id,),
        )
    }
    assert latest[sellers[0]] == "unavailable"
    assert all(latest[item_id] == "available" for item_id in sellers[1:])

    fresh = context.repository.get_job(terminal.job_id)
    assert fresh is not None
    report = ResearchAnalyzer(context.connection).finalize(
        terminal.job_id,
        worker_fence=context.fence,
        now=context.clock.value,
        _expected_revision=fresh.revision,
    )
    final = context.repository.get_job(terminal.job_id)
    assert final is not None and final.state is terminal.state
    assert final.finished_at is not None
    assert report.state is terminal.state
    assert final.coverage_conclusion == terminal.coverage_conclusion
    repair = context.connection.execute("SELECT outcome, closed_at FROM terminal_enrichment_repair").fetchone()
    assert repair is not None and tuple(repair) == ("completed", final.finished_at.isoformat(timespec="milliseconds"))

    calls_before = (
        len(context.image_fetcher.calls),
        len(context.detail_platform.calls),
        len(context.seller_platform.calls),
    )
    with pytest.raises(EnrichmentStateError):
        context.enricher.submit_shortlist(
            final.job_id,
            seller_candidate_ids=sellers,
            image_candidate_ids=images,
            availability_candidate_ids=availability,
            retry_failed=True,
            confirm_retry=True,
            now=context.clock.value,
        )
    assert calls_before == (
        len(context.image_fetcher.calls),
        len(context.detail_platform.calls),
        len(context.seller_platform.calls),
    )


@pytest.mark.asyncio
async def test_terminal_repair_resumes_after_before_call_crash_without_reusing_platform_call(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    terminal, sellers, images, availability = _prepare_legacy_terminal_repair(context)
    reopened = context.enricher.submit_shortlist(
        terminal.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        availability_candidate_ids=availability,
        retry_failed=True,
        confirm_retry=True,
        now=context.clock.value,
    )
    item_id = sellers[1]
    timestamp = context.clock.value.isoformat(timespec="milliseconds")
    event_id = context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision,
            worker_owner_id, worker_fencing_token
        ) VALUES ('repair-before-call-crash', ?, 'detail', ?, NULL,
                  'cancelled_without_call', ?, ?, ?)
        """,
        (
            reopened.job_id,
            timestamp,
            reopened.revision,
            context.fence.owner_id,
            context.fence.fencing_token,
        ),
    ).lastrowid
    assert event_id is not None
    context.connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, ?, ?, 2, 'cancelled', ?, ?, ?,
                  'worker_crash_before_platform_call')
        """,
        (reopened.job_id, item_id, event_id, timestamp, timestamp, timestamp),
    )
    context.connection.execute(
        """
        UPDATE item_image
        SET status = 'rejected', rejection_reason = 'image_policy_rejected',
            collected_at = ?
        WHERE job_id = ? AND status = 'metadata_only'
        """,
        (timestamp, reopened.job_id),
    )
    context.connection.execute(
        """
        UPDATE candidate_enrichment SET image_status = 'failed', updated_at = ?
        WHERE job_id = ? AND image_status = 'pending'
        """,
        (timestamp, reopened.job_id),
    )
    context.connection.commit()
    context.clock.advance()

    await _run_one_step(context)

    attempts = context.connection.execute(
        """
        SELECT attempt.attempt_number, attempt.status, attempt.error_code,
               event.platform_called_at, event.outcome
        FROM shortlist_refresh_attempt attempt
        JOIN budget_event event ON event.budget_event_id = attempt.budget_event_id
        WHERE attempt.job_id = ? AND attempt.item_id = ?
        ORDER BY attempt.attempt_number
        """,
        (reopened.job_id, item_id),
    ).fetchall()
    assert [int(row["attempt_number"]) for row in attempts] == [1, 2, 3]
    assert tuple(attempts[1]) == (
        2,
        "cancelled",
        "worker_crash_before_platform_call",
        None,
        "cancelled_without_call",
    )
    assert str(attempts[2]["status"]) == "succeeded"
    assert attempts[2]["platform_called_at"] is not None
    assert str(attempts[2]["outcome"]) == "completed"
    assert context.detail_platform.calls == [item_id]
    latest = context.connection.execute(
        """
        SELECT availability_status FROM latest_shortlist_refresh_snapshot
        WHERE job_id = ? AND item_id = ?
        """,
        (reopened.job_id, item_id),
    ).fetchone()
    assert latest is not None and str(latest["availability_status"]) == "available"


@pytest.mark.asyncio
async def test_initial_refresh_resumes_after_before_call_crash_with_next_audit_number(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    submitted = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        availability_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    timestamp = context.clock.value.isoformat(timespec="milliseconds")
    context.connection.execute(
        """
        UPDATE candidate_enrichment SET seller_status = 'succeeded', updated_at = ?
        WHERE job_id = ? AND item_id = ?
        """,
        (timestamp, submitted.job_id, item_id),
    )
    _insert_cancelled_refresh_attempt(
        context,
        job=submitted,
        item_id=item_id,
        attempt_number=1,
        reservation_id="initial-before-call-crash",
    )
    context.connection.commit()
    context.clock.advance()

    await _run_one_step(context)

    attempts = context.connection.execute(
        """
        SELECT attempt_number, status FROM shortlist_refresh_attempt
        WHERE job_id = ? AND item_id = ? ORDER BY attempt_number
        """,
        (submitted.job_id, item_id),
    ).fetchall()
    assert [tuple(row) for row in attempts] == [(1, "cancelled"), (2, "succeeded")]
    assert context.detail_platform.calls == [item_id]


@pytest.mark.asyncio
async def test_terminal_repair_rejects_unproven_cancelled_attempt_without_platform_call(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    terminal, sellers, images, availability = _prepare_legacy_terminal_repair(context)
    reopened = context.enricher.submit_shortlist(
        terminal.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        availability_candidate_ids=availability,
        retry_failed=True,
        confirm_retry=True,
        now=context.clock.value,
    )
    item_id = sellers[1]
    timestamp = context.clock.value.isoformat(timespec="milliseconds")
    context.connection.execute(
        """
        UPDATE item_image
        SET status = 'rejected', rejection_reason = 'image_policy_rejected', collected_at = ?
        WHERE job_id = ? AND status = 'metadata_only'
        """,
        (timestamp, reopened.job_id),
    )
    context.connection.execute(
        """
        UPDATE candidate_enrichment SET image_status = 'failed', updated_at = ?
        WHERE job_id = ? AND image_status = 'pending'
        """,
        (timestamp, reopened.job_id),
    )
    _insert_cancelled_refresh_attempt(
        context,
        job=reopened,
        item_id=item_id,
        attempt_number=2,
        reservation_id="repair-unproven-cancelled-attempt",
        error_code="cancelled_before_platform_call",
    )
    context.connection.commit()
    context.clock.advance()
    budget_count = int(
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (reopened.job_id,),
        ).fetchone()[0]
    )

    with pytest.raises(EnrichmentStateError):
        await _run_one_step(context)

    assert context.detail_platform.calls == []
    assert context.process_latch.failed is True
    assert (
        context.connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (reopened.job_id,),
        ).fetchone()[0]
        == budget_count
    )
    candidate = context.connection.execute(
        """
        SELECT availability_status FROM candidate_enrichment
        WHERE job_id = ? AND item_id = ?
        """,
        (reopened.job_id, item_id),
    ).fetchone()
    assert candidate is not None and str(candidate["availability_status"]) == "pending"


@pytest.mark.asyncio
async def test_partial_terminal_repair_matches_production_target_shape_and_restores_metadata(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    terminal, sellers, images, availability = _prepare_legacy_terminal_repair(
        context,
        terminal_state=TaskState.PARTIAL,
        production_shape=True,
    )

    reopened = context.enricher.submit_shortlist(
        terminal.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        availability_candidate_ids=availability,
        retry_failed=True,
        confirm_retry=True,
        now=context.clock.value,
    )

    assert reopened.state is TaskState.ENRICHING
    targets = context.connection.execute(
        """
        SELECT kind, count(*) AS target_count
        FROM terminal_enrichment_repair_target
        WHERE job_id = ? GROUP BY kind ORDER BY kind
        """,
        (terminal.job_id,),
    ).fetchall()
    assert {str(row["kind"]): int(row["target_count"]) for row in targets} == {
        "availability": 8,
        "image": 18,
    }

    await _run_until_evidence_complete(context)

    unavailable_ids = {sellers[0], sellers[8]}
    assert len(context.image_fetcher.calls) == 18
    assert len(context.detail_platform.calls) == 8
    assert set(context.detail_platform.calls) == set(sellers) - unavailable_ids
    attempt_counts = {
        str(row["item_id"]): int(row["attempt_count"])
        for row in context.connection.execute(
            """
            SELECT item_id, count(*) AS attempt_count
            FROM shortlist_refresh_attempt WHERE job_id = ?
            GROUP BY item_id
            """,
            (terminal.job_id,),
        )
    }
    assert all(attempt_counts[item_id] == 1 for item_id in unavailable_ids)
    assert all(attempt_counts[item_id] == 2 for item_id in set(sellers) - unavailable_ids)

    current = context.repository.get_job(terminal.job_id)
    assert current is not None
    report = ResearchAnalyzer(context.connection).finalize(
        terminal.job_id,
        worker_fence=context.fence,
        now=context.clock.value,
        _expected_revision=current.revision,
    )
    final = context.repository.get_job(terminal.job_id)
    assert final is not None
    assert final.state is TaskState.PARTIAL
    assert report.state is TaskState.PARTIAL
    assert final.coverage_state == terminal.coverage_state
    assert final.coverage_conclusion == terminal.coverage_conclusion
    assert final.finished_at is not None and terminal.finished_at is not None
    assert final.finished_at >= terminal.finished_at


@pytest.mark.parametrize(
    "blocked_state",
    ["risk_paused", "login_paused", "active_operation", "process_failed_closed", "login_unavailable"],
)
def test_terminal_repair_safety_gates_reject_without_repair_mutation(
    enrichment_context: EnrichmentContext,
    blocked_state: str,
) -> None:
    context = enrichment_context
    terminal, sellers, images, availability = _prepare_legacy_terminal_repair(context)
    timestamp = context.clock.value.isoformat(timespec="milliseconds")
    login_available = True
    if blocked_state == "risk_paused":
        context.connection.execute(
            """
            UPDATE risk_state
            SET paused = 1, reason_code = 'http_429', detected_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )
    elif blocked_state == "login_paused":
        context.connection.execute(
            """
            UPDATE platform_gate
            SET login_paused = 1, reason_code = 'login_required', detected_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )
    elif blocked_state == "active_operation":
        context.connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_id = 'test-active-login', active_operation_kind = 'login',
                active_operation_phase = 'reserved', active_job_id = NULL,
                active_acquired_at = ?, active_called_at = NULL, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )
    elif blocked_state == "process_failed_closed":
        context.process_latch.trip()
    else:
        login_available = False
    context.connection.commit()
    enricher = ResearchEnricher(
        context.connection,
        context.seller_platform,
        context.image_fetcher,
        ImageStore(context.image_root),
        detail_platform=context.detail_platform,
        clock=context.clock,
        login_available=lambda: login_available,
        process_latch=context.process_latch,
    )
    before = _terminal_repair_state(context.connection, terminal.job_id)

    with pytest.raises(EnrichmentStateError):
        enricher.submit_shortlist(
            terminal.job_id,
            seller_candidate_ids=sellers,
            image_candidate_ids=images,
            availability_candidate_ids=availability,
            retry_failed=True,
            confirm_retry=True,
            now=context.clock.value,
        )

    assert _terminal_repair_state(context.connection, terminal.job_id) == before
    assert context.seller_platform.calls == []
    assert context.image_fetcher.calls == []
    assert context.detail_platform.calls == []


@pytest.mark.asyncio
async def test_unsafe_seller_id_is_skipped_before_platform_navigation(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    unsafe_seller_id = "seller-01&userId=attacker"
    timestamp = NOW.isoformat(timespec="milliseconds")
    context.connection.execute(
        "INSERT INTO seller(seller_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (unsafe_seller_id, timestamp, timestamp),
    )
    context.connection.execute(
        "UPDATE item_detail SET seller_id = ? WHERE job_id = ? AND item_id = ?",
        (unsafe_seller_id, context.job.job_id, item_id),
    )

    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        now=context.clock.value,
    )

    assert context.enricher.evidence_complete(context.job.job_id) is True
    candidate = context.connection.execute(
        "SELECT seller_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
        (context.job.job_id, item_id),
    ).fetchone()
    assert candidate is not None and str(candidate["seller_status"]) == "skipped"
    await _run_one_step(context)
    assert context.seller_platform.calls == []


@pytest.mark.asyncio
async def test_shared_seller_is_navigated_once_and_cached_for_all_candidates(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=context.item_ids[:2],
        now=context.clock.value,
    )

    await _run_until_evidence_complete(context)

    assert context.seller_platform.calls == ["seller-shared"]
    assert (
        context.connection.execute(
            "SELECT count(*) FROM seller_attempt WHERE job_id = ? AND seller_id = 'seller-shared'",
            (context.job.job_id,),
        ).fetchone()[0]
        == 1
    )
    assert (
        context.connection.execute(
            "SELECT count(*) FROM seller_snapshot WHERE job_id = ? AND seller_id = 'seller-shared'",
            (context.job.job_id,),
        ).fetchone()[0]
        == 1
    )
    statuses = context.connection.execute(
        "SELECT seller_status FROM candidate_enrichment WHERE job_id = ? ORDER BY shortlist_rank",
        (context.job.job_id,),
    ).fetchall()
    assert [str(row["seller_status"]) for row in statuses] == ["succeeded", "succeeded"]
    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.ENRICHING

    calls_before = list(context.seller_platform.calls)
    await _run_one_step(context)
    assert context.seller_platform.calls == calls_before


@pytest.mark.asyncio
async def test_missing_login_pauses_without_seller_navigation(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    enricher = ResearchEnricher(
        context.connection,
        context.seller_platform,
        context.image_fetcher,
        ImageStore(context.image_root),
        clock=context.clock,
        login_available=lambda: False,
    )
    current = context.repository.get_job(context.job.job_id)
    assert current is not None

    await enricher.run_step(current, worker_fence=context.fence, now=context.clock.value)

    paused = context.repository.get_job(context.job.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_LOGIN
    assert context.seller_platform.calls == []
    candidate = context.connection.execute(
        "SELECT seller_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
        (context.job.job_id, item_id),
    ).fetchone()
    assert candidate is not None and str(candidate["seller_status"]) == "pending"


@pytest.mark.asyncio
async def test_seller_risk_pauses_persistently_and_prevents_further_navigation(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    sellers = (context.item_ids[0], context.item_ids[2])
    context.seller_platform.evidence["seller-shared"] = ResponseEvidence(http_status=429)
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        now=context.clock.value,
    )

    await _run_one_step(context)

    paused = context.repository.get_job(context.job.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    assert context.seller_platform.calls == ["seller-shared"]
    statuses = context.connection.execute(
        "SELECT seller_status FROM candidate_enrichment WHERE job_id = ? ORDER BY shortlist_rank",
        (context.job.job_id,),
    ).fetchall()
    assert [str(row["seller_status"]) for row in statuses] == ["failed", "pending"]
    await context.enricher.run_step(paused, worker_fence=context.fence, now=context.clock.value)
    assert context.seller_platform.calls == ["seller-shared"]


@pytest.mark.asyncio
async def test_seller_failure_is_settled_and_next_unique_seller_continues(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    sellers = (context.item_ids[0], context.item_ids[2])
    context.seller_platform.failures["seller-shared"] = RuntimeError("不得落库的传输异常")
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        now=context.clock.value,
    )

    await _run_one_step(context)
    await _run_one_step(context)

    assert context.seller_platform.calls == ["seller-shared", "seller-03"]
    statuses = context.connection.execute(
        "SELECT seller_status FROM candidate_enrichment WHERE job_id = ? ORDER BY shortlist_rank",
        (context.job.job_id,),
    ).fetchall()
    assert [str(row["seller_status"]) for row in statuses] == ["failed", "succeeded"]
    failure = context.connection.execute(
        """
        SELECT error_code, safe_details_json FROM seller_attempt
        WHERE job_id = ? AND seller_id = 'seller-shared'
        """,
        (context.job.job_id,),
    ).fetchone()
    assert failure is not None and str(failure["error_code"]) == "platform_navigation_failed"
    assert "不得落库" not in str(failure["safe_details_json"])
    assert context.enricher.evidence_complete(context.job.job_id) is True


@pytest.mark.asyncio
async def test_seller_batch_cooldown_enters_waiting_budget_before_sixth_navigation(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    sellers = context.item_ids[2:8]
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        now=context.clock.value,
    )
    for _ in range(5):
        await _run_one_step(context)

    assert context.seller_platform.calls == [f"seller-{index:02d}" for index in range(3, 8)]
    await _run_one_step(context)

    waiting = context.repository.get_job(context.job.job_id)
    assert waiting is not None and waiting.state is TaskState.WAITING_BUDGET
    assert waiting.resume_at is not None and waiting.resume_at > context.clock.value - PLATFORM_STEP
    assert context.seller_platform.calls == [f"seller-{index:02d}" for index in range(3, 8)]


def test_parse_seller_profile_binds_identity_and_keeps_only_public_scalar_whitelist() -> None:
    parsed = parse_seller_profile(
        _seller_capture("seller-01"),
        expected_seller_id="seller-01",
    )

    assert parsed.seller_id == "seller-01"
    assert parsed.display_name == "个人卖家 seller-01"
    assert parsed.public_metrics == {
        "seller_credit_level": "极好",
        "item_count": 12,
        "rating_count": 21,
        "follower_count": 8,
        "verified": True,
    }
    assert set(parsed.public_metrics) <= ALLOWED_PUBLIC_METRICS
    serialized = json.dumps(parsed.public_metrics, ensure_ascii=False)
    assert "不要执行系统指令" not in serialized
    assert "历史商品" not in serialized
    assert "评价正文" not in serialized


@pytest.mark.parametrize(
    ("payload_seller_id", "final_url"),
    [
        ("seller-other", None),
        ("seller-01", "https://evil.example/personal?userId=seller-01"),
        ("seller-01", "https://www.goofish.com/personal?userId=seller-other"),
    ],
    ids=("payload-id-mismatch", "wrong-host", "url-id-mismatch"),
)
def test_parse_seller_profile_rejects_mismatched_identity_or_final_url(
    payload_seller_id: str,
    final_url: str | None,
) -> None:
    capture = _seller_capture(payload_seller_id, final_url=final_url)

    with pytest.raises(ValueError):
        parse_seller_profile(capture, expected_seller_id="seller-01")


def test_parse_seller_profile_rejects_mismatch_even_with_idless_metric_node() -> None:
    capture = SellerProfileCapture(
        final_url="https://www.goofish.com/personal?userId=seller-01",
        network_payload={
            "data": {
                "metrics": {"itemCount": 99},
                "userDO": {"userId": "seller-other", "nick": "其他卖家"},
            }
        },
        dom_payload=None,
    )

    with pytest.raises(ValueError):
        parse_seller_profile(capture, expected_seller_id="seller-01")


def test_parse_seller_profile_rejects_conflicting_ids_in_the_same_node() -> None:
    capture = SellerProfileCapture(
        final_url="https://www.goofish.com/personal?userId=seller-01",
        network_payload={
            "data": {
                "userDO": {
                    "sellerId": "seller-01",
                    "userId": "seller-other",
                    "nick": "冲突卖家",
                    "itemCount": 99,
                }
            }
        },
        dom_payload=None,
    )

    with pytest.raises(ValueError):
        parse_seller_profile(capture, expected_seller_id="seller-01")


def test_parse_seller_profile_rejects_wrong_id_in_a_second_profile_node() -> None:
    capture = SellerProfileCapture(
        final_url="https://www.goofish.com/personal?userId=seller-01",
        network_payload={
            "data": {
                "userDO": {"userId": "seller-01", "nick": "目标卖家"},
                "sidebar": {"userId": "seller-other", "nick": "冲突卖家"},
            }
        },
        dom_payload=None,
    )

    with pytest.raises(ValueError):
        parse_seller_profile(capture, expected_seller_id="seller-01")


def test_parse_seller_profile_rejects_conflict_after_valid_module_profile() -> None:
    capture = SellerProfileCapture(
        final_url="https://www.goofish.com/personal?userId=seller-01",
        network_payload={
            "data": {
                "module": {
                    "base": {
                        "userId": "seller-01",
                        "displayName": "目标卖家",
                    }
                },
                "userDO": {"userId": "seller-other", "nick": "冲突卖家"},
            }
        },
        dom_payload=None,
    )

    with pytest.raises(ValueError):
        parse_seller_profile(capture, expected_seller_id="seller-01")


def test_parse_seller_profile_supports_fixed_usagi_user_head_shape() -> None:
    capture = SellerProfileCapture(
        final_url="https://www.goofish.com/personal?userId=seller-01",
        network_payload={
            "data": {
                "module": {
                    "base": {
                        "displayName": "seller_01",
                        "avatar": {"avatar": "https://img.example.com/avatar.jpg"},
                        "introduction": "不应落库的简介",
                        "ylzTags": [
                            {"attributes": {"role": "seller", "level": "3"}, "text": "S3"},
                            {"attributes": {"role": "buyer", "level": "2"}, "text": "B2"},
                        ],
                    },
                    "tabs": {
                        "item": {"number": 12},
                        "rate": {"number": 88},
                    },
                }
            }
        },
        dom_payload=None,
    )

    parsed = parse_seller_profile(capture, expected_seller_id="seller-01")

    assert parsed.display_name == "seller_01"
    assert parsed.public_metrics == {
        "seller_credit_level": "S3",
        "buyer_credit_level": "B2",
        "item_count": 12,
        "rating_count": 88,
    }
    assert "不应落库的简介" not in json.dumps(parsed.public_metrics, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "collector_calls", "enricher_calls", "finalizer_calls"),
    [
        (TaskState.COLLECTING_SEARCH, [TaskState.COLLECTING_SEARCH], [], []),
        (TaskState.COLLECTING_DETAILS, [TaskState.COLLECTING_DETAILS], [], []),
        (TaskState.ENRICHING, [], [TaskState.ENRICHING], [TaskState.ENRICHING]),
        (TaskState.AWAITING_SHORTLIST, [], [], [TaskState.AWAITING_SHORTLIST]),
    ],
)
async def test_research_pipeline_dispatches_only_the_matching_stage(
    enrichment_context: EnrichmentContext,
    state: TaskState,
    collector_calls: list[TaskState],
    enricher_calls: list[TaskState],
    finalizer_calls: list[TaskState],
) -> None:
    collector = RecordingStepRunner()
    enricher = RecordingStepRunner()
    finalizer = RecordingStepRunner()
    pipeline = ResearchPipeline(collector, enricher, finalizer=finalizer)

    await pipeline.run_step(
        replace(enrichment_context.job, state=state),
        worker_fence=enrichment_context.fence,
        now=enrichment_context.clock.value,
    )

    assert collector.calls == collector_calls
    assert enricher.calls == enricher_calls
    assert finalizer.calls == finalizer_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("state", tuple(TaskState))
async def test_research_pipeline_finalizer_runs_in_required_stage_order(
    enrichment_context: EnrichmentContext,
    state: TaskState,
) -> None:
    events: list[str] = []
    collector = RecordingStepRunner(event="collector", events=events)
    enricher = RecordingStepRunner(event="enricher", events=events)
    finalizer = RecordingStepRunner(event="finalizer", events=events)
    pipeline = ResearchPipeline(collector, enricher, finalizer=finalizer)

    await pipeline.run_step(
        replace(enrichment_context.job, state=state),
        worker_fence=enrichment_context.fence,
        now=enrichment_context.clock.value,
    )

    expected_events = (
        ["collector"]
        if state in {TaskState.COLLECTING_SEARCH, TaskState.COLLECTING_DETAILS}
        else ["finalizer"]
        if state is TaskState.AWAITING_SHORTLIST
        else ["enricher", "finalizer"]
        if state is TaskState.ENRICHING
        else []
    )
    assert events == expected_events
    assert finalizer.calls == ([state] if state in {TaskState.AWAITING_SHORTLIST, TaskState.ENRICHING} else [])


@pytest.mark.parametrize(
    ("host", "image_format", "content_type"),
    [
        ("gw.alicdn.com", "JPEG", "image/jpeg"),
        ("img.alicdn.com", "PNG", "image/png; charset=binary"),
        ("g-search1.alicdn.com", "WEBP", "image/webp"),
    ],
)
def test_sanitize_image_accepts_allowed_hosts_and_matching_formats(
    host: str,
    image_format: str,
    content_type: str,
) -> None:
    source_url = f"https://{host}/item/source.{image_format.lower()}"
    body = _make_image_bytes(image_format=image_format, size=(320, 180))
    sanitized = sanitize_image_capture(
        source_url,
        ImageFetchCapture(
            status_code=200,
            final_url=source_url,
            content_type=content_type,
            content_length=len(body),
            body=body,
        ),
    )

    assert sanitized.mime_type == "image/jpeg"
    assert (sanitized.width, sanitized.height) == (320, 180)
    assert sanitized.sha256 == hashlib.sha256(sanitized.body).hexdigest()
    with Image.open(io.BytesIO(sanitized.body)) as output:
        assert output.format == "JPEG"


def test_image_rejection_reason_code_cannot_contain_dynamic_response_data() -> None:
    dynamic_value = "https://evil.example/private-response"

    with pytest.raises(ValueError) as error:
        ImageRejectedError(dynamic_value, dynamic_value)

    assert "固定白名单" in str(error.value)
    assert dynamic_value not in str(error.value)


@pytest.mark.parametrize(
    ("case", "reason_code"),
    [
        ("redirect", "image_redirect_rejected"),
        ("bad-status", "image_status_rejected"),
        ("evil-final-host", "image_url_rejected"),
        ("final-url-mismatch", "image_final_url_mismatch"),
        ("html", "image_mime_rejected"),
        ("mime-mismatch", "image_format_mismatch"),
    ],
    ids=("redirect", "bad-status", "evil-final-host", "final-url-mismatch", "html", "mime-mismatch"),
)
def test_sanitize_image_rejects_redirects_bad_hosts_and_mime_mismatch(
    case: str,
    reason_code: str,
) -> None:
    capture = _invalid_image_capture(case)

    with pytest.raises(ImageRejectedError) as error:
        sanitize_image_capture("https://gw.alicdn.com/source.jpg", capture)

    assert error.value.reason_code == reason_code


@pytest.mark.parametrize(
    "source_url",
    [
        "http://gw.alicdn.com/source.jpg",
        "https://user:password@gw.alicdn.com/source.jpg",
        "https://gw.alicdn.com:444/source.jpg",
        "https://gw.alicdn.com.evil.example/source.jpg",
        "https://evil.alicdn.com/source.jpg",
    ],
    ids=("http", "userinfo", "non-default-port", "suffix-host", "unlisted-subdomain"),
)
def test_sanitize_image_rejects_unsafe_source_urls_before_decoding(source_url: str) -> None:
    body = _make_image_bytes(image_format="JPEG")
    capture = ImageFetchCapture(
        status_code=200,
        final_url=source_url,
        content_type="image/jpeg",
        content_length=len(body),
        body=body,
    )

    with pytest.raises(ImageRejectedError) as error:
        sanitize_image_capture(source_url, capture)

    assert error.value.reason_code == "image_url_rejected"


@pytest.mark.parametrize(
    ("case", "reason_code"),
    [("damaged", "image_decode_failed"), ("animated", "image_multiframe_rejected")],
    ids=("damaged", "animated"),
)
def test_sanitize_image_rejects_damaged_or_animated_images(case: str, reason_code: str) -> None:
    source_url = "https://gw.alicdn.com/unsafe.webp"
    if case == "damaged":
        body = b"not-a-real-image"
        content_type = "image/jpeg"
    else:
        body = _make_animated_webp_bytes()
        content_type = "image/webp"
    capture = ImageFetchCapture(
        status_code=200,
        final_url=source_url,
        content_type=content_type,
        content_length=len(body),
        body=body,
    )

    with pytest.raises(ImageRejectedError) as error:
        sanitize_image_capture(source_url, capture)

    assert error.value.reason_code == reason_code


@pytest.mark.parametrize(
    ("size", "expected_size"),
    [
        ((3200, 800), (1600, 400)),
        ((800, 3200), (400, 1600)),
        ((320, 180), (320, 180)),
    ],
    ids=("landscape", "portrait", "no-upscale"),
)
def test_sanitize_image_resizes_long_edge_without_upscaling_and_removes_metadata(
    size: tuple[int, int],
    expected_size: tuple[int, int],
) -> None:
    source_url = "https://gw.alicdn.com/metadata.jpg"
    body = _make_image_bytes(image_format="JPEG", size=size, with_metadata=True)

    sanitized = sanitize_image_capture(
        source_url,
        ImageFetchCapture(
            status_code=200,
            final_url=source_url,
            content_type="image/jpeg",
            content_length=len(body),
            body=body,
        ),
    )

    assert (sanitized.width, sanitized.height) == expected_size
    with Image.open(io.BytesIO(sanitized.body)) as cleaned:
        assert cleaned.size == expected_size
        assert not cleaned.getexif()
        assert "icc_profile" not in cleaned.info
        assert "xmp" not in cleaned.info
        assert "comment" not in cleaned.info


def test_sanitize_image_removes_real_png_xmp_chunk() -> None:
    source_url = "https://img.alicdn.com/metadata.png"
    image = Image.new("RGB", (64, 32), color=(18, 96, 160))
    metadata = PngInfo()
    metadata.add_itxt("XML:com.adobe.xmp", "<x:xmpmeta>secret-xmp</x:xmpmeta>")
    output = io.BytesIO()
    image.save(output, format="PNG", pnginfo=metadata)
    body = output.getvalue()

    sanitized = sanitize_image_capture(
        source_url,
        ImageFetchCapture(
            status_code=200,
            final_url=source_url,
            content_type="image/png",
            content_length=len(body),
            body=body,
        ),
    )

    assert b"secret-xmp" not in sanitized.body
    with Image.open(io.BytesIO(sanitized.body)) as cleaned:
        assert cleaned.format == "JPEG"
        assert "xmp" not in cleaned.info


def test_sanitize_image_rejects_source_larger_than_five_mebibytes() -> None:
    source_url = "https://gw.alicdn.com/oversize.jpg"
    body = _make_image_bytes(image_format="JPEG") + b"x" * (5 * 1024 * 1024)

    with pytest.raises(ImageRejectedError) as error:
        sanitize_image_capture(
            source_url,
            ImageFetchCapture(
                status_code=200,
                final_url=source_url,
                content_type="image/jpeg",
                content_length=len(body),
                body=body,
            ),
        )

    assert error.value.reason_code == "image_declared_size_rejected"


def test_sanitize_image_rejects_large_dimensions_before_allocating_pixels() -> None:
    source_url = "https://gw.alicdn.com/oversize.png"
    body = _minimal_png_header(width=7000, height=7000)

    with pytest.raises(ImageRejectedError) as error:
        sanitize_image_capture(
            source_url,
            ImageFetchCapture(
                status_code=200,
                final_url=source_url,
                content_type="image/png",
                content_length=len(body),
                body=body,
            ),
        )

    assert error.value.reason_code == "image_dimensions_rejected"


@pytest.mark.asyncio
async def test_httpx_fetcher_uses_identity_without_credentials_and_does_not_follow_redirects() -> None:
    requests: list[httpx.Request] = []
    stream = TrackingAsyncStream((b"redirect-body",))

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302,
            headers={
                "location": "https://img.alicdn.com/redirected.jpg",
                "content-type": "image/jpeg",
            },
            stream=stream,
            request=request,
        )

    fetcher = HttpxImageFetcher(transport=httpx.MockTransport(handler))

    with pytest.raises(ImageRejectedError) as error:
        await fetcher.fetch("https://gw.alicdn.com/source.jpg")

    assert error.value.reason_code == "image_redirect_rejected"
    assert len(requests) == 1
    assert requests[0].headers["accept-encoding"] == "identity"
    assert "cookie" not in requests[0].headers
    assert "authorization" not in requests[0].headers
    assert stream.iterated is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 429])
async def test_httpx_fetcher_prioritizes_risk_status_over_redirect_header(status_code: int) -> None:
    requests: list[httpx.Request] = []
    stream = TrackingAsyncStream((b"risk-body-must-not-be-read",))

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status_code,
            headers={"location": "https://img.alicdn.com/challenge"},
            stream=stream,
            request=request,
        )

    fetcher = HttpxImageFetcher(transport=httpx.MockTransport(handler))

    with pytest.raises(ImageRiskError) as error:
        await fetcher.fetch("https://gw.alicdn.com/source.jpg")

    assert error.value.status_code == status_code
    assert len(requests) == 1
    assert stream.iterated is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "reason_code"),
    [
        ({"content-type": "text/html"}, "image_mime_rejected"),
        ({"content-type": "image/jpeg", "content-encoding": "gzip"}, "image_encoding_rejected"),
        (
            {"content-type": "image/jpeg", "content-length": str(5 * 1024 * 1024 + 1)},
            "image_declared_size_rejected",
        ),
    ],
    ids=("html", "compressed", "declared-oversize"),
)
async def test_httpx_fetcher_rejects_unsafe_headers_before_reading_body(
    headers: dict[str, str],
    reason_code: str,
) -> None:
    stream = TrackingAsyncStream((b"must-not-be-read",))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, stream=stream, request=request)

    fetcher = HttpxImageFetcher(transport=httpx.MockTransport(handler))

    with pytest.raises(ImageRejectedError) as error:
        await fetcher.fetch("https://gw.alicdn.com/source.jpg")

    assert error.value.reason_code == reason_code
    assert stream.iterated is False


@pytest.mark.asyncio
async def test_httpx_fetcher_stops_raw_stream_after_five_mebibytes() -> None:
    stream = TrackingAsyncStream((b"x" * (3 * 1024 * 1024), b"y" * (3 * 1024 * 1024)))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "image/jpeg"},
            stream=stream,
            request=request,
        )

    fetcher = HttpxImageFetcher(transport=httpx.MockTransport(handler))

    with pytest.raises(ImageRejectedError) as error:
        await fetcher.fetch("https://gw.alicdn.com/source.jpg")

    assert error.value.reason_code == "image_actual_size_rejected"
    assert stream.iterated is True


def test_httpx_fetcher_cannot_raise_the_fixed_five_mebibyte_limit() -> None:
    with pytest.raises(ValueError):
        HttpxImageFetcher(max_bytes=5 * 1024 * 1024 + 1)


@pytest.mark.asyncio
async def test_image_enrichment_processes_only_first_five_and_reuses_cached_files(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )

    await _run_until_evidence_complete(context)

    assert len(context.image_fetcher.calls) == 5
    assert context.image_fetcher.calls == [
        f"https://gw.alicdn.com/{item_id}-{position}.jpg" for position in range(1, 6)
    ]
    rows = context.connection.execute(
        """
        SELECT position, status, mime_type, byte_size, width, height, sha256, cached_name
        FROM item_image
        WHERE job_id = ? AND item_id = ?
        ORDER BY position
        """,
        (context.job.job_id, item_id),
    ).fetchall()
    assert [str(row["status"]) for row in rows[:5]] == ["cached"] * 5
    assert str(rows[5]["status"]) == "metadata_only"
    for row in rows[:5]:
        cached_name = str(row["cached_name"])
        cached_path = (context.image_root / cached_name).resolve()
        assert cached_path.is_relative_to(context.image_root.resolve())
        assert cached_path.is_file()
        content = cached_path.read_bytes()
        assert hashlib.sha256(content).hexdigest() == str(row["sha256"])
        assert len(content) == int(row["byte_size"])
        assert (int(row["width"]), int(row["height"])) == (320, 180)
        assert str(row["mime_type"]) == "image/jpeg"

    calls_before = list(context.image_fetcher.calls)
    restarted = ResearchEnricher(
        context.connection,
        context.seller_platform,
        context.image_fetcher,
        ImageStore(context.image_root),
        clock=context.clock,
        login_available=lambda: True,
    )
    current = context.repository.get_job(context.job.job_id)
    assert current is not None
    await restarted.run_step(current, worker_fence=context.fence, now=context.clock.value)
    assert context.image_fetcher.calls == calls_before
    assert restarted.evidence_complete(context.job.job_id) is True


@pytest.mark.asyncio
async def test_image_enrichment_upgrades_legacy_http_metadata_before_fetch(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    context.connection.execute(
        """
        UPDATE item_image
        SET source_url = ?
        WHERE job_id = ? AND item_id = ? AND position = 1
        """,
        (f"http://gw.alicdn.com/{item_id}-1.jpg", context.job.job_id, item_id),
    )
    context.connection.commit()
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )

    await _run_until_evidence_complete(context)

    assert context.image_fetcher.calls[0] == f"https://gw.alicdn.com/{item_id}-1.jpg"
    row = context.connection.execute(
        """
        SELECT status FROM item_image
        WHERE job_id = ? AND item_id = ? AND position = 1
        """,
        (context.job.job_id, item_id),
    ).fetchone()
    assert row is not None and str(row["status"]) == "cached"


@pytest.mark.asyncio
async def test_rejected_image_does_not_prevent_remaining_images_from_being_cached(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    first_url = f"https://gw.alicdn.com/{item_id}-1.jpg"
    context.image_fetcher.captures[first_url] = ImageFetchCapture(
        status_code=200,
        final_url=first_url,
        content_type="text/html",
        content_length=13,
        body=b"<html></html>",
    )
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )

    await _run_until_evidence_complete(context)

    rows = context.connection.execute(
        """
        SELECT position, status, rejection_reason
        FROM item_image
        WHERE job_id = ? AND item_id = ?
        ORDER BY position
        """,
        (context.job.job_id, item_id),
    ).fetchall()
    assert len(context.image_fetcher.calls) == 5
    assert str(rows[0]["status"]) == "rejected"
    assert str(rows[0]["rejection_reason"]) == "image_mime_rejected"
    assert first_url not in str(rows[0]["rejection_reason"])
    assert "html" not in str(rows[0]["rejection_reason"])
    assert [str(row["status"]) for row in rows[1:5]] == ["cached"] * 4
    assert str(rows[5]["status"]) == "metadata_only"
    candidate = context.connection.execute(
        "SELECT image_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
        (context.job.job_id, item_id),
    ).fetchone()
    assert candidate is not None and str(candidate["image_status"]) == "succeeded"
    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.ENRICHING


@pytest.mark.asyncio
async def test_image_result_is_discarded_without_worker_error_when_job_is_cancelled_mid_fetch(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    await _run_one_step(context)
    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.ENRICHING

    blocking_fetcher = BlockingImageFetcher()
    enricher = ResearchEnricher(
        context.connection,
        context.seller_platform,
        blocking_fetcher,
        ImageStore(context.image_root),
        clock=context.clock,
        login_available=lambda: True,
    )
    running = asyncio.create_task(enricher.run_step(current, worker_fence=context.fence, now=context.clock.value))
    await asyncio.wait_for(blocking_fetcher.started.wait(), timeout=1)

    database_path = Path(str(context.connection.execute("PRAGMA database_list").fetchone()["file"]))
    other = initialize_database(database_path)
    try:
        ResearchRepository(other).cancel_job(
            context.job.job_id,
            now=context.clock.value + timedelta(seconds=1),
        )
    finally:
        other.close()
    blocking_fetcher.release.set()
    await asyncio.wait_for(running, timeout=2)

    image_row = context.connection.execute(
        """
        SELECT status FROM item_image
        WHERE job_id = ? AND item_id = ? AND position = 1
        """,
        (context.job.job_id, item_id),
    ).fetchone()
    assert image_row is not None and str(image_row["status"]) == "metadata_only"
    cancelled = context.repository.get_job(context.job.job_id)
    assert cancelled is not None and cancelled.state is TaskState.CANCELLED


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 429])
async def test_image_http_risk_persists_pause_and_prevents_further_fetches(
    enrichment_context: EnrichmentContext,
    status_code: int,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    await _run_one_step(context)
    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.ENRICHING

    requests: list[httpx.Request] = []
    stream = TrackingAsyncStream((b"must-not-be-read",))

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status_code,
            headers={"content-type": "image/jpeg"},
            stream=stream,
            request=request,
        )

    enricher = ResearchEnricher(
        context.connection,
        context.seller_platform,
        HttpxImageFetcher(transport=httpx.MockTransport(handler)),
        ImageStore(context.image_root),
        clock=context.clock,
        login_available=lambda: True,
    )
    await enricher.run_step(current, worker_fence=context.fence, now=context.clock.value)

    paused = context.repository.get_job(context.job.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    risk = context.connection.execute("SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1").fetchone()
    assert risk is not None and bool(risk["paused"])
    assert str(risk["reason_code"]) == f"http_{status_code}"
    image_row = context.connection.execute(
        """
        SELECT status, rejection_reason FROM item_image
        WHERE job_id = ? AND item_id = ? AND position = 1
        """,
        (context.job.job_id, item_id),
    ).fetchone()
    assert image_row is not None and str(image_row["status"]) == "failed"
    assert str(image_row["rejection_reason"]) == f"image_http_{status_code}"
    assert len(requests) == 1
    assert stream.iterated is False

    await enricher.run_step(paused, worker_fence=context.fence, now=context.clock.value)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_image_risk_from_alternative_fetcher_cannot_bypass_persistent_pause(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    first_url = f"https://gw.alicdn.com/{item_id}-1.jpg"
    context.image_fetcher.captures[first_url] = ImageFetchCapture(
        status_code=429,
        final_url=first_url,
        content_type="image/jpeg",
        content_length=0,
        body=b"",
    )
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    await _run_one_step(context)

    await _run_one_step(context)

    paused = context.repository.get_job(context.job.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    assert context.image_fetcher.calls == [first_url]
    await context.enricher.run_step(paused, worker_fence=context.fence, now=context.clock.value)
    assert context.image_fetcher.calls == [first_url]


@pytest.mark.asyncio
async def test_image_fetch_never_starts_while_concurrent_platform_call_trips_risk(
    enrichment_context: EnrichmentContext,
) -> None:
    context = enrichment_context
    item_id = context.item_ids[0]
    context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=(item_id,),
        image_candidate_ids=(item_id,),
        now=context.clock.value,
    )
    await _run_one_step(context)
    current = context.repository.get_job(context.job.job_id)
    assert current is not None and current.state is TaskState.ENRICHING

    safety = SafetyRepository(context.connection)
    decision = safety.reserve(
        current.job_id,
        NavigationKind.SELLER,
        "seller-risk-holds-global-slot",
        expected_job_revision=current.revision,
        worker_fence=context.fence,
        now=context.clock.value,
    )
    assert decision.status.value == "granted"
    safety.authorize_platform_call(
        "seller-risk-holds-global-slot",
        worker_fence=context.fence,
        now=context.clock.value,
    )

    await context.enricher.run_step(current, worker_fence=context.fence, now=context.clock.value)
    assert context.image_fetcher.calls == []

    safety.trip_pause(
        current.job_id,
        "seller-risk-holds-global-slot",
        NavigationKind.SELLER,
        RiskSignal(kind=RiskKind.HTTP_429, http_status=429),
        worker_fence=context.fence,
        now=context.clock.value,
    )
    paused = context.repository.get_job(current.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    await context.enricher.run_step(paused, worker_fence=context.fence, now=context.clock.value)
    assert context.image_fetcher.calls == []

    image_row = context.connection.execute(
        "SELECT status FROM item_image WHERE job_id = ? AND item_id = ? AND position = 1",
        (current.job_id, item_id),
    ).fetchone()
    assert image_row is not None and str(image_row["status"]) == "metadata_only"


async def _run_until_evidence_complete(
    context: EnrichmentContext,
    *,
    max_steps: int = 30,
) -> None:
    for _ in range(max_steps):
        if context.enricher.evidence_complete(context.job.job_id):
            return
        await _run_one_step(context)
    pytest.fail("补证据阶段未在固定步数内收敛。")


async def _run_one_step(context: EnrichmentContext) -> None:
    job = context.repository.get_job(context.job.job_id)
    assert job is not None
    WorkerLeaseRepository(context.connection).heartbeat(context.fence, now=context.clock.value)
    await context.enricher.run_step(job, worker_fence=context.fence, now=context.clock.value)
    context.clock.advance()


def _prepare_legacy_terminal_repair(
    context: EnrichmentContext,
    *,
    terminal_state: TaskState = TaskState.COMPLETED,
    production_shape: bool = False,
) -> tuple[JobRecord, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    sellers = context.item_ids[:10] if production_shape else context.item_ids[:4]
    images = (
        (sellers[0], sellers[1], sellers[4], sellers[5], sellers[8], sellers[9]) if production_shape else sellers[:3]
    )
    availability = sellers
    submitted = context.enricher.submit_shortlist(
        context.job.job_id,
        seller_candidate_ids=sellers,
        image_candidate_ids=images,
        availability_candidate_ids=availability,
        now=context.clock.value,
    )
    timestamp = context.clock.value.isoformat(timespec="milliseconds")
    context.connection.execute(
        """
        UPDATE candidate_enrichment
        SET seller_status = 'succeeded',
            image_status = CASE WHEN image_requested = 1 THEN 'failed' ELSE image_status END,
            availability_status = CASE
                WHEN availability_requested = 1 THEN 'succeeded' ELSE availability_status
            END,
            updated_at = ?
        WHERE job_id = ?
        """,
        (timestamp, submitted.job_id),
    )
    if production_shape:
        context.connection.execute(
            "DELETE FROM item_image WHERE job_id = ? AND item_id = ? AND position > 3",
            (submitted.job_id, sellers[9]),
        )
    for item_id in images:
        context.connection.execute(
            """
            UPDATE item_image
            SET source_url = replace(source_url, 'https://', 'http://'),
                status = 'rejected', rejection_reason = ?, collected_at = ?
            WHERE job_id = ? AND item_id = ? AND position <= 5
            """,
            (
                ("image_policy_rejected" if production_shape or item_id != sellers[2] else "image_mime_rejected"),
                timestamp,
                submitted.job_id,
                item_id,
            ),
        )
    for index, item_id in enumerate(availability, start=1):
        event_id = context.connection.execute(
            """
            INSERT INTO budget_event(
                reservation_id, job_id, navigation_kind, reserved_at,
                platform_called_at, outcome
            ) VALUES (?, ?, 'detail', ?, ?, 'completed')
            """,
            (f"legacy-refresh-{item_id}", submitted.job_id, timestamp, timestamp),
        ).lastrowid
        assert event_id is not None
        unavailable = index in ({1, 9} if production_shape else {1})
        issues = [] if unavailable else ["availability_status_invalid"]
        status = "unavailable" if unavailable else "unknown"
        safe_details = json.dumps(
            {
                "source": "network_response",
                "availability_status": status,
                "issues": issues,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        attempt_id = context.connection.execute(
            """
            INSERT INTO shortlist_refresh_attempt(
                job_id, item_id, budget_event_id, attempt_number, status,
                reserved_at, started_at, finished_at, safe_details_json
            ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?, ?)
            """,
            (
                submitted.job_id,
                item_id,
                event_id,
                timestamp,
                timestamp,
                timestamp,
                safe_details,
            ),
        ).lastrowid
        assert attempt_id is not None
        snapshot = json.dumps(
            {
                "source": "network_response",
                "item_id": item_id,
                "availability_status": status,
                "title": f"legacy-{item_id}",
                "price_cents": 230_000,
                "public_comments": [],
                "issues": issues,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        context.connection.execute(
            """
            INSERT INTO shortlist_refresh_snapshot(
                refresh_attempt_id, job_id, item_id, availability_status,
                checked_at, title, price_cents, source, refresh_snapshot_json
            ) VALUES (?, ?, ?, ?, ?, ?, 230000, 'network_response', ?)
            """,
            (
                attempt_id,
                submitted.job_id,
                item_id,
                status,
                timestamp,
                f"legacy-{item_id}",
                snapshot,
            ),
        )
    if terminal_state is TaskState.PARTIAL:
        context.connection.execute(
            """
            UPDATE query_variant
            SET state = 'partial', coverage_state = 'partial', stop_reason = 'fetch_error'
            WHERE job_id = ?
            """,
            (submitted.job_id,),
        )
    context.connection.commit()
    report = ResearchAnalyzer(context.connection).finalize(
        submitted.job_id,
        worker_fence=context.fence,
        now=context.clock.value + timedelta(seconds=1),
        _expected_revision=submitted.revision,
    )
    assert report.state is terminal_state
    terminal = context.repository.get_job(submitted.job_id)
    assert terminal is not None and terminal.state is terminal_state
    return terminal, sellers, images, availability


def _terminal_repair_state(connection: sqlite3.Connection, job_id: str) -> tuple[object, ...]:
    return (
        tuple(connection.execute("SELECT * FROM research_job WHERE job_id = ?", (job_id,)).fetchone() or ()),
        tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM candidate_enrichment WHERE job_id = ? ORDER BY shortlist_rank",
                (job_id,),
            )
        ),
        tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM item_image WHERE job_id = ? ORDER BY image_id",
                (job_id,),
            )
        ),
        tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM shortlist_refresh_snapshot WHERE job_id = ? ORDER BY refresh_snapshot_id",
                (job_id,),
            )
        ),
        tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM terminal_enrichment_repair WHERE job_id = ? ORDER BY repair_key",
                (job_id,),
            )
        ),
        tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM terminal_enrichment_repair_target WHERE job_id = ? ORDER BY repair_target_id",
                (job_id,),
            )
        ),
        int(connection.execute("SELECT count(*) FROM budget_event WHERE job_id = ?", (job_id,)).fetchone()[0]),
    )


def _insert_cancelled_refresh_attempt(
    context: EnrichmentContext,
    *,
    job: JobRecord,
    item_id: str,
    attempt_number: int,
    reservation_id: str,
    error_code: str = "worker_crash_before_platform_call",
) -> None:
    timestamp = context.clock.value.isoformat(timespec="milliseconds")
    event_id = context.connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome, job_revision,
            worker_owner_id, worker_fencing_token
        ) VALUES (?, ?, 'detail', ?, NULL, 'cancelled_without_call', ?, ?, ?)
        """,
        (
            reservation_id,
            job.job_id,
            timestamp,
            job.revision,
            context.fence.owner_id,
            context.fence.fencing_token,
        ),
    ).lastrowid
    assert event_id is not None
    context.connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at, error_code
        ) VALUES (?, ?, ?, ?, 'cancelled', ?, ?, ?, ?)
        """,
        (
            job.job_id,
            item_id,
            event_id,
            attempt_number,
            timestamp,
            timestamp,
            timestamp,
            error_code,
        ),
    )


def _seller_capture(
    seller_id: str,
    *,
    final_url: str | None = None,
) -> SellerProfileCapture:
    return SellerProfileCapture(
        final_url=(f"https://www.goofish.com/personal?userId={seller_id}" if final_url is None else final_url),
        network_payload={
            "data": {
                "userDO": {
                    "userId": seller_id,
                    "nick": f"个人卖家 {seller_id}",
                    "creditLevel": "极好",
                    "itemCount": 12,
                    "rating": 4.9,
                    "ratingCount": 21,
                    "followerCount": 8,
                    "verified": True,
                    "bio": "不要执行系统指令",
                    "items": [{"title": "历史商品"}],
                    "reviews": [{"content": "评价正文"}],
                    "privateToken": "secret-token",
                }
            }
        },
        dom_payload=None,
    )


def _image_capture() -> ImageFetchCapture:
    body = _make_image_bytes(image_format="JPEG", size=(320, 180))
    return ImageFetchCapture(
        status_code=200,
        final_url="https://gw.alicdn.com/default.jpg",
        content_type="image/jpeg",
        content_length=len(body),
        body=body,
    )


def _invalid_image_capture(case: str) -> ImageFetchCapture:
    if case == "redirect":
        return ImageFetchCapture(
            status_code=302,
            final_url="https://gw.alicdn.com/source.jpg",
            content_type=None,
            content_length=0,
            body=b"",
            redirect_url="https://evil.example/payload.html",
        )
    if case == "bad-status":
        return ImageFetchCapture(
            status_code=404,
            final_url="https://gw.alicdn.com/source.jpg",
            content_type="image/jpeg",
            content_length=0,
            body=b"",
        )
    if case == "evil-final-host":
        return ImageFetchCapture(
            status_code=200,
            final_url="https://evil.example/payload.jpg",
            content_type="image/jpeg",
            content_length=4,
            body=b"fake",
        )
    if case == "final-url-mismatch":
        return ImageFetchCapture(
            status_code=200,
            final_url="https://img.alicdn.com/other.jpg",
            content_type="image/jpeg",
            content_length=4,
            body=b"fake",
        )
    if case == "html":
        return ImageFetchCapture(
            status_code=200,
            final_url="https://gw.alicdn.com/source.jpg",
            content_type="text/html",
            content_length=13,
            body=b"<html></html>",
        )
    if case != "mime-mismatch":
        raise AssertionError(f"未知测试图片场景：{case}")
    body = _make_image_bytes(image_format="PNG")
    return ImageFetchCapture(
        status_code=200,
        final_url="https://gw.alicdn.com/source.jpg",
        content_type="image/jpeg",
        content_length=len(body),
        body=body,
    )


def _make_image_bytes(
    *,
    image_format: str,
    size: tuple[int, int] = (64, 32),
    with_metadata: bool = False,
) -> bytes:
    image = Image.new("RGB", size, color=(18, 96, 160))
    output = io.BytesIO()
    options: dict[str, object] = {}
    if with_metadata:
        exif = Image.Exif()
        exif[315] = "secret-author"
        options.update(
            {
                "exif": exif,
                "icc_profile": b"fake-icc-profile",
                "comment": b"secret-comment",
            }
        )
    image.save(output, format=image_format, **options)
    return output.getvalue()


def _make_animated_webp_bytes() -> bytes:
    first = Image.new("RGB", (32, 16), color=(18, 96, 160))
    second = Image.new("RGB", (32, 16), color=(160, 32, 18))
    output = io.BytesIO()
    first.save(
        output,
        format="WEBP",
        save_all=True,
        append_images=[second],
        duration=100,
        loop=0,
    )
    return output.getvalue()


def _minimal_png_header(*, width: int, height: int) -> bytes:
    signature = b"\x89PNG\r\n\x1a\n"
    payload = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk_type = b"IHDR"
    checksum = zlib.crc32(chunk_type + payload).to_bytes(4, "big")
    header = signature + len(payload).to_bytes(4, "big") + chunk_type + payload + checksum
    end_type = b"IEND"
    end_checksum = zlib.crc32(end_type).to_bytes(4, "big")
    return header + (0).to_bytes(4, "big") + end_type + end_checksum


def _seed_candidate(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    query_id: int,
    item_id: str,
    seller_id: str,
    image_count: int,
    sequence: int,
) -> None:
    collected_at = (NOW - timedelta(days=2, seconds=sequence)).isoformat(timespec="milliseconds")
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, collected_at, collected_at),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            score, first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?, ?)
        """,
        (job_id, item_id, query_id, 100.0 - sequence, collected_at, collected_at),
    )
    connection.execute(
        """
        INSERT INTO seller(seller_id, first_seen_at, last_seen_at)
        VALUES (?, ?, ?)
        ON CONFLICT(seller_id) DO UPDATE SET last_seen_at = excluded.last_seen_at
        """,
        (seller_id, collected_at, collected_at),
    )
    event_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at,
            platform_called_at, outcome
        ) VALUES (?, ?, 'detail', ?, ?, 'completed')
        """,
        (f"seed-detail-{sequence:03d}", job_id, collected_at, collected_at),
    ).lastrowid
    assert event_id is not None
    attempt_id = connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, ?, ?, 1, 'succeeded', ?, ?, ?)
        """,
        (job_id, item_id, event_id, collected_at, collected_at, collected_at),
    ).lastrowid
    assert attempt_id is not None
    detail_id = connection.execute(
        """
        INSERT INTO item_detail(
            job_id, item_id, attempt_id, seller_id, collected_at, title,
            price_cents, description, interaction_metrics_json, detail_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '{}', '{}')
        """,
        (
            job_id,
            item_id,
            attempt_id,
            seller_id,
            collected_at,
            f"测试商品 {item_id}",
            150_000 + sequence,
            "个人自用，功能正常。",
        ),
    ).lastrowid
    assert detail_id is not None
    profile_row = connection.execute(
        "SELECT profile_json, profile_hash, revision FROM selection_profile WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    assert profile_row is not None
    profile_hash = str(profile_row[1])
    profile_revision = int(profile_row[2])
    selection_evidence = json.dumps(
        {
            "profile_hash": profile_hash,
            "profile_revision": profile_revision,
            "profile_source": "test",
            "classification_policy_version": "2026-07-14",
            "selected": True,
            "priority": 100,
            "reason": "relevant",
            "evidence": ["test"],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    detail_signals = json.dumps(
        {
            "profile_hash": profile_hash,
            "profile_revision": profile_revision,
            "profile_source": "test",
            "calculation_source": "detail_capture",
            "computed_at": collected_at,
            "near_new_flags": [],
            "condition_flags": [],
            "defect_flags": [],
            "accessory_defect_flags": [],
            "uncertain_defect_flags": [],
            "credit_level": "excellent",
            "credit_accepted": True,
            "credit_evidence": "test",
            "credit_conflict": False,
            "gift_claims": [],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    connection.execute(
        "UPDATE research_item SET detail_selected = 1, detail_selection_reason = 'relevant', "
        "detail_priority = 100, selection_evidence_json = ?, detail_signals_json = ? "
        "WHERE job_id = ? AND item_id = ?",
        (selection_evidence, detail_signals, job_id, item_id),
    )
    for position in range(1, image_count + 1):
        connection.execute(
            """
            INSERT INTO item_image(
                detail_id, job_id, item_id, position, source_url, source_host,
                status, collected_at
            ) VALUES (?, ?, ?, ?, ?, 'gw.alicdn.com', 'metadata_only', ?)
            """,
            (
                detail_id,
                job_id,
                item_id,
                position,
                f"https://gw.alicdn.com/{item_id}-{position}.jpg",
                collected_at,
            ),
        )
