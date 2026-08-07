from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.repository import (
    JobRecord,
    QueryProbeRecord,
    ResearchRepository,
    ResearchRequest,
)
from xianyu_shopping_assistant.safety import (
    BudgetWaitingError,
    CompletionOutcome,
    GuardedPlatformNavigator,
    NavigationKind,
    NavigationResponse,
    PlatformCallBusyError,
    PlatformRecoveryWaitingError,
    ProcessSafetyLatch,
    ReservationStatus,
    ReservationUsedError,
    ResponseEvidence,
    RiskKind,
    RiskSignal,
    SafetyRepository,
    SafetyStorageError,
    WorkerLeaseLostError,
)
from xianyu_shopping_assistant.search import (
    ParsedSearchPage,
    apply_search_page_checkpoint,
    parse_search_page,
)
from xianyu_shopping_assistant.storage import initialize_database
from xianyu_shopping_assistant.worker import (
    WORKER_HEARTBEAT_INTERVAL,
    WORKER_LEASE_TTL,
    WORKER_RECOVERY_QUARANTINE,
    RecoveryReport,
    ResearchWorker,
    WorkerFence,
    WorkerLeaseBusyError,
    WorkerLeaseRepository,
    WorkerRunAction,
    WorkerRunBusyError,
    WorkerStorageError,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def database(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    database_path = tmp_path / "worker.sqlite3"
    connection = initialize_database(database_path)
    try:
        yield connection, database_path
    finally:
        connection.close()


class RecordingResumer:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.calls: list[tuple[str, int, WorkerFence, datetime]] = []

    def resume_waiting_job(
        self,
        job_id: str,
        *,
        expected_revision: int,
        worker_fence: WorkerFence,
        now: datetime | None = None,
    ) -> object:
        assert now is not None
        WorkerLeaseRepository(self._connection).assert_fence(worker_fence, now=now)
        cursor = self._connection.execute(
            """
            UPDATE research_job
            SET state = blocked_from_state, blocked_from_state = NULL, resume_at = NULL,
                pause_reason = NULL, updated_at = ?, revision = revision + 1
            WHERE job_id = ? AND state = 'waiting_budget' AND revision = ?
            """,
            (_format_time(now), job_id, expected_revision),
        )
        assert cursor.rowcount == 1
        self.calls.append((job_id, expected_revision, worker_fence, now))
        return object()


class RecordingStepRunner:
    def __init__(self, connection: sqlite3.Connection, *, complete_step: bool = False) -> None:
        self._connection = connection
        self._complete_step = complete_step
        self.calls: list[tuple[str, WorkerFence, datetime]] = []

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        WorkerLeaseRepository(self._connection).assert_fence(worker_fence, now=now)
        self.calls.append((job.job_id, worker_fence, now))
        if self._complete_step:
            if job.state is TaskState.AWAITING_SHORTLIST:
                self._connection.execute(
                    """
                    UPDATE research_job
                    SET analysis_version = ?, analysis_revision = revision
                    WHERE job_id = ? AND state = 'awaiting_shortlist' AND revision = ?
                    """,
                    (CURRENT_ANALYSIS_VERSION, job.job_id, job.revision),
                )
            else:
                ResearchRepository(self._connection).compare_and_set_job_state(
                    job.job_id,
                    expected_state=job.state,
                    expected_revision=job.revision,
                    target_state=TaskState.AWAITING_SHORTLIST,
                    now=now,
                )


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class RecordingPreviewRunner:
    def __init__(self, *, wait_once_until: datetime | None = None) -> None:
        self.wait_once_until = wait_once_until
        self.calls: list[tuple[str, str, WorkerFence, datetime]] = []

    async def run_query_probe(
        self,
        draft_id: str,
        keyword: str,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> QueryProbeRecord:
        self.calls.append((draft_id, keyword, worker_fence, now))
        if self.wait_once_until is not None:
            resume_at = self.wait_once_until
            self.wait_once_until = None
            raise BudgetWaitingError(resume_at)
        return QueryProbeRecord(
            probe_id=1,
            draft_id=draft_id,
            attempt_number=1,
            keyword=keyword,
            status="accepted",
            content_fingerprint="a" * 64,
            raw_item_count=3,
            strong_match_count=3,
            uncertain_count=0,
            conflict_count=0,
            decision_reason="accepted_small_sample",
            source="network_response",
            parsed_snapshot={"items": []},
            started_at=now,
            fetched_at=now,
            finished_at=now,
            promoted_query_id=None,
            promoted_page_id=None,
        )


class BlockingStepRunner:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.calls = 0

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        del job, worker_fence, now
        self.calls += 1
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class BlockingStartupMaintenance:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release = asyncio.Event()
        self.fence: WorkerFence | None = None

    async def __call__(self, fence: WorkerFence) -> None:
        self.fence = fence
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class AuthorizedBlockingStepRunner:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        operation_key: str,
        process_latch: ProcessSafetyLatch,
    ) -> None:
        self._connection = connection
        self._operation_key = operation_key
        self._process_latch = process_latch
        self.authorized = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.transport_calls = 0

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        async def operation() -> NavigationResponse[None]:
            self.transport_calls += 1
            self.authorized.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
            return NavigationResponse(value=None, evidence=ResponseEvidence())

        await GuardedPlatformNavigator(
            SafetyRepository(self._connection, process_latch=self._process_latch),
            worker_fence,
            clock=lambda: now,
        ).execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key=self._operation_key,
            operation=operation,
            commit_success=lambda _connection, _value: None,
            now=now,
        )


class LoginRaceStepRunner:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.busy_observed = asyncio.Event()
        self.continued = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None:
        self.calls += 1
        if self.calls == 1:
            safety = SafetyRepository(self._connection)
            operation_id = "login-race-after-prepare"
            safety.begin_login_call(operation_id, now=now)
            try:
                try:
                    safety.reserve(
                        job.job_id,
                        NavigationKind.SEARCH,
                        "research-loses-login-race",
                        expected_job_revision=job.revision,
                        worker_fence=worker_fence,
                        now=now,
                    )
                except PlatformCallBusyError:
                    self.busy_observed.set()
                    raise
            finally:
                safety.abort_login_call(operation_id)
            raise AssertionError("登录占用平台闸门时，研究预留必须返回忙碌错误。")

        self.continued.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


@pytest.mark.asyncio
async def test_worker_executes_preview_queue_with_its_current_fence(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 8, 8, 1, 0, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("preview-worker", now=now)
    preview_runner = RecordingPreviewRunner()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        RecordingStepRunner(connection),
        preview_runner=preview_runner,
    )

    preview_task = asyncio.create_task(worker.run_query_probe("draft-id", "DDR4 笔记本内存"))
    await asyncio.sleep(0)
    result = await worker.run_once(lease.fence, now=now)
    preview = await asyncio.wait_for(preview_task, timeout=1)

    assert result.action is WorkerRunAction.RAN_QUERY_PROBE
    assert preview.keyword == "DDR4 笔记本内存"
    assert preview_runner.calls == [("draft-id", "DDR4 笔记本内存", lease.fence, now)]


@pytest.mark.asyncio
async def test_worker_keeps_preview_queued_until_budget_resume_at(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 8, 8, 1, 5, tzinfo=UTC)
    resume_at = now + timedelta(seconds=15)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("preview-worker", now=now)
    preview_runner = RecordingPreviewRunner(wait_once_until=resume_at)
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        RecordingStepRunner(connection),
        preview_runner=preview_runner,
    )

    preview_task = asyncio.create_task(worker.run_query_probe("draft-id", "DDR4 笔记本内存"))
    await asyncio.sleep(0)
    waiting = await worker.run_once(lease.fence, now=now)

    assert waiting.action is WorkerRunAction.IDLE
    assert waiting.next_wake_at == resume_at
    assert not preview_task.done()

    early = await worker.run_once(lease.fence, now=now + timedelta(seconds=1))
    assert early.action is WorkerRunAction.IDLE
    assert early.next_wake_at == resume_at
    assert len(preview_runner.calls) == 1

    resumed = await worker.run_once(lease.fence, now=resume_at)
    preview = await asyncio.wait_for(preview_task, timeout=1)

    assert resumed.action is WorkerRunAction.RAN_QUERY_PROBE
    assert preview.status == "accepted"
    assert [call[3] for call in preview_runner.calls] == [now, resume_at]
    assert all(call[2] == lease.fence for call in preview_runner.calls)


