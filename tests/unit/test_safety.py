from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import cast

import pytest

from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.models import TaskState
from xianyu_shopping_assistant.repository import JobRecord, RepositoryError, ResearchRepository, ResearchRequest
from xianyu_shopping_assistant.safety import (
    BudgetWaitingError,
    BusinessCode,
    ChallengeMarker,
    CompletionOutcome,
    DetectorId,
    GuardedLoginNavigator,
    GuardedPlatformNavigator,
    LoginPausedError,
    LoginRouteSignal,
    NavigationKind,
    NavigationResponse,
    NavigationScope,
    PlatformCallBusyError,
    PlatformNavigationError,
    ProcessSafetyLatch,
    ReservationOutcome,
    ReservationStatus,
    ReservationUsedError,
    ResponseEvidence,
    ResponseScope,
    RiskHandoffError,
    RiskKind,
    RiskPausedError,
    RiskSignal,
    SafePlatformOperationError,
    SafetyInputError,
    SafetyRepository,
    SafetyStorageError,
    WorkerLeaseLostError,
    classify_risk,
    extract_known_business_codes,
    login_route_from_url,
)
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import WORKER_LEASE_TTL, WorkerLeaseRepository


@pytest.fixture
def safety_database(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    connection = initialize_database(config.paths.database_path)
    try:
        yield connection, config.paths.database_path
    finally:
        connection.close()


def _create_active_job(
    connection: sqlite3.Connection,
    keyword: str,
    *,
    now: datetime,
    state: TaskState = TaskState.COLLECTING_SEARCH,
) -> JobRecord:
    repository = ResearchRepository(connection)
    job = repository.create_or_reuse_job(ResearchRequest(original_keyword=keyword), now=now).job
    if state is TaskState.QUEUED:
        return job
    return repository.compare_and_set_job_state(
        job.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=job.revision,
        target_state=state,
        now=now,
        coverage_state="collecting",
    )


def _insert_historical_call(
    connection: sqlite3.Connection,
    *,
    job_id: str,
    kind: NavigationKind,
    sequence: int,
    called_at: datetime,
    outcome: ReservationOutcome = ReservationOutcome.COMPLETED,
) -> None:
    timestamp = called_at.astimezone(UTC).isoformat(timespec="milliseconds")
    platform_called_at = (
        None if outcome in {ReservationOutcome.RESERVED, ReservationOutcome.CANCELLED_WITHOUT_CALL} else timestamp
    )
    connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, units, reserved_at,
            platform_called_at, outcome
        ) VALUES (?, ?, ?, 1, ?, ?, ?)
        """,
        (
            f"history-{kind.value}-{sequence}",
            job_id,
            kind.value,
            timestamp,
            platform_called_at,
            outcome.value,
        ),
    )


def _create_domain_hook_audit_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE domain_hook_audit (
            budget_event_id INTEGER PRIMARY KEY,
            phase TEXT NOT NULL CHECK (phase IN ('reserved', 'failed')),
            FOREIGN KEY (budget_event_id) REFERENCES budget_event(budget_event_id)
        ) STRICT
        """
    )


def _create_shortlist_refresh_candidate(
    connection: sqlite3.Connection,
    keyword: str,
    *,
    now: datetime,
) -> tuple[JobRecord, str]:
    job = _create_active_job(connection, keyword, now=now, state=TaskState.ENRICHING)
    query_id = int(
        connection.execute(
            "SELECT query_id FROM query_variant WHERE job_id = ? AND position = 1",
            (job.job_id,),
        ).fetchone()[0]
    )
    timestamp = now.astimezone(UTC).isoformat(timespec="milliseconds")
    item_id = f"refresh-{job.job_id}"
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
        (item_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, ?, ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job.job_id, item_id, query_id, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO candidate_scan(
            job_id, snapshot_revision, expected_total, processed_unique,
            page_count, complete, started_at, updated_at, completed_at,
            shortlist_bound_at
        ) VALUES (?, ?, 1, 1, 1, 1, ?, ?, ?, ?)
        """,
        (job.job_id, job.revision, timestamp, timestamp, timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO candidate_scan_item(job_id, item_id, ordinal, returned_at)
        VALUES (?, ?, 1, ?)
        """,
        (job.job_id, item_id, timestamp),
    )
    connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, requested_at, updated_at,
            availability_requested, availability_status
        ) VALUES (?, ?, 1, 1, 0, 'succeeded', 'not_requested', ?, ?, 1, 'pending')
        """,
        (job.job_id, item_id, timestamp, timestamp),
    )
    return job, item_id


def _refresh_prepare_call(
    job_id: str,
    item_id: str,
) -> Callable[[sqlite3.Connection, int], None]:
    def prepare(connection: sqlite3.Connection, budget_event_id: int) -> None:
        event = connection.execute(
            "SELECT reserved_at FROM budget_event WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        assert event is not None
        attempt_number = int(
            connection.execute(
                """
                SELECT COALESCE(max(attempt_number), 0) + 1
                FROM shortlist_refresh_attempt WHERE job_id = ? AND item_id = ?
                """,
                (job_id, item_id),
            ).fetchone()[0]
        )
        connection.execute(
            """
            INSERT INTO shortlist_refresh_attempt(
                job_id, item_id, budget_event_id, attempt_number, status, reserved_at
            ) VALUES (?, ?, ?, ?, 'reserved', ?)
            """,
            (job_id, item_id, budget_event_id, attempt_number, str(event["reserved_at"])),
        )
        cursor = connection.execute(
            """
            UPDATE candidate_enrichment
            SET availability_status = 'collecting', updated_at = ?
            WHERE job_id = ? AND item_id = ? AND availability_requested = 1
              AND availability_status = 'pending'
            """,
            (str(event["reserved_at"]), job_id, item_id),
        )
        assert cursor.rowcount == 1

    return prepare


def _refresh_failure_checkpoint(
    job: JobRecord,
    item_id: str,
    *,
    now: datetime,
) -> Callable[[sqlite3.Connection, int], None]:
    def checkpoint(connection: sqlite3.Connection, budget_event_id: int) -> None:
        event = connection.execute(
            "SELECT platform_called_at, reserved_at FROM budget_event WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        assert event is not None
        timestamp = now.astimezone(UTC).isoformat(timespec="milliseconds")
        attempt_cursor = connection.execute(
            """
            UPDATE shortlist_refresh_attempt
            SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
                finished_at = ?, error_code = 'platform_navigation_failed',
                safe_details_json = '{"error_code":"platform_navigation_failed"}'
            WHERE budget_event_id = ? AND job_id = ? AND item_id = ? AND status = 'reserved'
            """,
            (str(event["platform_called_at"] or event["reserved_at"]), timestamp, budget_event_id, job.job_id, item_id),
        )
        candidate_cursor = connection.execute(
            """
            UPDATE candidate_enrichment
            SET availability_status = 'failed', updated_at = ?
            WHERE job_id = ? AND item_id = ? AND availability_requested = 1
              AND availability_status = 'collecting'
            """,
            (timestamp, job.job_id, item_id),
        )
        job_cursor = connection.execute(
            """
            UPDATE research_job SET updated_at = ?, revision = revision + 1
            WHERE job_id = ? AND state = 'enriching' AND revision = ? AND cancel_requested = 0
            """,
            (timestamp, job.job_id, job.revision),
        )
        assert (attempt_cursor.rowcount, candidate_cursor.rowcount, job_cursor.rowcount) == (1, 1, 1)

    return checkpoint


def _noop_refresh_checkpoint(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
    pass


def test_shortlist_refresh_reserve_requires_worker_fence_without_writes(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 17, 0, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新无租约", now=now)
    prepared_event_ids: list[int] = []

    def prepare_call(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        prepared_event_ids.append(budget_event_id)
        _refresh_prepare_call(job.job_id, item_id)(hook_connection, budget_event_id)

    with pytest.raises(SafetyInputError, match="必须持有 worker 租约"):
        SafetyRepository(connection).reserve(
            job.job_id,
            NavigationKind.DETAIL,
            "refresh-without-fence",
            expected_job_revision=job.revision,
            scope=NavigationScope.SHORTLIST_REFRESH,
            prepare_call=prepare_call,
            now=now,
        )

    assert prepared_event_ids == []
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM shortlist_refresh_attempt").fetchone()[0] == 0
    assert (
        connection.execute(
            "SELECT availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
            (job.job_id, item_id),
        ).fetchone()[0]
        == "pending"
    )
    assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None


@pytest.mark.parametrize("stale_reason", ["ttl", "revision", "state"])
def test_shortlist_refresh_stale_authorization_converges_and_requeues_candidate(
    safety_database: tuple[sqlite3.Connection, Path],
    stale_reason: str,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 17, 10, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, f"刷新失效-{stale_reason}", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover(f"worker-{stale_reason}", now=now).fence
    safety = SafetyRepository(connection)
    reservation_id = f"refresh-stale-{stale_reason}"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    if stale_reason == "ttl":
        connection.execute(
            "UPDATE budget_event SET reserved_at = ? WHERE reservation_id = ?",
            ((now - timedelta(minutes=5, milliseconds=1)).isoformat(timespec="milliseconds"), reservation_id),
        )
    elif stale_reason == "revision":
        connection.execute(
            "UPDATE research_job SET revision = revision + 1 WHERE job_id = ?",
            (job.job_id,),
        )
    else:
        connection.execute(
            "UPDATE research_job SET state = 'awaiting_shortlist' WHERE job_id = ?",
            (job.job_id,),
        )

    with pytest.raises(ReservationUsedError, match="预留已安全取消"):
        safety.authorize_platform_call(
            reservation_id,
            scope=NavigationScope.SHORTLIST_REFRESH,
            worker_fence=fence,
            now=now,
        )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, attempt.error_code,
               attempt.started_at, attempt.finished_at, candidate.availability_status
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None
    assert tuple(state) == (
        "cancelled_without_call",
        "cancelled",
        "cancelled_before_platform_call",
        now.isoformat(timespec="milliseconds"),
        now.isoformat(timespec="milliseconds"),
        "pending",
    )
    assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None


def test_shortlist_refresh_cancel_without_call_requeues_for_a_new_attempt(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 17, 20, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新主动取消", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-cancel-refresh", now=now).fence
    safety = SafetyRepository(connection)
    prepare_call = _refresh_prepare_call(job.job_id, item_id)
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        "refresh-cancel-first",
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=prepare_call,
        now=now,
    )

    safety.cancel_without_call("refresh-cancel-first", worker_fence=fence, now=now)
    retry = safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        "refresh-cancel-retry",
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=prepare_call,
        now=now,
    )

    assert retry.status is ReservationStatus.GRANTED
    attempts = connection.execute(
        """
        SELECT attempt.attempt_number, attempt.status, event.outcome
        FROM shortlist_refresh_attempt attempt
        JOIN budget_event event ON event.budget_event_id = attempt.budget_event_id
        WHERE attempt.job_id = ? AND attempt.item_id = ?
        ORDER BY attempt.attempt_number
        """,
        (job.job_id, item_id),
    ).fetchall()
    assert [tuple(row) for row in attempts] == [
        (1, "cancelled", "cancelled_without_call"),
        (2, "reserved", "reserved"),
    ]
    assert (
        connection.execute(
            "SELECT availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
            (job.job_id, item_id),
        ).fetchone()[0]
        == "collecting"
    )
    safety.cancel_without_call("refresh-cancel-retry", worker_fence=fence, now=now)


def test_shortlist_refresh_cancelled_job_keeps_skipped_candidate_semantics(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 17, 30, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新任务取消", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-cancelled-job", now=now).fence
    safety = SafetyRepository(connection)
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        "refresh-cancelled-job",
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    ResearchRepository(connection).cancel_job(job.job_id, now=now)

    safety.cancel_without_call("refresh-cancelled-job", worker_fence=fence, now=now)

    state = connection.execute(
        """
        SELECT job.state, job.cancel_requested, attempt.status,
               attempt.error_code, candidate.availability_status
        FROM research_job job
        JOIN shortlist_refresh_attempt attempt ON attempt.job_id = job.job_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE job.job_id = ? AND attempt.item_id = ?
        """,
        (job.job_id, item_id),
    ).fetchone()
    assert state is not None and tuple(state) == (
        "cancelled",
        1,
        "cancelled",
        "cancelled_before_platform_call",
        "skipped",
    )


def test_shortlist_refresh_cannot_finish_success_without_atomic_checkpoint(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 17, 40, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新完成防绕过", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-finish-refresh", now=now).fence
    safety = SafetyRepository(connection)
    reservation_id = "refresh-finish-bypass"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )

    with pytest.raises(SafetyInputError, match="刷新成功必须与领域检查点原子提交"):
        safety.finish_call(
            reservation_id,
            CompletionOutcome.COMPLETED,
            worker_fence=fence,
            now=now,
        )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status,
               gate.active_operation_phase
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None and tuple(state) == ("platform_called", "reserved", "collecting", "platform_called")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_callback", ["failure", "cancelled"])
async def test_shortlist_refresh_navigator_rejects_incomplete_callbacks_without_writes(
    safety_database: tuple[sqlite3.Connection, Path],
    missing_callback: str,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 17, 50, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, f"刷新缺少回调-{missing_callback}", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover(f"worker-missing-{missing_callback}", now=now).fence
    operation_calls = 0

    async def operation() -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    failure_checkpoint = None if missing_callback == "failure" else _refresh_failure_checkpoint(job, item_id, now=now)
    cancelled_checkpoint = None if missing_callback == "cancelled" else _noop_refresh_checkpoint
    navigator = GuardedPlatformNavigator(
        SafetyRepository(connection, process_latch=ProcessSafetyLatch()),
        fence,
        clock=lambda: now,
    )

    with pytest.raises(SafetyInputError, match="完整原子检查点"):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.DETAIL,
            scope=NavigationScope.SHORTLIST_REFRESH,
            operation_key=f"refresh-missing-{missing_callback}",
            operation=operation,
            commit_success=lambda _connection, _value: None,
            prepare_call=_refresh_prepare_call(job.job_id, item_id),
            failure_checkpoint=failure_checkpoint,
            cancelled_checkpoint=cancelled_checkpoint,
            now=now,
        )

    assert operation_calls == 0
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM shortlist_refresh_attempt").fetchone()[0] == 0
    assert (
        connection.execute(
            "SELECT availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = ?",
            (job.job_id, item_id),
        ).fetchone()[0]
        == "pending"
    )
    assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None


@pytest.mark.parametrize("checkpoint_mode", ["missing", "noop", "raises"])
def test_shortlist_refresh_risk_pause_falls_back_when_failure_checkpoint_is_invalid(
    safety_database: tuple[sqlite3.Connection, Path],
    checkpoint_mode: str,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 0, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, f"刷新风险回退-{checkpoint_mode}", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover(f"worker-risk-{checkpoint_mode}", now=now).fence
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    reservation_id = f"refresh-risk-{checkpoint_mode}"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )

    def broken_checkpoint(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
        raise RuntimeError("模拟刷新风险检查点失败")

    failure_checkpoint: Callable[[sqlite3.Connection, int], None] | None
    if checkpoint_mode == "missing":
        failure_checkpoint = None
    elif checkpoint_mode == "noop":
        failure_checkpoint = _noop_refresh_checkpoint
    else:
        failure_checkpoint = broken_checkpoint
    with pytest.raises(SafetyStorageError, match="风险暂停已持久化"):
        safety.trip_pause(
            job.job_id,
            reservation_id,
            NavigationKind.DETAIL,
            RiskSignal(kind=RiskKind.HTTP_403, http_status=403),
            worker_fence=fence,
            failure_checkpoint=failure_checkpoint,
            now=now,
        )

    state = connection.execute(
        """
        SELECT job.state, event.outcome, attempt.status,
               candidate.availability_status, gate.active_operation_id
        FROM research_job job
        JOIN budget_event event ON event.job_id = job.job_id
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None and tuple(state) == (
        "paused_risk",
        "failed",
        "permanent_failure",
        "failed",
        None,
    )
    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 1
    assert process_latch.failed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("risk_name", "evidence", "paused_state"),
    [
        ("login", ResponseEvidence(login_route=LoginRouteSignal.PASSPORT_HOST), TaskState.PAUSED_LOGIN),
        ("challenge", ResponseEvidence(visible_challenge=ChallengeMarker.BAXIA_DIALOG), TaskState.PAUSED_RISK),
        ("http_403", ResponseEvidence(http_status=403), TaskState.PAUSED_RISK),
        ("http_429", ResponseEvidence(http_status=429), TaskState.PAUSED_RISK),
    ],
)
async def test_shortlist_refresh_risk_matrix_converges_and_restart_makes_zero_calls(
    safety_database: tuple[sqlite3.Connection, Path],
    risk_name: str,
    evidence: ResponseEvidence,
    paused_state: TaskState,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 10, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, f"刷新风险矩阵-{risk_name}", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover(f"worker-matrix-{risk_name}", now=now).fence
    operation_calls = 0

    async def operation() -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=evidence)

    navigator = GuardedPlatformNavigator(
        SafetyRepository(connection, process_latch=ProcessSafetyLatch()),
        fence,
        clock=lambda: now,
    )
    expected_error = LoginPausedError if paused_state is TaskState.PAUSED_LOGIN else RiskPausedError
    with pytest.raises(expected_error):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.DETAIL,
            scope=NavigationScope.SHORTLIST_REFRESH,
            operation_key=f"refresh-matrix-{risk_name}",
            operation=operation,
            commit_success=lambda _connection, _value: None,
            prepare_call=_refresh_prepare_call(job.job_id, item_id),
            failure_checkpoint=_refresh_failure_checkpoint(job, item_id, now=now),
            cancelled_checkpoint=lambda _connection, _event_id: None,
            now=now,
        )

    paused_job = ResearchRepository(connection).get_job(job.job_id)
    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status,
               gate.active_operation_id
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (f"refresh-matrix-{risk_name}",),
    ).fetchone()
    assert paused_job is not None and paused_job.state is paused_state
    assert state is not None and tuple(state) == ("failed", "permanent_failure", "failed", None)
    assert operation_calls == 1

    restarted = GuardedPlatformNavigator(
        SafetyRepository(connection, process_latch=ProcessSafetyLatch()),
        fence,
        clock=lambda: now,
    )
    with pytest.raises(expected_error):
        await restarted.execute(
            job_id=job.job_id,
            expected_job_revision=paused_job.revision,
            kind=NavigationKind.DETAIL,
            scope=NavigationScope.SHORTLIST_REFRESH,
            operation_key=f"refresh-after-restart-{risk_name}",
            operation=operation,
            commit_success=lambda _connection, _value: None,
            prepare_call=_refresh_prepare_call(job.job_id, item_id),
            failure_checkpoint=_refresh_failure_checkpoint(job, item_id, now=now),
            cancelled_checkpoint=lambda _connection, _event_id: None,
            now=now,
        )
    assert operation_calls == 1
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 1


