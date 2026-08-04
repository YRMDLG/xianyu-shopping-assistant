from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from threading import Event
from typing import Final, Protocol, cast
from urllib.parse import urlsplit

from xianyu_shopping_assistant.config import DEFAULT_SAFETY_POLICY, NavigationPolicy
from xianyu_shopping_assistant.models import TaskState

_TWO_HOURS: Final = timedelta(hours=2)
_ROLLING_DAY: Final = timedelta(hours=24)
_RESERVATION_TTL: Final = timedelta(minutes=5)
RESEARCH_TRANSPORT_TIMEOUT_SECONDS: Final = 120.0
_RESERVATION_ID_MAX_LENGTH: Final = 128
_LOGIN_OPERATION_KIND: Final = "login"
_STATIC_RESOURCE_OPERATION_KIND: Final = _LOGIN_OPERATION_KIND
_ACTIVE_PLATFORM_STATES: Final = frozenset(
    {
        TaskState.QUEUED,
        TaskState.COLLECTING_SEARCH,
        TaskState.COLLECTING_DETAILS,
        TaskState.AWAITING_SHORTLIST,
        TaskState.ENRICHING,
    }
)
_PAUSABLE_PLATFORM_STATES: Final = _ACTIVE_PLATFORM_STATES | {TaskState.WAITING_BUDGET}
_TERMINAL_STATES: Final = frozenset(
    {
        TaskState.COMPLETED,
        TaskState.PARTIAL,
        TaskState.FAILED,
        TaskState.CANCELLED,
    }
)


class SafetyError(RuntimeError):
    """表示预算、暂停或平台外呼状态不允许继续。"""


class WorkerLeaseLostError(SafetyError):
    """表示 worker 已失去持久租约，旧执行者必须立即停止。"""


class WorkerFenceIdentity(Protocol):
    """安全闸门只依赖的最小 worker fencing 身份。"""

    @property
    def owner_id(self) -> str:
        """返回当前 worker 的稳定进程身份。"""
        ...

    @property
    def fencing_token(self) -> int:
        """返回本次租约持有期的单调 fencing token。"""
        ...


class SafetyStorageError(SafetyError):
    """表示安全状态无法可靠持久化，当前进程必须失败关闭。"""


class SafetyInputError(SafetyError):
    """表示安全组件收到无效的本地输入。"""


class SafePlatformOperationError(RuntimeError):
    """表示平台适配器已经脱敏、允许原样返回的本地错误。"""


class RiskPausedError(SafetyError):
    """表示真正平台风控已经持久触发，只能由 doctor 恢复。"""


class LoginPausedError(SafetyError):
    """表示登录态失效，需要用户明确扫码恢复。"""


class PlatformCallBusyError(SafetyError):
    """表示已有一个全局平台调用处于预留或执行阶段。"""


class ReservationUsedError(SafetyError):
    """表示幂等操作键已经执行或取消，不能再次产生平台调用。"""


class TaskNavigationLimitError(SafetyError):
    """表示当前任务已经达到不可自动恢复的导航硬上限。"""


class PlatformNavigationError(SafetyError):
    """表示平台导航异常已经安全记账，但不会暴露原始异常。"""


class BudgetWaitingError(SafetyError):
    """表示固定滚动预算或节奏要求尚未到期。"""

    def __init__(self, resume_at: datetime) -> None:
        super().__init__("已达到安全等待窗口，任务将在预算到期后恢复。")
        self.resume_at = resume_at


class PlatformRecoveryWaitingError(SafetyError):
    """表示崩溃恢复隔离期尚未结束，任何平台外呼都必须等待。"""

    def __init__(self, resume_at: datetime) -> None:
        super().__init__("平台调用仍处于崩溃恢复隔离期，请等待隔离结束。")
        self.resume_at = resume_at


class ProcessSafetyLatch:
    """进程内所有仓库实例共享且不可逆的失败关闭闩锁。"""

    def __init__(self) -> None:
        self._failed = Event()

    @property
    def failed(self) -> bool:
        """返回当前进程平台执行器是否已经失败关闭。"""
        return self._failed.is_set()

    def trip(self) -> None:
        """不可逆地阻止当前进程后续平台外呼。"""
        self._failed.set()


_PROCESS_SAFETY_LATCH: Final = ProcessSafetyLatch()


class NavigationKind(StrEnum):
    """受统一安全预算约束的平台导航种类。"""

    SEARCH = "search"
    DETAIL = "detail"
    SELLER = "seller"


class NavigationScope(StrEnum):
    """区分共享预算种类下的受限内部调用场景。"""

    DEFAULT = "default"
    SHORTLIST_REFRESH = "shortlist_refresh"


_REQUIRED_JOB_STATE: Final = {
    NavigationKind.SEARCH: TaskState.COLLECTING_SEARCH,
    NavigationKind.DETAIL: TaskState.COLLECTING_DETAILS,
    NavigationKind.SELLER: TaskState.ENRICHING,
}


class ReservationStatus(StrEnum):
    """预算预留的固定结果。"""

    GRANTED = "granted"
    WAITING = "waiting"
    TASK_EXHAUSTED = "task_exhausted"


class ReservationOutcome(StrEnum):
    """预算事件的单向生命周期。"""

    RESERVED = "reserved"
    PLATFORM_CALLED = "platform_called"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED_WITHOUT_CALL = "cancelled_without_call"


class CompletionOutcome(StrEnum):
    """已经发生平台调用后的最终结果。"""

    COMPLETED = "completed"
    FAILED = "failed"


class RiskKind(StrEnum):
    """SQLite risk_event 支持的类型化暂停原因。"""

    CHALLENGE = "challenge"
    HTTP_403 = "http_403"
    HTTP_429 = "http_429"
    LOGIN_REQUIRED = "login_required"
    BUSINESS_RISK = "business_risk"


class ResponseScope(StrEnum):
    """HTTP 状态是否来自当前声明的目标响应。"""

    TARGET = "target"
    SUBRESOURCE = "subresource"


class ChallengeMarker(StrEnum):
    """只有页面中实际可见时才可提交的已知挑战标志。"""

    BAXIA_DIALOG = "baxia_dialog_visible"
    MIDDLEWARE_FRAME = "middleware_frame_visible"


class LoginRouteSignal(StrEnum):
    """由精确主机解析得到的登录跳转信号。"""

    PASSPORT_HOST = "passport_host"


class BusinessCode(StrEnum):
    """有上游证据且允许参与分类的精确业务码。"""

    USER_VALIDATE = "FAIL_SYS_USER_VALIDATE"
    RGV587 = "RGV587_ERROR"
    ILLEGAL_ACCESS = "FAIL_SYS_ILLEGAL_ACCESS"
    SESSION_EXPIRED = "FAIL_SYS_SESSION_EXPIRED"
    TOKEN_EXPIRED = "FAIL_SYS_TOKEN_EXOIRED"
    TOKEN_EMPTY = "FAIL_SYS_TOKEN_EMPTY"


class DetectorId(StrEnum):
    """允许写入风险详情的固定检测器标识。"""

    BAXIA_DIALOG = "baxia_dialog_visible"
    MIDDLEWARE_FRAME = "middleware_frame_visible"
    PASSPORT_HOST = "passport_host"
    EXACT_BUSINESS_CODE = "exact_business_code"


_RISK_BUSINESS_CODES: Final = frozenset(
    {
        BusinessCode.USER_VALIDATE,
        BusinessCode.RGV587,
        BusinessCode.ILLEGAL_ACCESS,
    }
)
_LOGIN_BUSINESS_CODES: Final = frozenset(
    {
        BusinessCode.SESSION_EXPIRED,
        BusinessCode.TOKEN_EXPIRED,
        BusinessCode.TOKEN_EMPTY,
    }
)


@dataclass(frozen=True, slots=True)
class ResponseEvidence:
    """只包含白名单枚举和状态码，不携带 URL、正文、Header 或异常。"""

    response_scope: ResponseScope = ResponseScope.TARGET
    http_status: int | None = None
    visible_challenge: ChallengeMarker | None = None
    login_route: LoginRouteSignal | None = None
    business_codes: tuple[BusinessCode, ...] = ()

    def __post_init__(self) -> None:
        _validate_response_evidence_fields(
            self.response_scope,
            self.http_status,
            self.visible_challenge,
            self.login_route,
            self.business_codes,
        )


@dataclass(frozen=True, slots=True)
class RiskSignal:
    """分类后的最小持久信号。"""

    kind: RiskKind
    http_status: int | None = None
    detector_id: DetectorId | None = None
    business_code: BusinessCode | None = None

    def __post_init__(self) -> None:
        _validate_risk_signal(self)


class RiskHandoffError(SafePlatformOperationError):
    """风险结果因清理失败或取消无法正常返回，仅保留最小分类信号。"""

    def __init__(self, signal: RiskSignal, *, cancelled: bool = False) -> None:
        _validate_risk_signal(signal)
        super().__init__("平台风险结果交接中断，必须先持久化安全暂停。")
        self.signal = signal
        self.cancelled = bool(cancelled)


@dataclass(frozen=True, slots=True)
class ReservationDecision:
    """预算检查后的结果，不包含任何平台内容。"""

    status: ReservationStatus
    reservation_id: str | None
    resume_at: datetime | None
    job_revision: int


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """一种导航在当前滚动窗口内的本地计数。"""

    kind: NavigationKind
    used_two_hours: int
    used_rolling_day: int
    actual_calls_two_hours: int
    actual_calls_rolling_day: int
    task_used: int | None


@dataclass(frozen=True, slots=True)
class PauseSnapshot:
    """全局登录与真正风控闸门的只读快照。"""

    risk_paused: bool
    risk_reason: str | None
    risk_detected_at: datetime | None
    login_paused: bool
    login_reason: str | None
    login_detected_at: datetime | None
    process_failed_closed: bool


@dataclass(frozen=True, slots=True)
class ResumeResult:
    """预算等待到期后的任务状态。"""

    job_id: str
    state: TaskState
    revision: int


@dataclass(frozen=True, slots=True)
class NavigationResponse[T]:
    """平台传输层返回的值和类型化安全证据。"""

    value: T
    evidence: ResponseEvidence

    def __post_init__(self) -> None:
        _validate_navigation_evidence(self.evidence)


def _validate_response_evidence_fields(
    response_scope: object,
    http_status: object,
    visible_challenge: object,
    login_route: object,
    business_codes: object,
) -> None:
    if not isinstance(response_scope, ResponseScope):
        raise SafetyInputError("响应作用域不是受支持的枚举值。")
    if http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599):
        raise SafetyInputError("HTTP 状态码超出有效范围。")
    if visible_challenge is not None and not isinstance(visible_challenge, ChallengeMarker):
        raise SafetyInputError("挑战标志不是受支持的枚举值。")
    if login_route is not None and not isinstance(login_route, LoginRouteSignal):
        raise SafetyInputError("登录路由信号不是受支持的枚举值。")
    if not isinstance(business_codes, tuple) or any(
        not isinstance(code, BusinessCode) for code in cast(Sequence[object], business_codes)
    ):
        raise SafetyInputError("业务码集合必须只包含受支持的枚举值。")


def _validate_navigation_evidence(evidence: object) -> None:
    if type(evidence) is not ResponseEvidence:
        raise SafetyInputError("平台响应缺少类型化安全证据。")
    typed_evidence = evidence
    _validate_response_evidence_fields(
        typed_evidence.response_scope,
        typed_evidence.http_status,
        typed_evidence.visible_challenge,
        typed_evidence.login_route,
        typed_evidence.business_codes,
    )


def classify_risk(evidence: ResponseEvidence) -> RiskSignal | None:
    """按固定优先级分类目标响应，不扫描原始页面文本。"""
    if evidence.response_scope is ResponseScope.TARGET and evidence.http_status == 403:
        return RiskSignal(kind=RiskKind.HTTP_403, http_status=403)
    if evidence.response_scope is ResponseScope.TARGET and evidence.http_status == 429:
        return RiskSignal(kind=RiskKind.HTTP_429, http_status=429)
    if evidence.visible_challenge is not None:
        return RiskSignal(
            kind=RiskKind.CHALLENGE,
            detector_id=DetectorId(evidence.visible_challenge.value),
        )
    if evidence.login_route is not None:
        return RiskSignal(
            kind=RiskKind.LOGIN_REQUIRED,
            detector_id=DetectorId(evidence.login_route.value),
        )
    for code in evidence.business_codes:
        if code in _RISK_BUSINESS_CODES:
            return RiskSignal(
                kind=RiskKind.BUSINESS_RISK,
                detector_id=DetectorId.EXACT_BUSINESS_CODE,
                business_code=code,
            )
    for code in evidence.business_codes:
        if code in _LOGIN_BUSINESS_CODES:
            return RiskSignal(
                kind=RiskKind.LOGIN_REQUIRED,
                detector_id=DetectorId.EXACT_BUSINESS_CODE,
                business_code=code,
            )
    return None


def login_route_from_url(url: str) -> LoginRouteSignal | None:
    """只解析主机并丢弃完整 URL，恶意相似主机不会命中。"""
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        return None
    if hostname is not None and hostname.casefold() == "passport.goofish.com":
        return LoginRouteSignal.PASSPORT_HOST
    return None


def extract_known_business_codes(ret_values: object) -> tuple[BusinessCode, ...]:
    """从有限 ret 列表中提取 `::` 前的精确已知码，不保留消息。"""
    if not isinstance(ret_values, (list, tuple)):
        return ()
    known_by_value = {code.value: code for code in BusinessCode}
    found: list[BusinessCode] = []
    for value in cast(Sequence[object], ret_values):
        if not isinstance(value, str):
            continue
        code_text = value.split("::", 1)[0]
        code = known_by_value.get(code_text)
        if code is not None and code not in found:
            found.append(code)
    return tuple(found)