def test_lease_is_singleton_and_exact_expiry_takeover_fences_old_owner(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = database
    second_connection = initialize_database(database_path)
    now = datetime(2026, 7, 11, 9, 0, tzinfo=UTC)
    first_repository = WorkerLeaseRepository(connection)
    second_repository = WorkerLeaseRepository(second_connection)
    process_latch = ProcessSafetyLatch()
    try:
        first = first_repository.acquire_or_takeover("worker-a", now=now)
        assert first.fence == WorkerFence("worker-a", 1)
        assert first.expires_at == now + timedelta(seconds=45)
        assert timedelta(seconds=45) == WORKER_LEASE_TTL
        assert timedelta(seconds=10) == WORKER_HEARTBEAT_INTERVAL

        with pytest.raises(WorkerLeaseBusyError) as busy:
            second_repository.acquire_or_takeover("worker-b", now=first.expires_at - timedelta(milliseconds=1))
        assert busy.value.expires_at == first.expires_at

        second = second_repository.acquire_or_takeover("worker-b", now=first.expires_at)
        assert second.took_over is True
        assert second.fence == WorkerFence("worker-b", 2)
        with pytest.raises(WorkerLeaseLostError):
            first_repository.assert_fence(first.fence, now=first.expires_at)
        with pytest.raises(WorkerLeaseLostError):
            first_repository.heartbeat(first.fence, now=first.expires_at)
        with pytest.raises(WorkerLeaseLostError):
            first_repository.release(first.fence, now=first.expires_at)
        assert process_latch.failed is False
    finally:
        second_connection.close()


def test_concurrent_acquire_has_exactly_one_worker_owner(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = database
    now = datetime(2026, 7, 11, 9, 5, tzinfo=UTC)

    def acquire(owner_id: str) -> tuple[str, str, int | None]:
        contender_connection = initialize_database(database_path)
        try:
            try:
                snapshot = WorkerLeaseRepository(contender_connection).acquire_or_takeover(
                    owner_id,
                    now=now,
                )
            except WorkerLeaseBusyError:
                return ("busy", owner_id, None)
            return ("acquired", owner_id, snapshot.fence.fencing_token)
        finally:
            contender_connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(acquire, ("worker-a", "worker-b")))

    assert sorted(result[0] for result in results) == ["acquired", "busy"]
    winner = next(result for result in results if result[0] == "acquired")
    lease_row = connection.execute(
        "SELECT owner_id, fencing_token FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert lease_row is not None
    assert (str(lease_row["owner_id"]), int(lease_row["fencing_token"])) == (
        winner[1],
        1,
    )


def test_concurrent_acquire_with_same_owner_id_still_has_one_winner(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = database
    now = datetime(2026, 7, 11, 9, 7, tzinfo=UTC)
    start_barrier = Barrier(2)

    def acquire(_: int) -> str:
        contender_connection = initialize_database(database_path)
        try:
            start_barrier.wait(timeout=5)
            try:
                WorkerLeaseRepository(contender_connection).acquire_or_takeover(
                    "same-owner",
                    now=now,
                )
            except WorkerLeaseBusyError:
                return "busy"
            return "acquired"
        finally:
            contender_connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(acquire, range(2)))

    assert sorted(results) == ["acquired", "busy"]
    lease_row = connection.execute(
        "SELECT owner_id, fencing_token FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert lease_row is not None
    assert (str(lease_row["owner_id"]), int(lease_row["fencing_token"])) == (
        "same-owner",
        1,
    )


def test_heartbeat_extends_lease_and_release_preserves_monotonic_token(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 10, tzinfo=UTC)
    repository = WorkerLeaseRepository(connection)
    first = repository.acquire_or_takeover("worker-a", now=now)

    heartbeat_at = now + WORKER_HEARTBEAT_INTERVAL
    renewed = repository.heartbeat(first.fence, now=heartbeat_at)
    assert renewed.heartbeat_at == heartbeat_at
    assert renewed.expires_at == heartbeat_at + WORKER_LEASE_TTL
    assert repository.assert_fence(first.fence, now=first.expires_at).expires_at == renewed.expires_at

    release_at = heartbeat_at + timedelta(seconds=1)
    repository.release(first.fence, now=release_at)
    with pytest.raises(WorkerLeaseLostError):
        repository.assert_fence(first.fence, now=release_at)
    second = repository.acquire_or_takeover("worker-b", now=release_at)
    assert second.fence.fencing_token == first.fence.fencing_token + 1


def test_takeover_cancels_reserved_operation_without_consuming_call(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 20, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "预留崩溃", now)
    _insert_platform_operation(
        connection,
        job,
        first.fence,
        operation_id="reserved-before-crash",
        phase="reserved",
        now=now,
    )

    takeover_at = first.expires_at
    second = leases.acquire_or_takeover("worker-b", now=takeover_at)

    assert second.recovery.reserved_cancelled == 1
    assert second.recovery.platform_called_failed == 0
    event = connection.execute(
        "SELECT outcome, platform_called_at FROM budget_event WHERE reservation_id = 'reserved-before-crash'"
    ).fetchone()
    gate = connection.execute(
        "SELECT active_operation_id, quarantine_until FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    assert event is not None and gate is not None
    assert (str(event["outcome"]), event["platform_called_at"]) == (
        "cancelled_without_call",
        None,
    )
    assert gate["active_operation_id"] is None
    assert gate["quarantine_until"] is None
    recovered_job = ResearchRepository(connection).get_job(job.job_id)
    assert recovered_job is not None
    assert recovered_job.state is TaskState.COLLECTING_SEARCH


def test_takeover_never_replays_platform_called_and_persists_quarantine(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 30, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "调用后崩溃", now)
    _insert_platform_operation(
        connection,
        job,
        first.fence,
        operation_id="called-before-crash",
        phase="platform_called",
        now=now,
    )

    takeover_at = first.expires_at
    second = leases.acquire_or_takeover("worker-b", now=takeover_at)

    assert second.recovery.platform_called_failed == 1
    assert second.recovery.quarantine_until == takeover_at + WORKER_RECOVERY_QUARANTINE
    event = connection.execute(
        "SELECT outcome, platform_called_at FROM budget_event WHERE reservation_id = 'called-before-crash'"
    ).fetchone()
    gate = connection.execute(
        """
        SELECT active_operation_id, quarantine_until, quarantine_reason
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    checkpoint = connection.execute(
        "SELECT state, stop_reason FROM query_variant WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    recovered_job = ResearchRepository(connection).get_job(job.job_id)
    assert event is not None and gate is not None and checkpoint is not None
    assert str(event["outcome"]) == "failed"
    assert event["platform_called_at"] == _format_time(now)
    assert gate["active_operation_id"] is None
    assert gate["quarantine_until"] == _format_time(takeover_at + WORKER_RECOVERY_QUARANTINE)
    assert gate["quarantine_reason"] == "worker_crash_after_platform_call"
    assert (str(checkpoint["state"]), str(checkpoint["stop_reason"])) == (
        "partial",
        "fetch_error",
    )
    assert recovered_job is not None
    assert recovered_job.state is TaskState.PARTIAL
    assert "禁止自动重放" in (recovered_job.coverage_conclusion or "")


def test_detail_takeover_fails_only_unknown_item_and_continues_remaining_collection(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 35, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-detail-a", now=now)
    job, budget_event_id = _insert_detail_operation(
        connection,
        first.fence,
        phase="platform_called",
        now=now,
    )

    takeover_at = first.expires_at
    second = leases.acquire_or_takeover("worker-detail-b", now=takeover_at)

    recovered = ResearchRepository(connection).get_job(job.job_id)
    attempt = connection.execute(
        "SELECT status, error_code FROM detail_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    item = connection.execute(
        "SELECT detail_status FROM research_item WHERE job_id = ? AND item_id = 'detail-crash-item'",
        (job.job_id,),
    ).fetchone()
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    gate = connection.execute(
        "SELECT active_operation_id, quarantine_until, quarantine_reason FROM platform_gate"
    ).fetchone()

    assert second.recovery.platform_called_failed == 1
    assert recovered is not None
    assert recovered.state is TaskState.COLLECTING_DETAILS
    assert recovered.coverage_state == "partial"
    assert recovered.finished_at is None
    assert "其余候选继续采集" in (recovered.coverage_conclusion or "")
    assert attempt is not None and tuple(attempt) == (
        "permanent_failure",
        "worker_crash_after_platform_call",
    )
    assert item is not None and str(item["detail_status"]) == "failed"
    assert event is not None and str(event["outcome"]) == "failed"
    assert gate is not None
    assert gate["active_operation_id"] is None
    assert gate["quarantine_until"] == _format_time(takeover_at + WORKER_RECOVERY_QUARANTINE)
    assert gate["quarantine_reason"] == "worker_crash_after_platform_call"


def test_refresh_takeover_requeues_reserved_attempt_without_consuming_call(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 36, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-refresh-reserved-a", now=now)
    job, budget_event_id = _insert_refresh_operation(
        connection,
        first.fence,
        phase="reserved",
        now=now,
    )

    second = leases.acquire_or_takeover("worker-refresh-reserved-b", now=first.expires_at)

    attempt = connection.execute(
        "SELECT status, error_code FROM shortlist_refresh_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    candidate = connection.execute(
        "SELECT availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = 'refresh-crash-item'",
        (job.job_id,),
    ).fetchone()
    event = connection.execute(
        "SELECT outcome, platform_called_at FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    recovered = ResearchRepository(connection).get_job(job.job_id)

    assert second.recovery == RecoveryReport(reserved_cancelled=1)
    assert attempt is not None and tuple(attempt) == (
        "cancelled",
        "worker_crash_before_platform_call",
    )
    assert candidate is not None and str(candidate["availability_status"]) == "pending"
    assert event is not None and tuple(event) == ("cancelled_without_call", None)
    assert recovered is not None and recovered.state is TaskState.ENRICHING
    assert recovered.coverage_state == "collecting"


def test_refresh_takeover_fails_unknown_result_and_continues_remaining_shortlist(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 37, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-refresh-called-a", now=now)
    job, budget_event_id = _insert_refresh_operation(
        connection,
        first.fence,
        phase="platform_called",
        now=now,
    )

    takeover_at = first.expires_at
    second = leases.acquire_or_takeover("worker-refresh-called-b", now=takeover_at)

    attempt = connection.execute(
        "SELECT status, error_code FROM shortlist_refresh_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    candidate = connection.execute(
        "SELECT availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = 'refresh-crash-item'",
        (job.job_id,),
    ).fetchone()
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    gate = connection.execute(
        "SELECT active_operation_id, quarantine_until, quarantine_reason FROM platform_gate"
    ).fetchone()
    recovered = ResearchRepository(connection).get_job(job.job_id)

    assert second.recovery.platform_called_failed == 1
    assert second.recovery.quarantine_until == takeover_at + WORKER_RECOVERY_QUARANTINE
    assert attempt is not None and tuple(attempt) == (
        "permanent_failure",
        "worker_crash_after_platform_call",
    )
    assert candidate is not None and str(candidate["availability_status"]) == "failed"
    assert event is not None and str(event["outcome"]) == "failed"
    assert gate is not None
    assert gate["active_operation_id"] is None
    assert gate["quarantine_until"] == _format_time(takeover_at + WORKER_RECOVERY_QUARANTINE)
    assert gate["quarantine_reason"] == "worker_crash_after_platform_call"
    assert recovered is not None
    assert recovered.state is TaskState.ENRICHING
    assert recovered.coverage_state == "partial"
    assert recovered.finished_at is None
    assert "其余短名单" in (recovered.coverage_conclusion or "")


@pytest.mark.parametrize("operation_scope", ["detail", "shortlist_refresh"])
def test_called_operation_cancelled_from_second_connection_still_converges_on_takeover(
    database: tuple[sqlite3.Connection, Path],
    operation_scope: str,
) -> None:
    connection, database_path = database
    now = datetime(2026, 7, 11, 9, 37, 30, tzinfo=UTC)
    first = WorkerLeaseRepository(connection).acquire_or_takeover(
        f"worker-{operation_scope}-cancelled-a",
        now=now,
    )
    if operation_scope == "detail":
        job, budget_event_id = _insert_detail_operation(
            connection,
            first.fence,
            phase="platform_called",
            now=now,
        )
        attempt_table = "detail_attempt"
    else:
        job, budget_event_id = _insert_refresh_operation(
            connection,
            first.fence,
            phase="platform_called",
            now=now,
        )
        attempt_table = "shortlist_refresh_attempt"

    canceller = initialize_database(database_path)
    try:
        cancelled = ResearchRepository(canceller).cancel_job(
            job.job_id,
            now=now + timedelta(seconds=1),
        )
        assert cancelled.state is TaskState.CANCELLED
        assert cancelled.cancel_requested is True
    finally:
        canceller.close()

    takeover_at = first.expires_at
    second = WorkerLeaseRepository(connection).acquire_or_takeover(
        f"worker-{operation_scope}-cancelled-b",
        now=takeover_at,
    )

    recovered = ResearchRepository(connection).get_job(job.job_id)
    attempt = connection.execute(
        f"SELECT status, error_code FROM {attempt_table} WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    gate = connection.execute(
        "SELECT active_operation_id, quarantine_until, quarantine_reason FROM platform_gate"
    ).fetchone()

    assert second.recovery.platform_called_failed == 1
    assert recovered is not None
    assert recovered.state is TaskState.CANCELLED
    assert recovered.cancel_requested is True
    assert attempt is not None and tuple(attempt) == (
        "permanent_failure",
        "worker_crash_after_platform_call",
    )
    assert event is not None and str(event["outcome"]) == "failed"
    assert gate is not None
    assert gate["active_operation_id"] is None
    assert gate["quarantine_until"] == _format_time(takeover_at + WORKER_RECOVERY_QUARANTINE)
    assert gate["quarantine_reason"] == "worker_crash_after_platform_call"
    if operation_scope == "detail":
        detail = connection.execute(
            "SELECT detail_status FROM research_item WHERE job_id = ? AND item_id = 'detail-crash-item'",
            (job.job_id,),
        ).fetchone()
        assert detail is not None and str(detail["detail_status"]) == "failed"
    else:
        candidate = connection.execute(
            """
            SELECT availability_status FROM candidate_enrichment
            WHERE job_id = ? AND item_id = 'refresh-crash-item'
            """,
            (job.job_id,),
        ).fetchone()
        assert candidate is not None and str(candidate["availability_status"]) == "failed"


def test_refresh_takeover_recovers_committed_snapshot_without_replaying_call(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 38, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-refresh-committed-a", now=now)
    job, budget_event_id = _insert_refresh_operation(
        connection,
        first.fence,
        phase="platform_called",
        now=now,
        committed=True,
    )

    second = leases.acquire_or_takeover("worker-refresh-committed-b", now=first.expires_at)

    attempt = connection.execute(
        "SELECT status, error_code FROM shortlist_refresh_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    candidate = connection.execute(
        "SELECT availability_status FROM candidate_enrichment WHERE job_id = ? AND item_id = 'refresh-crash-item'",
        (job.job_id,),
    ).fetchone()
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    gate = connection.execute("SELECT active_operation_id, quarantine_until FROM platform_gate").fetchone()

    assert second.recovery == RecoveryReport(committed_checkpoint_recovered=1)
    assert attempt is not None and tuple(attempt) == ("succeeded", None)
    assert candidate is not None and str(candidate["availability_status"]) == "succeeded"
    assert event is not None and str(event["outcome"]) == "completed"
    assert gate is not None and tuple(gate) == (None, None)


def test_takeover_fails_closed_when_gate_and_budget_owner_disagree(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 40, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "损坏的 fencing", now)
    _insert_platform_operation(
        connection,
        job,
        first.fence,
        operation_id="mismatched-owner",
        phase="reserved",
        now=now,
    )
    connection.execute("DROP TRIGGER platform_gate_ledger_match_update")
    connection.execute("UPDATE platform_gate SET active_worker_owner_id = 'wrong-worker' WHERE singleton_id = 1")

    with pytest.raises(WorkerStorageError, match="不一致|不属于"):
        leases.acquire_or_takeover("worker-b", now=first.expires_at)

    lease_row = connection.execute(
        "SELECT owner_id, fencing_token FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    event = connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'mismatched-owner'").fetchone()
    assert lease_row is not None and event is not None
    assert (str(lease_row["owner_id"]), int(lease_row["fencing_token"])) == (
        "worker-a",
        1,
    )
    assert str(event["outcome"]) == "reserved"


def test_worker_takeover_does_not_clear_unowned_login_operation(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 9, 50, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = 'visible-login', active_operation_kind = 'login',
            active_operation_phase = 'platform_called', active_job_id = NULL,
            active_acquired_at = ?, active_called_at = ?, updated_at = ?
        WHERE singleton_id = 1
        """,
        (_format_time(now), _format_time(now), _format_time(now)),
    )

    second = leases.acquire_or_takeover("worker-b", now=first.expires_at)

    gate = connection.execute(
        "SELECT active_operation_id, active_operation_kind FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    assert second.took_over is True
    assert second.recovery == RecoveryReport(login_wait_until=now + WORKER_RECOVERY_QUARANTINE)
    assert gate is not None
    assert (str(gate["active_operation_id"]), str(gate["active_operation_kind"])) == (
        "visible-login",
        "login",
    )


@pytest.mark.asyncio
async def test_guarded_navigation_preserves_worker_fence_through_atomic_checkpoint(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 0, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "完整 fencing 调用链", now)
    query = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0]
    page = parse_search_page(
        {
            "data": {
                "resultList": [
                    {
                        "item_id": "fenced-item",
                        "title": "原子提交商品",
                        "price_cents": 159900,
                    }
                ],
                "hasMore": False,
                "nextCursor": None,
                "totalCount": 1,
            }
        },
        None,
        cursor_in=None,
    )
    safety = SafetyRepository(connection)
    operation_id = "fenced-full-chain"

    decision = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        operation_id,
        expected_job_revision=job.revision,
        worker_fence=lease.fence,
        now=now,
    )
    reserved_event = connection.execute(
        """
        SELECT outcome, worker_owner_id, worker_fencing_token
        FROM budget_event WHERE reservation_id = ?
        """,
        (operation_id,),
    ).fetchone()
    reserved_gate = connection.execute(
        """
        SELECT active_operation_phase, active_worker_owner_id, active_fencing_token
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert decision.status is ReservationStatus.GRANTED
    assert reserved_event is not None and reserved_gate is not None
    assert (
        str(reserved_event["outcome"]),
        str(reserved_event["worker_owner_id"]),
        int(reserved_event["worker_fencing_token"]),
    ) == ("reserved", lease.fence.owner_id, lease.fence.fencing_token)
    assert (
        str(reserved_gate["active_operation_phase"]),
        str(reserved_gate["active_worker_owner_id"]),
        int(reserved_gate["active_fencing_token"]),
    ) == ("reserved", lease.fence.owner_id, lease.fence.fencing_token)

    transport_calls = 0

    async def operation() -> NavigationResponse[ParsedSearchPage]:
        nonlocal transport_calls
        transport_calls += 1
        called_event = connection.execute(
            """
            SELECT outcome, worker_owner_id, worker_fencing_token
            FROM budget_event WHERE reservation_id = ?
            """,
            (operation_id,),
        ).fetchone()
        called_gate = connection.execute(
            """
            SELECT active_operation_phase, active_worker_owner_id, active_fencing_token
            FROM platform_gate WHERE singleton_id = 1
            """
        ).fetchone()
        assert called_event is not None and called_gate is not None
        assert (
            str(called_event["outcome"]),
            str(called_event["worker_owner_id"]),
            int(called_event["worker_fencing_token"]),
        ) == ("platform_called", lease.fence.owner_id, lease.fence.fencing_token)
        assert (
            str(called_gate["active_operation_phase"]),
            str(called_gate["active_worker_owner_id"]),
            int(called_gate["active_fencing_token"]),
        ) == ("platform_called", lease.fence.owner_id, lease.fence.fencing_token)
        return NavigationResponse(value=page, evidence=ResponseEvidence())

    def commit_success(
        checkpoint_connection: sqlite3.Connection,
        value: ParsedSearchPage,
    ) -> None:
        apply_search_page_checkpoint(
            checkpoint_connection,
            job_id=job.job_id,
            query_id=query.query_id,
            expected_job_revision=job.revision,
            expected_query_revision=query.revision,
            page=value,
            observed_at=now,
        )

    result = await GuardedPlatformNavigator(
        safety,
        lease.fence,
        clock=lambda: now,
    ).execute(
        job_id=job.job_id,
        expected_job_revision=job.revision,
        kind=NavigationKind.SEARCH,
        operation_key=operation_id,
        operation=operation,
        commit_success=commit_success,
        now=now,
    )

    completed_event = connection.execute(
        """
        SELECT outcome, worker_owner_id, worker_fencing_token
        FROM budget_event WHERE reservation_id = ?
        """,
        (operation_id,),
    ).fetchone()
    completed_gate = connection.execute(
        """
        SELECT active_operation_id, active_worker_owner_id, active_fencing_token
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert result == page
    assert transport_calls == 1
    assert completed_event is not None and completed_gate is not None
    assert (
        str(completed_event["outcome"]),
        str(completed_event["worker_owner_id"]),
        int(completed_event["worker_fencing_token"]),
    ) == ("completed", lease.fence.owner_id, lease.fence.fencing_token)
    assert completed_gate["active_operation_id"] is None
    assert completed_gate["active_worker_owner_id"] is None
    assert completed_gate["active_fencing_token"] is None
    assert (
        connection.execute(
            "SELECT count(*) FROM search_page WHERE query_id = ?",
            (query.query_id,),
        ).fetchone()[0]
        == 1
    )
    assert connection.execute("SELECT count(*) FROM query_item").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM item_snapshot").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM research_item").fetchone()[0] == 1
    committed_query = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0]
    committed_job = ResearchRepository(connection).get_job(job.job_id)
    assert committed_query.revision == query.revision + 1
    assert committed_query.state == "completed"
    assert committed_job is not None
    assert committed_job.revision == job.revision + 1


@pytest.mark.asyncio
async def test_search_checkpoint_failure_rolls_back_domain_data_and_keeps_unknown_call(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 5, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "搜索 checkpoint 故障回滚", now)
    query = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0]
    process_latch = ProcessSafetyLatch()
    safety = SafetyRepository(connection, process_latch=process_latch)
    operation_id = "search-checkpoint-rollback"
    page = parse_search_page(
        {
            "data": {
                "resultList": [
                    {
                        "item_id": "rollback-fenced-item",
                        "title": "不得残留",
                        "price_cents": 10000,
                    }
                ],
                "hasMore": False,
                "nextCursor": None,
                "totalCount": 1,
            }
        },
        None,
        cursor_in=None,
    )
    connection.execute(
        """
        CREATE TRIGGER test_abort_fenced_search_checkpoint
        BEFORE UPDATE OF page_count ON query_variant
        WHEN NEW.page_count > OLD.page_count
        BEGIN
            SELECT RAISE(ABORT, '测试 fenced 搜索回滚');
        END
        """
    )

    async def operation() -> NavigationResponse[ParsedSearchPage]:
        return NavigationResponse(value=page, evidence=ResponseEvidence())

    def commit_success(
        checkpoint_connection: sqlite3.Connection,
        value: ParsedSearchPage,
    ) -> None:
        apply_search_page_checkpoint(
            checkpoint_connection,
            job_id=job.job_id,
            query_id=query.query_id,
            expected_job_revision=job.revision,
            expected_query_revision=query.revision,
            page=value,
            observed_at=now,
        )

    with pytest.raises(SafetyStorageError, match="当前进程已停止平台外呼"):
        await GuardedPlatformNavigator(
            safety,
            lease.fence,
            clock=lambda: now,
        ).execute(
            job_id=job.job_id,
            expected_job_revision=job.revision,
            kind=NavigationKind.SEARCH,
            operation_key=operation_id,
            operation=operation,
            commit_success=commit_success,
            now=now,
        )

    for table in ("search_page", "catalog_item", "item_snapshot", "query_item", "research_item"):
        assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    unchanged_query = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0]
    unchanged_job = ResearchRepository(connection).get_job(job.job_id)
    assert unchanged_query.revision == query.revision
    assert unchanged_job is not None and unchanged_job.revision == job.revision
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = ?",
        (operation_id,),
    ).fetchone()
    gate = connection.execute(
        "SELECT active_operation_id, active_operation_phase FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    assert event is not None and str(event["outcome"]) == "platform_called"
    assert process_latch.failed is True
    assert gate is not None
    assert (str(gate["active_operation_id"]), str(gate["active_operation_phase"])) == (
        operation_id,
        "platform_called",
    )


def test_expired_worker_cannot_authorize_reserved_call_before_takeover(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 10, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "过期前已预留", now)
    safety = SafetyRepository(connection)
    operation_id = "expired-before-authorize"
    safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        operation_id,
        expected_job_revision=job.revision,
        worker_fence=lease.fence,
        now=now,
    )

    with pytest.raises(WorkerLeaseLostError, match="租约"):
        safety.authorize_platform_call(
            operation_id,
            worker_fence=lease.fence,
            now=lease.expires_at,
        )

    event = connection.execute(
        "SELECT outcome, platform_called_at FROM budget_event WHERE reservation_id = ?",
        (operation_id,),
    ).fetchone()
    gate = connection.execute("SELECT active_operation_id, active_operation_phase FROM platform_gate").fetchone()
    assert event is not None and gate is not None
    assert (str(event["outcome"]), event["platform_called_at"]) == ("reserved", None)
    assert (str(gate["active_operation_id"]), str(gate["active_operation_phase"])) == (
        operation_id,
        "reserved",
    )
    lease_row = connection.execute(
        "SELECT owner_id, fencing_token FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert lease_row is not None
    assert (str(lease_row["owner_id"]), int(lease_row["fencing_token"])) == (
        lease.fence.owner_id,
        lease.fence.fencing_token,
    )


def test_taken_over_worker_cannot_commit_checkpoint(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 20, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "接管后禁止旧 checkpoint", now)
    safety = SafetyRepository(connection)
    operation_id = "called-before-fenced-takeover"
    safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        operation_id,
        expected_job_revision=job.revision,
        worker_fence=first.fence,
        now=now,
    )
    safety.authorize_platform_call(
        operation_id,
        worker_fence=first.fence,
        now=now,
    )
    second = leases.acquire_or_takeover("worker-b", now=first.expires_at)
    checkpoint_calls = 0

    def stale_checkpoint(_: sqlite3.Connection) -> None:
        nonlocal checkpoint_calls
        checkpoint_calls += 1

    with pytest.raises(WorkerLeaseLostError, match="租约|fencing"):
        safety.complete_with_checkpoint(
            operation_id,
            stale_checkpoint,
            worker_fence=first.fence,
            now=first.expires_at,
        )

    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = ?",
        (operation_id,),
    ).fetchone()
    gate = connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()
    assert second.recovery.platform_called_failed == 1
    assert checkpoint_calls == 0
    assert event is not None and str(event["outcome"]) == "failed"
    assert gate is not None and gate["active_operation_id"] is None
    assert connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_atomic_checkpoint_restart_does_not_repeat_operation(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = database
    now = datetime(2026, 7, 11, 10, 30, tzinfo=UTC)
    first = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "原子 checkpoint 重启去重", now)
    operation_id = "atomic-checkpoint-once"
    operation_calls = 0

    async def operation() -> NavigationResponse[str]:
        nonlocal operation_calls
        operation_calls += 1
        return NavigationResponse(value="只提交一次", evidence=ResponseEvidence())

    def commit_success(
        checkpoint_connection: sqlite3.Connection,
        value: str,
    ) -> None:
        _insert_search_checkpoint(checkpoint_connection, job, value=value, now=now)

    first_result = await GuardedPlatformNavigator(
        SafetyRepository(connection),
        first.fence,
        clock=lambda: now,
    ).execute(
        job_id=job.job_id,
        expected_job_revision=job.revision,
        kind=NavigationKind.SEARCH,
        operation_key=operation_id,
        operation=operation,
        commit_success=commit_success,
        now=now,
    )
    assert first_result == "只提交一次"

    restarted_connection = initialize_database(database_path)
    try:
        restarted_lease = WorkerLeaseRepository(restarted_connection).acquire_or_takeover(
            "worker-b",
            now=first.expires_at,
        )
        assert restarted_lease.took_over is True
        assert restarted_lease.recovery == RecoveryReport()
        with pytest.raises(ReservationUsedError, match="已经执行"):
            await GuardedPlatformNavigator(
                SafetyRepository(restarted_connection),
                restarted_lease.fence,
                clock=lambda: first.expires_at,
            ).execute(
                job_id=job.job_id,
                expected_job_revision=job.revision,
                kind=NavigationKind.SEARCH,
                operation_key=operation_id,
                operation=operation,
                commit_success=commit_success,
                now=first.expires_at,
            )
        event = restarted_connection.execute(
            "SELECT outcome FROM budget_event WHERE reservation_id = ?",
            (operation_id,),
        ).fetchone()
        gate = restarted_connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()
        assert event is not None and str(event["outcome"]) == "completed"
        assert gate is not None and gate["active_operation_id"] is None
        assert restarted_connection.execute("SELECT count(*) FROM search_page").fetchone()[0] == 1
    finally:
        restarted_connection.close()
    assert operation_calls == 1