@pytest.mark.parametrize("checkpoint_mode", ["missing", "noop"])
def test_shortlist_refresh_fail_closed_uses_internal_failure_fallback(
    safety_database: tuple[sqlite3.Connection, Path],
    checkpoint_mode: str,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 20, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, f"刷新关闭回退-{checkpoint_mode}", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover(f"worker-close-{checkpoint_mode}", now=now).fence
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    reservation_id = f"refresh-close-{checkpoint_mode}"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )
    failure_checkpoint = None if checkpoint_mode == "missing" else _noop_refresh_checkpoint

    safety.fail_closed_authorized_call(
        reservation_id,
        login=False,
        worker_fence=fence,
        failure_checkpoint=failure_checkpoint,
        now=now,
    )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status,
               gate.active_operation_id
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None and tuple(state) == ("failed", "permanent_failure", "failed", None)
    assert process_latch.failed is True


def test_shortlist_refresh_failed_finish_without_checkpoint_stays_for_takeover(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 30, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新失败缺检查点", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-failed-refresh", now=now).fence
    safety = SafetyRepository(connection)
    reservation_id = "refresh-failed-without-checkpoint"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )

    with pytest.raises(SafetyInputError, match="刷新失败必须与领域检查点原子提交"):
        safety.finish_call(
            reservation_id,
            CompletionOutcome.FAILED,
            worker_fence=fence,
            now=now,
        )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status,
               gate.active_operation_phase
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None and tuple(state) == ("platform_called", "reserved", "collecting", "platform_called")


def test_shortlist_refresh_failed_finish_idempotence_rejects_unsettled_legacy_record(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 35, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新失败旧坏记录", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-failed-legacy", now=now).fence
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    reservation_id = "refresh-failed-legacy"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )
    safety.finish_call(
        reservation_id,
        CompletionOutcome.FAILED,
        worker_fence=fence,
        failure_checkpoint=_refresh_failure_checkpoint(job, item_id, now=now),
        now=now,
    )
    connection.execute(
        """
        UPDATE shortlist_refresh_attempt
        SET status = 'reserved', finished_at = NULL, error_code = NULL
        WHERE job_id = ? AND item_id = ?
        """,
        (job.job_id, item_id),
    )
    connection.execute(
        """
        UPDATE candidate_enrichment SET availability_status = 'collecting'
        WHERE job_id = ? AND item_id = ?
        """,
        (job.job_id, item_id),
    )
    connection.commit()
    checkpoint_calls = 0

    def repair_checkpoint(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
        nonlocal checkpoint_calls
        checkpoint_calls += 1

    with pytest.raises(SafetyStorageError, match="失败检查点未终结"):
        safety.finish_call(
            reservation_id,
            CompletionOutcome.FAILED,
            worker_fence=fence,
            failure_checkpoint=repair_checkpoint,
            now=now,
        )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert checkpoint_calls == 0
    assert state is not None and tuple(state) == ("failed", "reserved", "collecting")
    assert process_latch.failed is True


def test_shortlist_refresh_noop_success_checkpoint_rolls_back_and_fails_closed(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 40, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新成功空检查点", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-noop-success", now=now).fence
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    reservation_id = "refresh-noop-success"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )

    with pytest.raises(SafetyStorageError, match="成功检查点未完整终结"):
        safety.complete_with_checkpoint(
            reservation_id,
            lambda _connection: None,
            scope=NavigationScope.SHORTLIST_REFRESH,
            worker_fence=fence,
            now=now,
        )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status,
               gate.active_operation_phase
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None and tuple(state) == ("platform_called", "reserved", "collecting", "platform_called")
    assert process_latch.failed is True


def test_shortlist_refresh_noop_cancelled_checkpoint_rolls_back_and_fails_closed(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 50, tzinfo=UTC)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新取消空检查点", now=now)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-noop-cancelled", now=now).fence
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    reservation_id = "refresh-noop-cancelled"
    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        reservation_id,
        expected_job_revision=job.revision,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        prepare_call=_refresh_prepare_call(job.job_id, item_id),
        now=now,
    )
    safety.authorize_platform_call(
        reservation_id,
        scope=NavigationScope.SHORTLIST_REFRESH,
        worker_fence=fence,
        now=now,
    )
    ResearchRepository(connection).cancel_job(job.job_id, now=now)

    with pytest.raises(SafetyStorageError, match="取消检查点未完整终结"):
        safety.complete_with_checkpoint(
            reservation_id,
            lambda _connection: None,
            scope=NavigationScope.SHORTLIST_REFRESH,
            worker_fence=fence,
            cancelled_checkpoint=lambda _connection, _event_id: None,
            now=now,
        )

    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, candidate.availability_status,
               gate.active_operation_phase
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN platform_gate gate ON gate.singleton_id = 1
        WHERE event.reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    assert state is not None and tuple(state) == ("platform_called", "reserved", "collecting", "platform_called")
    assert process_latch.failed is True


