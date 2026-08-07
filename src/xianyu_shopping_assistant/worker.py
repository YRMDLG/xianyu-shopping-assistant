from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Protocol
from uuid import uuid4

from xianyu_shopping_assistant.models import CURRENT_ANALYSIS_VERSION, TaskState
from xianyu_shopping_assistant.repository import JobRecord, QueryProbeRecord, ResearchRepository
from xianyu_shopping_assistant.safety import BudgetWaitingError, PlatformCallBusyError, WorkerLeaseLostError

WORKER_LEASE_TTL: Final = timedelta(seconds=45)
WORKER_HEARTBEAT_INTERVAL: Final = timedelta(seconds=10)
WORKER_RECOVERY_QUARANTINE: Final = timedelta(seconds=240)
_LEASE_NAME: Final = "platform"
_RUNNABLE_STATES: Final = (
    TaskState.QUEUED,
    TaskState.COLLECTING_SEARCH,
    TaskState.COLLECTING_DETAILS,
    TaskState.AWAITING_SHORTLIST,
    TaskState.ENRICHING,
)


class WorkerError(RuntimeError):
    """表示本地 worker 无法安全推进。"""


class WorkerInputError(WorkerError):
    """表示 worker 收到无效的本地输入。"""


class WorkerStorageError(WorkerError):
    """表示 worker 的持久状态缺失、矛盾或无法写入。"""


class WorkerLeaseBusyError(WorkerError):
    """表示另一个未过期 worker 已持有全局租约。"""

    def __init__(self, expires_at: datetime) -> None:
        super().__init__("已有本地 worker 正在运行，请等待当前租约到期。")
        self.expires_at = expires_at


class WorkerActiveOperationError(WorkerError):
    """表示仍有属于当前 worker 的平台操作，不能释放租约。"""


class WorkerRunBusyError(WorkerError):
    """表示同一 ResearchWorker 已在执行另一个步骤。"""


@dataclass(frozen=True, slots=True)
class WorkerFence:
    """跨进程写入时使用的最小租约身份。"""

    owner_id: str
    fencing_token: int

    def __post_init__(self) -> None:
        _validate_owner_id(self.owner_id)
        if self.fencing_token < 1:
            raise WorkerInputError("worker fencing token 必须为正整数。")


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """一次接管事务对遗留平台操作的保守收敛结果。"""

    reserved_cancelled: int = 0
    platform_called_failed: int = 0
    committed_checkpoint_recovered: int = 0
    login_aborted: int = 0
    login_wait_until: datetime | None = None
    quarantine_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class LeaseSnapshot:
    """当前租约的只读时间快照；写权限只由 fence 身份决定。"""

    fence: WorkerFence
    acquired_at: datetime
    heartbeat_at: datetime
    expires_at: datetime
    took_over: bool
    recovery: RecoveryReport


class WaitingJobResumer(Protocol):
    """安全层对预算等待恢复提供的最小接口。"""

    def resume_waiting_job(
        self,
        job_id: str,
        *,
        expected_revision: int,
        worker_fence: WorkerFence,
        now: datetime | None = None,
    ) -> object: ...