def test_quarantine_blocks_research_and_login_until_exact_boundary(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 40, tzinfo=UTC)
    first = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    quarantine_until = now + WORKER_RECOVERY_QUARANTINE
    connection.execute(
        """
        UPDATE platform_gate
        SET quarantine_until = ?, quarantine_reason = 'worker_crash_after_platform_call'
        WHERE singleton_id = 1
        """,
        (_format_time(quarantine_until),),
    )
    job = _create_active_job(connection, "隔离阻止研究", now)
    safety = SafetyRepository(connection)

    waiting = safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "blocked-by-quarantine",
        expected_job_revision=job.revision,
        worker_fence=first.fence,
        now=now,
    )
    with pytest.raises(PlatformRecoveryWaitingError) as login_wait:
        safety.begin_login_call("login-blocked-by-quarantine", now=now)

    assert waiting.status is ReservationStatus.WAITING
    assert waiting.resume_at == quarantine_until
    assert login_wait.value.resume_at == quarantine_until
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    gate = connection.execute(
        "SELECT active_operation_id, quarantine_until, quarantine_reason FROM platform_gate"
    ).fetchone()
    assert gate is not None
    assert gate["active_operation_id"] is None
    assert gate["quarantine_until"] == _format_time(quarantine_until)
    assert gate["quarantine_reason"] == "worker_crash_after_platform_call"

    second = WorkerLeaseRepository(connection).acquire_or_takeover(
        "worker-b",
        now=quarantine_until,
    )
    boundary_job = _create_active_job(connection, "隔离边界允许研究", quarantine_until)
    granted = safety.reserve(
        boundary_job.job_id,
        NavigationKind.SEARCH,
        "allowed-at-quarantine-boundary",
        expected_job_revision=boundary_job.revision,
        worker_fence=second.fence,
        now=quarantine_until,
    )
    assert granted.status is ReservationStatus.GRANTED
    safety.cancel_without_call(
        "allowed-at-quarantine-boundary",
        worker_fence=second.fence,
        now=quarantine_until,
    )
    safety.begin_login_call("login-at-quarantine-boundary", now=quarantine_until)
    safety.abort_login_call("login-at-quarantine-boundary")