def test_passive_http_risk_rejects_stale_worker_without_database_mutation(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 0, tzinfo=UTC)
    stale = WorkerLeaseRepository(connection).acquire_or_takeover("worker-stale", now=now).fence
    job = _create_active_job(connection, "静态风险旧 fence", now=now, state=TaskState.ENRICHING)
    operation_id = f"image-{job.job_id}-stale"
    SafetyRepository(connection).begin_static_resource_call(
        operation_id,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=stale,
        now=now,
    )
    WorkerLeaseRepository(connection).acquire_or_takeover(
        "worker-current",
        now=now + timedelta(seconds=46),
    )
    revision_before = ResearchRepository(connection).get_job(job.job_id)
    assert revision_before is not None

    with pytest.raises(WorkerLeaseLostError):
        SafetyRepository(connection).trip_passive_http_risk(
            job.job_id,
            RiskSignal(kind=RiskKind.HTTP_429, http_status=429),
            operation_id=operation_id,
            expected_job_revision=job.revision,
            worker_fence=stale,
            now=now + timedelta(seconds=46),
        )

    unchanged = ResearchRepository(connection).get_job(job.job_id)
    assert unchanged is not None and unchanged.revision == revision_before.revision
    assert unchanged.state is TaskState.ENRICHING
    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("status_code", "risk_kind"),
    [(403, RiskKind.HTTP_403), (429, RiskKind.HTTP_429)],
)
def test_passive_http_risk_after_lease_expiry_persists_without_domain_callback(
    safety_database: tuple[sqlite3.Connection, Path],
    status_code: int,
    risk_kind: RiskKind,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 5, tzinfo=UTC)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-passive-expired", now=now).fence
    job = _create_active_job(connection, f"静态风险租约过期-{status_code}", now=now, state=TaskState.ENRICHING)
    safety = SafetyRepository(connection)
    operation_id = f"image-{job.job_id}-expired"
    safety.begin_static_resource_call(
        operation_id,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )
    gate = connection.execute(
        """
        SELECT active_operation_id, active_worker_owner_id, active_fencing_token
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert gate is not None
    assert tuple(gate) == (operation_id, fence.owner_id, fence.fencing_token)

    callback_calls = 0

    def forbidden_domain_callback(_connection: sqlite3.Connection) -> None:
        nonlocal callback_calls
        callback_calls += 1

    expired_at = now + WORKER_LEASE_TTL
    safety.trip_passive_http_risk(
        job.job_id,
        RiskSignal(kind=risk_kind, http_status=status_code),
        operation_id=operation_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        failure_checkpoint=forbidden_domain_callback,
        now=expired_at,
    )

    assert callback_calls == 0
    paused = ResearchRepository(connection).get_job(job.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 1
    event = connection.execute("SELECT event_kind FROM risk_event").fetchone()
    assert event is not None and str(event["event_kind"]) == risk_kind.value
    released = connection.execute(
        """
        SELECT active_operation_id, active_worker_owner_id, active_fencing_token
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert released is not None and tuple(released) == (None, None, None)


def test_passive_http_risk_is_idempotent_after_pause(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 0, tzinfo=UTC)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-passive", now=now).fence
    job = _create_active_job(connection, "静态风险幂等", now=now, state=TaskState.ENRICHING)
    safety = SafetyRepository(connection)
    signal = RiskSignal(kind=RiskKind.HTTP_403, http_status=403)
    operation_id = f"image-{job.job_id}-idempotent"
    safety.begin_static_resource_call(
        operation_id,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )

    safety.trip_passive_http_risk(
        job.job_id,
        signal,
        operation_id=operation_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )
    first = ResearchRepository(connection).get_job(job.job_id)
    assert first is not None and first.state is TaskState.PAUSED_RISK
    safety.trip_passive_http_risk(
        job.job_id,
        signal,
        operation_id=operation_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now + timedelta(seconds=1),
    )

    repeated = ResearchRepository(connection).get_job(job.job_id)
    assert repeated is not None and repeated.revision == first.revision
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 1


def test_passive_http_risk_keeps_pause_when_failure_checkpoint_raises(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 0, tzinfo=UTC)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-passive-fail", now=now).fence
    job = _create_active_job(connection, "静态风险检查点失败", now=now, state=TaskState.ENRICHING)
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    operation_id = f"image-{job.job_id}-checkpoint"
    safety.begin_static_resource_call(
        operation_id,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )

    def fail_checkpoint(_connection: sqlite3.Connection) -> None:
        raise RuntimeError("模拟图片检查点失败")

    with pytest.raises(SafetyStorageError):
        safety.trip_passive_http_risk(
            job.job_id,
            RiskSignal(kind=RiskKind.HTTP_429, http_status=429),
            operation_id=operation_id,
            expected_job_revision=job.revision,
            worker_fence=fence,
            failure_checkpoint=fail_checkpoint,
            now=now,
        )

    paused = ResearchRepository(connection).get_job(job.job_id)
    assert paused is not None and paused.state is TaskState.PAUSED_RISK
    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 1
    assert process_latch.failed is True


@pytest.mark.parametrize(
    ("evidence", "risk_kind"),
    [
        (ResponseEvidence(http_status=403), RiskKind.HTTP_403),
        (ResponseEvidence(http_status=429), RiskKind.HTTP_429),
        (ResponseEvidence(visible_challenge=ChallengeMarker.BAXIA_DIALOG), RiskKind.CHALLENGE),
    ],
    ids=("http-403", "http-429", "challenge"),
)
@pytest.mark.asyncio
async def test_navigation_risk_after_lease_expiry_persists_and_blocks_restart_calls(
    safety_database: tuple[sqlite3.Connection, Path],
    evidence: ResponseEvidence,
    risk_kind: RiskKind,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 10, tzinfo=UTC)
    clock_value = [now]
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-risk-expired", now=now)
    trigger = _create_active_job(connection, f"导航风险租约过期-{risk_kind.value}", now=now)
    later = _create_active_job(connection, f"风险后零外呼-{risk_kind.value}", now=now)
    callback_calls = 0
    transport_calls = 0

    async def risk_response() -> NavigationResponse[None]:
        nonlocal transport_calls
        transport_calls += 1
        clock_value[0] = lease.expires_at
        return NavigationResponse(value=None, evidence=evidence)

    def forbidden_domain_callback(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
        nonlocal callback_calls
        callback_calls += 1

    with pytest.raises(RiskPausedError):
        await GuardedPlatformNavigator(
            SafetyRepository(connection),
            lease.fence,
            clock=lambda: clock_value[0],
        ).execute(
            job_id=trigger.job_id,
            expected_job_revision=trigger.revision,
            kind=NavigationKind.SEARCH,
            operation_key=f"expired-risk-{risk_kind.value}",
            operation=risk_response,
            commit_success=lambda _connection, _value: None,
            failure_checkpoint=forbidden_domain_callback,
        )

    assert transport_calls == 1
    assert callback_calls == 0
    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 1
    risk_event = connection.execute("SELECT event_kind FROM risk_event").fetchone()
    assert risk_event is not None and str(risk_event["event_kind"]) == risk_kind.value
    budget = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = ?",
        (f"expired-risk-{risk_kind.value}",),
    ).fetchone()
    assert budget is not None and str(budget["outcome"]) == ReservationOutcome.FAILED.value

    current_lease = WorkerLeaseRepository(connection).acquire_or_takeover(
        "worker-after-risk",
        now=lease.expires_at,
    )
    paused_later = ResearchRepository(connection).get_job(later.job_id)
    assert paused_later is not None and paused_later.state is TaskState.PAUSED_RISK
    blocked_calls = 0

    async def must_not_run() -> NavigationResponse[None]:
        nonlocal blocked_calls
        blocked_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    with pytest.raises(RiskPausedError):
        await GuardedPlatformNavigator(
            SafetyRepository(connection),
            current_lease.fence,
            clock=lambda: lease.expires_at,
        ).execute(
            job_id=later.job_id,
            expected_job_revision=paused_later.revision,
            kind=NavigationKind.SEARCH,
            operation_key=f"after-expired-risk-{risk_kind.value}",
            operation=must_not_run,
            commit_success=lambda _connection, _value: None,
        )
    assert blocked_calls == 0


@pytest.mark.asyncio
async def test_shortlist_refresh_risk_after_lease_expiry_only_commits_conservative_failure(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 15, tzinfo=UTC)
    clock_value = [now]
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-refresh-risk-expired", now=now)
    job, item_id = _create_shortlist_refresh_candidate(connection, "刷新风险租约过期", now=now)
    callback_calls = 0

    async def risk_response() -> NavigationResponse[None]:
        clock_value[0] = lease.expires_at
        return NavigationResponse(value=None, evidence=ResponseEvidence(http_status=429))

    def forbidden_failure_callback(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
        nonlocal callback_calls
        callback_calls += 1

    operation_id = "refresh-risk-after-lease-expiry"
    with pytest.raises(RiskPausedError):
        await GuardedPlatformNavigator(
            SafetyRepository(connection),
            lease.fence,
            clock=lambda: clock_value[0],
        ).execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.DETAIL,
            scope=NavigationScope.SHORTLIST_REFRESH,
            operation_key=operation_id,
            operation=risk_response,
            prepare_call=_refresh_prepare_call(job.job_id, item_id),
            commit_success=lambda _connection, _value: None,
            failure_checkpoint=forbidden_failure_callback,
            cancelled_checkpoint=_noop_refresh_checkpoint,
        )

    assert callback_calls == 0
    state = connection.execute(
        """
        SELECT event.outcome, attempt.status, attempt.error_code,
               candidate.availability_status, job.state
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN research_job job ON job.job_id = attempt.job_id
        WHERE event.reservation_id = ?
        """,
        (operation_id,),
    ).fetchone()
    assert state is not None
    assert tuple(state) == (
        ReservationOutcome.FAILED.value,
        "permanent_failure",
        "platform_navigation_failed",
        "failed",
        TaskState.PAUSED_RISK.value,
    )


def test_navigation_risk_from_expired_worker_is_rejected_after_takeover(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 18, 20, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    expired = leases.acquire_or_takeover("worker-risk-before-takeover", now=now)
    job = _create_active_job(connection, "导航风险已接管拒绝", now=now)
    safety = SafetyRepository(connection)
    operation_id = "risk-rejected-after-takeover"
    safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        operation_id,
        expected_job_revision=job.revision,
        worker_fence=expired.fence,
        now=now,
    )
    safety.authorize_platform_call(operation_id, worker_fence=expired.fence, now=now)
    leases.acquire_or_takeover("worker-risk-after-takeover", now=expired.expires_at)

    with pytest.raises(WorkerLeaseLostError):
        safety.trip_pause(
            job.job_id,
            operation_id,
            NavigationKind.SEARCH,
            RiskSignal(kind=RiskKind.HTTP_429, http_status=429),
            worker_fence=expired.fence,
            now=expired.expires_at,
        )

    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("evidence", "expected_kind"),
    [
        (ResponseEvidence(http_status=403), RiskKind.HTTP_403),
        (ResponseEvidence(http_status=429), RiskKind.HTTP_429),
        (
            ResponseEvidence(visible_challenge=ChallengeMarker.BAXIA_DIALOG),
            RiskKind.CHALLENGE,
        ),
        (
            ResponseEvidence(visible_challenge=ChallengeMarker.MIDDLEWARE_FRAME),
            RiskKind.CHALLENGE,
        ),
        (
            ResponseEvidence(login_route=LoginRouteSignal.PASSPORT_HOST),
            RiskKind.LOGIN_REQUIRED,
        ),
        (
            ResponseEvidence(business_codes=(BusinessCode.USER_VALIDATE,)),
            RiskKind.BUSINESS_RISK,
        ),
        (
            ResponseEvidence(business_codes=(BusinessCode.SESSION_EXPIRED,)),
            RiskKind.LOGIN_REQUIRED,
        ),
        (
            ResponseEvidence(business_codes=(BusinessCode.SESSION_EXPIRED, BusinessCode.USER_VALIDATE)),
            RiskKind.BUSINESS_RISK,
        ),
        (
            ResponseEvidence(
                http_status=429,
                visible_challenge=ChallengeMarker.BAXIA_DIALOG,
                login_route=LoginRouteSignal.PASSPORT_HOST,
                business_codes=(BusinessCode.USER_VALIDATE,),
            ),
            RiskKind.HTTP_429,
        ),
    ],
)
def test_classifier_uses_fixed_priority_and_typed_evidence(
    evidence: ResponseEvidence,
    expected_kind: RiskKind,
) -> None:
    signal = classify_risk(evidence)
    assert signal is not None
    assert signal.kind is expected_kind