class WorkerStepRunner(Protocol):
    """后续采集阶段注入的单步执行器；now 仅用于本地检查点，不得作为网络安全时钟。"""

    async def run_step(
        self,
        job: JobRecord,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> None: ...


class QueryPreviewRunner(Protocol):
    """由唯一 worker fence 驱动关键词第一页预览的窄端口。"""

    async def run_query_probe(
        self,
        draft_id: str,
        keyword: str,
        *,
        worker_fence: WorkerFence,
        now: datetime,
    ) -> QueryProbeRecord: ...


class _CompletableTask(Protocol):
    def done(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class _PendingQueryProbe:
    draft_id: str
    keyword: str
    result: asyncio.Future[QueryProbeRecord]


class WorkerRunAction(StrEnum):
    """一次 run_once 实际完成的唯一动作。"""

    IDLE = "idle"
    RESUMED_WAITING = "resumed_waiting"
    STARTED_JOB = "started_job"
    RAN_STEP = "ran_step"
    RAN_QUERY_PROBE = "ran_query_probe"
    SKIPPED_CHANGED_JOB = "skipped_changed_job"


@dataclass(frozen=True, slots=True)
class WorkerRunResult:
    """一次单步调度的本地结果。"""

    action: WorkerRunAction
    job_id: str | None
    state: TaskState | None
    next_wake_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RuntimeGateDecision:
    """worker 每个步骤前读取的持久暂停与隔离决策。"""

    can_run: bool
    next_wake_at: datetime | None = None


class WorkerLeaseRepository:
    """以 SQLite 立即事务管理单例 worker、fencing 与崩溃接管。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def acquire_or_takeover(
        self,
        owner_id: str,
        *,
        now: datetime | None = None,
    ) -> LeaseSnapshot:
        """取得空闲租约，或在精确到期边界原子接管并收敛遗留调用。"""
        _validate_owner_id(owner_id)
        current_time = _ensure_utc(now)
        expires_at = current_time + WORKER_LEASE_TTL
        with self._transaction():
            row = self._connection.execute(
                "SELECT * FROM worker_lease WHERE lease_name = ?",
                (_LEASE_NAME,),
            ).fetchone()
            if row is None:
                recovery = self._reconcile_runtime_state(
                    previous_fence=None,
                    now=current_time,
                )
                fence = WorkerFence(owner_id=owner_id, fencing_token=1)
                self._connection.execute(
                    """
                    INSERT INTO worker_lease(
                        lease_name, owner_id, acquired_at, heartbeat_at, expires_at,
                        fencing_token
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _LEASE_NAME,
                        owner_id,
                        _format_time(current_time),
                        _format_time(current_time),
                        _format_time(expires_at),
                        fence.fencing_token,
                    ),
                )
                return LeaseSnapshot(
                    fence=fence,
                    acquired_at=current_time,
                    heartbeat_at=current_time,
                    expires_at=expires_at,
                    took_over=False,
                    recovery=recovery,
                )

            stored_owner = str(row["owner_id"])
            stored_token = int(row["fencing_token"])
            stored_expiry = _parse_time(row["expires_at"], "worker 租约到期时间")
            if stored_expiry > current_time:
                raise WorkerLeaseBusyError(stored_expiry)

            previous_fence = WorkerFence(stored_owner, stored_token)
            recovery = self._reconcile_runtime_state(
                previous_fence=previous_fence,
                now=current_time,
            )
            next_token = stored_token + 1
            cursor = self._connection.execute(
                """
                UPDATE worker_lease
                SET owner_id = ?, acquired_at = ?, heartbeat_at = ?, expires_at = ?,
                    fencing_token = ?
                WHERE lease_name = ? AND owner_id = ? AND fencing_token = ?
                  AND expires_at <= ?
                """,
                (
                    owner_id,
                    _format_time(current_time),
                    _format_time(current_time),
                    _format_time(expires_at),
                    next_token,
                    _LEASE_NAME,
                    stored_owner,
                    stored_token,
                    _format_time(current_time),
                ),
            )
            if cursor.rowcount != 1:
                raise WorkerLeaseLostError("worker 租约接管竞争失败，当前执行器必须停止。")
            next_fence = WorkerFence(owner_id, next_token)
            self._transfer_waiting_login_shape_fence(
                previous_fence,
                next_fence=next_fence,
                recovery=recovery,
                now=current_time,
            )
            return LeaseSnapshot(
                fence=next_fence,
                acquired_at=current_time,
                heartbeat_at=current_time,
                expires_at=expires_at,
                took_over=True,
                recovery=recovery,
            )

    def heartbeat(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> LeaseSnapshot:
        """仅为仍有效且完全匹配的租约续期固定 45 秒。"""
        with self._transaction():
            return self.heartbeat_in_transaction(fence, now=now)

    def heartbeat_in_transaction(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> LeaseSnapshot:
        """在调用方的立即事务内原子验证并续租，供受 fence 保护的维护写入使用。"""
        if not self._connection.in_transaction:
            raise WorkerStorageError("worker 事务内心跳要求已有写事务。")
        current_time = _ensure_utc(now)
        expires_at = current_time + WORKER_LEASE_TTL
        row = self._assert_fence_in_transaction(fence, now=current_time)
        cursor = self._connection.execute(
            """
            UPDATE worker_lease
            SET heartbeat_at = ?, expires_at = ?
            WHERE lease_name = ? AND owner_id = ? AND fencing_token = ?
              AND expires_at > ?
            """,
            (
                _format_time(current_time),
                _format_time(expires_at),
                _LEASE_NAME,
                fence.owner_id,
                fence.fencing_token,
                _format_time(current_time),
            ),
        )
        if cursor.rowcount != 1:
            raise WorkerLeaseLostError("worker 心跳未能续租，当前执行器必须停止。")
        return LeaseSnapshot(
            fence=fence,
            acquired_at=_parse_time(row["acquired_at"], "worker 租约取得时间"),
            heartbeat_at=current_time,
            expires_at=expires_at,
            took_over=False,
            recovery=RecoveryReport(),
        )

    def release(self, fence: WorkerFence, *, now: datetime | None = None) -> None:
        """在没有本 worker 活动平台调用时提前到期租约，保留单调 token。"""
        current_time = _ensure_utc(now)
        with self._transaction():
            self._assert_fence_in_transaction(fence, now=current_time)
            active = self._connection.execute(
                """
                SELECT active_operation_id FROM platform_gate
                WHERE singleton_id = 1 AND active_worker_owner_id = ?
                  AND active_fencing_token = ?
                """,
                (fence.owner_id, fence.fencing_token),
            ).fetchone()
            if active is not None:
                raise WorkerActiveOperationError("worker 仍有活动平台调用，不能释放租约。")
            cursor = self._connection.execute(
                """
                UPDATE worker_lease
                SET heartbeat_at = ?, expires_at = ?
                WHERE lease_name = ? AND owner_id = ? AND fencing_token = ?
                  AND expires_at > ?
                """,
                (
                    _format_time(current_time),
                    _format_time(current_time),
                    _LEASE_NAME,
                    fence.owner_id,
                    fence.fencing_token,
                    _format_time(current_time),
                ),
            )
            if cursor.rowcount != 1:
                raise WorkerLeaseLostError("worker 租约已丢失，不能执行释放。")

    def assert_fence(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> LeaseSnapshot:
        """验证 owner、token 与未过期条件，不改变租约时间。"""
        current_time = _ensure_utc(now)
        try:
            row = self._connection.execute(
                "SELECT * FROM worker_lease WHERE lease_name = ?",
                (_LEASE_NAME,),
            ).fetchone()
        except sqlite3.Error:
            raise WorkerStorageError("worker 租约无法读取。") from None
        if row is None or not _row_matches_live_fence(row, fence, current_time):
            raise WorkerLeaseLostError("worker 租约已过期或被接管，当前执行器必须停止。")
        return LeaseSnapshot(
            fence=fence,
            acquired_at=_parse_time(row["acquired_at"], "worker 租约取得时间"),
            heartbeat_at=_parse_time(row["heartbeat_at"], "worker 心跳时间"),
            expires_at=_parse_time(row["expires_at"], "worker 租约到期时间"),
            took_over=False,
            recovery=RecoveryReport(),
        )

    @contextmanager
    def fenced_transaction(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> Generator[None, None, None]:
        """建立一个在写入前原子验证当前 fence 的立即事务。"""
        current_time = _ensure_utc(now)
        with self._transaction():
            self._assert_fence_in_transaction(fence, now=current_time)
            yield

    def prepare_run(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> RuntimeGateDecision:
        """在同一事务中复核租约，并处理扫码过期与持久隔离。"""
        current_time = _ensure_utc(now)
        with self._transaction():
            self._assert_fence_in_transaction(fence, now=current_time)
            risk = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
            gate = self._connection.execute("SELECT * FROM platform_gate WHERE singleton_id = 1").fetchone()
            if risk is None or gate is None:
                raise WorkerStorageError("安全闸门缺失，worker 已停止调度。")
            if gate["active_operation_kind"] == "login":
                report = self._recover_or_wait_login(gate, now=current_time)
                wake_at = report.login_wait_until or report.quarantine_until
                return RuntimeGateDecision(can_run=False, next_wake_at=wake_at)
            if bool(risk["paused"]) or bool(gate["login_paused"]):
                return RuntimeGateDecision(can_run=False)
            if gate["active_operation_id"] is not None:
                raise WorkerStorageError("worker 开始新步骤前仍有活动研究调用。")
            quarantine_until = _parse_optional_time(
                gate["quarantine_until"],
                "平台恢复隔离时间",
            )
            if quarantine_until is not None and current_time < quarantine_until:
                return RuntimeGateDecision(can_run=False, next_wake_at=quarantine_until)
            return RuntimeGateDecision(can_run=True)

    def _assert_fence_in_transaction(
        self,
        fence: WorkerFence,
        *,
        now: datetime,
    ) -> sqlite3.Row:
        row = self._connection.execute(
            "SELECT * FROM worker_lease WHERE lease_name = ?",
            (_LEASE_NAME,),
        ).fetchone()
        if row is None or not _row_matches_live_fence(row, fence, now):
            raise WorkerLeaseLostError("worker 租约已过期或被接管，当前执行器必须停止。")
        return row

    def _reconcile_runtime_state(
        self,
        *,
        previous_fence: WorkerFence | None,
        now: datetime,
    ) -> RecoveryReport:
        gate = self._connection.execute("SELECT * FROM platform_gate WHERE singleton_id = 1").fetchone()
        if gate is None:
            raise WorkerStorageError("平台单飞闸门缺失，不能安全接管 worker。")
        inflight = self._connection.execute(
            """
            SELECT * FROM budget_event
            WHERE outcome IN ('reserved', 'platform_called')
            LIMIT 2
            """
        ).fetchall()
        if len(inflight) > 1:
            raise WorkerStorageError("存在多个活动预算事件，不能安全接管 worker。")

        operation_id = gate["active_operation_id"]
        if operation_id is None:
            if inflight:
                raise WorkerStorageError("活动预算事件缺少匹配的平台闸门，已停止接管。")
            return RecoveryReport()

        operation_kind = str(gate["active_operation_kind"])
        if operation_kind == "login":
            if inflight:
                raise WorkerStorageError("登录操作与研究预算事件同时活动，已停止接管。")
            self._assert_login_shape_operation_fence(
                gate,
                previous_fence=previous_fence,
            )
            return self._recover_or_wait_login(gate, now=now)
        if operation_kind not in {"search", "detail", "seller"}:
            raise WorkerStorageError("平台闸门包含未知操作种类，已停止接管。")
        if len(inflight) != 1:
            raise WorkerStorageError("研究平台闸门缺少唯一预算事件，已停止接管。")

        event = inflight[0]
        stored_owner = _optional_text(gate["active_worker_owner_id"])
        stored_token = _optional_int(gate["active_fencing_token"])
        event_owner = _optional_text(event["worker_owner_id"])
        event_token = _optional_int(event["worker_fencing_token"])
        active_job_id = _optional_text(gate["active_job_id"])
        if (
            str(event["reservation_id"]) != str(operation_id)
            or str(event["navigation_kind"]) != operation_kind
            or _optional_text(event["job_id"]) != active_job_id
            or stored_owner is None
            or stored_token is None
            or event_owner != stored_owner
            or event_token != stored_token
        ):
            raise WorkerStorageError("平台闸门与预算事件不一致，已停止接管。")
        if previous_fence is not None and (
            stored_owner != previous_fence.owner_id or stored_token != previous_fence.fencing_token
        ):
            raise WorkerStorageError("活动平台操作不属于过期 worker，已停止接管。")

        phase = str(gate["active_operation_phase"])
        outcome = str(event["outcome"])
        operation_scope = self._resolve_operation_scope(
            int(event["budget_event_id"]),
            operation_kind=operation_kind,
        )
        if (
            phase == "platform_called"
            and outcome == "platform_called"
            and self._has_committed_checkpoint(
                int(event["budget_event_id"]),
                operation_scope=operation_scope,
            )
        ):
            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'completed'
                WHERE budget_event_id = ? AND outcome = 'platform_called'
                """,
                (int(event["budget_event_id"]),),
            )
            self._clear_active_gate(now)
            return RecoveryReport(committed_checkpoint_recovered=1)
        if phase == "reserved" and outcome == "reserved":
            self._finish_recovered_attempt(
                int(event["budget_event_id"]),
                operation_scope=operation_scope,
                called=False,
                now=now,
            )
            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'cancelled_without_call'
                WHERE budget_event_id = ? AND outcome = 'reserved'
                """,
                (int(event["budget_event_id"]),),
            )
            self._clear_active_gate(now)
            return RecoveryReport(reserved_cancelled=1)
        if phase == "platform_called" and outcome == "platform_called":
            self._finish_recovered_attempt(
                int(event["budget_event_id"]),
                operation_scope=operation_scope,
                called=True,
                now=now,
            )
            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'failed'
                WHERE budget_event_id = ? AND outcome = 'platform_called'
                """,
                (int(event["budget_event_id"]),),
            )
            if operation_scope != "query_preview":
                if active_job_id is None:
                    raise WorkerStorageError("已调用的平台操作缺少研究任务，已停止接管。")
                self._mark_called_job_partial(
                    active_job_id,
                    operation_scope=operation_scope,
                    now=now,
                )
            quarantine_until = now + WORKER_RECOVERY_QUARANTINE
            existing_quarantine = _parse_optional_time(
                gate["quarantine_until"],
                "平台恢复隔离时间",
            )
            if existing_quarantine is not None and existing_quarantine > quarantine_until:
                quarantine_until = existing_quarantine
            self._connection.execute(
                """
                UPDATE platform_gate
                SET quarantine_until = ?,
                    quarantine_reason = 'worker_crash_after_platform_call'
                WHERE singleton_id = 1
                """,
                (_format_time(quarantine_until),),
            )
            self._clear_active_gate(now)
            return RecoveryReport(
                platform_called_failed=1,
                quarantine_until=quarantine_until,
            )
        raise WorkerStorageError("平台闸门阶段与预算事件结果不一致，已停止接管。")

    def _assert_login_shape_operation_fence(
        self,
        gate: sqlite3.Row,
        *,
        previous_fence: WorkerFence | None,
    ) -> None:
        """校验复用登录形态的静态资源槽仍属于过期 worker。"""
        stored_owner = _optional_text(gate["active_worker_owner_id"])
        stored_token = _optional_int(gate["active_fencing_token"])
        if stored_owner is None and stored_token is None:
            return
        if (
            stored_owner is None
            or stored_token is None
            or previous_fence is None
            or stored_owner != previous_fence.owner_id
            or stored_token != previous_fence.fencing_token
        ):
            raise WorkerStorageError("静态资源平台闸门不属于过期 worker，已停止接管。")

    def _transfer_waiting_login_shape_fence(
        self,
        previous_fence: WorkerFence,
        *,
        next_fence: WorkerFence,
        recovery: RecoveryReport,
        now: datetime,
    ) -> None:
        """在保守等待期间把静态资源槽转交给当前租约，登录槽保持无 fence。"""
        if recovery.login_wait_until is None:
            return
        gate = self._connection.execute(
            """
            SELECT active_worker_owner_id, active_fencing_token
            FROM platform_gate WHERE singleton_id = 1
            """
        ).fetchone()
        if gate is None:
            raise WorkerStorageError("等待恢复的平台闸门缺失，已停止接管。")
        stored_owner = _optional_text(gate["active_worker_owner_id"])
        stored_token = _optional_int(gate["active_fencing_token"])
        if stored_owner is None and stored_token is None:
            return
        cursor = self._connection.execute(
            """
            UPDATE platform_gate
            SET active_worker_owner_id = ?, active_fencing_token = ?, updated_at = ?
            WHERE singleton_id = 1 AND active_operation_kind = 'login'
              AND active_operation_phase = 'platform_called'
              AND active_worker_owner_id = ? AND active_fencing_token = ?
            """,
            (
                next_fence.owner_id,
                next_fence.fencing_token,
                _format_time(now),
                previous_fence.owner_id,
                previous_fence.fencing_token,
            ),
        )
        if cursor.rowcount != 1:
            raise WorkerStorageError("等待恢复的静态资源平台闸门无法原子转交。")

    def _recover_or_wait_login(
        self,
        gate: sqlite3.Row,
        *,
        now: datetime,
    ) -> RecoveryReport:
        acquired_at = _parse_time(gate["active_acquired_at"], "登录活动取得时间")
        expires_at = acquired_at + WORKER_RECOVERY_QUARANTINE
        if now < expires_at:
            return RecoveryReport(login_wait_until=expires_at)

        timestamp = _format_time(now)
        placeholders = ",".join(
            "?"
            for _ in (
                TaskState.QUEUED,
                TaskState.COLLECTING_SEARCH,
                TaskState.COLLECTING_DETAILS,
                TaskState.WAITING_BUDGET,
                TaskState.AWAITING_SHORTLIST,
                TaskState.ENRICHING,
            )
        )
        pausable_states = (
            TaskState.QUEUED,
            TaskState.COLLECTING_SEARCH,
            TaskState.COLLECTING_DETAILS,
            TaskState.WAITING_BUDGET,
            TaskState.AWAITING_SHORTLIST,
            TaskState.ENRICHING,
        )
        self._connection.execute(
            """
            UPDATE platform_gate
            SET login_paused = 1, reason_code = 'login_operation_interrupted',
                detected_at = ?, cleared_at = NULL, clear_confirmation = NULL,
                updated_at = ?
            WHERE singleton_id = 1
            """,
            (timestamp, timestamp),
        )
        self._connection.execute(
            f"""
            UPDATE research_job
            SET blocked_from_state = CASE
                    WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                END,
                state = 'paused_login',
                pause_reason = '扫码登录进程中断，需要重新明确扫码。',
                resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                END,
                coverage_conclusion = '登录流程中断导致当前覆盖不完整。',
                updated_at = ?, started_at = COALESCE(started_at, ?),
                revision = revision + 1
            WHERE state IN ({placeholders})
            """,
            (timestamp, timestamp, *(state.value for state in pausable_states)),
        )
        quarantine_until = now + WORKER_RECOVERY_QUARANTINE
        existing_quarantine = _parse_optional_time(
            gate["quarantine_until"],
            "平台恢复隔离时间",
        )
        if existing_quarantine is not None and existing_quarantine > quarantine_until:
            quarantine_until = existing_quarantine
        self._connection.execute(
            """
            UPDATE platform_gate
            SET quarantine_until = ?, quarantine_reason = 'login_operation_interrupted'
            WHERE singleton_id = 1
            """,
            (_format_time(quarantine_until),),
        )
        self._clear_active_gate(now)
        return RecoveryReport(
            login_aborted=1,
            quarantine_until=quarantine_until,
        )

    def _resolve_operation_scope(self, budget_event_id: int, *, operation_kind: str) -> str:
        if operation_kind == "search":
            event = self._connection.execute(
                "SELECT job_id FROM budget_event WHERE budget_event_id = ?",
                (budget_event_id,),
            ).fetchone()
            probe_rows = self._connection.execute(
                "SELECT count(*) FROM query_probe WHERE budget_event_id = ?",
                (budget_event_id,),
            ).fetchone()
            if event is None or probe_rows is None:
                raise WorkerStorageError("搜索预算事件缺少恢复身份，已停止接管。")
            probe_count = int(probe_rows[0])
            if event["job_id"] is None:
                if probe_count != 1:
                    raise WorkerStorageError("草稿预览预算必须且只能绑定一个关键词预览，已停止接管。")
                return "query_preview"
            if probe_count != 0:
                raise WorkerStorageError("正式搜索预算不能绑定草稿预览，已停止接管。")
            return "search"
        if operation_kind != "detail":
            return operation_kind
        detail_attempt = self._connection.execute(
            "SELECT 1 FROM detail_attempt WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        refresh_attempt = self._connection.execute(
            "SELECT 1 FROM shortlist_refresh_attempt WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        if (detail_attempt is None) == (refresh_attempt is None):
            raise WorkerStorageError("详情预算事件必须且只能绑定一种详情尝试，已停止接管。")
        return "detail" if detail_attempt is not None else "shortlist_refresh"

    def _has_committed_checkpoint(self, budget_event_id: int, *, operation_scope: str) -> bool:
        if operation_scope == "query_preview":
            row = self._connection.execute(
                """
                SELECT 1 FROM query_probe
                WHERE budget_event_id = ? AND status IN ('accepted', 'rejected')
                  AND content_fingerprint IS NOT NULL AND parsed_snapshot_json IS NOT NULL
                  AND finished_at IS NOT NULL
                LIMIT 1
                """,
                (budget_event_id,),
            ).fetchone()
            return row is not None
        if operation_scope == "detail":
            row = self._connection.execute(
                """
                SELECT 1
                FROM detail_attempt a
                JOIN item_detail d ON d.attempt_id = a.attempt_id
                WHERE a.budget_event_id = ? AND a.status = 'succeeded'
                LIMIT 1
                """,
                (budget_event_id,),
            ).fetchone()
            return row is not None
        if operation_scope == "shortlist_refresh":
            row = self._connection.execute(
                """
                SELECT 1
                FROM shortlist_refresh_attempt a
                JOIN shortlist_refresh_snapshot s
                  ON s.refresh_attempt_id = a.refresh_attempt_id
                WHERE a.budget_event_id = ? AND a.status = 'succeeded'
                LIMIT 1
                """,
                (budget_event_id,),
            ).fetchone()
            return row is not None
        if operation_scope == "seller":
            row = self._connection.execute(
                """
                SELECT 1
                FROM seller_attempt a
                JOIN seller_snapshot s ON s.seller_attempt_id = a.seller_attempt_id
                WHERE a.budget_event_id = ? AND a.status = 'succeeded'
                LIMIT 1
                """,
                (budget_event_id,),
            ).fetchone()
            return row is not None
        return False

    def _finish_recovered_attempt(
        self,
        budget_event_id: int,
        *,
        operation_scope: str,
        called: bool,
        now: datetime,
    ) -> None:
        if operation_scope == "query_preview":
            probe = self._connection.execute(
                """
                SELECT probe.probe_id, probe.draft_id, probe.status, draft.attempt_count
                FROM query_probe probe
                JOIN research_draft draft ON draft.draft_id = probe.draft_id
                WHERE probe.budget_event_id = ?
                """,
                (budget_event_id,),
            ).fetchone()
            if probe is None or str(probe["status"]) != "collecting":
                raise WorkerStorageError("遗留草稿预览缺少可恢复检查点，已停止接管。")
            if not called:
                cursor = self._connection.execute(
                    """
                    UPDATE query_probe SET budget_event_id = NULL
                    WHERE probe_id = ? AND status = 'collecting' AND budget_event_id = ?
                    """,
                    (int(probe["probe_id"]), budget_event_id),
                )
                if cursor.rowcount != 1:
                    raise WorkerStorageError("调用前中断的草稿预览无法释放预算绑定。")
                return
            timestamp = _format_time(now)
            cursor = self._connection.execute(
                """
                UPDATE query_probe
                SET status = 'failed', decision_reason = 'worker_crash_after_platform_call',
                    finished_at = ?
                WHERE probe_id = ? AND status = 'collecting' AND budget_event_id = ?
                """,
                (timestamp, int(probe["probe_id"]), budget_event_id),
            )
            if cursor.rowcount != 1:
                raise WorkerStorageError("调用后中断的草稿预览无法保守失败。")
            next_state = "needs_user_input" if int(probe["attempt_count"]) >= 3 else "draft"
            self._connection.execute(
                "UPDATE research_draft SET state = ?, updated_at = ? WHERE draft_id = ?",
                (next_state, timestamp, str(probe["draft_id"])),
            )
            return
        if operation_scope not in {"detail", "shortlist_refresh", "seller"}:
            return
        if operation_scope == "detail":
            table = "detail_attempt"
        elif operation_scope == "shortlist_refresh":
            table = "shortlist_refresh_attempt"
        else:
            table = "seller_attempt"
        status = "permanent_failure" if called else "cancelled"
        error_code = "worker_crash_after_platform_call" if called else "worker_crash_before_platform_call"
        self._connection.execute(
            f"""
            UPDATE {table}
            SET status = ?, started_at = COALESCE(started_at, reserved_at),
                finished_at = ?, error_code = ?
            WHERE budget_event_id = ? AND status IN ('reserved', 'started')
            """,
            (status, _format_time(now), error_code, budget_event_id),
        )
        if operation_scope == "detail":
            self._connection.execute(
                """
                UPDATE research_item
                SET detail_status = ?
                WHERE (job_id, item_id) IN (
                    SELECT job_id, item_id FROM detail_attempt
                    WHERE budget_event_id = ?
                )
                  AND detail_status != 'not_applicable'
                """,
                ("failed" if called else "pending", budget_event_id),
            )
            return
        if operation_scope == "shortlist_refresh":
            self._connection.execute(
                """
                UPDATE candidate_enrichment
                SET availability_status = ?, updated_at = ?
                WHERE availability_requested = 1
                  AND availability_status IN ('pending', 'collecting')
                  AND (job_id, item_id) IN (
                      SELECT job_id, item_id FROM shortlist_refresh_attempt
                      WHERE budget_event_id = ?
                  )
                """,
                ("failed" if called else "pending", _format_time(now), budget_event_id),
            )
            return
        self._connection.execute(
            """
            UPDATE candidate_enrichment
            SET seller_status = ?, updated_at = ?
            WHERE seller_requested = 1
              AND seller_status IN ('pending', 'collecting')
              AND (job_id, item_id) IN (
                    SELECT d.job_id, d.item_id
                    FROM item_detail d
                    JOIN seller_attempt a
                      ON a.job_id = d.job_id AND a.seller_id = d.seller_id
                    WHERE a.budget_event_id = ?
                )
            """,
            ("failed" if called else "pending", _format_time(now), budget_event_id),
        )

    def _mark_called_job_partial(
        self,
        job_id: str,
        *,
        operation_scope: str,
        now: datetime,
    ) -> None:
        timestamp = _format_time(now)
        if operation_scope in {"detail", "shortlist_refresh"}:
            if operation_scope == "detail":
                note = "详情平台调用后中断，该商品结果未知且禁止自动重放；其余候选继续采集。"
                active_state = TaskState.COLLECTING_DETAILS.value
                failure_message = "详情调用中断后无法保守保留剩余采集任务。"
            else:
                note = "短名单在售刷新调用后中断，该商品结果未知且禁止自动重放；其余短名单继续补证据。"
                active_state = TaskState.ENRICHING.value
                failure_message = "短名单在售刷新中断后无法保守保留剩余补证据任务。"
            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET coverage_state = 'partial',
                    coverage_conclusion = CASE
                        WHEN coverage_conclusion IS NULL OR trim(coverage_conclusion) = '' THEN ?
                        WHEN instr(coverage_conclusion, ?) > 0 THEN coverage_conclusion
                        ELSE coverage_conclusion || '；' || ?
                    END,
                    updated_at = ?, revision = revision + 1
                WHERE job_id = ? AND state = ?
                  AND cancel_requested = 0 AND finished_at IS NULL
                """,
                (note, note, note, timestamp, job_id, active_state),
            )
            if cursor.rowcount != 1:
                cancelled = self._connection.execute(
                    """
                    SELECT 1 FROM research_job
                    WHERE job_id = ? AND state = 'cancelled' AND cancel_requested = 1
                    """,
                    (job_id,),
                ).fetchone()
                if cancelled is not None:
                    return
                raise WorkerStorageError(failure_message)
            return
        if operation_scope == "search":
            self._connection.execute(
                """
                UPDATE query_variant
                SET state = 'partial',
                    coverage_state = CASE
                        WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                    END,
                    stop_reason = 'fetch_error', finished_at = ?, revision = revision + 1
                WHERE job_id = ? AND state IN ('pending', 'collecting')
                """,
                (timestamp, job_id),
            )
        self._connection.execute(
            """
            UPDATE research_job
            SET state = 'partial',
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                END,
                blocked_from_state = NULL, resume_at = NULL, pause_reason = NULL,
                coverage_conclusion = 'worker 在平台调用后中断，结果未知且禁止自动重放。',
                updated_at = ?, finished_at = ?, revision = revision + 1
            WHERE job_id = ?
              AND state NOT IN ('completed', 'partial', 'failed', 'cancelled')
            """,
            (timestamp, timestamp, job_id),
        )

    def _clear_active_gate(self, now: datetime) -> None:
        cursor = self._connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_id = NULL, active_operation_kind = NULL,
                active_operation_phase = NULL, active_job_id = NULL,
                active_acquired_at = NULL, active_called_at = NULL,
                active_worker_owner_id = NULL, active_fencing_token = NULL,
                updated_at = ?
            WHERE singleton_id = 1 AND active_operation_id IS NOT NULL
            """,
            (_format_time(now),),
        )
        if cursor.rowcount != 1:
            raise WorkerStorageError("遗留平台闸门无法原子释放，已停止接管。")

    @contextmanager
    def _transaction(self) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            raise WorkerStorageError("worker 仓库不能嵌套未完成事务。")
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            yield
            self._connection.commit()
        except (WorkerError, WorkerLeaseLostError):
            self._connection.rollback()
            raise
        except sqlite3.Error:
            self._connection.rollback()
            raise WorkerStorageError("worker 状态无法持久化。") from None
        except Exception:
            self._connection.rollback()
            raise


class ResearchWorker:
    """只执行一个持久步骤的本地研究任务调度骨架。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        waiting_resumer: WaitingJobResumer,
        step_runner: WorkerStepRunner,
        *,
        clock: Callable[[], datetime] | None = None,
        heartbeat_interval_seconds: float = WORKER_HEARTBEAT_INTERVAL.total_seconds(),
        startup_maintenance: Callable[[WorkerFence], Coroutine[Any, Any, None]] | None = None,
        preview_runner: QueryPreviewRunner | None = None,
    ) -> None:
        if not 0 < heartbeat_interval_seconds < WORKER_LEASE_TTL.total_seconds():
            raise WorkerInputError("worker 心跳间隔必须大于零且小于租约 TTL。")
        self._connection = connection
        self._leases = WorkerLeaseRepository(connection)
        self._jobs = ResearchRepository(connection)
        self._waiting_resumer = waiting_resumer
        self._step_runner = step_runner
        self._clock = clock or (lambda: datetime.now(UTC))
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._startup_maintenance = startup_maintenance
        self._preview_runner = preview_runner
        self._pending_previews: asyncio.Queue[_PendingQueryProbe] = asyncio.Queue()
        self._blocked_preview: _PendingQueryProbe | None = None
        self._preview_resume_at: datetime | None = None
        self._run_lock = asyncio.Lock()

    async def run_query_probe(self, draft_id: str, keyword: str) -> QueryProbeRecord:
        """把交互式预览交给当前唯一 worker，调用方不直接持有 fence。"""
        if self._preview_runner is None:
            raise WorkerInputError("当前 worker 未配置关键词预览执行器。")
        if not draft_id or not keyword.strip():
            raise WorkerInputError("关键词预览缺少研究草稿或关键词。")
        future = asyncio.get_running_loop().create_future()
        await self._pending_previews.put(
            _PendingQueryProbe(
                draft_id=draft_id,
                keyword=keyword,
                result=future,
            )
        )
        return await future

    async def run_once(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None = None,
    ) -> WorkerRunResult:
        """按等待恢复、任务启动、活动步骤的顺序只推进一次。"""
        if self._run_lock.locked():
            raise WorkerRunBusyError("同一 worker 已在执行持久步骤，禁止并发重入。")
        async with self._run_lock:
            return await self._run_once(fence, now=now)

    async def _run_once(
        self,
        fence: WorkerFence,
        *,
        now: datetime | None,
    ) -> WorkerRunResult:
        current_time = _ensure_utc(self._clock() if now is None else now)
        self._leases.assert_fence(fence, now=current_time)
        gate_decision = self._leases.prepare_run(fence, now=current_time)
        if not gate_decision.can_run:
            return WorkerRunResult(
                action=WorkerRunAction.IDLE,
                job_id=None,
                state=None,
                next_wake_at=gate_decision.next_wake_at,
            )

        preview, preview_wake_at = self._next_pending_preview(current_time)
        if preview_wake_at is not None:
            return WorkerRunResult(
                action=WorkerRunAction.IDLE,
                job_id=None,
                state=None,
                next_wake_at=preview_wake_at,
            )
        if preview is not None:
            try:
                result = await self._run_preview_with_heartbeat(preview, fence=fence, now=current_time)
            except BudgetWaitingError as error:
                self._blocked_preview = preview
                self._preview_resume_at = error.resume_at
                return WorkerRunResult(
                    action=WorkerRunAction.IDLE,
                    job_id=None,
                    state=None,
                    next_wake_at=error.resume_at,
                )
            except asyncio.CancelledError:
                if not preview.result.done():
                    preview.result.set_exception(WorkerInputError("worker 停止时关键词预览尚未完成。"))
                raise
            except Exception as error:
                if not preview.result.done():
                    preview.result.set_exception(error)
            else:
                if not preview.result.done():
                    preview.result.set_result(result)
            return WorkerRunResult(
                action=WorkerRunAction.RAN_QUERY_PROBE,
                job_id=None,
                state=None,
            )

        waiting = self._select_due_waiting(current_time)
        if waiting is not None:
            self._waiting_resumer.resume_waiting_job(
                waiting.job_id,
                expected_revision=waiting.revision,
                worker_fence=fence,
                now=current_time,
            )
            self._leases.assert_fence(fence, now=current_time)
            restored = self._jobs.get_job(waiting.job_id)
            if restored is None or restored.state is TaskState.WAITING_BUDGET:
                raise WorkerStorageError("预算等待恢复未形成可运行检查点。")
            return WorkerRunResult(
                action=WorkerRunAction.RESUMED_WAITING,
                job_id=restored.job_id,
                state=restored.state,
            )

        job = self._select_runnable_job()
        if job is None:
            return WorkerRunResult(
                action=WorkerRunAction.IDLE,
                job_id=None,
                state=None,
                next_wake_at=self._next_waiting_deadline(),
            )
        if job.state is TaskState.QUEUED:
            started = self._start_queued_job(job, fence=fence, now=current_time)
            if started is None:
                return WorkerRunResult(
                    action=WorkerRunAction.SKIPPED_CHANGED_JOB,
                    job_id=job.job_id,
                    state=None,
                )
            return WorkerRunResult(
                action=WorkerRunAction.STARTED_JOB,
                job_id=started.job_id,
                state=started.state,
            )

        heartbeat_time = current_time if now is not None else _ensure_utc(self._clock())
        self._leases.heartbeat(fence, now=heartbeat_time)
        await self._run_step_with_heartbeat(job, fence=fence, now=current_time)
        completion_time = current_time if now is not None else _ensure_utc(self._clock())
        self._leases.assert_fence(fence, now=completion_time)
        updated = self._jobs.get_job(job.job_id)
        return WorkerRunResult(
            action=WorkerRunAction.RAN_STEP,
            job_id=job.job_id,
            state=None if updated is None else updated.state,
        )

    async def run_until_stopped(
        self,
        stop_event: asyncio.Event,
        *,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        """以前台协程维持单例租约；不注册服务，也不创建自启动项。"""
        if poll_interval_seconds <= 0:
            raise WorkerInputError("worker 轮询间隔必须大于零。")
        owner_id = f"worker-{uuid4().hex}"
        lease = await self._acquire_until_stopped(
            owner_id,
            stop_event,
            poll_interval_seconds=poll_interval_seconds,
        )
        if lease is None:
            return
        fence = lease.fence
        try:
            if self._startup_maintenance is not None:
                self._leases.heartbeat(fence, now=_ensure_utc(self._clock()))
                maintenance_completed = await self._run_startup_maintenance_or_stop(
                    fence,
                    stop_event,
                )
                if not maintenance_completed:
                    return
                self._leases.heartbeat(fence, now=_ensure_utc(self._clock()))
            while not stop_event.is_set():
                loop_now = _ensure_utc(self._clock())
                self._leases.heartbeat(fence, now=loop_now)
                try:
                    result = await self._run_once_or_stop(fence, stop_event)
                except PlatformCallBusyError:
                    result = WorkerRunResult(
                        action=WorkerRunAction.IDLE,
                        job_id=None,
                        state=None,
                    )
                if result is None:
                    break
                if stop_event.is_set():
                    break
                delay = min(
                    poll_interval_seconds,
                    self._heartbeat_interval_seconds,
                )
                if result.next_wake_at is not None:
                    seconds_until_wake = max(
                        0.0,
                        (result.next_wake_at - _ensure_utc(self._clock())).total_seconds(),
                    )
                    delay = min(delay, seconds_until_wake)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except TimeoutError:
                    continue
        finally:
            self._fail_pending_previews()
            with suppress(WorkerActiveOperationError, WorkerLeaseLostError):
                self._leases.release(fence, now=_ensure_utc(self._clock()))

    def _next_pending_preview(
        self,
        now: datetime,
    ) -> tuple[_PendingQueryProbe | None, datetime | None]:
        blocked = self._blocked_preview
        if blocked is not None:
            if blocked.result.cancelled():
                self._blocked_preview = None
                self._preview_resume_at = None
            elif self._preview_resume_at is not None and now < self._preview_resume_at:
                return None, self._preview_resume_at
            else:
                self._blocked_preview = None
                self._preview_resume_at = None
                return blocked, None
        while True:
            try:
                pending = self._pending_previews.get_nowait()
            except asyncio.QueueEmpty:
                return None, None
            if not pending.result.cancelled():
                return pending, None

    async def _run_preview_with_heartbeat(
        self,
        pending: _PendingQueryProbe,
        *,
        fence: WorkerFence,
        now: datetime,
    ) -> QueryProbeRecord:
        preview_runner = self._preview_runner
        if preview_runner is None:
            raise WorkerInputError("当前 worker 未配置关键词预览执行器。")
        preview_task = asyncio.create_task(
            preview_runner.run_query_probe(
                pending.draft_id,
                pending.keyword,
                worker_fence=fence,
                now=now,
            )
        )
        heartbeat_task = asyncio.create_task(self._heartbeat_until_done(fence, preview_task))
        try:
            done, _ = await asyncio.wait(
                {preview_task, heartbeat_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if heartbeat_task in done:
                await heartbeat_task
            return await preview_task
        finally:
            for task in (preview_task, heartbeat_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(preview_task, heartbeat_task, return_exceptions=True)

    def _fail_pending_previews(self) -> None:
        blocked = self._blocked_preview
        self._blocked_preview = None
        self._preview_resume_at = None
        if blocked is not None and not blocked.result.done():
            blocked.result.set_exception(WorkerInputError("worker 已停止，关键词预览未执行。"))
        while True:
            try:
                pending = self._pending_previews.get_nowait()
            except asyncio.QueueEmpty:
                return
            if not pending.result.done():
                pending.result.set_exception(WorkerInputError("worker 已停止，关键词预览未执行。"))

    async def _run_startup_maintenance_or_stop(
        self,
        fence: WorkerFence,
        stop_event: asyncio.Event,
    ) -> bool:
        maintenance = self._startup_maintenance
        if maintenance is None:
            return True
        maintenance_task = asyncio.create_task(
            maintenance(fence),
            name="xianyu-startup-maintenance",
        )
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                {maintenance_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if maintenance_task in done:
                await maintenance_task
                return not stop_event.is_set()
            maintenance_task.cancel()
            await asyncio.gather(maintenance_task, return_exceptions=True)
            return False
        finally:
            for task in (maintenance_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(maintenance_task, stop_task, return_exceptions=True)

    async def _acquire_until_stopped(
        self,
        owner_id: str,
        stop_event: asyncio.Event,
        *,
        poll_interval_seconds: float,
    ) -> LeaseSnapshot | None:
        while not stop_event.is_set():
            current_time = _ensure_utc(self._clock())
            try:
                return self._leases.acquire_or_takeover(owner_id, now=current_time)
            except WorkerLeaseBusyError as error:
                delay = min(
                    poll_interval_seconds,
                    max(0.0, (error.expires_at - current_time).total_seconds()),
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except TimeoutError:
                    continue
        return None

    async def _run_once_or_stop(
        self,
        fence: WorkerFence,
        stop_event: asyncio.Event,
    ) -> WorkerRunResult | None:
        run_task = asyncio.create_task(self.run_once(fence))
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                {run_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done and stop_event.is_set() and not run_task.done():
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
                return None
            return await run_task
        finally:
            for task in (run_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(run_task, stop_task, return_exceptions=True)

    async def _run_step_with_heartbeat(
        self,
        job: JobRecord,
        *,
        fence: WorkerFence,
        now: datetime,
    ) -> None:
        step_task = asyncio.create_task(
            self._step_runner.run_step(
                job,
                worker_fence=fence,
                now=now,
            )
        )
        heartbeat_task = asyncio.create_task(self._heartbeat_until_done(fence, step_task))
        try:
            done, _ = await asyncio.wait(
                {step_task, heartbeat_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if heartbeat_task in done:
                await heartbeat_task
            await step_task
        finally:
            for task in (step_task, heartbeat_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(step_task, heartbeat_task, return_exceptions=True)

    async def _heartbeat_until_done(
        self,
        fence: WorkerFence,
        step_task: _CompletableTask,
    ) -> None:
        while not step_task.done():
            await asyncio.sleep(self._heartbeat_interval_seconds)
            if step_task.done():
                return
            self._leases.heartbeat(fence, now=_ensure_utc(self._clock()))

    def _select_due_waiting(self, now: datetime) -> JobRecord | None:
        search_owner = self._select_search_owner()
        if search_owner is not None:
            if (
                search_owner.state is TaskState.WAITING_BUDGET
                and search_owner.resume_at is not None
                and search_owner.resume_at <= now
            ):
                return search_owner
            return None
        row = self._connection.execute(
            """
            SELECT job_id FROM research_job
            WHERE state = 'waiting_budget' AND cancel_requested = 0
              AND resume_at IS NOT NULL AND resume_at <= ?
            ORDER BY resume_at, created_at, job_id
            LIMIT 1
            """,
            (_format_time(now),),
        ).fetchone()
        if row is None:
            return None
        return self._jobs.get_job(str(row["job_id"]))

    def _select_runnable_job(self) -> JobRecord | None:
        search_owner = self._select_search_owner()
        if search_owner is not None:
            return search_owner if search_owner.state is TaskState.COLLECTING_SEARCH else None
        placeholders = ",".join("?" for _ in _RUNNABLE_STATES)
        row = self._connection.execute(
            f"""
            SELECT job_id FROM research_job
            WHERE state IN ({placeholders}) AND cancel_requested = 0
              AND (
                    state != 'awaiting_shortlist'
                    OR analysis_version != ?
                    OR analysis_revision != revision
                  )
            ORDER BY created_at, job_id
            LIMIT 1
            """,
            (*tuple(state.value for state in _RUNNABLE_STATES), CURRENT_ANALYSIS_VERSION),
        ).fetchone()
        if row is None:
            return None
        return self._jobs.get_job(str(row["job_id"]))

    def _select_search_owner(self) -> JobRecord | None:
        row = self._connection.execute(
            """
            SELECT job_id FROM research_job
            WHERE cancel_requested = 0
              AND (
                    state = 'collecting_search'
                    OR (state = 'waiting_budget' AND blocked_from_state = 'collecting_search')
                  )
            ORDER BY COALESCE(started_at, created_at), created_at, job_id
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        return self._jobs.get_job(str(row["job_id"]))

    def _start_queued_job(
        self,
        job: JobRecord,
        *,
        fence: WorkerFence,
        now: datetime,
    ) -> JobRecord | None:
        timestamp = _format_time(now)
        with self._leases.fenced_transaction(fence, now=now):
            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = 'collecting_search', coverage_state = 'collecting',
                    updated_at = ?, started_at = COALESCE(started_at, ?),
                    revision = revision + 1
                WHERE job_id = ? AND state = 'queued' AND revision = ?
                  AND cancel_requested = 0
                """,
                (timestamp, timestamp, job.job_id, job.revision),
            )
            if cursor.rowcount != 1:
                return None
        return self._jobs.get_job(job.job_id)

    def _next_waiting_deadline(self) -> datetime | None:
        row = self._connection.execute(
            """
            SELECT min(resume_at) AS next_resume_at FROM research_job
            WHERE state = 'waiting_budget' AND cancel_requested = 0
              AND resume_at IS NOT NULL
            """
        ).fetchone()
        if row is None:
            return None
        return _parse_optional_time(row["next_resume_at"], "预算等待恢复时间")


def _row_matches_live_fence(
    row: sqlite3.Row,
    fence: WorkerFence,
    now: datetime,
) -> bool:
    return (
        str(row["owner_id"]) == fence.owner_id
        and int(row["fencing_token"]) == fence.fencing_token
        and _parse_time(row["expires_at"], "worker 租约到期时间") > now
    )


def _validate_owner_id(owner_id: str) -> None:
    if not owner_id or len(owner_id) > 128 or owner_id.strip() != owner_id:
        raise WorkerInputError("worker owner ID 必须是 1 到 128 个非空首尾字符。")


def _ensure_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        raise WorkerInputError("worker 时间必须包含时区。")
    return value.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse_time(value: object, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise WorkerStorageError(f"{field_name}缺失或类型无效。")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise WorkerStorageError(f"{field_name}格式无效。") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise WorkerStorageError(f"{field_name}缺少时区。")
    return parsed.astimezone(UTC)


def _parse_optional_time(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    return _parse_time(value, field_name)


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise WorkerStorageError("worker fencing token 类型无效。")
    return value