def test_expired_login_is_paused_and_quarantined_at_exact_240_second_boundary(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 50, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "登录中断保留风险", now)
    SafetyRepository(connection).begin_login_call("expired-visible-login", now=now)
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'challenge', detected_at = ?, updated_at = ?
        WHERE singleton_id = 1
        """,
        (_format_time(now), _format_time(now)),
    )

    second = leases.acquire_or_takeover("worker-b", now=first.expires_at)
    login_deadline = now + WORKER_RECOVERY_QUARANTINE
    assert second.recovery == RecoveryReport(login_wait_until=login_deadline)
    waiting_gate = connection.execute("SELECT active_operation_id, login_paused FROM platform_gate").fetchone()
    assert waiting_gate is not None
    assert str(waiting_gate["active_operation_id"]) == "expired-visible-login"
    assert int(waiting_gate["login_paused"]) == 0

    third = leases.acquire_or_takeover("worker-c", now=login_deadline)

    assert third.recovery.login_aborted == 1
    assert third.recovery.quarantine_until == login_deadline + WORKER_RECOVERY_QUARANTINE
    gate = connection.execute(
        """
        SELECT login_paused, reason_code, detected_at, cleared_at, clear_confirmation,
               active_operation_id, active_operation_kind, active_operation_phase,
               quarantine_until, quarantine_reason
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    risk = connection.execute("SELECT paused, reason_code, detected_at, cleared_at FROM risk_state").fetchone()
    recovered_job = ResearchRepository(connection).get_job(job.job_id)
    assert gate is not None and risk is not None and recovered_job is not None
    assert (int(gate["login_paused"]), str(gate["reason_code"])) == (
        1,
        "login_operation_interrupted",
    )
    assert gate["detected_at"] == _format_time(login_deadline)
    assert gate["cleared_at"] is None
    assert gate["clear_confirmation"] is None
    assert gate["active_operation_id"] is None
    assert gate["active_operation_kind"] is None
    assert gate["active_operation_phase"] is None
    assert gate["quarantine_until"] == _format_time(login_deadline + WORKER_RECOVERY_QUARANTINE)
    assert gate["quarantine_reason"] == "login_operation_interrupted"
    assert (
        int(risk["paused"]),
        str(risk["reason_code"]),
        str(risk["detected_at"]),
        risk["cleared_at"],
    ) == (1, "challenge", _format_time(now), None)
    assert recovered_job.state is TaskState.PAUSED_LOGIN
    assert recovered_job.blocked_from_state is TaskState.COLLECTING_SEARCH