def test_classifier_ignores_subresource_errors_unknown_codes_and_similar_hosts() -> None:
    assert classify_risk(ResponseEvidence()) is None
    assert classify_risk(ResponseEvidence(response_scope=ResponseScope.SUBRESOURCE, http_status=403)) is None
    sentinel = "SECRET_RESPONSE_MESSAGE"
    assert extract_known_business_codes([f"UNKNOWN_FAIL_SYS::{sentinel}", 403, None]) == ()
    assert extract_known_business_codes(
        [f"FAIL_SYS_USER_VALIDATE::{sentinel}", "FAIL_SYS_USER_VALIDATE::duplicate"]
    ) == (BusinessCode.USER_VALIDATE,)
    assert (
        login_route_from_url(f"https://passport.goofish.com/mini_login.htm?secret={sentinel}")
        is LoginRouteSignal.PASSPORT_HOST
    )
    assert login_route_from_url("https://passport.goofish.com.evil.invalid/mini_login.htm") is None
    assert login_route_from_url("not a url") is None
    with pytest.raises(SafetyInputError, match="状态码"):
        ResponseEvidence(http_status=700)
    with pytest.raises(SafetyInputError, match="持久化白名单"):
        RiskSignal(
            kind=RiskKind.CHALLENGE,
            detector_id=cast(DetectorId, "Cookie=SECRET_DETECTOR"),
        )


@pytest.mark.parametrize(
    "evidence_factory",
    [
        lambda: ResponseEvidence(response_scope=cast(ResponseScope, "target"), http_status=429),
        lambda: ResponseEvidence(http_status=True),
        lambda: ResponseEvidence(visible_challenge=cast(ChallengeMarker, "challenge")),
        lambda: ResponseEvidence(login_route=cast(LoginRouteSignal, "passport")),
        lambda: ResponseEvidence(business_codes=cast(tuple[BusinessCode, ...], ("FAIL_SYS_USER_VALIDATE",))),
    ],
)
def test_response_evidence_rejects_runtime_type_forgery(
    evidence_factory: Callable[[], ResponseEvidence],
) -> None:
    with pytest.raises(SafetyInputError):
        evidence_factory()


@pytest.mark.asyncio
async def test_invalid_evidence_from_transport_fails_all_repository_instances_closed(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "伪造证据", now=now)
    process_latch = ProcessSafetyLatch()
    first = SafetyRepository(connection, process_latch=process_latch)
    second = SafetyRepository(connection, process_latch=process_latch)

    class ForgedEvidence(ResponseEvidence):
        def __post_init__(self) -> None:
            pass

    async def forged_evidence() -> NavigationResponse[str]:
        return NavigationResponse(
            value="不应成功",
            evidence=ForgedEvidence(response_scope=cast(ResponseScope, "target"), http_status=429),
        )

    with pytest.raises(SafetyStorageError, match="传输证据无效"):
        await GuardedPlatformNavigator(first).execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="forged-evidence",
            operation=forged_evidence,
            now=now,
        )
    assert (
        connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'forged-evidence'").fetchone()[0]
        == ReservationOutcome.FAILED.value
    )
    with pytest.raises(SafetyStorageError, match="当前进程"):
        second.reserve(
            job.job_id,
            NavigationKind.SEARCH,
            "forged-evidence-after",
            expected_job_revision=job.revision,
            now=now + timedelta(seconds=31),
        )


def test_sqlite_safety_write_failure_closes_other_repository_instances(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "SQLite 失败关闭", now=now)
    process_latch = ProcessSafetyLatch()
    first = SafetyRepository(connection, process_latch=process_latch)
    second = SafetyRepository(connection, process_latch=process_latch)
    connection.execute(
        """
        CREATE TRIGGER fail_budget_insert
        BEFORE INSERT ON budget_event
        BEGIN
            SELECT RAISE(ABORT, '不应泄露的 SQLite 触发器');
        END
        """
    )

    with pytest.raises(SafetyStorageError, match="当前进程"):
        first.reserve(
            job.job_id,
            NavigationKind.SEARCH,
            "storage-failure",
            expected_job_revision=job.revision,
            now=now,
        )
    connection.execute("DROP TRIGGER fail_budget_insert")

    with pytest.raises(SafetyStorageError, match="当前进程"):
        second.reserve(
            job.job_id,
            NavigationKind.SEARCH,
            "storage-failure-after",
            expected_job_revision=job.revision,
            now=now,
        )
    assert second.get_pause_snapshot().process_failed_closed is True
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )


def test_reservation_lifecycle_distinguishes_used_budget_from_actual_calls(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "预算生命周期", now=now)
    safety = SafetyRepository(connection)

    granted = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-1",
        expected_job_revision=job.revision,
        now=now,
    )
    assert granted.status is ReservationStatus.GRANTED
    before_call = safety.get_budget_snapshot(NavigationKind.SEARCH, job_id=job.job_id, now=now)
    assert (before_call.used_two_hours, before_call.actual_calls_two_hours) == (1, 0)

    safety.authorize_platform_call("search-1", now=now)
    after_authorize = safety.get_budget_snapshot(NavigationKind.SEARCH, job_id=job.job_id, now=now)
    assert (after_authorize.used_two_hours, after_authorize.actual_calls_two_hours) == (1, 1)
    with pytest.raises(ReservationUsedError, match="重复外呼"):
        safety.authorize_platform_call("search-1", now=now)
    with pytest.raises(ReservationUsedError, match="不能释放"):
        safety.cancel_without_call("search-1")
    safety.finish_call("search-1", CompletionOutcome.COMPLETED)
    safety.finish_call("search-1", CompletionOutcome.COMPLETED)
    with pytest.raises(ReservationUsedError, match="已经执行"):
        safety.reserve(
            job.job_id,
            NavigationKind.SEARCH,
            "search-1",
            expected_job_revision=job.revision,
            now=now + timedelta(seconds=31),
        )

    safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-cancelled",
        expected_job_revision=job.revision,
        now=now + timedelta(seconds=31),
    )
    safety.cancel_without_call("search-cancelled")
    after_cancel = safety.get_budget_snapshot(
        NavigationKind.SEARCH,
        job_id=job.job_id,
        now=now + timedelta(seconds=31),
    )
    assert (after_cancel.used_two_hours, after_cancel.actual_calls_two_hours) == (1, 1)

    safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-failed",
        expected_job_revision=job.revision,
        now=now + timedelta(seconds=62),
    )
    safety.authorize_platform_call("search-failed", now=now + timedelta(seconds=62))
    safety.finish_call("search-failed", CompletionOutcome.FAILED)
    final = safety.get_budget_snapshot(
        NavigationKind.SEARCH,
        job_id=job.job_id,
        now=now + timedelta(seconds=62),
    )
    assert (final.used_two_hours, final.actual_calls_two_hours, final.task_used) == (2, 2, 2)


def test_cancelled_changed_or_expired_reservations_release_global_inflight(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    safety = SafetyRepository(connection)
    repository = ResearchRepository(connection)

    cancelled_job = _create_active_job(connection, "取消预留", now=now)
    safety.reserve(
        cancelled_job.job_id,
        NavigationKind.SEARCH,
        "cancel-before-authorize",
        expected_job_revision=cancelled_job.revision,
        now=now,
    )
    repository.cancel_job(cancelled_job.job_id, now=now)
    with pytest.raises(ReservationUsedError):
        safety.authorize_platform_call("cancel-before-authorize", now=now)
    assert (
        connection.execute(
            "SELECT outcome FROM budget_event WHERE reservation_id = 'cancel-before-authorize'"
        ).fetchone()[0]
        == ReservationOutcome.CANCELLED_WITHOUT_CALL.value
    )

    changed_job = _create_active_job(connection, "阶段变化", now=now)
    safety.reserve(
        changed_job.job_id,
        NavigationKind.SEARCH,
        "revision-changed",
        expected_job_revision=changed_job.revision,
        now=now,
    )
    repository.compare_and_set_job_state(
        changed_job.job_id,
        expected_state=TaskState.COLLECTING_SEARCH,
        expected_revision=changed_job.revision,
        target_state=TaskState.COLLECTING_DETAILS,
        now=now,
    )
    with pytest.raises(ReservationUsedError, match="阶段已变化"):
        safety.authorize_platform_call("revision-changed", now=now)
    assert (
        connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'revision-changed'").fetchone()[0]
        == ReservationOutcome.CANCELLED_WITHOUT_CALL.value
    )

    expired_job = _create_active_job(connection, "预留过期", now=now)
    safety.reserve(
        expired_job.job_id,
        NavigationKind.SEARCH,
        "expired-reservation",
        expected_job_revision=expired_job.revision,
        now=now,
    )
    with pytest.raises(ReservationUsedError, match="预留已过期"):
        safety.authorize_platform_call(
            "expired-reservation",
            now=now + timedelta(minutes=5, milliseconds=1),
        )
    assert (
        connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'expired-reservation'").fetchone()[
            0
        ]
        == ReservationOutcome.CANCELLED_WITHOUT_CALL.value
    )

    next_job = _create_active_job(connection, "后续任务", now=now)
    next_decision = safety.reserve(
        next_job.job_id,
        NavigationKind.SEARCH,
        "after-stale-reservations",
        expected_job_revision=next_job.revision,
        now=now,
    )
    assert next_decision.status is ReservationStatus.GRANTED
    safety.cancel_without_call("after-stale-reservations")
    snapshot = safety.get_budget_snapshot(NavigationKind.SEARCH, now=now)
    assert (snapshot.used_two_hours, snapshot.actual_calls_two_hours) == (0, 0)


def test_rolling_windows_enter_waiting_and_resume_at_exact_boundary(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "滚动窗口", now=now)
    for index in range(40):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=NavigationKind.SEARCH,
            sequence=index,
            called_at=now - timedelta(hours=3),
        )
    for index in range(40, 60):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=NavigationKind.SEARCH,
            sequence=index,
            called_at=now - timedelta(hours=1),
        )
    safety = SafetyRepository(connection)

    waiting = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-window-blocked",
        expected_job_revision=job.revision,
        now=now,
    )

    expected_resume = now + timedelta(hours=21)
    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at == expected_resume
    assert (
        connection.execute(
            "SELECT count(*) FROM budget_event WHERE reservation_id = 'search-window-blocked'"
        ).fetchone()[0]
        == 0
    )
    waiting_job = ResearchRepository(connection).get_job(job.job_id)
    assert waiting_job is not None
    assert waiting_job.state is TaskState.WAITING_BUDGET
    assert waiting_job.blocked_from_state is TaskState.COLLECTING_SEARCH
    assert waiting_job.resume_at == expected_resume
    with pytest.raises(BudgetWaitingError) as early:
        safety.resume_waiting_job(
            job.job_id,
            expected_revision=waiting.job_revision,
            now=expected_resume - timedelta(milliseconds=1),
        )
    assert early.value.resume_at == expected_resume

    resumed = safety.resume_waiting_job(
        job.job_id,
        expected_revision=waiting.job_revision,
        now=expected_resume,
    )
    assert resumed.state is TaskState.COLLECTING_SEARCH
    assert resumed.revision == waiting.job_revision + 1
    granted = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-at-boundary",
        expected_job_revision=resumed.revision,
        now=expected_resume,
    )
    assert granted.status is ReservationStatus.GRANTED
    safety.cancel_without_call("search-at-boundary")


def test_two_hour_boundary_is_half_open_and_cancelled_events_do_not_count(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "两小时边界", now=now)
    for index in range(20):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=NavigationKind.SEARCH,
            sequence=index,
            called_at=now - timedelta(hours=2),
        )
    safety = SafetyRepository(connection)
    at_boundary = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-half-open",
        expected_job_revision=job.revision,
        now=now,
    )
    assert at_boundary.status is ReservationStatus.GRANTED
    safety.cancel_without_call("search-half-open")

    connection.execute("DELETE FROM budget_event")
    for index in range(20):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=NavigationKind.SEARCH,
            sequence=100 + index,
            called_at=now - timedelta(hours=2) + timedelta(milliseconds=1),
        )
    just_inside = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "search-inside-window",
        expected_job_revision=job.revision,
        now=now,
    )
    assert just_inside.status is ReservationStatus.WAITING
    assert just_inside.resume_at == now + timedelta(milliseconds=1)


@pytest.mark.parametrize(
    ("kind", "state", "two_hour_limit"),
    [
        (NavigationKind.SEARCH, TaskState.COLLECTING_SEARCH, 20),
        (NavigationKind.DETAIL, TaskState.COLLECTING_DETAILS, 60),
        (NavigationKind.SELLER, TaskState.ENRICHING, 10),
    ],
)
def test_each_navigation_kind_enforces_its_two_hour_limit(
    safety_database: tuple[sqlite3.Connection, Path],
    kind: NavigationKind,
    state: TaskState,
    two_hour_limit: int,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, f"两小时-{kind.value}", now=now, state=state)
    called_at = now - timedelta(hours=1)
    for index in range(two_hour_limit):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=kind,
            sequence=index,
            called_at=called_at,
        )

    waiting = SafetyRepository(connection).reserve(
        job.job_id,
        kind,
        f"two-hour-limit-{kind.value}",
        expected_job_revision=job.revision,
        now=now,
    )

    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at == now + timedelta(hours=1)