class SafetyRepository:
    """以 SQLite 立即事务管理预算、授权、暂停和专用恢复。"""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        process_latch: ProcessSafetyLatch | None = None,
    ) -> None:
        if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise SafetyInputError("安全仓库连接必须启用外键约束。")
        self._connection = connection
        self._process_latch = _PROCESS_SAFETY_LATCH if process_latch is None else process_latch
        self._process_risk_paused = False
        self._process_login_paused = False

    def get_pause_snapshot(self) -> PauseSnapshot:
        """读取持久闸门，不访问平台。"""
        risk_row = self._connection.execute(
            "SELECT paused, reason_code, detected_at FROM risk_state WHERE singleton_id = 1"
        ).fetchone()
        login_row = self._connection.execute(
            "SELECT login_paused, reason_code, detected_at FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        if risk_row is None or login_row is None:
            self._process_latch.trip()
            raise SafetyStorageError("安全闸门记录缺失，当前进程已停止平台外呼。")
        risk_paused = bool(risk_row["paused"]) or self._process_risk_paused
        login_paused = bool(login_row["login_paused"])
        if not login_paused:
            self._process_login_paused = False
        return PauseSnapshot(
            risk_paused=risk_paused,
            risk_reason=None if risk_row["reason_code"] is None else str(risk_row["reason_code"]),
            risk_detected_at=_parse_optional_time(risk_row["detected_at"]),
            login_paused=login_paused,
            login_reason=None if login_row["reason_code"] is None else str(login_row["reason_code"]),
            login_detected_at=_parse_optional_time(login_row["detected_at"]),
            process_failed_closed=self._process_latch.failed,
        )

    def pause_for_missing_login(
        self,
        job_id: str,
        *,
        expected_job_revision: int,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """在零平台外呼时因本地登录态缺失暂停全部活动研究任务。"""
        current_time = _ensure_utc(now)
        timestamp = _format_time(current_time)
        _validate_identifier(job_id, "任务 ID")
        self._raise_if_process_failed_closed()
        self._process_login_paused = True
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            risk = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
            gate = self._connection.execute("SELECT * FROM platform_gate WHERE singleton_id = 1").fetchone()
            job = self._connection.execute(
                "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            inflight = self._connection.execute(
                "SELECT 1 FROM budget_event WHERE outcome IN ('reserved', 'platform_called') LIMIT 1"
            ).fetchone()
            if risk is None or gate is None:
                raise SafetyStorageError("安全闸门记录缺失，当前进程已停止平台外呼。")
            if bool(risk["paused"]):
                self._process_risk_paused = True
                raise RiskPausedError("平台风险已暂停，doctor 确认前禁止平台外呼。")
            if gate["active_operation_id"] is not None or inflight is not None:
                raise PlatformCallBusyError("已有全局平台调用正在处理，不能切换登录暂停。")
            if (
                job is None
                or bool(job["cancel_requested"])
                or int(job["revision"]) != expected_job_revision
                or TaskState(str(job["state"])) not in _PAUSABLE_PLATFORM_STATES
            ):
                raise SafetyInputError("研究任务状态已变化，不能写入登录暂停。")

            gate_cursor = self._connection.execute(
                """
                UPDATE platform_gate
                SET login_paused = 1, reason_code = 'login_required', detected_at = ?,
                    cleared_at = NULL, clear_confirmation = NULL, updated_at = ?
                WHERE singleton_id = 1 AND login_paused = 0
                """,
                (timestamp, timestamp),
            )
            if gate_cursor.rowcount == 1:
                self._connection.execute(
                    """
                    INSERT INTO risk_event(job_id, event_kind, detected_at, safe_details_json)
                    VALUES (?, 'login_required', ?, '{}')
                    """,
                    (job_id, timestamp),
                )
            placeholders = ",".join("?" for _ in _PAUSABLE_PLATFORM_STATES)
            pausable_values = tuple(state.value for state in sorted(_PAUSABLE_PLATFORM_STATES, key=str))
            self._connection.execute(
                f"""
                UPDATE research_job
                SET blocked_from_state = CASE
                        WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                    END,
                    state = 'paused_login',
                    pause_reason = '本地没有可用登录态，已暂停等待用户扫码。',
                    resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                    coverage_state = CASE
                        WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                    END,
                    coverage_conclusion = '本地登录态缺失，当前覆盖尚未完成。',
                    updated_at = ?, started_at = COALESCE(started_at, ?),
                    revision = revision + 1
                WHERE state IN ({placeholders})
                """,
                (timestamp, timestamp, *pausable_values),
            )

    def pause_query_probe_for_missing_login(
        self,
        probe_id: int,
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """在零平台外呼时暂停当前预览及所有正式活动任务。"""
        current_time = _ensure_utc(now)
        timestamp = _format_time(current_time)
        if type(probe_id) is not int or probe_id < 1:
            raise SafetyInputError("关键词预览 ID 无效。")
        self._raise_if_process_failed_closed()
        self._process_login_paused = True
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            self._raise_if_database_paused()
            gate = self._connection.execute("SELECT * FROM platform_gate WHERE singleton_id = 1").fetchone()
            probe = self._connection.execute(
                """
                SELECT probe.status, probe.budget_event_id, probe.draft_id, draft.state AS draft_state
                FROM query_probe probe
                JOIN research_draft draft ON draft.draft_id = probe.draft_id
                WHERE probe.probe_id = ?
                """,
                (probe_id,),
            ).fetchone()
            inflight = self._connection.execute(
                "SELECT 1 FROM budget_event WHERE outcome IN ('reserved', 'platform_called') LIMIT 1"
            ).fetchone()
            if gate is None:
                raise SafetyStorageError("平台安全闸门缺失，当前进程已停止平台外呼。")
            if gate["active_operation_id"] is not None or inflight is not None:
                raise PlatformCallBusyError("已有全局平台调用正在处理，不能切换登录暂停。")
            if (
                probe is None
                or str(probe["status"]) != "collecting"
                or probe["budget_event_id"] is not None
                or str(probe["draft_state"]) != "calibrating"
            ):
                raise SafetyInputError("关键词预览状态已变化，不能写入登录暂停。")
            gate_cursor = self._connection.execute(
                """
                UPDATE platform_gate
                SET login_paused = 1, reason_code = 'login_required', detected_at = ?,
                    cleared_at = NULL, clear_confirmation = NULL, updated_at = ?
                WHERE singleton_id = 1 AND login_paused = 0
                """,
                (timestamp, timestamp),
            )
            if gate_cursor.rowcount == 1:
                self._connection.execute(
                    """
                    INSERT INTO risk_event(job_id, event_kind, detected_at, safe_details_json)
                    VALUES (NULL, 'login_required', ?, '{}')
                    """,
                    (timestamp,),
                )
            self._connection.execute(
                """
                UPDATE query_probe
                SET status = 'paused_login', decision_reason = 'local_login_required',
                    finished_at = ?
                WHERE probe_id = ? AND status = 'collecting' AND budget_event_id IS NULL
                """,
                (timestamp, probe_id),
            )
            self._connection.execute(
                """
                UPDATE research_draft SET state = 'needs_user_input', updated_at = ?
                WHERE draft_id = ? AND state = 'calibrating'
                """,
                (timestamp, str(probe["draft_id"])),
            )
            self._pause_active_jobs(
                target_state=TaskState.PAUSED_LOGIN,
                pause_reason="本地没有可用登录态，已暂停等待用户扫码。",
                coverage_conclusion="本地登录态缺失，当前覆盖尚未完成。",
                timestamp=timestamp,
            )

    def reserve_query_probe(
        self,
        probe_id: int,
        reservation_id: str,
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> ReservationDecision:
        """为草稿第一页预览预留搜索预算，不创建临时研究任务。"""
        current_time = _ensure_utc(now)
        if type(probe_id) is not int or probe_id < 1:
            raise SafetyInputError("关键词预览 ID 无效。")
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_blocked()
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            self._raise_if_database_paused()
            probe = self._query_probe_runtime_row(probe_id)
            if (
                str(probe["status"]) != "collecting"
                or str(probe["draft_state"]) != "calibrating"
                or current_time >= _parse_time(str(probe["expires_at"]))
            ):
                raise SafetyInputError("关键词预览状态已变化，不能预留平台调用。")

            existing = self._connection.execute(
                "SELECT * FROM budget_event WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["job_id"] is not None
                    or str(existing["navigation_kind"]) != NavigationKind.SEARCH.value
                    or probe["budget_event_id"] is None
                    or int(probe["budget_event_id"]) != int(existing["budget_event_id"])
                ):
                    raise ReservationUsedError("预留 ID 已属于其他平台操作。")
                if str(existing["outcome"]) != ReservationOutcome.RESERVED.value:
                    raise ReservationUsedError("该关键词预览已经执行或取消，不能重复调用。")
                self._assert_event_worker_fence(existing, worker_fence)
                self._assert_active_operation(
                    reservation_id,
                    NavigationKind.SEARCH.value,
                    ReservationOutcome.RESERVED.value,
                    job_id=None,
                    worker_fence=worker_fence,
                )
                return ReservationDecision(
                    status=ReservationStatus.GRANTED,
                    reservation_id=reservation_id,
                    resume_at=None,
                    job_revision=0,
                )
            if probe["budget_event_id"] is not None:
                raise ReservationUsedError("关键词预览已有其他预算事件，不能重复预留。")
            inflight = self._connection.execute(
                """
                SELECT 1 FROM budget_event
                WHERE outcome IN ('reserved', 'platform_called') LIMIT 1
                """
            ).fetchone()
            if inflight is not None:
                raise PlatformCallBusyError("已有全局平台调用正在处理，请稍后重试。")

            policy = _policy_for_kind(NavigationKind.SEARCH)
            ready_at = self._calculate_ready_at(NavigationKind.SEARCH, policy, current_time)
            if ready_at > current_time:
                return ReservationDecision(
                    status=ReservationStatus.WAITING,
                    reservation_id=None,
                    resume_at=ready_at,
                    job_revision=0,
                )
            event_cursor = self._connection.execute(
                """
                INSERT INTO budget_event(
                    reservation_id, job_id, navigation_kind, units, reserved_at, outcome,
                    job_revision, worker_owner_id, worker_fencing_token
                ) VALUES (?, NULL, 'search', 1, ?, 'reserved', 0, ?, ?)
                """,
                (
                    reservation_id,
                    _format_time(current_time),
                    worker_fence.owner_id,
                    worker_fence.fencing_token,
                ),
            )
            budget_event_id = event_cursor.lastrowid
            if budget_event_id is None:
                raise SafetyStorageError("预览预算事件缺少数据库标识，当前进程已停止平台外呼。")
            self._acquire_active_operation(
                reservation_id,
                NavigationKind.SEARCH.value,
                ReservationOutcome.RESERVED.value,
                job_id=None,
                acquired_at=current_time,
                worker_fence=worker_fence,
            )
            cursor = self._connection.execute(
                """
                UPDATE query_probe SET budget_event_id = ?
                WHERE probe_id = ? AND status = 'collecting' AND budget_event_id IS NULL
                """,
                (int(budget_event_id), probe_id),
            )
            if cursor.rowcount != 1:
                raise SafetyStorageError("关键词预览无法绑定唯一预算事件，当前进程已停止平台外呼。")
            return ReservationDecision(
                status=ReservationStatus.GRANTED,
                reservation_id=reservation_id,
                resume_at=None,
                job_revision=0,
            )

    def authorize_query_probe_call(
        self,
        probe_id: int,
        reservation_id: str,
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """最终复检草稿、预算、单飞槽和 worker 后授权第一页访问。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_blocked()
        authorization_error: SafetyError | None = None
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            self._raise_if_database_paused()
            probe = self._query_probe_runtime_row(probe_id)
            event = self._query_probe_budget_event(probe_id, reservation_id)
            if str(event["outcome"]) != ReservationOutcome.RESERVED.value:
                raise ReservationUsedError("关键词预览授权已经使用，禁止重复外呼。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                NavigationKind.SEARCH.value,
                ReservationOutcome.RESERVED.value,
                job_id=None,
                worker_fence=worker_fence,
            )
            stale = (
                str(probe["status"]) != "collecting"
                or str(probe["draft_state"]) != "calibrating"
                or current_time >= _parse_time(str(probe["expires_at"]))
                or current_time - _parse_time(str(event["reserved_at"])) > _RESERVATION_TTL
            )
            if stale:
                self._connection.execute(
                    "UPDATE query_probe SET budget_event_id = NULL WHERE probe_id = ? AND budget_event_id = ?",
                    (probe_id, int(event["budget_event_id"])),
                )
                self._connection.execute(
                    "UPDATE budget_event SET outcome = 'cancelled_without_call' WHERE budget_event_id = ?",
                    (int(event["budget_event_id"]),),
                )
                self._release_active_operation(
                    reservation_id,
                    expected_phase=ReservationOutcome.RESERVED.value,
                    worker_fence=worker_fence,
                )
                authorization_error = ReservationUsedError("关键词预览预留已过期或草稿已变化，预留已安全取消。")
            else:
                cursor = self._connection.execute(
                    """
                    UPDATE budget_event SET outcome = 'platform_called', platform_called_at = ?
                    WHERE budget_event_id = ? AND outcome = 'reserved'
                    """,
                    (_format_time(current_time), int(event["budget_event_id"])),
                )
                if cursor.rowcount != 1:
                    raise ReservationUsedError("关键词预览授权已经使用，禁止重复外呼。")
                self._advance_active_operation(
                    reservation_id,
                    called_at=current_time,
                    worker_fence=worker_fence,
                )
        if authorization_error is not None:
            raise authorization_error

    def complete_query_probe_call(
        self,
        probe_id: int,
        reservation_id: str,
        checkpoint: Callable[[sqlite3.Connection, int], None],
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """把预览校准检查点与搜索预算完成原子提交。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            event = self._query_probe_budget_event(probe_id, reservation_id)
            if str(event["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value:
                raise ReservationUsedError("关键词预览不处于可提交状态。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                NavigationKind.SEARCH.value,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
                worker_fence=worker_fence,
            )
            checkpoint(self._connection, int(event["budget_event_id"]))
            probe = self._query_probe_runtime_row(probe_id)
            if str(probe["status"]) not in {"accepted", "rejected"}:
                raise SafetyStorageError("关键词预览校准检查点未形成终态。")
            self._assert_worker_lease(worker_fence, current_time)
            cursor = self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'completed'
                WHERE budget_event_id = ? AND outcome = 'platform_called'
                  AND worker_owner_id = ? AND worker_fencing_token = ?
                """,
                (int(event["budget_event_id"]), worker_fence.owner_id, worker_fence.fencing_token),
            )
            if cursor.rowcount != 1:
                raise WorkerLeaseLostError("worker fencing 已变化，禁止提交关键词预览。")
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )

    def fail_query_probe_call(
        self,
        probe_id: int,
        reservation_id: str,
        checkpoint: Callable[[sqlite3.Connection, int], None],
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
        fail_closed: bool = False,
    ) -> None:
        """把已调用的预览失败与草稿检查点原子收敛。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_failed_closed()
        try:
            with self._transaction():
                self._assert_worker_lease(worker_fence, current_time)
                event = self._query_probe_budget_event(probe_id, reservation_id)
                if str(event["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value:
                    raise ReservationUsedError("关键词预览不处于可结束状态。")
                self._assert_event_worker_fence(event, worker_fence)
                self._assert_active_operation(
                    reservation_id,
                    NavigationKind.SEARCH.value,
                    ReservationOutcome.PLATFORM_CALLED.value,
                    job_id=None,
                    worker_fence=worker_fence,
                )
                checkpoint(self._connection, int(event["budget_event_id"]))
                self._assert_query_probe_failed_checkpoint(probe_id, int(event["budget_event_id"]))
                self._connection.execute(
                    "UPDATE budget_event SET outcome = 'failed' WHERE budget_event_id = ?",
                    (int(event["budget_event_id"]),),
                )
                self._release_active_operation(
                    reservation_id,
                    expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                    worker_fence=worker_fence,
                )
        finally:
            if fail_closed:
                self._process_latch.trip()

    def cancel_query_probe_without_call(
        self,
        probe_id: int,
        reservation_id: str,
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """释放尚未授权的预览预算，并允许同一 probe 稍后重新预留。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            event = self._query_probe_budget_event(probe_id, reservation_id)
            if str(event["outcome"]) != ReservationOutcome.RESERVED.value:
                raise ReservationUsedError("已经发生的关键词预览不能释放预算。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                NavigationKind.SEARCH.value,
                ReservationOutcome.RESERVED.value,
                job_id=None,
                worker_fence=worker_fence,
            )
            self._connection.execute(
                "UPDATE query_probe SET budget_event_id = NULL WHERE probe_id = ? AND budget_event_id = ?",
                (probe_id, int(event["budget_event_id"])),
            )
            self._connection.execute(
                "UPDATE budget_event SET outcome = 'cancelled_without_call' WHERE budget_event_id = ?",
                (int(event["budget_event_id"]),),
            )
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.RESERVED.value,
                worker_fence=worker_fence,
            )

    def trip_query_probe_pause(
        self,
        probe_id: int,
        reservation_id: str,
        signal: RiskSignal,
        checkpoint: Callable[[sqlite3.Connection, int], None],
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """原子暂停预览、全局安全闸门及全部正式活动任务。"""
        current_time = _ensure_utc(now)
        _validate_risk_signal(signal)
        if signal.kind is RiskKind.LOGIN_REQUIRED:
            self._process_login_paused = True
        else:
            self._process_risk_paused = True
        timestamp = _format_time(current_time)
        checkpoint_failed = False
        with self._trip_failure_guard(), self._transaction():
            self._assert_worker_risk_identity(worker_fence, current_time)
            event = self._query_probe_budget_event(probe_id, reservation_id)
            if str(event["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value:
                raise SafetyInputError("风险信号没有对应的已授权关键词预览。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                NavigationKind.SEARCH.value,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
                worker_fence=worker_fence,
            )
            if signal.kind is RiskKind.LOGIN_REQUIRED:
                gate_cursor = self._connection.execute(
                    """
                    UPDATE platform_gate
                    SET login_paused = 1, reason_code = 'login_required', detected_at = ?,
                        cleared_at = NULL, clear_confirmation = NULL, updated_at = ?
                    WHERE singleton_id = 1 AND login_paused = 0
                    """,
                    (timestamp, timestamp),
                )
                target_state = TaskState.PAUSED_LOGIN
                probe_status = "paused_login"
                pause_reason = "登录态失效，已暂停等待用户扫码。"
                conclusion = "登录失效导致当前覆盖不完整。"
            else:
                gate_cursor = self._connection.execute(
                    """
                    UPDATE risk_state
                    SET paused = 1, reason_code = ?, detected_at = ?, cleared_at = NULL,
                        clear_confirmation = NULL, updated_at = ?
                    WHERE singleton_id = 1 AND paused = 0
                    """,
                    (signal.kind.value, timestamp, timestamp),
                )
                target_state = TaskState.PAUSED_RISK
                probe_status = "paused_risk"
                pause_reason = "检测到平台风险，已停止全部平台外呼。"
                conclusion = "平台风险导致当前覆盖不完整。"
            if gate_cursor.rowcount == 1:
                self._connection.execute(
                    """
                    INSERT INTO risk_event(job_id, event_kind, detected_at, safe_details_json)
                    VALUES (NULL, ?, ?, ?)
                    """,
                    (signal.kind.value, timestamp, _safe_signal_json(NavigationKind.SEARCH, signal)),
                )
            self._connection.execute("SAVEPOINT query_probe_risk_checkpoint")
            try:
                checkpoint(self._connection, int(event["budget_event_id"]))
                self._assert_query_probe_failed_checkpoint(probe_id, int(event["budget_event_id"]))
            except Exception:
                self._connection.execute("ROLLBACK TO SAVEPOINT query_probe_risk_checkpoint")
                self._connection.execute("RELEASE SAVEPOINT query_probe_risk_checkpoint")
                checkpoint_failed = True
                self._fallback_query_probe_failure(
                    probe_id,
                    budget_event_id=int(event["budget_event_id"]),
                    status=probe_status,
                    reason=signal.kind.value,
                    timestamp=timestamp,
                )
            else:
                self._connection.execute("RELEASE SAVEPOINT query_probe_risk_checkpoint")
            self._connection.execute(
                "UPDATE budget_event SET outcome = 'failed' WHERE budget_event_id = ?",
                (int(event["budget_event_id"]),),
            )
            self._connection.execute(
                "UPDATE budget_event SET outcome = 'cancelled_without_call' WHERE outcome = 'reserved'"
            )
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )
            self._pause_active_jobs(
                target_state=target_state,
                pause_reason=pause_reason,
                coverage_conclusion=conclusion,
                timestamp=timestamp,
            )
        if checkpoint_failed:
            self._process_latch.trip()
            raise SafetyStorageError("风险暂停已持久化，但预览失败检查点使用了保守降级，当前进程已停止外呼。")

    def reserve(
        self,
        job_id: str,
        kind: NavigationKind,
        reservation_id: str,
        *,
        expected_job_revision: int,
        scope: NavigationScope = NavigationScope.DEFAULT,
        worker_fence: WorkerFenceIdentity | None = None,
        prepare_call: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> ReservationDecision:
        """在单个立即事务中检查全部预算并预留一个平台调用。"""
        current_time = _ensure_utc(now)
        _validate_identifier(job_id, "任务 ID")
        _validate_identifier(reservation_id, "预留 ID")
        required_state = _navigation_job_state(kind, scope)
        if required_state is None:
            raise SafetyInputError("平台导航场景与预算种类不匹配。")
        if scope is NavigationScope.SHORTLIST_REFRESH:
            if worker_fence is None:
                raise SafetyInputError("短名单在售刷新必须持有 worker 租约。")
            if prepare_call is None:
                raise SafetyInputError("短名单在售刷新必须原子绑定刷新检查点。")
        self._raise_if_process_blocked()
        with self._transaction():
            if worker_fence is not None:
                self._assert_worker_lease(worker_fence, current_time)
            else:
                self._assert_unfenced_research_allowed()
            self._raise_if_database_paused()
            job = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise SafetyInputError("研究任务不存在。")
            state = TaskState(str(job["state"]))
            revision = int(job["revision"])
            if revision != expected_job_revision:
                raise SafetyInputError("研究任务状态已变化，请刷新后重试。")
            if bool(job["cancel_requested"]) or state in _TERMINAL_STATES:
                raise SafetyInputError("研究任务已结束，不能预留平台调用。")
            if state is TaskState.WAITING_BUDGET:
                resume_at = _parse_optional_time(job["resume_at"])
                if resume_at is None:
                    raise SafetyStorageError("预算等待任务缺少恢复时间。")
                return ReservationDecision(
                    status=ReservationStatus.WAITING,
                    reservation_id=None,
                    resume_at=resume_at,
                    job_revision=revision,
                )
            if state not in _ACTIVE_PLATFORM_STATES:
                raise SafetyInputError("当前任务状态不能产生平台调用。")
            if state is not required_state:
                raise SafetyInputError("导航种类与当前任务阶段不匹配。")

            existing = self._connection.execute(
                "SELECT * FROM budget_event WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["job_id"]) != job_id or str(existing["navigation_kind"]) != kind.value:
                    raise ReservationUsedError("预留 ID 已属于其他平台操作。")
                if str(existing["outcome"]) == ReservationOutcome.RESERVED.value:
                    self._assert_active_operation(
                        reservation_id,
                        kind.value,
                        ReservationOutcome.RESERVED.value,
                        job_id=job_id,
                        worker_fence=worker_fence,
                    )
                    self._assert_event_worker_fence(existing, worker_fence)
                    if scope is NavigationScope.SHORTLIST_REFRESH and not _is_shortlist_refresh_binding(
                        self._connection,
                        budget_event_id=int(existing["budget_event_id"]),
                        job_id=job_id,
                    ):
                        raise SafetyStorageError("短名单在售刷新预留缺少受限候选绑定。")
                    return ReservationDecision(
                        status=ReservationStatus.GRANTED,
                        reservation_id=reservation_id,
                        resume_at=None,
                        job_revision=revision,
                    )
                raise ReservationUsedError("该平台操作已经执行或取消，不能重复调用。")

            inflight = self._connection.execute(
                """
                SELECT reservation_id FROM budget_event
                WHERE outcome IN ('reserved', 'platform_called')
                LIMIT 1
                """
            ).fetchone()
            if inflight is not None:
                raise PlatformCallBusyError("已有全局平台调用正在处理，请稍后重试。")

            policy = _policy_for_kind(kind)
            if policy.per_task_limit is not None:
                task_used = self._task_used(job_id, kind)
                if task_used + 1 > policy.per_task_limit:
                    return ReservationDecision(
                        status=ReservationStatus.TASK_EXHAUSTED,
                        reservation_id=None,
                        resume_at=None,
                        job_revision=revision,
                    )

            ready_at = self._calculate_ready_at(kind, policy, current_time)
            if ready_at > current_time:
                timestamp = _format_time(current_time)
                cursor = self._connection.execute(
                    """
                    UPDATE research_job
                    SET state = 'waiting_budget', blocked_from_state = ?, resume_at = ?,
                        pause_reason = '达到固定安全等待窗口', updated_at = ?,
                        started_at = COALESCE(started_at, ?), revision = revision + 1
                    WHERE job_id = ? AND state = ? AND revision = ?
                    """,
                    (
                        state.value,
                        _format_time(ready_at),
                        timestamp,
                        timestamp,
                        job_id,
                        state.value,
                        revision,
                    ),
                )
                if cursor.rowcount != 1:
                    raise SafetyInputError("研究任务状态已变化，请刷新后重试。")
                return ReservationDecision(
                    status=ReservationStatus.WAITING,
                    reservation_id=None,
                    resume_at=ready_at,
                    job_revision=revision + 1,
                )

            worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
            event_cursor = self._connection.execute(
                """
                INSERT INTO budget_event(
                    reservation_id, job_id, navigation_kind, units, reserved_at, outcome,
                    job_revision, worker_owner_id, worker_fencing_token
                ) VALUES (?, ?, ?, 1, ?, 'reserved', ?, ?, ?)
                """,
                (
                    reservation_id,
                    job_id,
                    kind.value,
                    _format_time(current_time),
                    revision,
                    worker_owner_id,
                    fencing_token,
                ),
            )
            budget_event_id = event_cursor.lastrowid
            if budget_event_id is None:
                raise SafetyStorageError("预算事件缺少数据库标识，当前进程已停止平台外呼。")
            self._acquire_active_operation(
                reservation_id,
                kind.value,
                ReservationOutcome.RESERVED.value,
                job_id=job_id,
                acquired_at=current_time,
                worker_fence=worker_fence,
            )
            if prepare_call is not None:
                with self._trip_failure_guard():
                    prepare_call(self._connection, budget_event_id)
            if scope is NavigationScope.SHORTLIST_REFRESH and not _is_shortlist_refresh_binding(
                self._connection,
                budget_event_id=budget_event_id,
                job_id=job_id,
            ):
                raise SafetyStorageError("短名单在售刷新未能原子绑定受限候选。")
            return ReservationDecision(
                status=ReservationStatus.GRANTED,
                reservation_id=reservation_id,
                resume_at=None,
                job_revision=revision,
            )

    def authorize_platform_call(
        self,
        reservation_id: str,
        *,
        scope: NavigationScope = NavigationScope.DEFAULT,
        worker_fence: WorkerFenceIdentity | None = None,
        now: datetime | None = None,
    ) -> None:
        """最终复检闸门；只有条件更新成功的调用方可以执行真实网络操作。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_blocked()
        authorization_error: SafetyError | None = None
        with self._transaction():
            if worker_fence is not None:
                self._assert_worker_lease(worker_fence, current_time)
            else:
                self._assert_unfenced_research_allowed()
            self._raise_if_database_paused()
            event = self._connection.execute(
                "SELECT * FROM budget_event WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if event is None:
                raise SafetyInputError("平台调用预留不存在。")
            if str(event["outcome"]) != ReservationOutcome.RESERVED.value:
                raise ReservationUsedError("平台调用授权已经使用，禁止重复外呼。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                str(event["navigation_kind"]),
                ReservationOutcome.RESERVED.value,
                job_id=str(event["job_id"]),
                worker_fence=worker_fence,
            )
            job = self._connection.execute(
                "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
                (event["job_id"],),
            ).fetchone()
            kind = NavigationKind(str(event["navigation_kind"]))
            required_state = _navigation_job_state(kind, scope)
            reserved_at = _parse_time(str(event["reserved_at"]))
            state = None if job is None else TaskState(str(job["state"]))
            refresh_binding_valid = scope is not NavigationScope.SHORTLIST_REFRESH or _is_shortlist_refresh_binding(
                self._connection,
                budget_event_id=int(event["budget_event_id"]),
                job_id=str(event["job_id"]),
            )
            is_stale = (
                job is None
                or bool(job["cancel_requested"])
                or int(job["revision"]) != int(event["job_revision"])
                or required_state is None
                or state is not required_state
                or not refresh_binding_valid
                or current_time - reserved_at > _RESERVATION_TTL
            )
            if is_stale:
                if _is_shortlist_refresh_event(
                    self._connection,
                    budget_event_id=int(event["budget_event_id"]),
                ):
                    _settle_shortlist_refresh_without_call(
                        self._connection,
                        budget_event_id=int(event["budget_event_id"]),
                        settled_at=current_time,
                    )
                self._connection.execute(
                    """
                    UPDATE budget_event SET outcome = 'cancelled_without_call'
                    WHERE reservation_id = ? AND outcome = 'reserved'
                    """,
                    (reservation_id,),
                )
                self._release_active_operation(
                    reservation_id,
                    expected_phase=ReservationOutcome.RESERVED.value,
                    worker_fence=worker_fence,
                )
                authorization_error = ReservationUsedError("平台调用预留已过期或任务阶段已变化，预留已安全取消。")
            else:
                cursor = self._connection.execute(
                    """
                    UPDATE budget_event
                    SET outcome = 'platform_called', platform_called_at = ?
                    WHERE reservation_id = ? AND outcome = 'reserved'
                    """,
                    (_format_time(current_time), reservation_id),
                )
                if cursor.rowcount != 1:
                    raise ReservationUsedError("平台调用授权已经使用，禁止重复外呼。")
                self._advance_active_operation(
                    reservation_id,
                    called_at=current_time,
                    worker_fence=worker_fence,
                )
        if authorization_error is not None:
            raise authorization_error

    def finish_call(
        self,
        reservation_id: str,
        outcome: CompletionOutcome,
        *,
        worker_fence: WorkerFenceIdentity | None = None,
        failure_checkpoint: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> None:
        """将已授权调用单向结束为 completed 或 failed。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            if worker_fence is None:
                self._assert_unfenced_research_allowed()
            else:
                self._assert_worker_lease(worker_fence, current_time)
            row = self._connection.execute(
                "SELECT * FROM budget_event WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise SafetyInputError("平台调用预留不存在。")
            if outcome is CompletionOutcome.COMPLETED and _is_shortlist_refresh_event(
                self._connection,
                budget_event_id=int(row["budget_event_id"]),
            ):
                raise SafetyInputError("短名单在售刷新成功必须与领域检查点原子提交。")
            if worker_fence is not None and outcome is CompletionOutcome.COMPLETED:
                raise SafetyInputError("持租约的成功调用必须与领域检查点原子提交。")
            is_shortlist_refresh = _is_shortlist_refresh_event(
                self._connection,
                budget_event_id=int(row["budget_event_id"]),
            )
            current = str(row["outcome"])
            if current == outcome.value:
                if outcome is CompletionOutcome.FAILED and is_shortlist_refresh:
                    _assert_shortlist_refresh_failure_settled(
                        self._connection,
                        budget_event_id=int(row["budget_event_id"]),
                    )
                return
            if current != ReservationOutcome.PLATFORM_CALLED.value:
                raise ReservationUsedError("平台调用不处于可结束状态。")
            if outcome is CompletionOutcome.FAILED and is_shortlist_refresh and failure_checkpoint is None:
                raise SafetyInputError("短名单在售刷新失败必须与领域检查点原子提交。")
            self._assert_event_worker_fence(row, worker_fence)
            self._assert_active_operation(
                reservation_id,
                str(row["navigation_kind"]),
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=str(row["job_id"]),
                worker_fence=worker_fence,
            )
            if outcome is CompletionOutcome.FAILED and failure_checkpoint is not None:
                with self._trip_failure_guard():
                    failure_checkpoint(self._connection, int(row["budget_event_id"]))
                if worker_fence is not None:
                    self._assert_worker_lease(worker_fence, current_time)
                if is_shortlist_refresh:
                    _assert_shortlist_refresh_failure_settled(
                        self._connection,
                        budget_event_id=int(row["budget_event_id"]),
                    )
            self._connection.execute(
                "UPDATE budget_event SET outcome = ? WHERE reservation_id = ?",
                (outcome.value, reservation_id),
            )
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )

    def complete_with_checkpoint(
        self,
        reservation_id: str,
        checkpoint: Callable[[sqlite3.Connection], None],
        *,
        scope: NavigationScope = NavigationScope.DEFAULT,
        worker_fence: WorkerFenceIdentity,
        cancelled_checkpoint: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> None:
        """将成功或用户取消检查点、调用账本和活动槽原子提交。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            event = self._connection.execute(
                "SELECT * FROM budget_event WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if event is None:
                raise SafetyInputError("平台调用预留不存在。")
            if str(event["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value:
                raise ReservationUsedError("平台调用不处于可提交状态。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                str(event["navigation_kind"]),
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=str(event["job_id"]),
                worker_fence=worker_fence,
            )
            job = self._connection.execute(
                "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
                (event["job_id"],),
            ).fetchone()
            kind = NavigationKind(str(event["navigation_kind"]))
            required_state = _navigation_job_state(kind, scope)
            refresh_binding_valid = scope is not NavigationScope.SHORTLIST_REFRESH or _is_shortlist_refresh_binding(
                self._connection,
                budget_event_id=int(event["budget_event_id"]),
                job_id=str(event["job_id"]),
            )
            job_was_cancelled = bool(
                job is not None
                and bool(job["cancel_requested"])
                and TaskState(str(job["state"])) is TaskState.CANCELLED
            )
            if job_was_cancelled:
                if cancelled_checkpoint is None:
                    raise WorkerLeaseLostError("任务已取消且缺少取消检查点，禁止丢弃平台结果。")
                cancelled_checkpoint(self._connection, int(event["budget_event_id"]))
                self._assert_worker_lease(worker_fence, current_time)
                if _is_shortlist_refresh_event(
                    self._connection,
                    budget_event_id=int(event["budget_event_id"]),
                ):
                    _assert_shortlist_refresh_cancelled_settled(
                        self._connection,
                        budget_event_id=int(event["budget_event_id"]),
                    )
                cursor = self._connection.execute(
                    """
                    UPDATE budget_event SET outcome = 'failed'
                    WHERE reservation_id = ? AND outcome = 'platform_called'
                      AND worker_owner_id = ? AND worker_fencing_token = ?
                    """,
                    (reservation_id, worker_fence.owner_id, worker_fence.fencing_token),
                )
                if cursor.rowcount != 1:
                    raise WorkerLeaseLostError("worker fencing 已变化，禁止提交取消检查点。")
                self._release_active_operation(
                    reservation_id,
                    expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                    worker_fence=worker_fence,
                )
                return
            if (
                job is None
                or int(job["revision"]) != int(event["job_revision"])
                or required_state is None
                or TaskState(str(job["state"])) is not required_state
                or not refresh_binding_valid
            ):
                raise WorkerLeaseLostError("任务检查点已变化，旧 worker 禁止提交平台结果。")
            checkpoint(self._connection)
            if _is_shortlist_refresh_event(
                self._connection,
                budget_event_id=int(event["budget_event_id"]),
            ):
                _assert_shortlist_refresh_completion_settled(
                    self._connection,
                    budget_event_id=int(event["budget_event_id"]),
                )
            self._assert_worker_lease(worker_fence, current_time)
            cursor = self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'completed'
                WHERE reservation_id = ? AND outcome = 'platform_called'
                  AND worker_owner_id = ? AND worker_fencing_token = ?
                """,
                (reservation_id, worker_fence.owner_id, worker_fence.fencing_token),
            )
            if cursor.rowcount != 1:
                raise WorkerLeaseLostError("worker fencing 已变化，禁止提交平台结果。")
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )

    def cancel_without_call(
        self,
        reservation_id: str,
        *,
        worker_fence: WorkerFenceIdentity | None = None,
        now: datetime | None = None,
    ) -> None:
        """只允许释放尚未获得最终外呼授权的预留。"""
        current_time = _ensure_utc(now)
        _validate_identifier(reservation_id, "预留 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            if worker_fence is None:
                self._assert_unfenced_research_allowed()
            else:
                self._assert_worker_lease(worker_fence, current_time)
            row = self._connection.execute(
                "SELECT * FROM budget_event WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise SafetyInputError("平台调用预留不存在。")
            current = str(row["outcome"])
            if current == ReservationOutcome.CANCELLED_WITHOUT_CALL.value:
                if _is_shortlist_refresh_event(
                    self._connection,
                    budget_event_id=int(row["budget_event_id"]),
                ):
                    _settle_shortlist_refresh_without_call(
                        self._connection,
                        budget_event_id=int(row["budget_event_id"]),
                        settled_at=current_time,
                    )
                return
            if current != ReservationOutcome.RESERVED.value:
                raise ReservationUsedError("已经发生的平台调用不能释放预算。")
            self._assert_event_worker_fence(row, worker_fence)
            self._assert_active_operation(
                reservation_id,
                str(row["navigation_kind"]),
                ReservationOutcome.RESERVED.value,
                job_id=str(row["job_id"]),
                worker_fence=worker_fence,
            )
            if _is_shortlist_refresh_event(
                self._connection,
                budget_event_id=int(row["budget_event_id"]),
            ):
                _settle_shortlist_refresh_without_call(
                    self._connection,
                    budget_event_id=int(row["budget_event_id"]),
                    settled_at=current_time,
                )
            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'cancelled_without_call'
                WHERE reservation_id = ? AND outcome = 'reserved'
                """,
                (reservation_id,),
            )
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.RESERVED.value,
                worker_fence=worker_fence,
            )

    def trip_pause(
        self,
        job_id: str,
        reservation_id: str,
        kind: NavigationKind,
        signal: RiskSignal,
        *,
        worker_fence: WorkerFenceIdentity | None = None,
        failure_checkpoint: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> None:
        """原子持久化首次暂停、失败当前调用并取消所有未调用预留。"""
        current_time = _ensure_utc(now)
        _validate_risk_signal(signal)
        if signal.kind is RiskKind.LOGIN_REQUIRED:
            self._process_login_paused = True
        else:
            self._process_risk_paused = True
        timestamp = _format_time(current_time)
        checkpoint_failed = False
        worker_lease_live = True
        with self._trip_failure_guard(), self._transaction():
            if worker_fence is None:
                self._assert_unfenced_research_allowed()
            else:
                worker_lease_live = self._assert_worker_risk_identity(worker_fence, current_time)
            event = self._connection.execute(
                """
                SELECT * FROM budget_event
                WHERE reservation_id = ?
                """,
                (reservation_id,),
            ).fetchone()
            if (
                event is None
                or str(event["job_id"]) != job_id
                or str(event["navigation_kind"]) != kind.value
                or str(event["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value
            ):
                raise SafetyInputError("风险信号没有对应的已授权平台调用。")
            self._assert_event_worker_fence(event, worker_fence)
            self._assert_active_operation(
                reservation_id,
                kind.value,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=job_id,
                worker_fence=worker_fence,
            )
            is_shortlist_refresh = _is_shortlist_refresh_event(
                self._connection,
                budget_event_id=int(event["budget_event_id"]),
            )

            if signal.kind is RiskKind.LOGIN_REQUIRED:
                gate_cursor = self._connection.execute(
                    """
                    UPDATE platform_gate
                    SET login_paused = 1, reason_code = 'login_required', detected_at = ?,
                        cleared_at = NULL, clear_confirmation = NULL, updated_at = ?
                    WHERE singleton_id = 1 AND login_paused = 0
                    """,
                    (timestamp, timestamp),
                )
                target_state = TaskState.PAUSED_LOGIN
                pause_reason = "登录态失效，已暂停等待用户扫码。"
                coverage_conclusion = "登录失效导致当前覆盖不完整。"
            else:
                gate_cursor = self._connection.execute(
                    """
                    UPDATE risk_state
                    SET paused = 1, reason_code = ?, detected_at = ?, cleared_at = NULL,
                        clear_confirmation = NULL, updated_at = ?
                    WHERE singleton_id = 1 AND paused = 0
                    """,
                    (signal.kind.value, timestamp, timestamp),
                )
                target_state = TaskState.PAUSED_RISK
                pause_reason = "检测到平台风险，已停止全部平台外呼。"
                coverage_conclusion = "平台风险导致当前覆盖不完整。"

            if gate_cursor.rowcount == 1:
                self._connection.execute(
                    """
                    INSERT INTO risk_event(job_id, event_kind, detected_at, safe_details_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        signal.kind.value,
                        timestamp,
                        _safe_signal_json(kind, signal),
                    ),
                )

            checkpoint_succeeded = False
            if worker_lease_live and failure_checkpoint is not None:
                self._connection.execute("SAVEPOINT risk_failure_checkpoint")
                try:
                    failure_checkpoint(self._connection, int(event["budget_event_id"]))
                    if worker_fence is not None:
                        self._assert_worker_lease(worker_fence, current_time)
                    if is_shortlist_refresh:
                        _assert_shortlist_refresh_failure_settled(
                            self._connection,
                            budget_event_id=int(event["budget_event_id"]),
                        )
                except WorkerLeaseLostError:
                    self._connection.execute("ROLLBACK TO SAVEPOINT risk_failure_checkpoint")
                    self._connection.execute("RELEASE SAVEPOINT risk_failure_checkpoint")
                    raise
                except Exception:
                    self._connection.execute("ROLLBACK TO SAVEPOINT risk_failure_checkpoint")
                    self._connection.execute("RELEASE SAVEPOINT risk_failure_checkpoint")
                    checkpoint_failed = True
                else:
                    self._connection.execute("RELEASE SAVEPOINT risk_failure_checkpoint")
                    checkpoint_succeeded = True
            if worker_fence is not None and not worker_lease_live:
                _settle_expired_worker_risk_operation(
                    self._connection,
                    event=event,
                    kind=kind,
                    failed_at=current_time,
                )
            elif is_shortlist_refresh and not checkpoint_succeeded:
                if failure_checkpoint is None:
                    checkpoint_failed = True
                _fallback_shortlist_refresh_failure(
                    self._connection,
                    budget_event_id=int(event["budget_event_id"]),
                    failed_at=current_time,
                )
                if worker_fence is not None:
                    self._assert_worker_lease(worker_fence, current_time)

            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'failed'
                WHERE reservation_id = ? AND outcome = 'platform_called'
                """,
                (reservation_id,),
            )
            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'cancelled_without_call'
                WHERE outcome = 'reserved'
                """
            )
            self._release_active_operation(
                reservation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )
            placeholders = ",".join("?" for _ in _PAUSABLE_PLATFORM_STATES)
            pausable_values = tuple(state.value for state in sorted(_PAUSABLE_PLATFORM_STATES, key=str))
            self._connection.execute(
                f"""
                UPDATE research_job
                SET blocked_from_state = CASE
                        WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                    END,
                    state = ?, pause_reason = ?,
                    resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                    coverage_state = CASE
                        WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                    END,
                    coverage_conclusion = ?, updated_at = ?,
                    started_at = COALESCE(started_at, ?), revision = revision + 1
                WHERE state IN ({placeholders})
                """,
                (
                    target_state.value,
                    pause_reason,
                    coverage_conclusion,
                    timestamp,
                    timestamp,
                    *pausable_values,
                ),
            )
        if checkpoint_failed:
            self._process_latch.trip()
            raise SafetyStorageError("风险暂停已持久化，但领域失败检查点未能同步，当前进程已停止平台外呼。")

    def trip_passive_http_risk(
        self,
        job_id: str,
        signal: RiskSignal,
        *,
        operation_id: str,
        expected_job_revision: int,
        worker_fence: WorkerFenceIdentity,
        failure_checkpoint: Callable[[sqlite3.Connection], None] | None = None,
        now: datetime | None = None,
    ) -> None:
        """持久暂停不占导航预算的静态资源 403/429，并收敛当前本地检查点。"""
        current_time = _ensure_utc(now)
        _validate_identifier(job_id, "任务 ID")
        _validate_identifier(operation_id, "静态资源操作 ID")
        _validate_risk_signal(signal)
        if signal.kind not in {RiskKind.HTTP_403, RiskKind.HTTP_429}:
            raise SafetyInputError("静态资源只能提交 403 或 429 风险信号。")
        self._process_risk_paused = True
        timestamp = _format_time(current_time)
        checkpoint_failed = False
        with self._trip_failure_guard(), self._transaction():
            risk = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
            job = self._connection.execute(
                "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if risk is None or job is None:
                raise SafetyStorageError("静态资源风险缺少持久安全状态。")

            if bool(risk["paused"]):
                gate = self._connection.execute(
                    "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
                ).fetchone()
                if gate is None:
                    raise SafetyStorageError("静态资源风险缺少平台单飞闸门。")
                if gate["active_operation_id"] is None:
                    return
                if str(gate["active_operation_id"]) != operation_id:
                    raise SafetyInputError("风险已暂停，当前静态资源操作不再拥有平台单飞槽。")
                self._assert_worker_risk_identity(worker_fence, current_time)
                self._assert_active_operation(
                    operation_id,
                    _STATIC_RESOURCE_OPERATION_KIND,
                    ReservationOutcome.PLATFORM_CALLED.value,
                    job_id=None,
                    worker_fence=worker_fence,
                )
                self._release_active_operation(
                    operation_id,
                    expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                    worker_fence=worker_fence,
                )
                return
            worker_lease_live = self._assert_worker_risk_identity(worker_fence, current_time)
            self._assert_active_operation(
                operation_id,
                _STATIC_RESOURCE_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
                worker_fence=worker_fence,
            )

            risk_cursor = self._connection.execute(
                """
                UPDATE risk_state
                SET paused = 1, reason_code = ?, detected_at = ?, cleared_at = NULL,
                    clear_confirmation = NULL, updated_at = ?
                WHERE singleton_id = 1 AND paused = 0
                """,
                (signal.kind.value, timestamp, timestamp),
            )
            if risk_cursor.rowcount == 1:
                self._connection.execute(
                    """
                    INSERT INTO risk_event(job_id, event_kind, detected_at, safe_details_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        signal.kind.value,
                        timestamp,
                        _safe_signal_json("image", signal),
                    ),
                )

            checkpoint_allowed = bool(
                worker_lease_live
                and not bool(job["cancel_requested"])
                and int(job["revision"]) == expected_job_revision
                and TaskState(str(job["state"])) is TaskState.ENRICHING
            )
            if checkpoint_allowed and failure_checkpoint is not None:
                self._connection.execute("SAVEPOINT passive_risk_failure_checkpoint")
                try:
                    failure_checkpoint(self._connection)
                    self._assert_worker_lease(worker_fence, current_time)
                except WorkerLeaseLostError:
                    self._connection.execute("ROLLBACK TO SAVEPOINT passive_risk_failure_checkpoint")
                    self._connection.execute("RELEASE SAVEPOINT passive_risk_failure_checkpoint")
                    raise
                except Exception:
                    self._connection.execute("ROLLBACK TO SAVEPOINT passive_risk_failure_checkpoint")
                    self._connection.execute("RELEASE SAVEPOINT passive_risk_failure_checkpoint")
                    checkpoint_failed = True
                else:
                    self._connection.execute("RELEASE SAVEPOINT passive_risk_failure_checkpoint")

            self._release_active_operation(
                operation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )

            placeholders = ",".join("?" for _ in _PAUSABLE_PLATFORM_STATES)
            pausable_values = tuple(state.value for state in sorted(_PAUSABLE_PLATFORM_STATES, key=str))
            self._connection.execute(
                f"""
                UPDATE research_job
                SET blocked_from_state = CASE
                        WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                    END,
                    state = 'paused_risk',
                    pause_reason = '静态图片返回平台风险状态，已停止全部平台外呼。',
                    resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                    coverage_state = CASE
                        WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                    END,
                    coverage_conclusion = '图片 CDN 风险导致当前覆盖不完整。',
                    updated_at = ?, started_at = COALESCE(started_at, ?),
                    revision = revision + 1
                WHERE state IN ({placeholders})
                """,
                (timestamp, timestamp, *pausable_values),
            )
        if checkpoint_failed:
            self._process_latch.trip()
            raise SafetyStorageError("静态资源风险暂停已持久化，但图片失败检查点未能同步，当前进程已停止外呼。")

    def begin_static_resource_call(
        self,
        operation_id: str,
        job_id: str,
        *,
        expected_job_revision: int,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """原子复检持久安全状态，并占用与平台导航和登录共享的单飞槽。"""
        current_time = _ensure_utc(now)
        _validate_identifier(operation_id, "静态资源操作 ID")
        _validate_identifier(job_id, "任务 ID")
        self._raise_if_process_blocked()
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            self._raise_if_database_paused()
            quarantine_until = self._quarantine_until()
            if quarantine_until is not None and current_time < quarantine_until:
                raise PlatformRecoveryWaitingError(quarantine_until)
            job = self._connection.execute(
                "SELECT state, revision, cancel_requested FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if (
                job is None
                or bool(job["cancel_requested"])
                or int(job["revision"]) != expected_job_revision
                or TaskState(str(job["state"])) is not TaskState.ENRICHING
            ):
                raise SafetyInputError("静态资源所属任务已变化，禁止发起网络请求。")
            # 静态图片不消耗导航预算；复用登录形态的无预算槽，使旧版本数据库也能安全单飞。
            # 若进程在请求中崩溃，worker 会按登录中断保守暂停，绝不会自动清除登录或风险状态。
            self._acquire_active_operation(
                operation_id,
                _STATIC_RESOURCE_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
                acquired_at=current_time,
                called_at=current_time,
                worker_fence=worker_fence,
            )

    def finish_static_resource_call(
        self,
        operation_id: str,
        *,
        worker_fence: WorkerFenceIdentity,
        now: datetime | None = None,
    ) -> None:
        """释放一次静态资源调用；不会修改或清除登录、风险暂停。"""
        current_time = _ensure_utc(now)
        _validate_identifier(operation_id, "静态资源操作 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            self._assert_worker_lease(worker_fence, current_time)
            self._assert_active_operation(
                operation_id,
                _STATIC_RESOURCE_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
                worker_fence=worker_fence,
            )
            self._release_active_operation(
                operation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                worker_fence=worker_fence,
            )

    def begin_login_call(
        self,
        operation_id: str,
        *,
        now: datetime | None = None,
    ) -> None:
        """在同一持久单飞槽位中原子授权一次显式扫码导航。"""
        current_time = _ensure_utc(now)
        _validate_identifier(operation_id, "登录操作 ID")
        self._raise_if_process_failed_closed()
        if self._process_risk_paused:
            raise RiskPausedError("平台风控已暂停，doctor 确认前不能打开登录页面。")
        with self._transaction():
            quarantine_until = self._quarantine_until()
            if quarantine_until is not None and current_time < quarantine_until:
                raise PlatformRecoveryWaitingError(quarantine_until)
            risk_row = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
            if risk_row is None:
                raise SafetyStorageError("风险安全闸门缺失，当前进程已停止平台外呼。")
            if bool(risk_row["paused"]):
                self._process_risk_paused = True
                raise RiskPausedError("平台风控已暂停，doctor 确认前不能打开登录页面。")
            self._acquire_active_operation(
                operation_id,
                _LOGIN_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
                acquired_at=current_time,
                called_at=current_time,
            )

    def abort_login_call(self, operation_id: str) -> None:
        """登录未成功保存时仅释放对应活动槽位，不清除任何暂停。"""
        _validate_identifier(operation_id, "登录操作 ID")
        self._raise_if_process_failed_closed()
        with self._transaction():
            self._assert_active_operation(
                operation_id,
                _LOGIN_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
            )
            self._release_active_operation(
                operation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
            )

    def complete_login_after_state_saved(
        self,
        operation_id: str,
        *,
        now: datetime | None = None,
    ) -> int:
        """仅在匹配的扫码状态已加密保存后，原子清暂停并释放单飞槽位。"""
        current_time = _ensure_utc(now)
        _validate_identifier(operation_id, "登录操作 ID")
        timestamp = _format_time(current_time)
        self._raise_if_process_failed_closed()
        completion_error: RiskPausedError | None = None
        with self._transaction():
            self._assert_active_operation(
                operation_id,
                _LOGIN_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
            )
            risk_row = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
            if risk_row is None:
                raise SafetyStorageError("风险安全闸门缺失，当前进程已停止平台外呼。")
            risk_paused = bool(risk_row["paused"])
            restored = 0
            if risk_paused:
                self._release_active_operation(
                    operation_id,
                    expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                )
                completion_error = RiskPausedError("扫码期间检测到平台风控，登录暂停未被清除。")
            else:
                self._connection.execute(
                    """
                    UPDATE platform_gate
                    SET login_paused = 0, reason_code = NULL, detected_at = NULL,
                        cleared_at = ?, clear_confirmation = '扫码登录成功', updated_at = ?
                    WHERE singleton_id = 1 AND login_paused = 1
                    """,
                    (timestamp, timestamp),
                )
                cursor = self._connection.execute(
                    """
                    UPDATE research_job
                    SET state = CASE
                            WHEN resume_at IS NOT NULL THEN 'waiting_budget'
                            ELSE blocked_from_state
                        END,
                        pause_reason = CASE
                            WHEN resume_at IS NOT NULL
                                THEN '达到固定安全等待窗口'
                            ELSE NULL
                        END,
                        blocked_from_state = CASE
                            WHEN resume_at IS NOT NULL THEN blocked_from_state ELSE NULL
                        END,
                        updated_at = ?, revision = revision + 1
                    WHERE state = 'paused_login' AND blocked_from_state IS NOT NULL
                    """,
                    (timestamp,),
                )
                restored = cursor.rowcount
                self._release_active_operation(
                    operation_id,
                    expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                )
        if completion_error is not None:
            self._process_risk_paused = True
            raise completion_error
        self._process_login_paused = False
        return restored

    def trip_login_risk(
        self,
        operation_id: str,
        signal: RiskSignal,
        *,
        now: datetime | None = None,
    ) -> None:
        """将扫码入口发现的真正风险原子持久化，且事件不关联研究任务。"""
        current_time = _ensure_utc(now)
        _validate_identifier(operation_id, "登录操作 ID")
        _validate_risk_signal(signal)
        if signal.kind is RiskKind.LOGIN_REQUIRED:
            raise SafetyInputError("扫码入口不能把预期登录需求作为平台风险。")
        self._process_risk_paused = True
        timestamp = _format_time(current_time)
        with self._trip_failure_guard(), self._transaction():
            self._assert_active_operation(
                operation_id,
                _LOGIN_OPERATION_KIND,
                ReservationOutcome.PLATFORM_CALLED.value,
                job_id=None,
            )
            gate_cursor = self._connection.execute(
                """
                UPDATE risk_state
                SET paused = 1, reason_code = ?, detected_at = ?, cleared_at = NULL,
                    clear_confirmation = NULL, updated_at = ?
                WHERE singleton_id = 1 AND paused = 0
                """,
                (signal.kind.value, timestamp, timestamp),
            )
            if gate_cursor.rowcount == 1:
                self._connection.execute(
                    """
                    INSERT INTO risk_event(job_id, event_kind, detected_at, safe_details_json)
                    VALUES (NULL, ?, ?, ?)
                    """,
                    (
                        signal.kind.value,
                        timestamp,
                        _safe_signal_json(_LOGIN_OPERATION_KIND, signal),
                    ),
                )
            self._connection.execute(
                """
                UPDATE budget_event SET outcome = 'cancelled_without_call'
                WHERE outcome = 'reserved'
                """
            )
            self._release_active_operation(
                operation_id,
                expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
            )
            placeholders = ",".join("?" for _ in _PAUSABLE_PLATFORM_STATES)
            pausable_values = tuple(state.value for state in sorted(_PAUSABLE_PLATFORM_STATES, key=str))
            self._connection.execute(
                f"""
                UPDATE research_job
                SET blocked_from_state = CASE
                        WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                    END,
                    state = 'paused_risk',
                    pause_reason = '检测到平台风险，已停止全部平台外呼。',
                    resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                    coverage_state = CASE
                        WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                    END,
                    coverage_conclusion = '平台风险导致当前覆盖不完整。',
                    updated_at = ?, started_at = COALESCE(started_at, ?),
                    revision = revision + 1
                WHERE state IN ({placeholders})
                """,
                (timestamp, timestamp, *pausable_values),
            )

    def fail_closed_authorized_call(
        self,
        operation_id: str,
        *,
        login: bool,
        worker_fence: WorkerFenceIdentity | None = None,
        failure_checkpoint: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> None:
        """收敛畸形传输结果并不可逆关闭当前进程的平台执行器。"""
        current_time = _ensure_utc(now)
        _validate_identifier(operation_id, "平台操作 ID")
        stale_fence = False
        try:
            with self._transaction():
                if login:
                    self._assert_active_operation(
                        operation_id,
                        _LOGIN_OPERATION_KIND,
                        ReservationOutcome.PLATFORM_CALLED.value,
                        job_id=None,
                        worker_fence=None,
                    )
                else:
                    if worker_fence is None:
                        self._assert_unfenced_research_allowed()
                    else:
                        self._assert_worker_lease(worker_fence, current_time)
                    event = self._connection.execute(
                        """
                        SELECT * FROM budget_event
                        WHERE reservation_id = ?
                        """,
                        (operation_id,),
                    ).fetchone()
                    if event is None or str(event["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value:
                        raise SafetyStorageError("畸形结果没有匹配的已授权平台调用。")
                    self._assert_event_worker_fence(event, worker_fence)
                    self._assert_active_operation(
                        operation_id,
                        str(event["navigation_kind"]),
                        ReservationOutcome.PLATFORM_CALLED.value,
                        job_id=str(event["job_id"]),
                        worker_fence=worker_fence,
                    )
                    is_shortlist_refresh = _is_shortlist_refresh_event(
                        self._connection,
                        budget_event_id=int(event["budget_event_id"]),
                    )
                    refresh_checkpoint_succeeded = False
                    if is_shortlist_refresh and failure_checkpoint is not None:
                        self._connection.execute("SAVEPOINT fail_closed_refresh_checkpoint")
                        try:
                            failure_checkpoint(self._connection, int(event["budget_event_id"]))
                            if worker_fence is not None:
                                self._assert_worker_lease(worker_fence, current_time)
                            _assert_shortlist_refresh_failure_settled(
                                self._connection,
                                budget_event_id=int(event["budget_event_id"]),
                            )
                        except WorkerLeaseLostError:
                            self._connection.execute("ROLLBACK TO SAVEPOINT fail_closed_refresh_checkpoint")
                            self._connection.execute("RELEASE SAVEPOINT fail_closed_refresh_checkpoint")
                            raise
                        except Exception:
                            self._connection.execute("ROLLBACK TO SAVEPOINT fail_closed_refresh_checkpoint")
                            self._connection.execute("RELEASE SAVEPOINT fail_closed_refresh_checkpoint")
                        else:
                            self._connection.execute("RELEASE SAVEPOINT fail_closed_refresh_checkpoint")
                            refresh_checkpoint_succeeded = True
                    elif not is_shortlist_refresh and failure_checkpoint is not None:
                        with self._trip_failure_guard():
                            failure_checkpoint(self._connection, int(event["budget_event_id"]))
                        if worker_fence is not None:
                            self._assert_worker_lease(worker_fence, current_time)
                    if is_shortlist_refresh and not refresh_checkpoint_succeeded:
                        _fallback_shortlist_refresh_failure(
                            self._connection,
                            budget_event_id=int(event["budget_event_id"]),
                            failed_at=current_time,
                        )
                        if worker_fence is not None:
                            self._assert_worker_lease(worker_fence, current_time)
                    self._connection.execute(
                        """
                        UPDATE budget_event SET outcome = 'failed'
                        WHERE reservation_id = ? AND outcome = 'platform_called'
                        """,
                        (operation_id,),
                    )
                self._release_active_operation(
                    operation_id,
                    expected_phase=ReservationOutcome.PLATFORM_CALLED.value,
                    worker_fence=None if login else worker_fence,
                )
        except WorkerLeaseLostError:
            stale_fence = True
            raise
        finally:
            if not stale_fence:
                self._process_latch.trip()

    def resume_waiting_job(
        self,
        job_id: str,
        *,
        expected_revision: int,
        worker_fence: WorkerFenceIdentity | None = None,
        now: datetime | None = None,
    ) -> ResumeResult:
        """仅在固定 resume_at 到期后恢复预算等待任务。"""
        current_time = _ensure_utc(now)
        self._raise_if_process_blocked()
        with self._transaction():
            if worker_fence is not None:
                self._assert_worker_lease(worker_fence, current_time)
            else:
                self._assert_unfenced_research_allowed()
            self._raise_if_database_paused()
            quarantine_until = self._quarantine_until()
            if quarantine_until is not None and current_time < quarantine_until:
                raise PlatformRecoveryWaitingError(quarantine_until)
            row = self._connection.execute(
                "SELECT * FROM research_job WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise SafetyInputError("研究任务不存在。")
            revision = int(row["revision"])
            if revision != expected_revision or str(row["state"]) != TaskState.WAITING_BUDGET.value:
                raise SafetyInputError("预算等待任务状态已变化。")
            resume_at = _parse_optional_time(row["resume_at"])
            blocked_from_state = row["blocked_from_state"]
            if resume_at is None or blocked_from_state is None:
                raise SafetyStorageError("预算等待任务缺少恢复检查点。")
            if current_time < resume_at:
                raise BudgetWaitingError(resume_at)
            restored_state = TaskState(str(blocked_from_state))
            cursor = self._connection.execute(
                """
                UPDATE research_job
                SET state = ?, blocked_from_state = NULL, resume_at = NULL, pause_reason = NULL,
                    updated_at = ?, revision = revision + 1
                WHERE job_id = ? AND state = 'waiting_budget' AND revision = ?
                """,
                (restored_state.value, _format_time(current_time), job_id, revision),
            )
            if cursor.rowcount != 1:
                raise SafetyInputError("预算等待任务状态已变化。")
            return ResumeResult(job_id=job_id, state=restored_state, revision=revision + 1)

    def get_budget_snapshot(
        self,
        kind: NavigationKind,
        *,
        job_id: str | None = None,
        now: datetime | None = None,
    ) -> BudgetSnapshot:
        """读取预算使用量和真实调用量，不改变任何状态。"""
        current_time = _ensure_utc(now)
        two_hour_cutoff = _format_time(current_time - _TWO_HOURS)
        day_cutoff = _format_time(current_time - _ROLLING_DAY)
        used_two_hours = self._sum_used(kind, two_hour_cutoff)
        used_day = self._sum_used(kind, day_cutoff)
        actual_two_hours = self._sum_actual(kind, two_hour_cutoff)
        actual_day = self._sum_actual(kind, day_cutoff)
        task_used = None if job_id is None else self._task_used(job_id, kind)
        return BudgetSnapshot(
            kind=kind,
            used_two_hours=used_two_hours,
            used_rolling_day=used_day,
            actual_calls_two_hours=actual_two_hours,
            actual_calls_rolling_day=actual_day,
            task_used=task_used,
        )

    def _query_probe_runtime_row(self, probe_id: int) -> sqlite3.Row:
        row = self._connection.execute(
            """
            SELECT probe.*, draft.state AS draft_state, draft.expires_at,
                   draft.attempt_count AS draft_attempt_count
            FROM query_probe probe
            JOIN research_draft draft ON draft.draft_id = probe.draft_id
            WHERE probe.probe_id = ?
            """,
            (probe_id,),
        ).fetchone()
        if row is None:
            raise SafetyInputError("关键词预览不存在。")
        return row

    def _query_probe_budget_event(self, probe_id: int, reservation_id: str) -> sqlite3.Row:
        probe = self._query_probe_runtime_row(probe_id)
        if probe["budget_event_id"] is None:
            raise SafetyInputError("关键词预览尚未绑定预算事件。")
        event = self._connection.execute(
            "SELECT * FROM budget_event WHERE budget_event_id = ? AND reservation_id = ?",
            (int(probe["budget_event_id"]), reservation_id),
        ).fetchone()
        if event is None or event["job_id"] is not None or str(event["navigation_kind"]) != NavigationKind.SEARCH.value:
            raise SafetyStorageError("关键词预览与搜索预算事件绑定不一致。")
        return event

    def _assert_query_probe_failed_checkpoint(self, probe_id: int, budget_event_id: int) -> None:
        probe = self._connection.execute(
            """
            SELECT status, decision_reason, finished_at, budget_event_id
            FROM query_probe WHERE probe_id = ?
            """,
            (probe_id,),
        ).fetchone()
        if (
            probe is None
            or probe["budget_event_id"] is None
            or int(probe["budget_event_id"]) != budget_event_id
            or str(probe["status"]) not in {"partial", "paused_login", "paused_risk", "failed"}
            or probe["decision_reason"] is None
            or probe["finished_at"] is None
        ):
            raise SafetyStorageError("关键词预览失败检查点未完整结算。")

    def _fallback_query_probe_failure(
        self,
        probe_id: int,
        *,
        budget_event_id: int,
        status: str,
        reason: str,
        timestamp: str,
    ) -> None:
        probe = self._query_probe_runtime_row(probe_id)
        cursor = self._connection.execute(
            """
            UPDATE query_probe
            SET status = ?, decision_reason = ?, finished_at = ?
            WHERE probe_id = ? AND status = 'collecting' AND budget_event_id = ?
            """,
            (status, reason, timestamp, probe_id, budget_event_id),
        )
        if cursor.rowcount != 1:
            raise SafetyStorageError("关键词预览保守失败检查点无法持久化。")
        next_state = (
            "needs_user_input"
            if status in {"paused_login", "paused_risk"} or int(probe["draft_attempt_count"]) >= 3
            else "draft"
        )
        self._connection.execute(
            "UPDATE research_draft SET state = ?, updated_at = ? WHERE draft_id = ?",
            (next_state, timestamp, str(probe["draft_id"])),
        )

    def _pause_active_jobs(
        self,
        *,
        target_state: TaskState,
        pause_reason: str,
        coverage_conclusion: str,
        timestamp: str,
    ) -> None:
        placeholders = ",".join("?" for _ in _PAUSABLE_PLATFORM_STATES)
        pausable_values = tuple(state.value for state in sorted(_PAUSABLE_PLATFORM_STATES, key=str))
        self._connection.execute(
            f"""
            UPDATE research_job
            SET blocked_from_state = CASE
                    WHEN state = 'waiting_budget' THEN blocked_from_state ELSE state
                END,
                state = ?, pause_reason = ?,
                resume_at = CASE WHEN state = 'waiting_budget' THEN resume_at ELSE NULL END,
                coverage_state = CASE
                    WHEN coverage_state = 'not_started' THEN coverage_state ELSE 'partial'
                END,
                coverage_conclusion = ?, updated_at = ?,
                started_at = COALESCE(started_at, ?), revision = revision + 1
            WHERE state IN ({placeholders})
            """,
            (
                target_state.value,
                pause_reason,
                coverage_conclusion,
                timestamp,
                timestamp,
                *pausable_values,
            ),
        )

    def _acquire_active_operation(
        self,
        operation_id: str,
        kind: str,
        phase: str,
        *,
        job_id: str | None,
        acquired_at: datetime,
        called_at: datetime | None = None,
        worker_fence: WorkerFenceIdentity | None = None,
    ) -> None:
        acquired_timestamp = _format_time(acquired_at)
        called_timestamp = None if called_at is None else _format_time(called_at)
        worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
        cursor = self._connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_id = ?, active_operation_kind = ?,
                active_operation_phase = ?, active_job_id = ?, active_acquired_at = ?,
                active_called_at = ?, active_worker_owner_id = ?, active_fencing_token = ?,
                updated_at = ?
            WHERE singleton_id = 1 AND active_operation_id IS NULL
            """,
            (
                operation_id,
                kind,
                phase,
                job_id,
                acquired_timestamp,
                called_timestamp,
                worker_owner_id,
                fencing_token,
                acquired_timestamp,
            ),
        )
        if cursor.rowcount == 1:
            return
        gate = self._connection.execute(
            "SELECT active_operation_id FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        if gate is None:
            raise SafetyStorageError("平台单飞闸门缺失，当前进程已停止平台外呼。")
        raise PlatformCallBusyError("已有全局平台调用正在处理，请稍后重试。")

    def _assert_active_operation(
        self,
        operation_id: str,
        kind: str,
        phase: str,
        *,
        job_id: str | None,
        worker_fence: WorkerFenceIdentity | None = None,
    ) -> None:
        gate = self._connection.execute(
            """
            SELECT active_operation_id, active_operation_kind, active_operation_phase,
                   active_job_id, active_worker_owner_id, active_fencing_token
            FROM platform_gate WHERE singleton_id = 1
            """
        ).fetchone()
        if gate is None:
            raise SafetyStorageError("平台单飞闸门缺失，当前进程已停止平台外呼。")
        stored_job_id = None if gate["active_job_id"] is None else str(gate["active_job_id"])
        if (
            gate["active_operation_id"] is None
            or str(gate["active_operation_id"]) != operation_id
            or str(gate["active_operation_kind"]) != kind
            or str(gate["active_operation_phase"]) != phase
            or stored_job_id != job_id
        ):
            raise SafetyStorageError("平台单飞闸门与调用账本不一致，当前进程已停止外呼。")
        self._assert_stored_worker_fence(
            gate["active_worker_owner_id"],
            gate["active_fencing_token"],
            worker_fence,
        )

    def _advance_active_operation(
        self,
        operation_id: str,
        *,
        called_at: datetime,
        worker_fence: WorkerFenceIdentity | None = None,
    ) -> None:
        timestamp = _format_time(called_at)
        worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
        cursor = self._connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_phase = 'platform_called', active_called_at = ?, updated_at = ?
            WHERE singleton_id = 1 AND active_operation_id = ?
              AND active_operation_phase = 'reserved'
              AND (
                    (? IS NULL AND active_worker_owner_id IS NULL AND active_fencing_token IS NULL)
                    OR (active_worker_owner_id = ? AND active_fencing_token = ?)
                  )
            """,
            (
                timestamp,
                timestamp,
                operation_id,
                worker_owner_id,
                worker_owner_id,
                fencing_token,
            ),
        )
        if cursor.rowcount != 1:
            raise SafetyStorageError("平台单飞闸门无法授权，当前进程已停止外呼。")

    def _release_active_operation(
        self,
        operation_id: str,
        *,
        expected_phase: str,
        worker_fence: WorkerFenceIdentity | None = None,
    ) -> None:
        worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
        cursor = self._connection.execute(
            """
            UPDATE platform_gate
            SET active_operation_id = NULL, active_operation_kind = NULL,
                active_operation_phase = NULL, active_job_id = NULL,
                active_acquired_at = NULL, active_called_at = NULL,
                active_worker_owner_id = NULL, active_fencing_token = NULL,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE singleton_id = 1 AND active_operation_id = ?
              AND active_operation_phase = ?
              AND (
                    (? IS NULL AND active_worker_owner_id IS NULL AND active_fencing_token IS NULL)
                    OR (active_worker_owner_id = ? AND active_fencing_token = ?)
                  )
            """,
            (
                operation_id,
                expected_phase,
                worker_owner_id,
                worker_owner_id,
                fencing_token,
            ),
        )
        if cursor.rowcount != 1:
            raise SafetyStorageError("平台单飞闸门无法释放，当前进程已停止外呼。")

    def _assert_event_worker_fence(
        self,
        event: sqlite3.Row,
        worker_fence: WorkerFenceIdentity | None,
    ) -> None:
        self._assert_stored_worker_fence(
            event["worker_owner_id"],
            event["worker_fencing_token"],
            worker_fence,
        )

    def _assert_stored_worker_fence(
        self,
        stored_owner: object,
        stored_token: object,
        worker_fence: WorkerFenceIdentity | None,
    ) -> None:
        worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
        normalized_owner = None if stored_owner is None else str(stored_owner)
        if stored_token is not None and type(stored_token) is not int:
            raise SafetyStorageError("持久 worker fencing token 类型无效。")
        normalized_token = stored_token
        if normalized_owner != worker_owner_id or normalized_token != fencing_token:
            raise WorkerLeaseLostError("worker fencing 已变化，旧执行器必须立即停止。")

    def _assert_worker_lease(
        self,
        worker_fence: WorkerFenceIdentity,
        now: datetime,
    ) -> None:
        worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
        row = self._connection.execute(
            """
            SELECT owner_id, fencing_token, expires_at
            FROM worker_lease WHERE lease_name = 'platform'
            """
        ).fetchone()
        if (
            row is None
            or str(row["owner_id"]) != worker_owner_id
            or int(row["fencing_token"]) != fencing_token
            or _parse_time(str(row["expires_at"])) <= now
        ):
            raise WorkerLeaseLostError("worker 租约已过期或被接管，禁止继续平台操作。")

    def _assert_worker_risk_identity(
        self,
        worker_fence: WorkerFenceIdentity,
        now: datetime,
    ) -> bool:
        """确认风险报告者尚未被接管，并返回其租约是否仍有效。"""
        worker_owner_id, fencing_token = _worker_fence_values(worker_fence)
        row = self._connection.execute(
            """
            SELECT owner_id, fencing_token, expires_at
            FROM worker_lease WHERE lease_name = 'platform'
            """
        ).fetchone()
        if row is None or str(row["owner_id"]) != worker_owner_id or int(row["fencing_token"]) != fencing_token:
            raise WorkerLeaseLostError("风险响应所属 worker 已被接管，旧执行器禁止修改安全状态。")
        return _parse_time(str(row["expires_at"])) > now

    def _assert_unfenced_research_allowed(self) -> None:
        row = self._connection.execute("SELECT 1 FROM worker_lease WHERE lease_name = 'platform'").fetchone()
        if row is not None:
            raise WorkerLeaseLostError("worker 租约体系已启用，禁止无 fencing 的研究操作。")

    def _quarantine_until(self) -> datetime | None:
        row = self._connection.execute("SELECT quarantine_until FROM platform_gate WHERE singleton_id = 1").fetchone()
        if row is None:
            raise SafetyStorageError("平台单飞闸门缺失，当前进程已停止平台外呼。")
        return _parse_optional_time(row["quarantine_until"])

    def _calculate_ready_at(
        self,
        kind: NavigationKind,
        policy: NavigationPolicy,
        now: datetime,
    ) -> datetime:
        ready_times = [now]
        quarantine_until = self._quarantine_until()
        if quarantine_until is not None:
            ready_times.append(quarantine_until)
        ready_times.append(
            self._window_ready_at(
                kind,
                now,
                window=_TWO_HOURS,
                limit=policy.two_hour_limit,
            )
        )
        if policy.daily_limit is not None:
            ready_times.append(
                self._window_ready_at(
                    kind,
                    now,
                    window=_ROLLING_DAY,
                    limit=policy.daily_limit,
                )
            )

        last_call = self._connection.execute(
            """
            SELECT budget_event_id, platform_called_at FROM budget_event
            WHERE platform_called_at IS NOT NULL
            ORDER BY platform_called_at DESC, budget_event_id DESC
            LIMIT 1
            """
        ).fetchone()
        if last_call is not None:
            last_called_at = _parse_time(str(last_call["platform_called_at"]))
            interval = _stable_interval_seconds(kind, int(last_call["budget_event_id"]), policy)
            ready_times.append(last_called_at + timedelta(seconds=interval))

        last_kind_call = self._connection.execute(
            """
            SELECT platform_called_at FROM budget_event
            WHERE navigation_kind = ? AND platform_called_at IS NOT NULL
            ORDER BY platform_called_at DESC, budget_event_id DESC
            LIMIT 1
            """,
            (kind.value,),
        ).fetchone()
        if last_kind_call is not None:
            last_kind_called_at = _parse_time(str(last_kind_call["platform_called_at"]))
            actual_units = int(
                self._connection.execute(
                    """
                    SELECT COALESCE(sum(units), 0) FROM budget_event
                    WHERE navigation_kind = ? AND platform_called_at IS NOT NULL
                    """,
                    (kind.value,),
                ).fetchone()[0]
            )
            if actual_units > 0 and actual_units % policy.cooldown_after == 0:
                ready_times.append(last_kind_called_at + timedelta(seconds=policy.cooldown_seconds))
        return max(ready_times)

    def _window_ready_at(
        self,
        kind: NavigationKind,
        now: datetime,
        *,
        window: timedelta,
        limit: int,
    ) -> datetime:
        cutoff = _format_time(now - window)
        rows = list(
            self._connection.execute(
                """
                SELECT units, COALESCE(platform_called_at, reserved_at) AS budget_at
                FROM budget_event
                WHERE navigation_kind = ?
                  AND outcome != 'cancelled_without_call'
                  AND COALESCE(platform_called_at, reserved_at) > ?
                ORDER BY budget_at, budget_event_id
                """,
                (kind.value, cutoff),
            )
        )
        used = sum(int(row["units"]) for row in rows)
        if used + 1 <= limit:
            return now
        units_to_release = used + 1 - limit
        released = 0
        for row in rows:
            released += int(row["units"])
            if released >= units_to_release:
                return _parse_time(str(row["budget_at"])) + window
        raise SafetyStorageError("滚动预算记录无法计算恢复时间。")

    def _sum_used(self, kind: NavigationKind, cutoff: str) -> int:
        return int(
            self._connection.execute(
                """
                SELECT COALESCE(sum(units), 0) FROM budget_event
                WHERE navigation_kind = ?
                  AND outcome != 'cancelled_without_call'
                  AND COALESCE(platform_called_at, reserved_at) > ?
                """,
                (kind.value, cutoff),
            ).fetchone()[0]
        )

    def _sum_actual(self, kind: NavigationKind, cutoff: str) -> int:
        return int(
            self._connection.execute(
                """
                SELECT COALESCE(sum(units), 0) FROM budget_event
                WHERE navigation_kind = ?
                  AND platform_called_at IS NOT NULL
                  AND platform_called_at > ?
                """,
                (kind.value, cutoff),
            ).fetchone()[0]
        )

    def _task_used(self, job_id: str, kind: NavigationKind) -> int:
        return int(
            self._connection.execute(
                """
                SELECT COALESCE(sum(units), 0) FROM budget_event
                WHERE job_id = ? AND navigation_kind = ?
                  AND outcome != 'cancelled_without_call'
                """,
                (job_id, kind.value),
            ).fetchone()[0]
        )

    def _raise_if_process_failed_closed(self) -> None:
        if self._process_latch.failed:
            raise SafetyStorageError("安全状态持久化曾失败，当前进程已停止平台外呼。")

    def _raise_if_process_blocked(self) -> None:
        self._raise_if_process_failed_closed()
        if self._process_risk_paused:
            raise RiskPausedError("平台风险已暂停，doctor 确认前禁止平台外呼。")
        if self._process_login_paused:
            row = self._connection.execute("SELECT login_paused FROM platform_gate WHERE singleton_id = 1").fetchone()
            if row is None:
                self._process_latch.trip()
                raise SafetyStorageError("登录安全闸门缺失，当前进程已停止平台外呼。")
            if bool(row["login_paused"]):
                raise LoginPausedError("登录态已暂停，请先明确扫码恢复。")
            self._process_login_paused = False

    def _raise_if_database_paused(self) -> None:
        risk_row = self._connection.execute("SELECT paused FROM risk_state WHERE singleton_id = 1").fetchone()
        login_row = self._connection.execute("SELECT login_paused FROM platform_gate WHERE singleton_id = 1").fetchone()
        if risk_row is None or login_row is None:
            self._process_latch.trip()
            raise SafetyStorageError("安全闸门记录缺失，当前进程已停止平台外呼。")
        if bool(risk_row["paused"]):
            self._process_risk_paused = True
            raise RiskPausedError("平台风险已暂停，doctor 确认前禁止平台外呼。")
        if bool(login_row["login_paused"]):
            self._process_login_paused = True
            raise LoginPausedError("登录态已暂停，请先明确扫码恢复。")

    @contextmanager
    def _trip_failure_guard(self) -> Generator[None, None, None]:
        try:
            yield
        except WorkerLeaseLostError:
            raise
        except Exception:
            self._process_latch.trip()
            raise

    @contextmanager
    def _transaction(self) -> Generator[None, None, None]:
        if self._connection.in_transaction:
            raise SafetyInputError("安全仓库操作不能嵌套未完成事务。")
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            yield
            self._connection.commit()
        except SafetyStorageError:
            self._connection.rollback()
            self._process_latch.trip()
            raise
        except SafetyError:
            self._connection.rollback()
            raise
        except sqlite3.Error:
            self._connection.rollback()
            self._process_latch.trip()
            raise SafetyStorageError("安全状态无法持久化，当前进程已停止平台外呼。") from None
        except Exception:
            self._connection.rollback()
            self._process_latch.trip()
            raise


class GuardedPlatformNavigator:
    """唯一的预算授权、平台调用、分类与暂停编排门面。"""

    def __init__(
        self,
        repository: SafetyRepository,
        worker_fence: WorkerFenceIdentity | None = None,
        *,
        operation_timeout_seconds: float = RESEARCH_TRANSPORT_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if operation_timeout_seconds <= 0:
            raise SafetyInputError("平台传输超时必须大于零。")
        self._repository = repository
        self._worker_fence = worker_fence
        self._operation_timeout_seconds = operation_timeout_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._platform_lock = asyncio.Lock()

    async def execute[T](
        self,
        *,
        job_id: str,
        expected_job_revision: int,
        kind: NavigationKind,
        scope: NavigationScope = NavigationScope.DEFAULT,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
        commit_success: Callable[[sqlite3.Connection, T], None] | None = None,
        prepare_call: Callable[[sqlite3.Connection, int], None] | None = None,
        failure_checkpoint: Callable[[sqlite3.Connection, int], None] | None = None,
        cancelled_checkpoint: Callable[[sqlite3.Connection, int], None] | None = None,
        now: datetime | None = None,
    ) -> T:
        """持锁直到平台结果已完成记账或原子触发暂停。"""
        if self._worker_fence is not None and commit_success is None:
            raise SafetyInputError("持租约的平台调用必须提供原子检查点提交器。")
        if scope is NavigationScope.SHORTLIST_REFRESH and (
            self._worker_fence is None
            or commit_success is None
            or prepare_call is None
            or failure_checkpoint is None
            or cancelled_checkpoint is None
        ):
            raise SafetyInputError("短名单在售刷新必须持有 worker 租约并提供完整原子检查点。")
        async with self._platform_lock:
            reserve_time = self._stage_time(now)
            decision = self._repository.reserve(
                job_id,
                kind,
                operation_key,
                expected_job_revision=expected_job_revision,
                scope=scope,
                worker_fence=self._worker_fence,
                prepare_call=prepare_call,
                now=reserve_time,
            )
            if decision.status is ReservationStatus.WAITING:
                if decision.resume_at is None:
                    raise SafetyStorageError("预算等待结果缺少恢复时间。")
                raise BudgetWaitingError(decision.resume_at)
            if decision.status is ReservationStatus.TASK_EXHAUSTED:
                raise TaskNavigationLimitError("当前任务已达到卖家页面安全上限。")
            self._repository.authorize_platform_call(
                operation_key,
                scope=scope,
                worker_fence=self._worker_fence,
                now=self._stage_time(now),
            )
            try:
                async with asyncio.timeout(self._operation_timeout_seconds):
                    raw_response = await operation()
            except RiskHandoffError as error:
                signal = error.signal
                self._repository.trip_pause(
                    job_id,
                    operation_key,
                    kind,
                    signal,
                    worker_fence=self._worker_fence,
                    failure_checkpoint=failure_checkpoint,
                    now=self._stage_time(now),
                )
                if error.cancelled:
                    raise asyncio.CancelledError from None
                if signal.kind is RiskKind.LOGIN_REQUIRED:
                    raise LoginPausedError("登录态失效，已持久暂停并停止后续平台外呼。") from None
                raise RiskPausedError("检测到平台风险，已持久暂停并停止后续平台外呼。") from None
            except asyncio.CancelledError:
                if self._worker_fence is None:
                    self._repository.finish_call(
                        operation_key,
                        CompletionOutcome.FAILED,
                        failure_checkpoint=failure_checkpoint,
                        now=self._stage_time(now),
                    )
                raise
            except TimeoutError:
                if self._worker_fence is None:
                    self._repository.finish_call(
                        operation_key,
                        CompletionOutcome.FAILED,
                        failure_checkpoint=failure_checkpoint,
                        now=self._stage_time(now),
                    )
                raise PlatformNavigationError("平台导航超过固定超时，调用结果未知且禁止自动重试。") from None
            except SafetyInputError:
                self._repository.fail_closed_authorized_call(
                    operation_key,
                    login=False,
                    worker_fence=self._worker_fence,
                    failure_checkpoint=failure_checkpoint,
                    now=self._stage_time(now),
                )
                raise SafetyStorageError("平台传输证据无效，当前进程已停止平台外呼。") from None
            except Exception:
                self._repository.finish_call(
                    operation_key,
                    CompletionOutcome.FAILED,
                    worker_fence=self._worker_fence,
                    failure_checkpoint=failure_checkpoint,
                    now=self._stage_time(now),
                )
                raise PlatformNavigationError("平台导航失败，原始异常已丢弃。") from None

            try:
                response = cast(
                    NavigationResponse[T],
                    _require_navigation_response(raw_response),
                )
                signal = classify_risk(response.evidence)
            except (SafetyInputError, TypeError):
                self._repository.fail_closed_authorized_call(
                    operation_key,
                    login=False,
                    worker_fence=self._worker_fence,
                    failure_checkpoint=failure_checkpoint,
                    now=self._stage_time(now),
                )
                raise SafetyStorageError("平台传输证据无效，当前进程已停止平台外呼。") from None

            if signal is not None:
                self._repository.trip_pause(
                    job_id,
                    operation_key,
                    kind,
                    signal,
                    worker_fence=self._worker_fence,
                    failure_checkpoint=failure_checkpoint,
                    now=self._stage_time(now),
                )
                if signal.kind is RiskKind.LOGIN_REQUIRED:
                    raise LoginPausedError("登录态失效，已持久暂停并停止后续平台外呼。")
                raise RiskPausedError("检测到平台风险，已持久暂停并停止后续平台外呼。")
            if self._worker_fence is None:
                self._repository.finish_call(
                    operation_key,
                    CompletionOutcome.COMPLETED,
                    now=self._stage_time(now),
                )
            else:
                assert commit_success is not None
                self._repository.complete_with_checkpoint(
                    operation_key,
                    lambda connection: commit_success(connection, response.value),
                    scope=scope,
                    worker_fence=self._worker_fence,
                    cancelled_checkpoint=cancelled_checkpoint,
                    now=self._stage_time(now),
                )
            return response.value

    def _stage_time(self, unfenced_time: datetime | None) -> datetime | None:
        if self._worker_fence is None:
            return unfenced_time
        return _ensure_utc(self._clock())


class GuardedQueryProbeNavigator:
    """为无正式 job 的关键词第一页预览提供完整安全状态机。"""

    def __init__(
        self,
        repository: SafetyRepository,
        worker_fence: WorkerFenceIdentity,
        *,
        operation_timeout_seconds: float = RESEARCH_TRANSPORT_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if operation_timeout_seconds <= 0:
            raise SafetyInputError("平台传输超时必须大于零。")
        self._repository = repository
        self._worker_fence = worker_fence
        self._operation_timeout_seconds = operation_timeout_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._platform_lock = asyncio.Lock()

    async def execute[T](
        self,
        *,
        probe_id: int,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
        commit_success: Callable[[sqlite3.Connection, T, int], None],
        failure_checkpoint: Callable[[sqlite3.Connection, int, str, str], None],
        now: datetime | None = None,
    ) -> T:
        """只访问第一页，并在返回前原子结算 probe 与统一预算账本。"""
        async with self._platform_lock:
            reserve_time = self._stage_time(now)
            decision = self._repository.reserve_query_probe(
                probe_id,
                operation_key,
                worker_fence=self._worker_fence,
                now=reserve_time,
            )
            if decision.status is ReservationStatus.WAITING:
                if decision.resume_at is None:
                    raise SafetyStorageError("预览预算等待结果缺少恢复时间。")
                raise BudgetWaitingError(decision.resume_at)
            self._repository.authorize_query_probe_call(
                probe_id,
                operation_key,
                worker_fence=self._worker_fence,
                now=self._stage_time(now),
            )
            try:
                async with asyncio.timeout(self._operation_timeout_seconds):
                    raw_response = await operation()
            except RiskHandoffError as error:
                self._trip_pause(
                    probe_id,
                    operation_key,
                    error.signal,
                    failure_checkpoint,
                    now=now,
                )
                if error.cancelled:
                    raise asyncio.CancelledError from None
                if error.signal.kind is RiskKind.LOGIN_REQUIRED:
                    raise LoginPausedError("登录态失效，已持久暂停并停止后续平台外呼。") from None
                raise RiskPausedError("检测到平台风险，已持久暂停并停止后续平台外呼。") from None
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                raise PlatformNavigationError("预览导航超过固定超时，调用结果未知且禁止自动重试。") from None
            except SafetyInputError:
                self._fail_call(
                    probe_id,
                    operation_key,
                    failure_checkpoint,
                    reason="invalid_transport_evidence",
                    fail_closed=True,
                    now=now,
                )
                raise SafetyStorageError("预览传输证据无效，当前进程已停止平台外呼。") from None
            except Exception:
                self._fail_call(
                    probe_id,
                    operation_key,
                    failure_checkpoint,
                    reason="platform_navigation_failed",
                    now=now,
                )
                raise PlatformNavigationError("关键词预览导航失败，原始异常已丢弃。") from None

            try:
                response = cast(NavigationResponse[T], _require_navigation_response(raw_response))
                signal = classify_risk(response.evidence)
            except (SafetyInputError, TypeError):
                self._fail_call(
                    probe_id,
                    operation_key,
                    failure_checkpoint,
                    reason="invalid_transport_evidence",
                    fail_closed=True,
                    now=now,
                )
                raise SafetyStorageError("预览传输证据无效，当前进程已停止平台外呼。") from None
            if signal is not None:
                self._trip_pause(
                    probe_id,
                    operation_key,
                    signal,
                    failure_checkpoint,
                    now=now,
                )
                if signal.kind is RiskKind.LOGIN_REQUIRED:
                    raise LoginPausedError("登录态失效，已持久暂停并停止后续平台外呼。")
                raise RiskPausedError("检测到平台风险，已持久暂停并停止后续平台外呼。")

            self._repository.complete_query_probe_call(
                probe_id,
                operation_key,
                lambda connection, event_id: commit_success(connection, response.value, event_id),
                worker_fence=self._worker_fence,
                now=self._stage_time(now),
            )
            return response.value

    def _fail_call(
        self,
        probe_id: int,
        operation_key: str,
        failure_checkpoint: Callable[[sqlite3.Connection, int, str, str], None],
        *,
        reason: str,
        fail_closed: bool = False,
        now: datetime | None,
    ) -> None:
        self._repository.fail_query_probe_call(
            probe_id,
            operation_key,
            lambda connection, event_id: failure_checkpoint(connection, event_id, "failed", reason),
            worker_fence=self._worker_fence,
            now=self._stage_time(now),
            fail_closed=fail_closed,
        )

    def _trip_pause(
        self,
        probe_id: int,
        operation_key: str,
        signal: RiskSignal,
        failure_checkpoint: Callable[[sqlite3.Connection, int, str, str], None],
        *,
        now: datetime | None,
    ) -> None:
        status = "paused_login" if signal.kind is RiskKind.LOGIN_REQUIRED else "paused_risk"
        self._repository.trip_query_probe_pause(
            probe_id,
            operation_key,
            signal,
            lambda connection, event_id: failure_checkpoint(
                connection,
                event_id,
                status,
                signal.kind.value,
            ),
            worker_fence=self._worker_fence,
            now=self._stage_time(now),
        )

    def _stage_time(self, unfenced_time: datetime | None) -> datetime:
        del unfenced_time
        return _ensure_utc(self._clock())


class GuardedLoginNavigator:
    """让显式扫码与研究导航共享持久单飞和真正风险闸门。"""

    def __init__(self, repository: SafetyRepository) -> None:
        self._repository = repository
        self._platform_lock = asyncio.Lock()

    async def execute[T](
        self,
        *,
        operation_key: str,
        operation: Callable[[], Awaitable[NavigationResponse[T]]],
        persist_success: Callable[[T], None],
        now: datetime | None = None,
    ) -> T:
        """仅在证据安全且登录态持久化成功后清除登录暂停。"""
        async with self._platform_lock:
            self._repository.begin_login_call(operation_key, now=now)
            try:
                raw_response = await operation()
            except RiskHandoffError as error:
                signal = error.signal
                if signal.kind is RiskKind.LOGIN_REQUIRED:
                    self._repository.fail_closed_authorized_call(operation_key, login=True)
                    raise SafetyStorageError("登录入口返回了无效的登录需求证据，进程已停止外呼。") from None
                self._repository.trip_login_risk(operation_key, signal, now=now)
                if error.cancelled:
                    raise asyncio.CancelledError from None
                raise RiskPausedError("登录入口检测到平台风险，已停止全部平台外呼。") from None
            except asyncio.CancelledError:
                self._repository.abort_login_call(operation_key)
                raise
            except SafePlatformOperationError:
                self._repository.abort_login_call(operation_key)
                raise
            except SafetyInputError:
                self._repository.fail_closed_authorized_call(operation_key, login=True)
                raise SafetyStorageError("登录传输证据无效，当前进程已停止平台外呼。") from None
            except Exception:
                self._repository.abort_login_call(operation_key)
                raise PlatformNavigationError("登录导航失败，原始异常已丢弃。") from None

            try:
                response = cast(
                    NavigationResponse[T],
                    _require_navigation_response(raw_response),
                )
                signal = classify_risk(response.evidence)
            except (SafetyInputError, TypeError):
                self._repository.fail_closed_authorized_call(operation_key, login=True)
                raise SafetyStorageError("登录传输证据无效，当前进程已停止平台外呼。") from None

            if signal is not None:
                if signal.kind is RiskKind.LOGIN_REQUIRED:
                    self._repository.fail_closed_authorized_call(operation_key, login=True)
                    raise SafetyStorageError("登录入口返回了无效的登录需求证据，进程已停止外呼。")
                self._repository.trip_login_risk(operation_key, signal, now=now)
                raise RiskPausedError("登录入口检测到平台风险，已停止全部平台外呼。")

            try:
                persist_success(response.value)
            except SafePlatformOperationError:
                self._repository.abort_login_call(operation_key)
                raise
            except Exception:
                self._repository.abort_login_call(operation_key)
                raise PlatformNavigationError("登录态保存失败，原始异常已丢弃。") from None

            self._repository.complete_login_after_state_saved(operation_key, now=now)
            return response.value


def _require_navigation_response(value: object) -> NavigationResponse[object]:
    """在不信任传输适配器实现时保留运行时结果边界。"""
    if type(value) is not NavigationResponse:
        raise TypeError
    typed_response = cast(NavigationResponse[object], value)
    _validate_navigation_evidence(typed_response.evidence)
    return typed_response


def _validate_risk_signal(signal: RiskSignal) -> None:
    detector = signal.detector_id
    code = signal.business_code
    valid = False
    if signal.kind is RiskKind.HTTP_403:
        valid = signal.http_status == 403 and detector is None and code is None
    elif signal.kind is RiskKind.HTTP_429:
        valid = signal.http_status == 429 and detector is None and code is None
    elif signal.kind is RiskKind.CHALLENGE:
        valid = (
            signal.http_status is None
            and detector in {DetectorId.BAXIA_DIALOG, DetectorId.MIDDLEWARE_FRAME}
            and code is None
        )
    elif signal.kind is RiskKind.LOGIN_REQUIRED:
        valid = signal.http_status is None and (
            (detector is DetectorId.PASSPORT_HOST and code is None)
            or (
                detector is DetectorId.EXACT_BUSINESS_CODE
                and isinstance(code, BusinessCode)
                and code in _LOGIN_BUSINESS_CODES
            )
        )
    elif signal.kind is RiskKind.BUSINESS_RISK:
        valid = (
            signal.http_status is None
            and detector is DetectorId.EXACT_BUSINESS_CODE
            and isinstance(code, BusinessCode)
            and code in _RISK_BUSINESS_CODES
        )
    if not valid:
        raise SafetyInputError("风险信号字段组合不在持久化白名单中。")


def _safe_signal_json(kind: NavigationKind | str, signal: RiskSignal) -> str:
    navigation_kind = kind.value if isinstance(kind, NavigationKind) else kind
    details: dict[str, str | int] = {
        "event_kind": signal.kind.value,
        "navigation_kind": navigation_kind,
    }
    if signal.http_status is not None:
        details["http_status"] = signal.http_status
    if signal.detector_id is not None:
        details["detector_id"] = signal.detector_id.value
    if signal.business_code is not None:
        details["business_code"] = signal.business_code.value
    return json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _navigation_job_state(kind: NavigationKind, scope: NavigationScope) -> TaskState | None:
    if scope is NavigationScope.DEFAULT:
        return _REQUIRED_JOB_STATE[kind]
    if scope is NavigationScope.SHORTLIST_REFRESH and kind is NavigationKind.DETAIL:
        return TaskState.ENRICHING
    return None


def _is_shortlist_refresh_binding(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    job_id: str,
) -> bool:
    row = connection.execute(
        """
        SELECT 1
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt
          ON attempt.budget_event_id = event.budget_event_id
         AND attempt.job_id = event.job_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN candidate_scan scan ON scan.job_id = attempt.job_id
        JOIN candidate_scan_item scanned
          ON scanned.job_id = attempt.job_id AND scanned.item_id = attempt.item_id
        WHERE event.budget_event_id = ? AND event.job_id = ?
          AND event.navigation_kind = 'detail'
          AND event.outcome IN ('reserved', 'platform_called')
          AND attempt.status = 'reserved'
          AND candidate.availability_requested = 1
          AND candidate.availability_status = 'collecting'
          AND scan.complete = 1 AND scan.shortlist_bound_at IS NOT NULL
        LIMIT 1
        """,
        (budget_event_id, job_id),
    ).fetchone()
    return row is not None


def _is_shortlist_refresh_event(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
) -> bool:
    row = connection.execute(
        "SELECT 1 FROM shortlist_refresh_attempt WHERE budget_event_id = ? LIMIT 1",
        (budget_event_id,),
    ).fetchone()
    return row is not None


def _settle_shortlist_refresh_without_call(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    settled_at: datetime,
) -> None:
    """原子取消未外呼的刷新尝试，并按任务状态恢复或跳过候选。"""
    row = connection.execute(
        """
        SELECT attempt.refresh_attempt_id, attempt.status, attempt.reserved_at,
               attempt.job_id, attempt.item_id,
               candidate.availability_requested, candidate.availability_status,
               job.state, job.cancel_requested
        FROM shortlist_refresh_attempt attempt
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        JOIN research_job job ON job.job_id = attempt.job_id
        WHERE attempt.budget_event_id = ?
        """,
        (budget_event_id,),
    ).fetchone()
    if row is None:
        raise SafetyStorageError("短名单在售刷新预留缺少可收敛的候选绑定。")

    attempt_status = str(row["status"])
    timestamp = _format_time(settled_at)
    if attempt_status in {"reserved", "started"}:
        cursor = connection.execute(
            """
            UPDATE shortlist_refresh_attempt
            SET status = 'cancelled', started_at = COALESCE(started_at, reserved_at),
                finished_at = ?, error_code = 'cancelled_before_platform_call',
                safe_details_json = '{"error_code":"cancelled_before_platform_call"}'
            WHERE refresh_attempt_id = ? AND status IN ('reserved', 'started')
            """,
            (timestamp, int(row["refresh_attempt_id"])),
        )
        if cursor.rowcount != 1:
            raise SafetyStorageError("短名单在售刷新取消状态已变化，无法安全收敛。")
    elif attempt_status != "cancelled":
        raise SafetyStorageError("短名单在售刷新已产生结果，不能按未外呼路径取消。")

    state = TaskState(str(row["state"]))
    can_retry = not bool(row["cancel_requested"]) and state not in _TERMINAL_STATES
    target_status = "pending" if can_retry else "skipped"
    current_status = str(row["availability_status"])
    if not bool(row["availability_requested"]):
        raise SafetyStorageError("短名单在售刷新候选已不再请求可用性补证据。")
    if current_status == "collecting":
        cursor = connection.execute(
            """
            UPDATE candidate_enrichment
            SET availability_status = ?, updated_at = ?
            WHERE job_id = ? AND item_id = ? AND availability_requested = 1
              AND availability_status = 'collecting'
            """,
            (target_status, timestamp, str(row["job_id"]), str(row["item_id"])),
        )
        if cursor.rowcount != 1:
            raise SafetyStorageError("短名单在售刷新候选状态已变化，无法安全收敛。")
    elif current_status != target_status:
        raise SafetyStorageError("短名单在售刷新候选状态与取消结果不一致。")


def _assert_shortlist_refresh_failure_settled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
) -> None:
    row = connection.execute(
        """
        SELECT attempt.status, candidate.availability_status
        FROM shortlist_refresh_attempt attempt
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE attempt.budget_event_id = ?
        """,
        (budget_event_id,),
    ).fetchone()
    if row is None or tuple(row) != ("permanent_failure", "failed"):
        raise SafetyStorageError("短名单在售刷新失败检查点未终结尝试与候选。")


def _assert_shortlist_refresh_completion_settled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
) -> None:
    row = connection.execute(
        """
        SELECT attempt.status, candidate.availability_status,
               EXISTS(
                   SELECT 1 FROM shortlist_refresh_snapshot snapshot
                   WHERE snapshot.refresh_attempt_id = attempt.refresh_attempt_id
               ) AS has_snapshot
        FROM shortlist_refresh_attempt attempt
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE attempt.budget_event_id = ?
        """,
        (budget_event_id,),
    ).fetchone()
    if row is None:
        raise SafetyStorageError("短名单在售刷新成功检查点缺少候选绑定。")
    state = tuple(row)
    if state not in {
        ("succeeded", "succeeded", 1),
        ("permanent_failure", "failed", 0),
    }:
        raise SafetyStorageError("短名单在售刷新成功检查点未完整终结领域状态。")


def _assert_shortlist_refresh_cancelled_settled(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
) -> None:
    row = connection.execute(
        """
        SELECT attempt.status, attempt.error_code, candidate.availability_status
        FROM shortlist_refresh_attempt attempt
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE attempt.budget_event_id = ?
        """,
        (budget_event_id,),
    ).fetchone()
    if (
        row is None
        or str(row["status"]) != "cancelled"
        or str(row["error_code"]) != "cancelled_during_platform_call"
        or str(row["availability_status"]) not in {"failed", "skipped"}
    ):
        raise SafetyStorageError("短名单在售刷新取消检查点未完整终结领域状态。")


def _settle_expired_worker_risk_operation(
    connection: sqlite3.Connection,
    *,
    event: sqlite3.Row,
    kind: NavigationKind,
    failed_at: datetime,
) -> None:
    """只将过期 worker 的活动尝试保守终结，不提交其领域响应。"""
    budget_event_id = int(event["budget_event_id"])
    timestamp = _format_time(failed_at)
    if event["platform_called_at"] is None:
        raise SafetyStorageError("过期 worker 的风险响应缺少平台调用时间。")
    called_at = str(event["platform_called_at"])
    error_code = "worker_lease_expired_after_risk_response"
    safe_details_json = json.dumps(
        {"error_code": error_code},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if kind is NavigationKind.DETAIL:
        detail_attempt = connection.execute(
            "SELECT status FROM detail_attempt WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        refresh_attempt = connection.execute(
            "SELECT status FROM shortlist_refresh_attempt WHERE budget_event_id = ?",
            (budget_event_id,),
        ).fetchone()
        if detail_attempt is not None and refresh_attempt is not None:
            raise SafetyStorageError("详情风险调用同时绑定了两种领域尝试，无法保守收敛。")
        if refresh_attempt is not None:
            _fallback_shortlist_refresh_failure(
                connection,
                budget_event_id=budget_event_id,
                failed_at=failed_at,
            )
            return
        if detail_attempt is None:
            return
        if str(detail_attempt["status"]) not in {"reserved", "started"}:
            raise SafetyStorageError("详情风险调用的领域尝试已产生其他结果。")
        cursor = connection.execute(
            """
            UPDATE detail_attempt
            SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
                finished_at = ?, error_code = ?, safe_details_json = ?
            WHERE budget_event_id = ? AND status IN ('reserved', 'started')
            """,
            (called_at, timestamp, error_code, safe_details_json, budget_event_id),
        )
        if cursor.rowcount != 1:
            raise SafetyStorageError("详情风险调用无法保守终结领域尝试。")
        connection.execute(
            """
            UPDATE research_item SET detail_status = 'failed'
            WHERE (job_id, item_id) IN (
                SELECT job_id, item_id FROM detail_attempt WHERE budget_event_id = ?
            ) AND detail_status != 'not_applicable'
            """,
            (budget_event_id,),
        )
        return
    if kind is not NavigationKind.SELLER:
        return
    seller_attempt = connection.execute(
        "SELECT status FROM seller_attempt WHERE budget_event_id = ?",
        (budget_event_id,),
    ).fetchone()
    if seller_attempt is None:
        return
    if str(seller_attempt["status"]) not in {"reserved", "started"}:
        raise SafetyStorageError("卖家风险调用的领域尝试已产生其他结果。")
    cursor = connection.execute(
        """
        UPDATE seller_attempt
        SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = ?, safe_details_json = ?
        WHERE budget_event_id = ? AND status IN ('reserved', 'started')
        """,
        (called_at, timestamp, error_code, safe_details_json, budget_event_id),
    )
    if cursor.rowcount != 1:
        raise SafetyStorageError("卖家风险调用无法保守终结领域尝试。")
    connection.execute(
        """
        UPDATE candidate_enrichment
        SET seller_status = 'failed', updated_at = ?
        WHERE seller_requested = 1 AND seller_status IN ('pending', 'collecting')
          AND (job_id, item_id) IN (
              SELECT detail.job_id, detail.item_id
              FROM item_detail detail
              JOIN seller_attempt attempt
                ON attempt.job_id = detail.job_id AND attempt.seller_id = detail.seller_id
              WHERE attempt.budget_event_id = ?
          )
        """,
        (timestamp, budget_event_id),
    )


def _fallback_shortlist_refresh_failure(
    connection: sqlite3.Connection,
    *,
    budget_event_id: int,
    failed_at: datetime,
) -> None:
    row = connection.execute(
        """
        SELECT event.outcome, event.platform_called_at,
               attempt.refresh_attempt_id, attempt.status, attempt.job_id, attempt.item_id,
               candidate.availability_status
        FROM budget_event event
        JOIN shortlist_refresh_attempt attempt
          ON attempt.budget_event_id = event.budget_event_id
        JOIN candidate_enrichment candidate
          ON candidate.job_id = attempt.job_id AND candidate.item_id = attempt.item_id
        WHERE event.budget_event_id = ?
        """,
        (budget_event_id,),
    ).fetchone()
    if (
        row is None
        or str(row["outcome"]) != ReservationOutcome.PLATFORM_CALLED.value
        or row["platform_called_at"] is None
    ):
        raise SafetyStorageError("短名单在售刷新失败回退缺少已授权平台调用。")
    if (str(row["status"]), str(row["availability_status"])) == ("permanent_failure", "failed"):
        return
    if str(row["status"]) not in {"reserved", "started"} or str(row["availability_status"]) != "collecting":
        raise SafetyStorageError("短名单在售刷新失败回退遇到不一致的领域状态。")

    timestamp = _format_time(failed_at)
    attempt_cursor = connection.execute(
        """
        UPDATE shortlist_refresh_attempt
        SET status = 'permanent_failure', started_at = COALESCE(started_at, ?),
            finished_at = ?, error_code = 'platform_navigation_failed',
            safe_details_json = '{"error_code":"platform_navigation_failed"}'
        WHERE refresh_attempt_id = ? AND status IN ('reserved', 'started')
        """,
        (str(row["platform_called_at"]), timestamp, int(row["refresh_attempt_id"])),
    )
    candidate_cursor = connection.execute(
        """
        UPDATE candidate_enrichment
        SET availability_status = 'failed', updated_at = ?
        WHERE job_id = ? AND item_id = ? AND availability_requested = 1
          AND availability_status = 'collecting'
        """,
        (timestamp, str(row["job_id"]), str(row["item_id"])),
    )
    if attempt_cursor.rowcount != 1 or candidate_cursor.rowcount != 1:
        raise SafetyStorageError("短名单在售刷新失败回退无法原子终结领域状态。")
    connection.execute(
        """
        UPDATE research_job SET updated_at = ?, revision = revision + 1
        WHERE job_id = ? AND state = 'enriching' AND cancel_requested = 0
        """,
        (timestamp, str(row["job_id"])),
    )
    _assert_shortlist_refresh_failure_settled(connection, budget_event_id=budget_event_id)


def _policy_for_kind(kind: NavigationKind) -> NavigationPolicy:
    if kind is NavigationKind.SEARCH:
        return DEFAULT_SAFETY_POLICY.search
    if kind is NavigationKind.DETAIL:
        return DEFAULT_SAFETY_POLICY.detail
    return DEFAULT_SAFETY_POLICY.seller


def _stable_interval_seconds(kind: NavigationKind, event_id: int, policy: NavigationPolicy) -> int:
    span = policy.max_interval_seconds - policy.min_interval_seconds + 1
    digest = sha256(f"{kind.value}:{event_id}".encode("ascii")).digest()
    offset = int.from_bytes(digest[:4], "big") % span
    return policy.min_interval_seconds + offset


def _validate_identifier(value: str, label: str) -> None:
    if not value or len(value) > _RESERVATION_ID_MAX_LENGTH:
        raise SafetyInputError(f"{label}为空或长度超过限制。")


def _worker_fence_values(
    worker_fence: WorkerFenceIdentity | None,
) -> tuple[str | None, int | None]:
    if worker_fence is None:
        return None, None
    owner_id = worker_fence.owner_id
    fencing_token = worker_fence.fencing_token
    if (
        not owner_id
        or len(owner_id) > 128
        or owner_id.strip() != owner_id
        or type(fencing_token) is not int
        or fencing_token < 1
    ):
        raise SafetyInputError("worker fencing 身份无效。")
    return owner_id, fencing_token


def _ensure_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None or value.utcoffset() is None:
        raise SafetyInputError("安全时间必须包含时区。")
    return value.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SafetyStorageError("安全时间格式损坏。") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SafetyStorageError("安全时间缺少时区。")
    return parsed.astimezone(UTC)


def _parse_optional_time(value: object) -> datetime | None:
    return None if value is None else _parse_time(str(value))