def test_expired_static_image_slot_recovers_as_login_pause_without_clearing_risk(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 53, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-image-a", now=now)
    collecting = _create_active_job(connection, "图片中断保守恢复", now)
    job = ResearchRepository(connection).compare_and_set_job_state(
        collecting.job_id,
        expected_state=TaskState.COLLECTING_SEARCH,
        expected_revision=collecting.revision,
        target_state=TaskState.ENRICHING,
        coverage_state="partial",
        now=now,
    )
    operation_id = f"image-{job.job_id}-crash"
    SafetyRepository(connection).begin_static_resource_call(
        operation_id,
        job.job_id,
        expected_job_revision=job.revision,
        worker_fence=first.fence,
        now=now,
    )
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'challenge', detected_at = ?, updated_at = ?
        WHERE singleton_id = 1
        """,
        (_format_time(now), _format_time(now)),
    )

    second = leases.acquire_or_takeover("worker-image-b", now=first.expires_at)
    recovery_at = now + WORKER_RECOVERY_QUARANTINE
    assert second.recovery == RecoveryReport(login_wait_until=recovery_at)
    waiting_gate = connection.execute(
        """
        SELECT active_worker_owner_id, active_fencing_token
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    assert waiting_gate is not None
    assert tuple(waiting_gate) == (second.fence.owner_id, second.fence.fencing_token)
    third = leases.acquire_or_takeover("worker-image-c", now=recovery_at)

    recovered = ResearchRepository(connection).get_job(job.job_id)
    gate = connection.execute(
        "SELECT login_paused, reason_code, active_operation_id FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    risk = connection.execute("SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1").fetchone()
    assert third.recovery.login_aborted == 1
    assert recovered is not None and recovered.state is TaskState.PAUSED_LOGIN
    assert recovered.blocked_from_state is TaskState.ENRICHING
    assert gate is not None and (int(gate["login_paused"]), str(gate["reason_code"])) == (
        1,
        "login_operation_interrupted",
    )
    assert gate["active_operation_id"] is None
    assert risk is not None and (int(risk["paused"]), str(risk["reason_code"])) == (1, "challenge")


def test_prepare_run_recovers_expired_active_login_even_when_login_already_paused(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 55, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    lease = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "已暂停但仍活动的登录", now)
    SafetyRepository(connection).begin_login_call("paused-active-login", now=now)
    connection.execute(
        """
        UPDATE platform_gate
        SET login_paused = 1, reason_code = 'login_required',
            detected_at = ?, updated_at = ?
        WHERE singleton_id = 1
        """,
        (_format_time(now), _format_time(now)),
    )
    for seconds in (40, 80, 120, 160, 200):
        leases.heartbeat(lease.fence, now=now + timedelta(seconds=seconds))

    deadline = now + WORKER_RECOVERY_QUARANTINE
    before = leases.prepare_run(
        lease.fence,
        now=deadline - timedelta(milliseconds=1),
    )
    assert before.can_run is False
    assert before.next_wake_at == deadline
    active_before = connection.execute("SELECT active_operation_id, login_paused FROM platform_gate").fetchone()
    assert active_before is not None
    assert (str(active_before["active_operation_id"]), int(active_before["login_paused"])) == (
        "paused-active-login",
        1,
    )

    at_boundary = leases.prepare_run(lease.fence, now=deadline)

    gate = connection.execute(
        """
        SELECT active_operation_id, login_paused, reason_code,
               quarantine_until, quarantine_reason
        FROM platform_gate
        """
    ).fetchone()
    recovered_job = ResearchRepository(connection).get_job(job.job_id)
    assert at_boundary.can_run is False
    assert at_boundary.next_wake_at == deadline + WORKER_RECOVERY_QUARANTINE
    assert gate is not None and recovered_job is not None
    assert gate["active_operation_id"] is None
    assert (int(gate["login_paused"]), str(gate["reason_code"])) == (
        1,
        "login_operation_interrupted",
    )
    assert gate["quarantine_until"] == _format_time(deadline + WORKER_RECOVERY_QUARANTINE)
    assert gate["quarantine_reason"] == "login_operation_interrupted"
    assert recovered_job.state is TaskState.PAUSED_LOGIN
    assert recovered_job.blocked_from_state is TaskState.COLLECTING_SEARCH


def test_takeover_failure_rolls_back_recovery_and_lease_change(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 0, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "接管事务整体回滚", now)
    safety = SafetyRepository(connection)
    operation_id = "rollback-after-recovery"
    safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        operation_id,
        expected_job_revision=job.revision,
        worker_fence=first.fence,
        now=now,
    )
    safety.authorize_platform_call(
        operation_id,
        worker_fence=first.fence,
        now=now,
    )
    connection.execute(
        """
        CREATE TRIGGER fail_final_lease_takeover
        BEFORE UPDATE OF owner_id ON worker_lease
        WHEN NEW.owner_id = 'worker-b'
        BEGIN
            SELECT RAISE(ABORT, '强制接管失败');
        END
        """
    )

    with pytest.raises(WorkerStorageError, match="无法持久化"):
        leases.acquire_or_takeover("worker-b", now=first.expires_at)

    lease_row = connection.execute(
        "SELECT owner_id, fencing_token, expires_at FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = ?",
        (operation_id,),
    ).fetchone()
    gate = connection.execute(
        """
        SELECT active_operation_id, active_operation_phase,
               quarantine_until, quarantine_reason
        FROM platform_gate WHERE singleton_id = 1
        """
    ).fetchone()
    query = connection.execute(
        "SELECT state, coverage_state, stop_reason FROM query_variant WHERE job_id = ?",
        (job.job_id,),
    ).fetchone()
    recovered_job = ResearchRepository(connection).get_job(job.job_id)
    assert lease_row is not None
    assert event is not None and gate is not None and query is not None
    assert recovered_job is not None
    assert (
        str(lease_row["owner_id"]),
        int(lease_row["fencing_token"]),
        str(lease_row["expires_at"]),
    ) == (first.fence.owner_id, first.fence.fencing_token, _format_time(first.expires_at))
    assert str(event["outcome"]) == "platform_called"
    assert (str(gate["active_operation_id"]), str(gate["active_operation_phase"])) == (
        operation_id,
        "platform_called",
    )
    assert gate["quarantine_until"] is None
    assert gate["quarantine_reason"] is None
    assert (
        str(query["state"]),
        str(query["coverage_state"]),
        query["stop_reason"],
    ) == ("pending", "not_started", None)
    assert recovered_job.state is TaskState.COLLECTING_SEARCH
    assert recovered_job.coverage_state == "collecting"


@pytest.mark.asyncio
async def test_long_step_renews_before_start_and_heartbeats_past_old_expiry(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, database_path = database
    now = datetime.now(UTC)
    acquired_at = now - timedelta(seconds=30)
    first = WorkerLeaseRepository(connection).acquire_or_takeover(
        "worker-a",
        now=acquired_at,
    )
    old_expiry = first.expires_at
    _create_active_job(connection, "长步骤心跳", now)
    clock = MutableClock(now)
    runner = BlockingStepRunner()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        clock=clock,
        heartbeat_interval_seconds=0.01,
    )

    run_task = asyncio.create_task(worker.run_once(first.fence))
    try:
        await asyncio.wait_for(runner.started.wait(), timeout=1)
        immediate_row = connection.execute(
            "SELECT heartbeat_at, expires_at FROM worker_lease WHERE lease_name = 'platform'"
        ).fetchone()
        assert immediate_row is not None
        assert immediate_row["heartbeat_at"] == _format_time(now)
        assert immediate_row["expires_at"] == _format_time(now + WORKER_LEASE_TTL)
        assert now + WORKER_LEASE_TTL > old_expiry

        clock.value = old_expiry + timedelta(seconds=1)
        await _wait_for_heartbeat(connection, at_least=clock.value)
        background_row = connection.execute(
            "SELECT heartbeat_at, expires_at FROM worker_lease WHERE lease_name = 'platform'"
        ).fetchone()
        assert background_row is not None
        assert background_row["heartbeat_at"] == _format_time(clock.value)
        assert background_row["expires_at"] == _format_time(clock.value + WORKER_LEASE_TTL)

        contender = initialize_database(database_path)
        try:
            with pytest.raises(WorkerLeaseBusyError):
                WorkerLeaseRepository(contender).acquire_or_takeover(
                    "worker-b",
                    now=old_expiry,
                )
        finally:
            contender.close()
    finally:
        runner.release.set()
        if not run_task.done():
            try:
                await asyncio.wait_for(run_task, timeout=1)
            except BaseException:
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
                raise
    result = await run_task
    assert result.action is WorkerRunAction.RAN_STEP


@pytest.mark.asyncio
async def test_run_once_rejects_reentrant_step(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 10, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    _create_active_job(connection, "拒绝 run_once 重入", now)
    runner = BlockingStepRunner()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        heartbeat_interval_seconds=0.01,
    )

    first_run = asyncio.create_task(worker.run_once(lease.fence, now=now))
    await asyncio.wait_for(runner.started.wait(), timeout=1)
    with pytest.raises(WorkerRunBusyError, match="重入|并发"):
        await worker.run_once(lease.fence, now=now)
    assert runner.calls == 1
    runner.release.set()
    await asyncio.wait_for(first_run, timeout=1)


@pytest.mark.asyncio
async def test_cancelling_run_once_stops_step_and_heartbeat_but_leaves_called_for_takeover(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 20, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    _create_active_job(connection, "直接取消 run_once", now)
    process_latch = ProcessSafetyLatch()
    runner = AuthorizedBlockingStepRunner(
        connection,
        operation_key="cancelled-run-once-call",
        process_latch=process_latch,
    )
    clock = MutableClock(now)
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        clock=clock,
        heartbeat_interval_seconds=0.01,
    )

    run_task = asyncio.create_task(worker.run_once(first.fence, now=now))
    await asyncio.wait_for(runner.authorized.wait(), timeout=1)
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task
    assert runner.cancelled.is_set()
    lease_before_wait = connection.execute(
        "SELECT heartbeat_at, expires_at FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert lease_before_wait is not None
    clock.value = now + timedelta(seconds=10)
    await asyncio.sleep(0.03)
    lease_after_wait = connection.execute(
        "SELECT heartbeat_at, expires_at FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert lease_after_wait is not None
    assert tuple(lease_after_wait) == tuple(lease_before_wait)

    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = 'cancelled-run-once-call'"
    ).fetchone()
    gate = connection.execute("SELECT active_operation_id, active_operation_phase FROM platform_gate").fetchone()
    assert event is not None and gate is not None
    assert str(event["outcome"]) == "platform_called"
    assert (
        str(gate["active_operation_id"]),
        str(gate["active_operation_phase"]),
    ) == ("cancelled-run-once-call", "platform_called")
    assert process_latch.failed is False

    second = leases.acquire_or_takeover("worker-b", now=first.expires_at)
    assert second.recovery.platform_called_failed == 1
    assert runner.transport_calls == 1


@pytest.mark.asyncio
async def test_direct_worker_cancel_cancels_startup_maintenance_before_releasing_lease(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 25, tzinfo=UTC)
    maintenance = BlockingStartupMaintenance()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        RecordingStepRunner(connection),
        clock=lambda: now,
        heartbeat_interval_seconds=0.01,
        startup_maintenance=maintenance,
    )
    stop_event = asyncio.Event()
    serve_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.01))

    await asyncio.wait_for(maintenance.started.wait(), timeout=1)
    serve_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serve_task

    assert maintenance.cancelled.is_set()
    assert maintenance.fence is not None
    await asyncio.sleep(0)
    assert all(task.done() or task.get_name() != "xianyu-startup-maintenance" for task in asyncio.all_tasks())
    lease = connection.execute(
        "SELECT heartbeat_at, expires_at FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert lease is not None
    assert str(lease["heartbeat_at"]) == str(lease["expires_at"])


@pytest.mark.asyncio
async def test_stopping_run_until_stopped_cancels_authorized_step_without_orphan_heartbeat(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 30, tzinfo=UTC)
    _create_active_job(connection, "停止持续 worker", now)
    process_latch = ProcessSafetyLatch()
    runner = AuthorizedBlockingStepRunner(
        connection,
        operation_key="stopped-run-until-call",
        process_latch=process_latch,
    )
    clock = MutableClock(now)
    stop_event = asyncio.Event()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        clock=clock,
        heartbeat_interval_seconds=0.01,
    )

    serve_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.01))
    await asyncio.wait_for(runner.authorized.wait(), timeout=1)
    stop_event.set()
    await asyncio.wait_for(serve_task, timeout=1)
    assert runner.cancelled.is_set()
    lease_before_wait = connection.execute(
        """
        SELECT owner_id, fencing_token, heartbeat_at, expires_at
        FROM worker_lease WHERE lease_name = 'platform'
        """
    ).fetchone()
    assert lease_before_wait is not None
    expiry = _parse_time(str(lease_before_wait["expires_at"]))
    clock.value = expiry - timedelta(seconds=1)
    await asyncio.sleep(0.03)
    lease_after_wait = connection.execute(
        """
        SELECT owner_id, fencing_token, heartbeat_at, expires_at
        FROM worker_lease WHERE lease_name = 'platform'
        """
    ).fetchone()
    assert lease_after_wait is not None
    assert tuple(lease_after_wait) == tuple(lease_before_wait)
    event = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = 'stopped-run-until-call'"
    ).fetchone()
    gate = connection.execute("SELECT active_operation_id, active_operation_phase FROM platform_gate").fetchone()
    assert event is not None and gate is not None
    assert str(event["outcome"]) == "platform_called"
    assert (
        str(gate["active_operation_id"]),
        str(gate["active_operation_phase"]),
    ) == ("stopped-run-until-call", "platform_called")
    assert process_latch.failed is False

    takeover = WorkerLeaseRepository(connection).acquire_or_takeover(
        "worker-after-stop",
        now=expiry,
    )
    assert takeover.recovery.platform_called_failed == 1
    assert runner.transport_calls == 1