def test_default_detail_navigation_remains_forbidden_during_enrichment(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "补证据阶段禁止普通详情",
        now=now,
        state=TaskState.ENRICHING,
    )

    with pytest.raises(SafetyInputError, match="导航种类与当前任务阶段不匹配"):
        SafetyRepository(connection).reserve(
            job.job_id,
            NavigationKind.DETAIL,
            "unbound-enrichment-detail",
            expected_job_revision=job.revision,
            now=now,
        )

    assert (
        connection.execute(
            "SELECT count(*) FROM budget_event WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()[0]
        == 0
    )


def test_detail_rolling_day_limit_is_180_calls(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "详情每日预算",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    called_at = now - timedelta(hours=3)
    for index in range(180):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=NavigationKind.DETAIL,
            sequence=index,
            called_at=called_at,
        )

    waiting = SafetyRepository(connection).reserve(
        job.job_id,
        NavigationKind.DETAIL,
        "detail-daily-limit",
        expected_job_revision=job.revision,
        now=now,
    )

    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at == now + timedelta(hours=21)


@pytest.mark.parametrize(
    ("kind", "state", "minimum", "maximum"),
    [
        (NavigationKind.SEARCH, TaskState.COLLECTING_SEARCH, 15, 30),
        (NavigationKind.DETAIL, TaskState.COLLECTING_DETAILS, 15, 30),
        (NavigationKind.SELLER, TaskState.ENRICHING, 20, 40),
    ],
)
def test_each_navigation_kind_uses_its_fixed_interval_range(
    safety_database: tuple[sqlite3.Connection, Path],
    kind: NavigationKind,
    state: TaskState,
    minimum: int,
    maximum: int,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, f"间隔-{kind.value}", now=now, state=state)
    called_at = now - timedelta(seconds=1)
    _insert_historical_call(
        connection,
        job_id=job.job_id,
        kind=kind,
        sequence=1,
        called_at=called_at,
    )

    waiting = SafetyRepository(connection).reserve(
        job.job_id,
        kind,
        f"interval-{kind.value}",
        expected_job_revision=job.revision,
        now=now,
    )

    assert waiting.resume_at is not None
    delay = (waiting.resume_at - called_at).total_seconds()
    assert minimum <= delay <= maximum


@pytest.mark.parametrize(
    (
        "previous_kind",
        "previous_state",
        "next_kind",
        "next_state",
        "minimum",
        "maximum",
    ),
    [
        (
            NavigationKind.SEARCH,
            TaskState.COLLECTING_SEARCH,
            NavigationKind.DETAIL,
            TaskState.COLLECTING_DETAILS,
            15,
            30,
        ),
        (
            NavigationKind.DETAIL,
            TaskState.COLLECTING_DETAILS,
            NavigationKind.SELLER,
            TaskState.ENRICHING,
            20,
            40,
        ),
        (
            NavigationKind.SELLER,
            TaskState.ENRICHING,
            NavigationKind.SEARCH,
            TaskState.COLLECTING_SEARCH,
            15,
            30,
        ),
    ],
)
def test_fixed_interval_is_global_across_navigation_kinds(
    safety_database: tuple[sqlite3.Connection, Path],
    previous_kind: NavigationKind,
    previous_state: TaskState,
    next_kind: NavigationKind,
    next_state: TaskState,
    minimum: int,
    maximum: int,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    previous_job = _create_active_job(
        connection,
        f"前序-{previous_kind.value}",
        now=now,
        state=previous_state,
    )
    _insert_historical_call(
        connection,
        job_id=previous_job.job_id,
        kind=previous_kind,
        sequence=1,
        called_at=now,
    )
    next_job = _create_active_job(
        connection,
        f"后续-{previous_kind.value}-{next_kind.value}",
        now=now,
        state=next_state,
    )

    waiting = SafetyRepository(connection).reserve(
        next_job.job_id,
        next_kind,
        f"cross-kind-{previous_kind.value}-{next_kind.value}",
        expected_job_revision=next_job.revision,
        now=now,
    )

    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at is not None
    delay = (waiting.resume_at - now).total_seconds()
    assert minimum <= delay <= maximum


@pytest.mark.parametrize(
    ("kind", "state", "batch_size", "cooldown_seconds"),
    [
        (NavigationKind.SEARCH, TaskState.COLLECTING_SEARCH, 10, 300),
        (NavigationKind.DETAIL, TaskState.COLLECTING_DETAILS, 20, 300),
        (NavigationKind.SELLER, TaskState.ENRICHING, 5, 300),
    ],
)
def test_each_navigation_kind_applies_its_batch_cooldown(
    safety_database: tuple[sqlite3.Connection, Path],
    kind: NavigationKind,
    state: TaskState,
    batch_size: int,
    cooldown_seconds: int,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, f"批次-{kind.value}", now=now, state=state)
    called_at = now - timedelta(seconds=1)
    for index in range(batch_size):
        _insert_historical_call(
            connection,
            job_id=job.job_id,
            kind=kind,
            sequence=index,
            called_at=called_at,
        )

    waiting = SafetyRepository(connection).reserve(
        job.job_id,
        kind,
        f"batch-cooldown-{kind.value}",
        expected_job_revision=job.revision,
        now=now,
    )

    assert waiting.resume_at == called_at + timedelta(seconds=cooldown_seconds)


def test_fixed_interval_batch_cooldown_and_seller_task_cap(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    search_job = _create_active_job(connection, "搜索冷却", now=now)
    for index in range(10):
        _insert_historical_call(
            connection,
            job_id=search_job.job_id,
            kind=NavigationKind.SEARCH,
            sequence=index,
            called_at=now - timedelta(seconds=1),
        )
    safety = SafetyRepository(connection)
    search_wait = safety.reserve(
        search_job.job_id,
        NavigationKind.SEARCH,
        "search-cooldown",
        expected_job_revision=search_job.revision,
        now=now,
    )
    assert search_wait.resume_at == now - timedelta(seconds=1) + timedelta(minutes=5)

    detail_job = _create_active_job(connection, "详情间隔", now=now, state=TaskState.COLLECTING_DETAILS)
    _insert_historical_call(
        connection,
        job_id=detail_job.job_id,
        kind=NavigationKind.DETAIL,
        sequence=1,
        called_at=now - timedelta(seconds=1),
    )
    detail_wait = safety.reserve(
        detail_job.job_id,
        NavigationKind.DETAIL,
        "detail-interval",
        expected_job_revision=detail_job.revision,
        now=now,
    )
    assert detail_wait.resume_at is not None
    detail_delay = (detail_wait.resume_at - (now - timedelta(seconds=1))).total_seconds()
    assert 15 <= detail_delay <= 30

    seller_job = _create_active_job(connection, "卖家硬上限", now=now, state=TaskState.ENRICHING)
    for index in range(20):
        _insert_historical_call(
            connection,
            job_id=seller_job.job_id,
            kind=NavigationKind.SELLER,
            sequence=index,
            called_at=now - timedelta(days=2, minutes=index),
        )
    exhausted = safety.reserve(
        seller_job.job_id,
        NavigationKind.SELLER,
        "seller-over-task-cap",
        expected_job_revision=seller_job.revision,
        now=now,
    )
    assert exhausted.status is ReservationStatus.TASK_EXHAUSTED
    unchanged = ResearchRepository(connection).get_job(seller_job.job_id)
    assert unchanged is not None and unchanged.state is TaskState.ENRICHING

    other_job = _create_active_job(connection, "另一卖家任务", now=now, state=TaskState.ENRICHING)
    other_granted = safety.reserve(
        other_job.job_id,
        NavigationKind.SELLER,
        "seller-other-job",
        expected_job_revision=other_job.revision,
        now=now + timedelta(seconds=41),
    )
    assert other_granted.status is ReservationStatus.GRANTED
    safety.cancel_without_call("seller-other-job")


def test_concurrent_reserve_and_authorize_allow_only_one_platform_call(tmp_path: Path) -> None:
    config = load_config({"LOCALAPPDATA": str(tmp_path)})
    config.paths.ensure_directories()
    initial = initialize_database(config.paths.database_path)
    try:
        now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
        job = _create_active_job(initial, "并发预算", now=now)
    finally:
        initial.close()
    barrier = Barrier(8)

    def reserve_once(index: int) -> tuple[str, str]:
        connection = initialize_database(config.paths.database_path)
        try:
            barrier.wait(timeout=10)
            reservation_id = f"concurrent-{index}"
            try:
                decision = SafetyRepository(connection).reserve(
                    job.job_id,
                    NavigationKind.SEARCH,
                    reservation_id,
                    expected_job_revision=job.revision,
                    now=now,
                )
                return decision.status.value, reservation_id
            except PlatformCallBusyError:
                return "busy", reservation_id
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=8) as executor:
        reserve_results = list(executor.map(reserve_once, range(8)))
    granted_ids = [reservation_id for status, reservation_id in reserve_results if status == "granted"]
    assert len(granted_ids) == 1
    assert [status for status, _ in reserve_results].count("busy") == 7
    granted_id = granted_ids[0]

    authorize_barrier = Barrier(8)

    def authorize_once(_: int) -> str:
        connection = initialize_database(config.paths.database_path)
        try:
            authorize_barrier.wait(timeout=10)
            try:
                SafetyRepository(connection).authorize_platform_call(granted_id, now=now)
                return "authorized"
            except ReservationUsedError:
                return "used"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=8) as executor:
        authorize_results = list(executor.map(authorize_once, range(8)))
    assert authorize_results.count("authorized") == 1
    assert authorize_results.count("used") == 7

    final = initialize_database(config.paths.database_path)
    try:
        row = final.execute(
            "SELECT outcome, platform_called_at FROM budget_event WHERE reservation_id = ?",
            (granted_id,),
        ).fetchone()
        assert row is not None
        assert str(row["outcome"]) == ReservationOutcome.PLATFORM_CALLED.value
        assert row["platform_called_at"] is not None
        SafetyRepository(final).finish_call(granted_id, CompletionOutcome.COMPLETED)
    finally:
        final.close()


@pytest.mark.asyncio
async def test_login_and_research_calls_share_one_persistent_platform_slot(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    safety = SafetyRepository(connection)
    research_job = _create_active_job(connection, "研究占用单飞", now=now)
    decision = safety.reserve(
        research_job.job_id,
        NavigationKind.SEARCH,
        "research-holds-slot",
        expected_job_revision=research_job.revision,
        now=now,
    )
    assert decision.status is ReservationStatus.GRANTED
    operation_calls = 0

    async def login_operation() -> NavigationResponse[str]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value="state", evidence=ResponseEvidence())

    with pytest.raises(PlatformCallBusyError):
        await GuardedLoginNavigator(safety).execute(
            operation_key="login-blocked-by-research",
            operation=login_operation,
            persist_success=lambda _value: None,
            now=now,
        )
    assert operation_calls == 0
    safety.cancel_without_call("research-holds-slot")

    login_started = asyncio.Event()
    release_login = asyncio.Event()
    persisted: list[str] = []

    async def held_login_operation() -> NavigationResponse[str]:
        nonlocal operation_calls
        operation_calls += 1
        login_started.set()
        await release_login.wait()
        return NavigationResponse(value="saved-state", evidence=ResponseEvidence())

    login_task = asyncio.create_task(
        GuardedLoginNavigator(safety).execute(
            operation_key="login-holds-slot",
            operation=held_login_operation,
            persist_success=persisted.append,
            now=now + timedelta(seconds=31),
        )
    )
    await login_started.wait()
    other_job = _create_active_job(connection, "登录期间研究被阻止", now=now)
    with pytest.raises(PlatformCallBusyError):
        safety.reserve(
            other_job.job_id,
            NavigationKind.SEARCH,
            "research-blocked-by-login",
            expected_job_revision=other_job.revision,
            now=now + timedelta(seconds=31),
        )
    release_login.set()
    assert await login_task == "saved-state"
    assert operation_calls == 1
    assert persisted == ["saved-state"]
    gate = connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()
    assert gate is not None and gate["active_operation_id"] is None
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 1


def test_static_image_calls_share_the_persistent_slot_with_research_and_login(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 30, tzinfo=UTC)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-image-slot", now=now).fence
    job = _create_active_job(connection, "图片共享单飞", now=now, state=TaskState.ENRICHING)
    safety = SafetyRepository(connection)
    image_operation = f"image-{job.job_id}-slot"

    safety.begin_static_resource_call(
        image_operation,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )
    with pytest.raises(PlatformCallBusyError):
        safety.reserve(
            job.job_id,
            NavigationKind.SELLER,
            "seller-blocked-by-image",
            expected_job_revision=job.revision,
            worker_fence=fence,
            now=now,
        )
    with pytest.raises(PlatformCallBusyError):
        safety.begin_login_call("login-blocked-by-image", now=now)
    safety.finish_static_resource_call(image_operation, worker_fence=fence, now=now)

    decision = safety.reserve(
        job.job_id,
        NavigationKind.SELLER,
        "seller-holds-image-slot",
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )
    assert decision.status is ReservationStatus.GRANTED
    with pytest.raises(PlatformCallBusyError):
        safety.begin_static_resource_call(
            f"image-{job.job_id}-blocked-by-seller",
            job.job_id,
            expected_job_revision=job.revision,
            worker_fence=fence,
            now=now,
        )
    safety.cancel_without_call("seller-holds-image-slot", worker_fence=fence, now=now)

    safety.begin_login_call("login-holds-image-slot", now=now)
    with pytest.raises(PlatformCallBusyError):
        safety.begin_static_resource_call(
            f"image-{job.job_id}-blocked-by-login",
            job.job_id,
            expected_job_revision=job.revision,
            worker_fence=fence,
            now=now,
        )
    safety.abort_login_call("login-holds-image-slot")

    gate = connection.execute(
        "SELECT login_paused, active_operation_id FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    risk = connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
    assert gate is not None and risk is not None
    assert (int(gate["login_paused"]), gate["active_operation_id"], int(risk["paused"])) == (0, None, 0)


@pytest.mark.parametrize(
    ("gate", "expected_error"),
    (("risk", RiskPausedError), ("login", LoginPausedError)),
)
def test_static_image_authorization_atomically_rechecks_persistent_pause_before_call(
    safety_database: tuple[sqlite3.Connection, Path],
    gate: str,
    expected_error: type[Exception],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 40, tzinfo=UTC)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-image-pause", now=now).fence
    job = _create_active_job(connection, f"图片复检-{gate}", now=now, state=TaskState.ENRICHING)
    timestamp = now.isoformat(timespec="milliseconds")
    if gate == "risk":
        connection.execute(
            """
            UPDATE risk_state
            SET paused = 1, reason_code = 'http_429', detected_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )
    else:
        connection.execute(
            """
            UPDATE platform_gate
            SET login_paused = 1, reason_code = 'login_required', detected_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )

    with pytest.raises(expected_error):
        SafetyRepository(connection).begin_static_resource_call(
            f"image-{job.job_id}-paused",
            job.job_id,
            expected_job_revision=job.revision,
            worker_fence=fence,
            now=now,
        )

    active = connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()
    assert active is not None and active["active_operation_id"] is None


@pytest.mark.parametrize("gate", ("risk", "login"))
def test_static_image_release_never_clears_pause_persisted_after_authorization(
    safety_database: tuple[sqlite3.Connection, Path],
    gate: str,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 45, tzinfo=UTC)
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("worker-image-release", now=now).fence
    job = _create_active_job(connection, f"图片释放保留-{gate}", now=now, state=TaskState.ENRICHING)
    safety = SafetyRepository(connection)
    operation_id = f"image-{job.job_id}-preserve"
    safety.begin_static_resource_call(
        operation_id,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=fence,
        now=now,
    )
    timestamp = now.isoformat(timespec="milliseconds")
    if gate == "risk":
        connection.execute(
            """
            UPDATE risk_state
            SET paused = 1, reason_code = 'challenge', detected_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )
    else:
        connection.execute(
            """
            UPDATE platform_gate
            SET login_paused = 1, reason_code = 'login_required', detected_at = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )

    safety.finish_static_resource_call(operation_id, worker_fence=fence, now=now)

    state = safety.get_pause_snapshot()
    assert state.risk_paused is (gate == "risk")
    assert state.login_paused is (gate == "login")
    active = connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()
    assert active is not None and active["active_operation_id"] is None


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.asyncio
async def test_login_target_risk_pauses_globally_without_consuming_navigation_budget(
    safety_database: tuple[sqlite3.Connection, Path],
    status: int,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    queued_job = _create_active_job(
        connection,
        f"登录目标风险-{status}",
        now=now,
        state=TaskState.QUEUED,
    )
    safety = SafetyRepository(connection)
    operation_calls = 0
    persisted: list[str | None] = []

    async def risky_login() -> NavigationResponse[str | None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence(http_status=status))

    with pytest.raises(RiskPausedError, match="登录入口"):
        await GuardedLoginNavigator(safety).execute(
            operation_key=f"login-risk-{status}",
            operation=risky_login,
            persist_success=persisted.append,
            now=now,
        )
    assert operation_calls == 1
    assert persisted == []
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    event = connection.execute("SELECT job_id, event_kind, safe_details_json FROM risk_event").fetchone()
    assert event is not None
    assert event["job_id"] is None
    assert str(event["event_kind"]) == f"http_{status}"
    assert json.loads(str(event["safe_details_json"]))["navigation_kind"] == "login"
    paused_job = ResearchRepository(connection).get_job(queued_job.job_id)
    assert paused_job is not None and paused_job.state is TaskState.PAUSED_RISK
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )

    async def must_not_run() -> NavigationResponse[str]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value="unexpected", evidence=ResponseEvidence())

    with pytest.raises(RiskPausedError):
        await GuardedLoginNavigator(safety).execute(
            operation_key=f"login-after-login-risk-{status}",
            operation=must_not_run,
            persist_success=lambda _value: None,
            now=now + timedelta(minutes=1),
        )
    assert operation_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "signal",
    [
        RiskSignal(kind=RiskKind.HTTP_403, http_status=403),
        RiskSignal(kind=RiskKind.HTTP_429, http_status=429),
        RiskSignal(kind=RiskKind.CHALLENGE, detector_id=DetectorId.BAXIA_DIALOG),
    ],
)
async def test_login_risk_handoff_persists_pause_and_restart_makes_zero_calls(
    safety_database: tuple[sqlite3.Connection, Path],
    signal: RiskSignal,
) -> None:
    connection, database_path = safety_database
    now = datetime(2026, 7, 11, 6, 5, tzinfo=UTC)
    _create_active_job(connection, f"登录风险交接-{signal.kind.value}", now=now)
    operation_calls = 0

    async def interrupted_risk() -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        raise RiskHandoffError(signal)

    with pytest.raises(RiskPausedError):
        await GuardedLoginNavigator(SafetyRepository(connection)).execute(
            operation_key=f"login-risk-handoff-{signal.kind.value}",
            operation=interrupted_risk,
            persist_success=lambda _value: None,
            now=now,
        )

    assert operation_calls == 1
    snapshot = SafetyRepository(connection).get_pause_snapshot()
    assert snapshot.risk_paused is True
    assert snapshot.risk_reason == signal.kind.value
    event = connection.execute("SELECT event_kind, safe_details_json FROM risk_event").fetchone()
    assert event is not None
    assert str(event["event_kind"]) == signal.kind.value
    assert "UNIQUE_LOGIN_BODY_COOKIE_AND_URL" not in str(event["safe_details_json"])

    async def must_not_run() -> NavigationResponse[None]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    reopened = initialize_database(database_path)
    try:
        with pytest.raises(RiskPausedError):
            await GuardedLoginNavigator(SafetyRepository(reopened)).execute(
                operation_key=f"login-risk-handoff-restart-{signal.kind.value}",
                operation=must_not_run,
                persist_success=lambda _value: None,
                now=now,
            )
        assert operation_calls == 1
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_cancelled_risk_handoff_persists_pause_before_propagating_cancel(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 6, tzinfo=UTC)
    signal = RiskSignal(kind=RiskKind.HTTP_429, http_status=429)

    async def interrupted_risk() -> NavigationResponse[None]:
        raise RiskHandoffError(signal, cancelled=True)

    with pytest.raises(asyncio.CancelledError):
        await GuardedLoginNavigator(SafetyRepository(connection)).execute(
            operation_key="login-risk-handoff-cancelled",
            operation=interrupted_risk,
            persist_success=lambda _value: None,
            now=now,
        )

    snapshot = SafetyRepository(connection).get_pause_snapshot()
    assert snapshot.risk_paused is True
    assert snapshot.risk_reason == RiskKind.HTTP_429.value
    assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None


@pytest.mark.asyncio
async def test_login_persistence_failure_releases_slot_without_clearing_login_pause(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "登录保存失败", now=now)
    safety = SafetyRepository(connection)

    async def login_required() -> NavigationResponse[None]:
        return NavigationResponse(
            value=None,
            evidence=ResponseEvidence(login_route=LoginRouteSignal.PASSPORT_HOST),
        )

    with pytest.raises(LoginPausedError):
        await GuardedPlatformNavigator(safety).execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="login-save-failure-trigger",
            operation=login_required,
            now=now,
        )

    async def successful_capture() -> NavigationResponse[str]:
        return NavigationResponse(value="state", evidence=ResponseEvidence())

    def fail_persistence(_value: str) -> None:
        raise SafePlatformOperationError("已脱敏的保存失败")

    with pytest.raises(SafePlatformOperationError, match="已脱敏"):
        await GuardedLoginNavigator(safety).execute(
            operation_key="login-save-failed",
            operation=successful_capture,
            persist_success=fail_persistence,
            now=now + timedelta(minutes=1),
        )
    assert safety.get_pause_snapshot().login_paused is True
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )
    paused_job = ResearchRepository(connection).get_job(job.job_id)
    assert paused_job is not None and paused_job.state is TaskState.PAUSED_LOGIN