@pytest.mark.asyncio
async def test_run_until_stopped_waits_for_old_lease_and_takes_over_at_expiry(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 40, tzinfo=UTC)
    old_lease = WorkerLeaseRepository(connection).acquire_or_takeover(
        "old-worker",
        now=now,
    )
    _create_active_job(connection, "等待旧租约后接管", now)
    clock = MutableClock(now)
    runner = BlockingStepRunner()
    stop_event = asyncio.Event()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        clock=clock,
        heartbeat_interval_seconds=0.01,
    )

    serve_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.01))
    await asyncio.sleep(0)
    assert serve_task.done() is False
    still_old = connection.execute(
        "SELECT owner_id, fencing_token FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert still_old is not None
    assert (str(still_old["owner_id"]), int(still_old["fencing_token"])) == (
        "old-worker",
        old_lease.fence.fencing_token,
    )

    clock.value = old_lease.expires_at
    await asyncio.wait_for(runner.started.wait(), timeout=1)
    taken_over = connection.execute(
        "SELECT owner_id, fencing_token FROM worker_lease WHERE lease_name = 'platform'"
    ).fetchone()
    assert taken_over is not None
    assert str(taken_over["owner_id"]) != "old-worker"
    assert int(taken_over["fencing_token"]) == old_lease.fence.fencing_token + 1

    stop_event.set()
    await asyncio.wait_for(serve_task, timeout=1)
    assert runner.cancelled.is_set()


@pytest.mark.asyncio
async def test_run_until_stopped_stop_interrupts_wait_for_unexpired_lease(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 11, 50, tzinfo=UTC)
    old_lease = WorkerLeaseRepository(connection).acquire_or_takeover(
        "old-worker",
        now=now,
    )
    clock = MutableClock(now)
    runner = BlockingStepRunner()
    stop_event = asyncio.Event()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        clock=clock,
        heartbeat_interval_seconds=0.01,
    )

    serve_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=30))
    await asyncio.sleep(0)
    assert serve_task.done() is False
    stop_event.set()
    await asyncio.wait_for(serve_task, timeout=1)

    lease_row = connection.execute(
        """
        SELECT owner_id, fencing_token, heartbeat_at, expires_at
        FROM worker_lease WHERE lease_name = 'platform'
        """
    ).fetchone()
    assert lease_row is not None
    assert (
        str(lease_row["owner_id"]),
        int(lease_row["fencing_token"]),
        str(lease_row["heartbeat_at"]),
        str(lease_row["expires_at"]),
    ) == (
        "old-worker",
        old_lease.fence.fencing_token,
        _format_time(now),
        _format_time(old_lease.expires_at),
    )
    assert runner.calls == 0


def test_stale_worker_mutations_cannot_touch_new_owner_slot_or_trip_latch(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    takeover_at = first.expires_at
    second = leases.acquire_or_takeover("worker-b", now=takeover_at)
    job = _create_active_job(connection, "新 owner 活动槽", takeover_at)
    process_latch = ProcessSafetyLatch()
    stale_safety = SafetyRepository(connection, process_latch=process_latch)
    current_safety = SafetyRepository(connection, process_latch=process_latch)

    current_safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "new-owner-reserved",
        expected_job_revision=job.revision,
        worker_fence=second.fence,
        now=takeover_at,
    )
    with pytest.raises(WorkerLeaseLostError):
        stale_safety.cancel_without_call(
            "new-owner-reserved",
            worker_fence=first.fence,
            now=takeover_at,
        )
    reserved = connection.execute(
        "SELECT outcome FROM budget_event WHERE reservation_id = 'new-owner-reserved'"
    ).fetchone()
    assert reserved is not None and str(reserved["outcome"]) == "reserved"
    current_safety.cancel_without_call(
        "new-owner-reserved",
        worker_fence=second.fence,
        now=takeover_at,
    )

    current_safety.reserve(
        job.job_id,
        NavigationKind.SEARCH,
        "new-owner-called",
        expected_job_revision=job.revision,
        worker_fence=second.fence,
        now=takeover_at,
    )
    current_safety.authorize_platform_call(
        "new-owner-called",
        worker_fence=second.fence,
        now=takeover_at,
    )
    with pytest.raises(WorkerLeaseLostError):
        stale_safety.finish_call(
            "new-owner-called",
            CompletionOutcome.FAILED,
            worker_fence=first.fence,
            now=takeover_at,
        )
    with pytest.raises(WorkerLeaseLostError):
        stale_safety.trip_pause(
            job.job_id,
            "new-owner-called",
            NavigationKind.SEARCH,
            RiskSignal(kind=RiskKind.HTTP_429, http_status=429),
            worker_fence=first.fence,
            now=takeover_at,
        )
    with pytest.raises(WorkerLeaseLostError):
        stale_safety.fail_closed_authorized_call(
            "new-owner-called",
            login=False,
            worker_fence=first.fence,
            now=takeover_at,
        )
    with pytest.raises(WorkerLeaseLostError):
        leases.heartbeat(first.fence, now=takeover_at)

    event = connection.execute(
        """
        SELECT outcome, worker_owner_id, worker_fencing_token
        FROM budget_event WHERE reservation_id = 'new-owner-called'
        """
    ).fetchone()
    gate = connection.execute(
        """
        SELECT active_operation_id, active_operation_phase,
               active_worker_owner_id, active_fencing_token
        FROM platform_gate
        """
    ).fetchone()
    assert event is not None and gate is not None
    assert (
        str(event["outcome"]),
        str(event["worker_owner_id"]),
        int(event["worker_fencing_token"]),
    ) == ("platform_called", second.fence.owner_id, second.fence.fencing_token)
    assert (
        str(gate["active_operation_id"]),
        str(gate["active_operation_phase"]),
        str(gate["active_worker_owner_id"]),
        int(gate["active_fencing_token"]),
    ) == (
        "new-owner-called",
        "platform_called",
        second.fence.owner_id,
        second.fence.fencing_token,
    )
    assert connection.execute("SELECT paused FROM risk_state").fetchone()[0] == 0
    assert connection.execute("SELECT count(*) FROM risk_event").fetchone()[0] == 0
    assert process_latch.failed is False

    current_safety.complete_with_checkpoint(
        "new-owner-called",
        lambda _connection: None,
        worker_fence=second.fence,
        now=takeover_at,
    )
    assert (
        connection.execute("SELECT outcome FROM budget_event WHERE reservation_id = 'new-owner-called'").fetchone()[0]
        == "completed"
    )
    assert connection.execute("SELECT active_operation_id FROM platform_gate").fetchone()[0] is None


@pytest.mark.asyncio
async def test_fenced_navigator_uses_advanced_clock_instead_of_stale_step_time(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 12, 10, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    _create_active_job(connection, "旧步骤时间不得续命", now)
    clock = MutableClock(now)
    transport_calls = 0
    checkpoint_calls = 0

    class AdvancingRunner:
        async def run_step(
            self,
            job: JobRecord,
            *,
            worker_fence: WorkerFence,
            now: datetime,
        ) -> None:
            nonlocal transport_calls, checkpoint_calls
            clock.value = now + WORKER_LEASE_TTL + timedelta(seconds=1)

            async def operation() -> NavigationResponse[None]:
                nonlocal transport_calls
                transport_calls += 1
                return NavigationResponse(value=None, evidence=ResponseEvidence())

            def commit_success(_: sqlite3.Connection, _value: None) -> None:
                nonlocal checkpoint_calls
                checkpoint_calls += 1

            await GuardedPlatformNavigator(
                SafetyRepository(connection),
                worker_fence,
                clock=clock,
            ).execute(
                job_id=job.job_id,
                expected_job_revision=job.revision,
                kind=NavigationKind.SEARCH,
                operation_key="advanced-clock-rejects-stale-now",
                operation=operation,
                commit_success=commit_success,
                now=now,
            )

    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        AdvancingRunner(),
        clock=clock,
    )

    with pytest.raises(WorkerLeaseLostError):
        await worker.run_once(lease.fence, now=now)

    assert transport_calls == 0
    assert checkpoint_calls == 0
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
    gate = connection.execute("SELECT active_operation_id, active_operation_kind FROM platform_gate").fetchone()
    assert gate is not None
    assert gate["active_operation_id"] is None
    assert gate["active_operation_kind"] is None