@pytest.mark.asyncio
async def test_guarded_navigator_persists_risk_and_prevents_all_later_calls_after_restart(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    trigger_job = _create_active_job(connection, "触发风控", now=now)
    queued_job = _create_active_job(connection, "排队任务", now=now)
    safety = SafetyRepository(connection)
    navigator = GuardedPlatformNavigator(safety)
    call_count = 0
    sentinel = "UNIQUE_RAW_RESPONSE_SECRET"

    async def trigger_risk() -> NavigationResponse[str]:
        nonlocal call_count
        call_count += 1
        return NavigationResponse(
            value=sentinel,
            evidence=ResponseEvidence(http_status=429),
        )

    with pytest.raises(RiskPausedError, match="停止后续平台外呼") as paused_error:
        await navigator.execute(
            job_id=trigger_job.job_id,
            expected_job_revision=trigger_job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="risk-trigger",
            operation=trigger_risk,
            now=now,
        )
    assert sentinel not in str(paused_error.value)
    assert call_count == 1
    snapshot = safety.get_pause_snapshot()
    assert snapshot.risk_paused is True
    assert snapshot.login_paused is False
    assert snapshot.risk_reason == RiskKind.HTTP_429.value
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 1
    event = connection.execute("SELECT event_kind, safe_details_json FROM risk_event").fetchone()
    assert event is not None
    assert str(event["event_kind"]) == RiskKind.HTTP_429.value
    assert sentinel not in str(event["safe_details_json"])
    assert (
        connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'risk-trigger'").fetchone()[0]
        == ReservationOutcome.FAILED.value
    )
    paused_states = {
        str(row["state"])
        for row in connection.execute(
            "SELECT state FROM research_job WHERE job_id IN (?, ?)",
            (trigger_job.job_id, queued_job.job_id),
        )
    }
    assert paused_states == {TaskState.PAUSED_RISK.value}

    async def must_not_run() -> NavigationResponse[str]:
        nonlocal call_count
        call_count += 1
        return NavigationResponse(value="unexpected", evidence=ResponseEvidence())

    with pytest.raises(RiskPausedError):
        await navigator.execute(
            job_id=queued_job.job_id,
            expected_job_revision=queued_job.revision,
            kind=NavigationKind.DETAIL,
            operation_key="after-risk-same-process",
            operation=must_not_run,
            now=now + timedelta(minutes=1),
        )
    assert call_count == 1
    with pytest.raises(RiskPausedError):
        await GuardedLoginNavigator(safety).execute(
            operation_key="login-after-risk",
            operation=must_not_run,
            persist_success=lambda _value: None,
            now=now + timedelta(minutes=1),
        )
    assert safety.get_pause_snapshot().risk_paused is True

    reopened = initialize_database(database_path)
    try:
        restarted_navigator = GuardedPlatformNavigator(SafetyRepository(reopened))
        with pytest.raises(RiskPausedError):
            await restarted_navigator.execute(
                job_id=queued_job.job_id,
                expected_job_revision=queued_job.revision,
                kind=NavigationKind.SELLER,
                operation_key="after-risk-restart",
                operation=must_not_run,
                now=now + timedelta(minutes=2),
            )
    finally:
        reopened.close()
    assert call_count == 1
    database_dump = "\n".join(connection.iterdump())
    assert sentinel not in database_dump

    cancelled = ResearchRepository(connection).cancel_job(queued_job.job_id, now=now + timedelta(minutes=3))
    assert cancelled.state is TaskState.CANCELLED


@pytest.mark.asyncio
async def test_global_risk_pause_preserves_nested_budget_wait_checkpoint(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    waiting_job = _create_active_job(
        connection,
        "等待预算后遇到全局风险",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    _insert_historical_call(
        connection,
        job_id=waiting_job.job_id,
        kind=NavigationKind.DETAIL,
        sequence=1,
        called_at=now - timedelta(seconds=1),
    )
    safety = SafetyRepository(connection)
    waiting = safety.reserve(
        waiting_job.job_id,
        NavigationKind.DETAIL,
        "nested-budget-wait",
        expected_job_revision=waiting_job.revision,
        now=now,
    )
    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at is not None

    trigger_time = now + timedelta(seconds=31)
    trigger_job = _create_active_job(connection, "另一个任务触发风险", now=trigger_time)
    navigator = GuardedPlatformNavigator(safety)

    async def risk_response() -> NavigationResponse[None]:
        return NavigationResponse(value=None, evidence=ResponseEvidence(http_status=429))

    with pytest.raises(RiskPausedError):
        await navigator.execute(
            job_id=trigger_job.job_id,
            expected_job_revision=trigger_job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="risk-while-other-job-waits",
            operation=risk_response,
            now=trigger_time,
        )

    paused_waiting_job = ResearchRepository(connection).get_job(waiting_job.job_id)
    assert paused_waiting_job is not None
    assert paused_waiting_job.state is TaskState.PAUSED_RISK
    assert paused_waiting_job.blocked_from_state is TaskState.COLLECTING_DETAILS
    assert paused_waiting_job.resume_at == waiting.resume_at
    assert paused_waiting_job.coverage_conclusion == "平台风险导致当前覆盖不完整。"
    with pytest.raises(RiskPausedError):
        safety.resume_waiting_job(
            waiting_job.job_id,
            expected_revision=paused_waiting_job.revision,
            now=trigger_time + timedelta(hours=1),
        )


@pytest.mark.parametrize(
    "business_code",
    [
        BusinessCode.USER_VALIDATE,
        BusinessCode.RGV587,
        BusinessCode.ILLEGAL_ACCESS,
    ],
)
@pytest.mark.asyncio
async def test_business_risk_persists_only_exact_whitelisted_details(
    safety_database: tuple[sqlite3.Connection, Path],
    business_code: BusinessCode,
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, f"业务风控-{business_code.value}", now=now)
    safety = SafetyRepository(connection)
    navigator = GuardedPlatformNavigator(safety)
    sentinel = f"RAW_MESSAGE_SECRET_{business_code.value}"
    codes = extract_known_business_codes([f"{business_code.value}::{sentinel}"])

    async def business_risk() -> NavigationResponse[str]:
        return NavigationResponse(
            value=sentinel,
            evidence=ResponseEvidence(business_codes=codes),
        )

    with pytest.raises(RiskPausedError):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key=f"business-risk-{business_code.value}",
            operation=business_risk,
            now=now,
        )

    row = connection.execute("SELECT safe_details_json FROM risk_event").fetchone()
    assert row is not None
    details_object: object = json.loads(str(row["safe_details_json"]))
    details = cast(dict[str, object], details_object)
    assert details == {
        "business_code": business_code.value,
        "detector_id": DetectorId.EXACT_BUSINESS_CODE.value,
        "event_kind": RiskKind.BUSINESS_RISK.value,
        "navigation_kind": NavigationKind.SEARCH.value,
    }
    assert sentinel not in "\n".join(connection.iterdump())


@pytest.mark.asyncio
async def test_login_pause_only_clears_after_explicit_success_and_never_clears_risk(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "登录失效", now=now)
    safety = SafetyRepository(connection)
    navigator = GuardedPlatformNavigator(safety)
    sentinel = "URL_QUERY_SECRET"

    async def login_redirect() -> NavigationResponse[None]:
        return NavigationResponse(
            value=None,
            evidence=ResponseEvidence(
                login_route=login_route_from_url(f"https://passport.goofish.com/mini_login.htm?secret={sentinel}")
            ),
        )

    with pytest.raises(LoginPausedError):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="login-expired",
            operation=login_redirect,
            now=now,
        )
    paused_job = ResearchRepository(connection).get_job(job.job_id)
    assert paused_job is not None
    assert paused_job.state is TaskState.PAUSED_LOGIN
    assert paused_job.blocked_from_state is TaskState.COLLECTING_SEARCH
    assert safety.get_pause_snapshot().login_paused is True
    assert safety.get_pause_snapshot().risk_paused is False
    with pytest.raises(RepositoryError, match="专用流程"):
        ResearchRepository(connection).compare_and_set_job_state(
            job.job_id,
            expected_state=TaskState.PAUSED_LOGIN,
            expected_revision=paused_job.revision,
            target_state=TaskState.COLLECTING_SEARCH,
        )

    blocked_call_count = 0

    async def must_not_run_before_login() -> NavigationResponse[None]:
        nonlocal blocked_call_count
        blocked_call_count += 1
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    with pytest.raises(LoginPausedError):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=paused_job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="login-paused-same-process",
            operation=must_not_run_before_login,
            now=now + timedelta(seconds=31),
        )
    reopened = initialize_database(database_path)
    try:
        with pytest.raises(LoginPausedError):
            await GuardedPlatformNavigator(SafetyRepository(reopened)).execute(
                job_id=job.job_id,
                expected_job_revision=paused_job.revision,
                kind=NavigationKind.SEARCH,
                operation_key="login-paused-after-restart",
                operation=must_not_run_before_login,
                now=now + timedelta(seconds=31),
            )
    finally:
        reopened.close()
    assert blocked_call_count == 0

    persisted_states: list[str] = []

    async def successful_login() -> NavigationResponse[str]:
        return NavigationResponse(value="encrypted-state", evidence=ResponseEvidence())

    budget_count_before_login = int(connection.execute("SELECT count(*) FROM budget_event").fetchone()[0])
    saved_state = await GuardedLoginNavigator(safety).execute(
        operation_key="explicit-login-success",
        operation=successful_login,
        persist_success=persisted_states.append,
        now=now + timedelta(minutes=1),
    )
    restored_job = ResearchRepository(connection).get_job(job.job_id)
    assert saved_state == "encrypted-state"
    assert persisted_states == ["encrypted-state"]
    assert int(connection.execute("SELECT count(*) FROM budget_event").fetchone()[0]) == (budget_count_before_login)
    assert restored_job is not None
    assert restored_job.state is TaskState.COLLECTING_SEARCH
    assert restored_job.blocked_from_state is None
    assert safety.get_pause_snapshot().login_paused is False
    assert safety.get_pause_snapshot().risk_paused is False
    assert sentinel not in "\n".join(connection.iterdump())