@pytest.mark.asyncio
async def test_run_once_resumes_waiting_only_at_exact_deadline(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 0, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    job = _create_active_job(connection, "精确恢复", now)
    resume_at = now + timedelta(seconds=20)
    _set_waiting(connection, job.job_id, blocked_from=TaskState.COLLECTING_SEARCH, resume_at=resume_at)
    resumer = RecordingResumer(connection)
    runner = RecordingStepRunner(connection)
    worker = ResearchWorker(connection, resumer, runner)

    before = await worker.run_once(lease.fence, now=resume_at - timedelta(milliseconds=1))
    assert before.action is WorkerRunAction.IDLE
    assert before.next_wake_at == resume_at
    assert resumer.calls == []

    at_boundary = await worker.run_once(lease.fence, now=resume_at)
    assert at_boundary.action is WorkerRunAction.RESUMED_WAITING
    assert at_boundary.job_id == job.job_id
    assert at_boundary.state is TaskState.COLLECTING_SEARCH
    assert len(resumer.calls) == 1
    assert runner.calls == []


@pytest.mark.asyncio
async def test_run_once_uses_durable_state_as_single_step_checkpoint(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 10, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    created = (
        ResearchRepository(connection)
        .create_or_reuse_job(
            ResearchRequest(original_keyword="小米7sPRO12+256"),
            now=now,
        )
        .job
    )
    resumer = RecordingResumer(connection)
    runner = RecordingStepRunner(connection, complete_step=True)
    worker = ResearchWorker(connection, resumer, runner)

    started = await worker.run_once(lease.fence, now=now)
    assert started.action is WorkerRunAction.STARTED_JOB
    assert started.job_id == created.job_id
    assert started.state is TaskState.COLLECTING_SEARCH
    assert runner.calls == []

    ran = await worker.run_once(lease.fence, now=now + timedelta(seconds=1))
    assert ran.action is WorkerRunAction.RAN_STEP
    assert ran.state is TaskState.AWAITING_SHORTLIST
    assert len(runner.calls) == 1

    after_restart = ResearchWorker(connection, resumer, runner)
    pre_scored = await after_restart.run_once(lease.fence, now=now + timedelta(seconds=2))
    assert pre_scored.action is WorkerRunAction.RAN_STEP
    assert pre_scored.state is TaskState.AWAITING_SHORTLIST
    assert len(runner.calls) == 2

    idle = await after_restart.run_once(lease.fence, now=now + timedelta(seconds=3))
    assert idle.action is WorkerRunAction.IDLE
    assert len(runner.calls) == 2


@pytest.mark.asyncio
async def test_run_once_ignores_paused_awaiting_terminal_and_cancelled_jobs(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 20, tzinfo=UTC)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    states = (
        TaskState.PAUSED_LOGIN,
        TaskState.PAUSED_RISK,
        TaskState.AWAITING_SHORTLIST,
        TaskState.COMPLETED,
        TaskState.PARTIAL,
        TaskState.FAILED,
        TaskState.CANCELLED,
    )
    for index, state in enumerate(states):
        job = (
            ResearchRepository(connection)
            .create_or_reuse_job(
                ResearchRequest(original_keyword=f"不可运行-{index}"),
                now=now + timedelta(milliseconds=index),
            )
            .job
        )
        _force_non_runnable_state(connection, job.job_id, state=state, now=now)

    cancelled = (
        ResearchRepository(connection)
        .create_or_reuse_job(
            ResearchRequest(original_keyword="本地取消"),
            now=now + timedelta(seconds=1),
        )
        .job
    )
    ResearchRepository(connection).cancel_job(cancelled.job_id, now=now + timedelta(seconds=2))
    resumer = RecordingResumer(connection)
    runner = RecordingStepRunner(connection)
    worker = ResearchWorker(connection, resumer, runner)

    result = await worker.run_once(lease.fence, now=now + timedelta(seconds=3))

    assert result.action is WorkerRunAction.IDLE
    assert resumer.calls == []
    assert runner.calls == []
    assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_run_once_with_stale_fence_stops_before_step_and_does_not_trip_safety_latch(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 10, 30, tzinfo=UTC)
    leases = WorkerLeaseRepository(connection)
    first = leases.acquire_or_takeover("worker-a", now=now)
    _create_active_job(connection, "旧 worker 不得执行", now)
    leases.acquire_or_takeover("worker-b", now=first.expires_at)
    resumer = RecordingResumer(connection)
    runner = RecordingStepRunner(connection)
    worker = ResearchWorker(connection, resumer, runner)
    process_latch = ProcessSafetyLatch()

    with pytest.raises(WorkerLeaseLostError):
        await worker.run_once(first.fence, now=first.expires_at)

    assert resumer.calls == []
    assert runner.calls == []
    assert process_latch.failed is False


@pytest.mark.asyncio
async def test_collecting_search_owner_advances_before_older_runnable_jobs(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 12, 20, tzinfo=UTC)
    repository = ResearchRepository(connection)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    older_created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="较早的详情任务"),
        now=now,
    ).job
    older_details = repository.compare_and_set_job_state(
        older_created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=older_created.revision,
        target_state=TaskState.COLLECTING_DETAILS,
        now=now,
    )
    search_owner = _create_active_job(
        connection,
        "较晚的搜索 owner",
        now + timedelta(seconds=1),
    )
    queued = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="不得启动的排队任务"),
        now=now + timedelta(seconds=2),
    ).job
    runner = RecordingStepRunner(connection)
    worker = ResearchWorker(connection, RecordingResumer(connection), runner)

    result = await worker.run_once(lease.fence, now=now + timedelta(seconds=3))

    assert result.action is WorkerRunAction.RAN_STEP
    assert result.job_id == search_owner.job_id
    assert [call[0] for call in runner.calls] == [search_owner.job_id]
    assert repository.get_job(older_details.job_id) == older_details
    assert repository.get_job(queued.job_id) == queued


@pytest.mark.asyncio
async def test_waiting_search_owner_blocks_other_jobs_until_its_deadline(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 12, 30, tzinfo=UTC)
    repository = ResearchRepository(connection)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    details_created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="不得推进的详情任务"),
        now=now,
    ).job
    details = repository.compare_and_set_job_state(
        details_created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=details_created.revision,
        target_state=TaskState.COLLECTING_DETAILS,
        now=now,
    )
    search_owner = _create_active_job(
        connection,
        "预算等待中的搜索 owner",
        now + timedelta(seconds=1),
    )
    resume_at = now + timedelta(seconds=20)
    _set_waiting(
        connection,
        search_owner.job_id,
        blocked_from=TaskState.COLLECTING_SEARCH,
        resume_at=resume_at,
    )
    queued = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="不得启动的后续任务"),
        now=now + timedelta(seconds=2),
    ).job
    resumer = RecordingResumer(connection)
    runner = RecordingStepRunner(connection)
    worker = ResearchWorker(connection, resumer, runner)

    result = await worker.run_once(lease.fence, now=resume_at - timedelta(milliseconds=1))

    assert result.action is WorkerRunAction.IDLE
    assert result.next_wake_at == resume_at
    assert resumer.calls == []
    assert runner.calls == []
    assert repository.get_job(details.job_id) == details
    assert repository.get_job(queued.job_id) == queued


@pytest.mark.asyncio
async def test_due_waiting_search_owner_resumes_before_earlier_due_other_job(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 12, 40, tzinfo=UTC)
    repository = ResearchRepository(connection)
    lease = WorkerLeaseRepository(connection).acquire_or_takeover("worker-a", now=now)
    details_created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword="更早到期的详情等待任务"),
        now=now,
    ).job
    details = repository.compare_and_set_job_state(
        details_created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=details_created.revision,
        target_state=TaskState.COLLECTING_DETAILS,
        now=now,
    )
    _set_waiting(
        connection,
        details.job_id,
        blocked_from=TaskState.COLLECTING_DETAILS,
        resume_at=now + timedelta(seconds=5),
    )
    search_owner = _create_active_job(
        connection,
        "稍后到期的搜索 owner",
        now + timedelta(seconds=1),
    )
    owner_resume_at = now + timedelta(seconds=10)
    _set_waiting(
        connection,
        search_owner.job_id,
        blocked_from=TaskState.COLLECTING_SEARCH,
        resume_at=owner_resume_at,
    )
    resumer = RecordingResumer(connection)
    runner = RecordingStepRunner(connection)
    worker = ResearchWorker(connection, resumer, runner)

    result = await worker.run_once(lease.fence, now=owner_resume_at)

    assert result.action is WorkerRunAction.RESUMED_WAITING
    assert result.job_id == search_owner.job_id
    assert result.state is TaskState.COLLECTING_SEARCH
    assert [call[0] for call in resumer.calls] == [search_owner.job_id]
    assert runner.calls == []
    waiting_details = repository.get_job(details.job_id)
    assert waiting_details is not None
    assert waiting_details.state is TaskState.WAITING_BUDGET


@pytest.mark.asyncio
async def test_run_until_stopped_survives_login_race_after_prepare_run_and_continues(
    database: tuple[sqlite3.Connection, Path],
) -> None:
    connection, _ = database
    now = datetime(2026, 7, 11, 12, 50, tzinfo=UTC)
    _create_active_job(connection, "登录抢闸门后继续", now)
    runner = LoginRaceStepRunner(connection)
    stop_event = asyncio.Event()
    worker = ResearchWorker(
        connection,
        RecordingResumer(connection),
        runner,
        clock=lambda: now,
        heartbeat_interval_seconds=0.01,
    )

    serve_task = asyncio.create_task(worker.run_until_stopped(stop_event, poll_interval_seconds=0.01))
    try:
        await asyncio.wait_for(runner.busy_observed.wait(), timeout=1)
        await asyncio.wait_for(runner.continued.wait(), timeout=1)
        assert serve_task.done() is False
        assert runner.calls == 2
        assert connection.execute("SELECT count(*) FROM budget_event").fetchone()[0] == 0
        gate = connection.execute("SELECT active_operation_id, active_operation_kind FROM platform_gate").fetchone()
        assert gate is not None
        assert gate["active_operation_id"] is None
        assert gate["active_operation_kind"] is None
    finally:
        stop_event.set()
        await asyncio.wait_for(serve_task, timeout=1)
    assert runner.cancelled.is_set()


def _create_active_job(
    connection: sqlite3.Connection,
    keyword: str,
    now: datetime,
) -> JobRecord:
    repository = ResearchRepository(connection)
    created = repository.create_or_reuse_job(
        ResearchRequest(original_keyword=keyword),
        now=now,
    ).job
    return repository.compare_and_set_job_state(
        created.job_id,
        expected_state=TaskState.QUEUED,
        expected_revision=created.revision,
        target_state=TaskState.COLLECTING_SEARCH,
        coverage_state="collecting",
        now=now,
    )


def _insert_platform_operation(
    connection: sqlite3.Connection,
    job: JobRecord,
    fence: WorkerFence,
    *,
    operation_id: str,
    phase: str,
    now: datetime,
) -> None:
    called_at = _format_time(now) if phase == "platform_called" else None
    connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at,
            outcome, job_revision, worker_owner_id, worker_fencing_token
        ) VALUES (?, ?, 'search', ?, ?, ?, ?, ?, ?)
        """,
        (
            operation_id,
            job.job_id,
            _format_time(now),
            called_at,
            phase,
            job.revision,
            fence.owner_id,
            fence.fencing_token,
        ),
    )
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = ?, active_operation_kind = 'search',
            active_operation_phase = ?, active_job_id = ?, active_acquired_at = ?,
            active_called_at = ?, active_worker_owner_id = ?, active_fencing_token = ?,
            updated_at = ?
        WHERE singleton_id = 1
        """,
        (
            operation_id,
            phase,
            job.job_id,
            _format_time(now),
            called_at,
            fence.owner_id,
            fence.fencing_token,
            _format_time(now),
        ),
    )


def _insert_detail_operation(
    connection: sqlite3.Connection,
    fence: WorkerFence,
    *,
    phase: str,
    now: datetime,
) -> tuple[JobRecord, int]:
    created = _create_active_job(connection, f"详情崩溃-{phase}", now)
    connection.execute(
        "UPDATE research_job SET state = 'collecting_details', revision = revision + 1 WHERE job_id = ?",
        (created.job_id,),
    )
    job = ResearchRepository(connection).get_job(created.job_id)
    assert job is not None
    query_id = int(
        connection.execute(
            "SELECT query_id FROM query_variant WHERE job_id = ? AND position = 1",
            (job.job_id,),
        ).fetchone()[0]
    )
    timestamp = _format_time(now)
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('detail-crash-item', ?, ?)",
        (timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, 'detail-crash-item', ?, 'uncertain', 'pending', ?, ?)
        """,
        (job.job_id, query_id, timestamp, timestamp),
    )
    operation_id = f"detail-{phase}-before-crash"
    called_at = timestamp if phase == "platform_called" else None
    budget_event_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at,
            outcome, job_revision, worker_owner_id, worker_fencing_token
        ) VALUES (?, ?, 'detail', ?, ?, ?, ?, ?, ?)
        """,
        (
            operation_id,
            job.job_id,
            timestamp,
            called_at,
            phase,
            job.revision,
            fence.owner_id,
            fence.fencing_token,
        ),
    ).lastrowid
    assert budget_event_id is not None
    connection.execute(
        """
        INSERT INTO detail_attempt(
            job_id, item_id, budget_event_id, attempt_number, status, reserved_at
        ) VALUES (?, 'detail-crash-item', ?, 1, 'reserved', ?)
        """,
        (job.job_id, budget_event_id, timestamp),
    )
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = ?, active_operation_kind = 'detail',
            active_operation_phase = ?, active_job_id = ?, active_acquired_at = ?,
            active_called_at = ?, active_worker_owner_id = ?, active_fencing_token = ?,
            updated_at = ?
        WHERE singleton_id = 1
        """,
        (
            operation_id,
            phase,
            job.job_id,
            timestamp,
            called_at,
            fence.owner_id,
            fence.fencing_token,
            timestamp,
        ),
    )
    return job, int(budget_event_id)


def _insert_refresh_operation(
    connection: sqlite3.Connection,
    fence: WorkerFence,
    *,
    phase: str,
    now: datetime,
    committed: bool = False,
) -> tuple[JobRecord, int]:
    created = _create_active_job(connection, f"刷新崩溃-{phase}-{committed}", now)
    connection.execute(
        "UPDATE research_job SET state = 'enriching', revision = revision + 1 WHERE job_id = ?",
        (created.job_id,),
    )
    job = ResearchRepository(connection).get_job(created.job_id)
    assert job is not None
    query_id = int(
        connection.execute(
            "SELECT query_id FROM query_variant WHERE job_id = ? AND position = 1",
            (job.job_id,),
        ).fetchone()[0]
    )
    timestamp = _format_time(now)
    connection.execute(
        "INSERT INTO catalog_item(item_id, first_seen_at, last_seen_at) VALUES ('refresh-crash-item', ?, ?)",
        (timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO research_item(
            job_id, item_id, first_query_id, relevance, detail_status,
            first_seen_at, last_seen_at
        ) VALUES (?, 'refresh-crash-item', ?, 'relevant', 'succeeded', ?, ?)
        """,
        (job.job_id, query_id, timestamp, timestamp),
    )
    availability_status = "succeeded" if committed else "collecting"
    connection.execute(
        """
        INSERT INTO candidate_enrichment(
            job_id, item_id, shortlist_rank, seller_requested, image_requested,
            seller_status, image_status, requested_at, updated_at,
            availability_requested, availability_status
        ) VALUES (?, 'refresh-crash-item', 1, 1, 0, 'succeeded', 'not_requested', ?, ?, 1, ?)
        """,
        (job.job_id, timestamp, timestamp, availability_status),
    )
    operation_id = f"refresh-{phase}-{int(committed)}"
    called_at = timestamp if phase == "platform_called" else None
    budget_event_id = connection.execute(
        """
        INSERT INTO budget_event(
            reservation_id, job_id, navigation_kind, reserved_at, platform_called_at,
            outcome, job_revision, worker_owner_id, worker_fencing_token
        ) VALUES (?, ?, 'detail', ?, ?, ?, ?, ?, ?)
        """,
        (
            operation_id,
            job.job_id,
            timestamp,
            called_at,
            phase,
            job.revision,
            fence.owner_id,
            fence.fencing_token,
        ),
    ).lastrowid
    assert budget_event_id is not None
    attempt_status = "succeeded" if committed else "reserved"
    attempt_id = connection.execute(
        """
        INSERT INTO shortlist_refresh_attempt(
            job_id, item_id, budget_event_id, attempt_number, status,
            reserved_at, started_at, finished_at
        ) VALUES (?, 'refresh-crash-item', ?, 1, ?, ?, ?, ?)
        """,
        (
            job.job_id,
            budget_event_id,
            attempt_status,
            timestamp,
            timestamp if committed else None,
            timestamp if committed else None,
        ),
    ).lastrowid
    assert attempt_id is not None
    if committed:
        connection.execute(
            """
            INSERT INTO shortlist_refresh_snapshot(
                refresh_attempt_id, job_id, item_id, availability_status,
                checked_at, title, price_cents, source, refresh_snapshot_json
            ) VALUES (?, ?, 'refresh-crash-item', 'available', ?, '已提交刷新', 230000,
                      'network_response', '{"availability_status":"available"}')
            """,
            (attempt_id, job.job_id, timestamp),
        )
    connection.execute(
        """
        UPDATE platform_gate
        SET active_operation_id = ?, active_operation_kind = 'detail',
            active_operation_phase = ?, active_job_id = ?, active_acquired_at = ?,
            active_called_at = ?, active_worker_owner_id = ?, active_fencing_token = ?,
            updated_at = ?
        WHERE singleton_id = 1
        """,
        (
            operation_id,
            phase,
            job.job_id,
            timestamp,
            called_at,
            fence.owner_id,
            fence.fencing_token,
            timestamp,
        ),
    )
    return job, int(budget_event_id)


def _set_waiting(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    blocked_from: TaskState,
    resume_at: datetime,
) -> None:
    connection.execute(
        """
        UPDATE research_job
        SET state = 'waiting_budget', blocked_from_state = ?, resume_at = ?,
            pause_reason = '达到固定安全等待窗口', revision = revision + 1
        WHERE job_id = ?
        """,
        (blocked_from.value, _format_time(resume_at), job_id),
    )


def _force_non_runnable_state(
    connection: sqlite3.Connection,
    job_id: str,
    *,
    state: TaskState,
    now: datetime,
) -> None:
    blocked_from = None
    finished_at = None
    cancel_requested = 0
    if state in {TaskState.PAUSED_LOGIN, TaskState.PAUSED_RISK}:
        blocked_from = TaskState.QUEUED.value
    if state in {
        TaskState.COMPLETED,
        TaskState.PARTIAL,
        TaskState.FAILED,
        TaskState.CANCELLED,
    }:
        finished_at = _format_time(now)
    if state is TaskState.CANCELLED:
        cancel_requested = 1
    connection.execute(
        """
        UPDATE research_job
        SET state = ?, blocked_from_state = ?, finished_at = ?, cancel_requested = ?,
            updated_at = ?, revision = revision + 1
        WHERE job_id = ?
        """,
        (
            state.value,
            blocked_from,
            finished_at,
            cancel_requested,
            _format_time(now),
            job_id,
        ),
    )
    if state is TaskState.AWAITING_SHORTLIST:
        connection.execute(
            """
            UPDATE research_job
            SET analysis_version = ?, analysis_revision = revision
            WHERE job_id = ?
            """,
            (CURRENT_ANALYSIS_VERSION, job_id),
        )


def _insert_search_checkpoint(
    connection: sqlite3.Connection,
    job: JobRecord,
    *,
    value: str,
    now: datetime,
) -> None:
    query = ResearchRepository(connection).get_query_checkpoints(job.job_id)[0]
    connection.execute(
        """
        INSERT INTO search_page(
            query_id, page_number, content_fingerprint, raw_item_count,
            new_item_count, source, parsed_snapshot_json, fetched_at
        ) VALUES (?, 1, ?, 1, 1, 'network_response', ?, ?)
        """,
        (
            query.query_id,
            "a" * 64,
            json.dumps({"value": value}, ensure_ascii=False, separators=(",", ":")),
            _format_time(now),
        ),
    )


async def _wait_for_heartbeat(
    connection: sqlite3.Connection,
    *,
    at_least: datetime,
) -> None:
    persisted_threshold = _parse_time(_format_time(at_least))

    async def wait_until_visible() -> None:
        while True:
            row = connection.execute("SELECT heartbeat_at FROM worker_lease WHERE lease_name = 'platform'").fetchone()
            if row is not None and _parse_time(str(row["heartbeat_at"])) >= persisted_threshold:
                return
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_until_visible(), timeout=1)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")