@pytest.mark.asyncio
async def test_login_recovery_from_another_connection_preserves_nested_budget_wait(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    waiting_job = _create_active_job(
        connection,
        "登录暂停前等待预算",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    _insert_historical_call(
        connection,
        job_id=waiting_job.job_id,
        kind=NavigationKind.DETAIL,
        sequence=1,
        called_at=now - timedelta(seconds=1),
    )
    safety = SafetyRepository(connection)
    waiting = safety.reserve(
        waiting_job.job_id,
        NavigationKind.DETAIL,
        "login-nested-wait",
        expected_job_revision=waiting_job.revision,
        now=now,
    )
    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at is not None

    trigger_time = now + timedelta(seconds=31)
    trigger_job = _create_active_job(connection, "另一任务登录失效", now=trigger_time)
    navigator = GuardedPlatformNavigator(safety)

    async def login_required() -> NavigationResponse[None]:
        return NavigationResponse(
            value=None,
            evidence=ResponseEvidence(business_codes=(BusinessCode.SESSION_EXPIRED,)),
        )

    with pytest.raises(LoginPausedError):
        await navigator.execute(
            job_id=trigger_job.job_id,
            expected_job_revision=trigger_job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="login-pause-while-other-job-waits",
            operation=login_required,
            now=trigger_time,
        )

    reopened = initialize_database(database_path)
    try:
        restarted_safety = SafetyRepository(reopened)

        async def successful_relogin() -> NavigationResponse[str]:
            return NavigationResponse(value="saved", evidence=ResponseEvidence())

        assert (
            await GuardedLoginNavigator(restarted_safety).execute(
                operation_key="nested-wait-login-success",
                operation=successful_relogin,
                persist_success=lambda _value: None,
                now=trigger_time,
            )
            == "saved"
        )
        restored_waiting = ResearchRepository(reopened).get_job(waiting_job.job_id)
        assert restored_waiting is not None
        assert restored_waiting.state is TaskState.WAITING_BUDGET
        assert restored_waiting.blocked_from_state is TaskState.COLLECTING_DETAILS
        assert restored_waiting.resume_at == waiting.resume_at
        assert restored_waiting.pause_reason == "达到固定安全等待窗口"

        resumed = restarted_safety.resume_waiting_job(
            waiting_job.job_id,
            expected_revision=restored_waiting.revision,
            now=trigger_time,
        )
        assert resumed.state is TaskState.COLLECTING_DETAILS
    finally:
        reopened.close()


def test_plain_budget_wait_survives_restart_and_resumes_only_at_deadline(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "普通预算等待重启恢复",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    _insert_historical_call(
        connection,
        job_id=job.job_id,
        kind=NavigationKind.DETAIL,
        sequence=1,
        called_at=now - timedelta(seconds=1),
    )
    waiting = SafetyRepository(connection).reserve(
        job.job_id,
        NavigationKind.DETAIL,
        "plain-budget-wait",
        expected_job_revision=job.revision,
        now=now,
    )
    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at is not None

    reopened = initialize_database(database_path)
    try:
        restarted_safety = SafetyRepository(reopened)
        restarted_job = ResearchRepository(reopened).get_job(job.job_id)
        assert restarted_job is not None
        assert restarted_job.state is TaskState.WAITING_BUDGET
        assert restarted_job.blocked_from_state is TaskState.COLLECTING_DETAILS
        assert restarted_job.resume_at == waiting.resume_at
        with pytest.raises(BudgetWaitingError):
            restarted_safety.resume_waiting_job(
                job.job_id,
                expected_revision=restarted_job.revision,
                now=waiting.resume_at - timedelta(milliseconds=1),
            )
        resumed = restarted_safety.resume_waiting_job(
            job.job_id,
            expected_revision=restarted_job.revision,
            now=waiting.resume_at,
        )
        assert resumed.state is TaskState.COLLECTING_DETAILS
    finally:
        reopened.close()


def test_prepare_call_is_atomic_and_not_repeated_for_existing_reservation(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    _create_domain_hook_audit_table(connection)
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "准备钩子原子性", now=now)
    safety = SafetyRepository(connection)
    prepared_event_ids: list[int] = []

    def prepare_call(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        event = hook_connection.execute(
            "SELECT reservation_id, outcome FROM budget_event WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        gate = hook_connection.execute(
            """
            SELECT active_operation_id, active_operation_phase
            FROM platform_gate WHERE singleton_id = 1
            """
        ).fetchone()
        assert event is not None and gate is not None
        assert tuple(event) == ("prepare-atomic", ReservationOutcome.RESERVED.value)
        assert tuple(gate) == ("prepare-atomic", ReservationOutcome.RESERVED.value)
        hook_connection.execute(
            "INSERT INTO domain_hook_audit(budget_event_id, phase) VALUES (?, 'reserved')",
            (budget_event_id,),
        )
        prepared_event_ids.append(budget_event_id)

    first = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "prepare-atomic",
        expected_job_revision=job.revision,
        prepare_call=prepare_call,
        now=now,
    )

    def must_not_prepare(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
        pytest.fail("复用已有预留时不应重复执行准备钩子")

    reused = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "prepare-atomic",
        expected_job_revision=job.revision,
        prepare_call=must_not_prepare,
        now=now,
    )

    assert first.status is ReservationStatus.GRANTED
    assert reused.status is ReservationStatus.GRANTED
    assert len(prepared_event_ids) == 1
    assert connection.execute("SELECT count(*) FROM domain_hook_audit").fetchone()[0] == 1
    safety.cancel_without_call("prepare-atomic", now=now)


def test_prepare_call_failure_rolls_back_reservation_and_trips_process_latch(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    _create_domain_hook_audit_table(connection)
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "准备钩子失败", now=now)
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)

    def broken_prepare(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        hook_connection.execute(
            "INSERT INTO domain_hook_audit(budget_event_id, phase) VALUES (?, 'reserved')",
            (budget_event_id,),
        )
        raise RuntimeError("模拟领域准备失败")

    with pytest.raises(RuntimeError, match="模拟领域准备失败"):
        safety.reserve(
            job.job_id,
            NavigationKind.SEARCH,
            "prepare-rollback",
            expected_job_revision=job.revision,
            prepare_call=broken_prepare,
            now=now,
        )

    assert (
        connection.execute("SELECT count(*) FROM budget_event WHERE reservation_id = 'prepare-rollback'").fetchone()[0]
        == 0
    )
    assert connection.execute("SELECT count(*) FROM domain_hook_audit").fetchone()[0] == 0
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )
    assert process_latch.failed is True


@pytest.mark.asyncio
async def test_known_operation_failure_commits_domain_checkpoint_with_failed_ledger(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    _create_domain_hook_audit_table(connection)
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "已知失败检查点",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    observed_phases: list[tuple[str, int]] = []

    def prepare_call(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        hook_connection.execute(
            "INSERT INTO domain_hook_audit(budget_event_id, phase) VALUES (?, 'reserved')",
            (budget_event_id,),
        )
        observed_phases.append(("prepared", budget_event_id))

    def failure_checkpoint(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        event = hook_connection.execute(
            "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        gate = hook_connection.execute(
            "SELECT active_operation_phase FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        assert event is not None and gate is not None
        assert event["outcome"] == ReservationOutcome.PLATFORM_CALLED.value
        assert gate["active_operation_phase"] == ReservationOutcome.PLATFORM_CALLED.value
        hook_connection.execute(
            "UPDATE domain_hook_audit SET phase = 'failed' WHERE budget_event_id = ?",
            (budget_event_id,),
        )
        observed_phases.append(("failed", budget_event_id))

    async def known_failure() -> NavigationResponse[None]:
        raise RuntimeError("不应暴露的传输异常")

    navigator = GuardedPlatformNavigator(SafetyRepository(connection))
    with pytest.raises(PlatformNavigationError, match="原始异常已丢弃"):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.DETAIL,
            operation_key="known-failure-checkpoint",
            operation=known_failure,
            prepare_call=prepare_call,
            failure_checkpoint=failure_checkpoint,
            now=now,
        )

    event = connection.execute(
        """
        SELECT budget_event_id, outcome FROM budget_event
        WHERE reservation_id = 'known-failure-checkpoint'
        """
    ).fetchone()
    assert event is not None
    budget_event_id = int(event["budget_event_id"])
    assert event["outcome"] == ReservationOutcome.FAILED.value
    assert observed_phases == [("prepared", budget_event_id), ("failed", budget_event_id)]
    assert (
        connection.execute(
            "SELECT phase FROM domain_hook_audit WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()[0]
        == "failed"
    )
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )

    def must_not_repeat(_connection: sqlite3.Connection, _budget_event_id: int) -> None:
        pytest.fail("已经结束的失败事件不应重复执行领域检查点")

    SafetyRepository(connection).finish_call(
        "known-failure-checkpoint",
        CompletionOutcome.FAILED,
        failure_checkpoint=must_not_repeat,
        now=now,
    )


def test_failure_checkpoint_error_rolls_back_both_domain_and_ledger(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    _create_domain_hook_audit_table(connection)
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "失败检查点回滚",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)

    def prepare_call(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        hook_connection.execute(
            "INSERT INTO domain_hook_audit(budget_event_id, phase) VALUES (?, 'reserved')",
            (budget_event_id,),
        )

    safety.reserve(
        job.job_id,
        NavigationKind.DETAIL,
        "failure-checkpoint-rollback",
        expected_job_revision=job.revision,
        prepare_call=prepare_call,
        now=now,
    )
    safety.authorize_platform_call("failure-checkpoint-rollback", now=now)

    def broken_checkpoint(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        hook_connection.execute(
            "UPDATE domain_hook_audit SET phase = 'failed' WHERE budget_event_id = ?",
            (budget_event_id,),
        )
        raise RuntimeError("模拟领域失败落盘异常")

    with pytest.raises(RuntimeError, match="模拟领域失败落盘异常"):
        safety.finish_call(
            "failure-checkpoint-rollback",
            CompletionOutcome.FAILED,
            failure_checkpoint=broken_checkpoint,
            now=now,
        )

    event = connection.execute(
        """
        SELECT budget_event_id, outcome FROM budget_event
        WHERE reservation_id = 'failure-checkpoint-rollback'
        """
    ).fetchone()
    assert event is not None
    assert event["outcome"] == ReservationOutcome.PLATFORM_CALLED.value
    assert (
        connection.execute(
            "SELECT phase FROM domain_hook_audit WHERE budget_event_id = ?",
            (event["budget_event_id"],),
        ).fetchone()[0]
        == "reserved"
    )
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        == "failure-checkpoint-rollback"
    )
    assert process_latch.failed is True


@pytest.mark.asyncio
async def test_risk_pause_survives_domain_checkpoint_failure(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    _create_domain_hook_audit_table(connection)
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "风险优先持久化", now=now)
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)

    def prepare_call(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        hook_connection.execute(
            "INSERT INTO domain_hook_audit(budget_event_id, phase) VALUES (?, 'reserved')",
            (budget_event_id,),
        )

    def broken_checkpoint(hook_connection: sqlite3.Connection, budget_event_id: int) -> None:
        hook_connection.execute(
            "UPDATE domain_hook_audit SET phase = 'failed' WHERE budget_event_id = ?",
            (budget_event_id,),
        )
        raise RuntimeError("模拟风险领域检查点失败")

    async def risk_response() -> NavigationResponse[None]:
        return NavigationResponse(value=None, evidence=ResponseEvidence(http_status=403))

    with pytest.raises(SafetyStorageError, match="风险暂停已持久化"):
        await GuardedPlatformNavigator(safety).execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="risk-checkpoint-fallback",
            operation=risk_response,
            prepare_call=prepare_call,
            failure_checkpoint=broken_checkpoint,
            now=now,
        )

    event = connection.execute(
        "SELECT budget_event_id, outcome FROM budget_event WHERE reservation_id = 'risk-checkpoint-fallback'"
    ).fetchone()
    paused_job = ResearchRepository(connection).get_job(job.job_id)
    assert event is not None and event["outcome"] == ReservationOutcome.FAILED.value
    assert (
        connection.execute(
            "SELECT phase FROM domain_hook_audit WHERE budget_event_id = ?",
            (event["budget_event_id"],),
        ).fetchone()[0]
        == "reserved"
    )
    assert connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 1
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )
    assert paused_job is not None and paused_job.state is TaskState.PAUSED_RISK
    assert process_latch.failed is True


@pytest.mark.asyncio
async def test_fenced_timeout_keeps_unknown_call_for_takeover_without_failure_checkpoint(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "持 fencing 超时",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    fence = WorkerLeaseRepository(connection).acquire_or_takeover("safety-timeout-worker", now=now).fence
    failure_event_ids: list[int] = []

    async def timeout_operation() -> NavigationResponse[None]:
        await asyncio.sleep(0.05)
        return NavigationResponse(value=None, evidence=ResponseEvidence())

    def commit_success(_connection: sqlite3.Connection, _value: None) -> None:
        pytest.fail("超时调用不应提交成功检查点")

    def failure_checkpoint(_connection: sqlite3.Connection, budget_event_id: int) -> None:
        failure_event_ids.append(budget_event_id)

    navigator = GuardedPlatformNavigator(
        SafetyRepository(connection),
        fence,
        operation_timeout_seconds=0.01,
        clock=lambda: now,
    )
    with pytest.raises(PlatformNavigationError, match="调用结果未知"):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.DETAIL,
            operation_key="fenced-timeout-unknown",
            operation=timeout_operation,
            commit_success=commit_success,
            failure_checkpoint=failure_checkpoint,
            now=now,
        )

    assert failure_event_ids == []
    assert (
        connection.execute(
            "SELECT outcome FROM budget_event WHERE reservation_id = 'fenced-timeout-unknown'"
        ).fetchone()[0]
        == ReservationOutcome.PLATFORM_CALLED.value
    )
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0]
        == "fenced-timeout-unknown"
    )


@pytest.mark.asyncio
async def test_transport_exception_is_redacted_and_counted_as_failed_call(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(
        connection,
        "传输异常",
        now=now,
        state=TaskState.COLLECTING_DETAILS,
    )
    safety = SafetyRepository(connection)
    navigator = GuardedPlatformNavigator(safety)
    sentinel = "COOKIE_AND_RESPONSE_SECRET"

    async def broken_transport() -> NavigationResponse[None]:
        raise RuntimeError(sentinel)

    with pytest.raises(PlatformNavigationError, match="原始异常已丢弃") as error:
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.DETAIL,
            operation_key="transport-failed",
            operation=broken_transport,
            now=now,
        )
    assert sentinel not in str(error.value)
    row = connection.execute(
        "SELECT outcome, platform_called_at FROM budget_event WHERE reservation_id = 'transport-failed'"
    ).fetchone()
    assert row is not None
    assert str(row["outcome"]) == ReservationOutcome.FAILED.value
    assert row["platform_called_at"] is not None
    assert sentinel not in "\n".join(connection.iterdump())


@pytest.mark.asyncio
async def test_malformed_transport_result_releases_inflight_and_fails_process_closed(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "畸形传输结果", now=now)
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    navigator = GuardedPlatformNavigator(safety)

    async def malformed_transport() -> NavigationResponse[None]:
        return cast(NavigationResponse[None], None)

    with pytest.raises(SafetyStorageError, match="传输证据无效"):
        await navigator.execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key="malformed-transport",
            operation=malformed_transport,
            now=now,
        )

    assert (
        connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'malformed-transport'").fetchone()[
            0
        ]
        == ReservationOutcome.FAILED.value
    )
    assert (
        connection.execute("SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1").fetchone()[0] is None
    )
    next_job = _create_active_job(connection, "畸形后续任务", now=now)
    with pytest.raises(SafetyStorageError, match="当前进程"):
        SafetyRepository(connection, process_latch=process_latch).reserve(
            next_job.job_id,
            NavigationKind.SEARCH,
            "after-malformed",
            expected_job_revision=next_job.revision,
            now=now + timedelta(seconds=31),
        )


def test_naive_times_are_rejected_and_no_risk_clear_api_is_exposed(
    safety_database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = safety_database
    aware_now = datetime(2026, 7, 11, 6, 0, tzinfo=UTC)
    job = _create_active_job(connection, "时区检查", now=aware_now)
    safety = SafetyRepository(connection)
    with pytest.raises(SafetyInputError, match="时区"):
        safety.reserve(
            job.job_id,
            NavigationKind.SEARCH,
            "naive-time",
            expected_job_revision=job.revision,
            now=datetime(2026, 7, 11, 6, 0),
        )
    assert not hasattr(safety, "clear_risk")
    assert not hasattr(safety, "resume_risk")
    assert not hasattr(safety, "clear_login_pause_after_success")


def test_session_owns_playwright_and_only_platform_performs_authorized_page_navigation() -> None:
    source_root = Path(__file__).parents[2] / "src" / "xianyu_shopping_assistant"
    for path in source_root.rglob("*.py"):
        if path.name == "session.py":
            continue
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(not alias.name.startswith("playwright") for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module is None or not node.module.startswith("playwright")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                forbidden = {"reload", "go_back", "open_page"}
                if path.name != "platform.py":
                    forbidden.add("goto")
                assert node.func.attr not in forbidden
