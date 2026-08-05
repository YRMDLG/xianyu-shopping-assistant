from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, cast

from xianyu_shopping_assistant.storage import LATEST_SCHEMA_VERSION

CLEAR_CONFIRMATION: Final = "用户通过 doctor.ps1 -ResumeRisk -Confirm 明确确认人工恢复风险闸门。"
_ACTIVE_OPERATION_COLUMNS: Final = (
    "active_operation_id",
    "active_operation_kind",
    "active_operation_phase",
    "active_job_id",
    "active_acquired_at",
    "active_called_at",
    "active_worker_owner_id",
    "active_fencing_token",
)


class DoctorError(RuntimeError):
    """表示本地诊断或风险恢复无法安全完成。"""


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """不包含账号秘密的本地安全闸门摘要。"""

    risk_paused: bool
    risk_reason: str | None
    login_paused: bool
    login_reason: str | None
    active_operation: bool
    inflight_budget_count: int
    active_detail_attempt_count: int
    active_seller_attempt_count: int
    active_shortlist_refresh_attempt_count: int
    collecting_seller_count: int
    collecting_availability_count: int
    risk_event_count: int
    worker_lease_expires_at: datetime | None
    quarantine_until: datetime | None
    nonterminal_job_count: int
    waiting_budget_job_count: int
    next_resume_at: datetime | None

    def lines(self) -> tuple[str, ...]:
        """生成只包含脱敏状态的中文诊断行。"""
        risk_state = "已暂停" if self.risk_paused else "未暂停"
        login_state = "已暂停" if self.login_paused else "未暂停"
        lease_text = _format_optional_time(self.worker_lease_expires_at)
        quarantine_text = _format_optional_time(self.quarantine_until)
        next_resume_text = _format_optional_time(self.next_resume_at)
        return (
            f"[诊断] 风险闸门：{risk_state}；原因：{self.risk_reason or '无'}",
            f"[诊断] 登录闸门：{login_state}；原因：{self.login_reason or '无'}",
            f"[诊断] 活动平台操作：{'有' if self.active_operation else '无'}",
            f"[诊断] 未收敛预算操作：{self.inflight_budget_count}",
            f"[诊断] 未收敛详情尝试：{self.active_detail_attempt_count}",
            f"[诊断] 未收敛卖家尝试：{self.active_seller_attempt_count}",
            f"[诊断] 未收敛短名单在售刷新尝试：{self.active_shortlist_refresh_attempt_count}",
            f"[诊断] 正在采集卖家证据：{self.collecting_seller_count}",
            f"[诊断] 正在刷新短名单在售状态：{self.collecting_availability_count}",
            f"[诊断] 历史风险事件：{self.risk_event_count}",
            f"[诊断] worker 租约到期时间：{lease_text}",
            f"[诊断] 恢复隔离截止时间：{quarantine_text}",
            f"[诊断] 非终态任务：{self.nonterminal_job_count}",
            f"[诊断] 等待预算任务：{self.waiting_budget_job_count}",
            f"[诊断] 最早预算恢复时间：{next_resume_text}",
        )


def diagnose_database(database_path: Path) -> Diagnosis:
    """以 SQLite 只读模式检查固定数据库，不创建文件或执行迁移。"""
    resolved_path = _resolve_existing_database(database_path)
    _assert_no_pending_wal(resolved_path)
    uri = f"{resolved_path.as_uri()}?mode=ro&immutable=1"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        _validate_database(connection)
        return _read_diagnosis(connection)
    except sqlite3.Error as error:
        raise DoctorError("本地数据库无法只读诊断，请先停止 Codex/MCP 后重试。") from error
    finally:
        if connection is not None:
            connection.close()


def resume_risk(database_path: Path, *, now: datetime | None = None) -> bool:
    """在所有平台执行器停止后，以事务和 CAS 解除全局风险闸门。"""
    resolved_path = _resolve_existing_database(database_path)
    current_time = _ensure_utc(now)
    timestamp = _format_time(current_time)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(str(resolved_path), timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("BEGIN IMMEDIATE")
        _validate_database(connection)
        diagnosis = _read_diagnosis(connection)
        risk = connection.execute(
            "SELECT paused, reason_code, detected_at FROM risk_state WHERE singleton_id = 1"
        ).fetchone()
        gate = connection.execute(
            f"SELECT {', '.join(_ACTIVE_OPERATION_COLUMNS)}, quarantine_until FROM platform_gate WHERE singleton_id = 1"
        ).fetchone()
        if risk is None or gate is None:
            raise DoctorError("安全闸门表不完整，已拒绝恢复。")
        _assert_recovery_is_safe(diagnosis, current_time)
        if not diagnosis.risk_paused:
            connection.execute("ROLLBACK")
            return False

        gate_where = " AND ".join(f"{column} IS NULL" for column in _ACTIVE_OPERATION_COLUMNS)
        gate_cursor = connection.execute(
            f"UPDATE platform_gate SET updated_at = updated_at WHERE singleton_id = 1 AND {gate_where}"
        )
        if gate_cursor.rowcount != 1:
            raise DoctorError("平台闸门已变化，未执行恢复。")
        risk_cursor = connection.execute(
            """
            UPDATE risk_state
            SET paused = 0, reason_code = NULL, detected_at = NULL,
                cleared_at = ?, clear_confirmation = ?, updated_at = ?
            WHERE singleton_id = 1 AND paused = 1
              AND reason_code IS ? AND detected_at IS ?
            """,
            (
                timestamp,
                CLEAR_CONFIRMATION,
                timestamp,
                risk["reason_code"],
                risk["detected_at"],
            ),
        )
        if risk_cursor.rowcount != 1:
            raise DoctorError("风险闸门已变化，未执行恢复。")
        connection.execute("COMMIT")
        return True
    except DoctorError:
        if connection is not None and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    except sqlite3.Error as error:
        if connection is not None and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise DoctorError("本地数据库恢复事务失败，风险闸门保持暂停。") from error
    finally:
        if connection is not None:
            connection.close()


def assert_lifecycle_idle(database_path: Path, *, now: datetime | None = None) -> None:
    """确认没有仍可执行平台外呼的 worker、槽位或未收敛尝试。"""
    resolved_path = _resolve_existing_database(database_path)
    current_time = _ensure_utc(now)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(str(resolved_path), timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("BEGIN IMMEDIATE")
        _validate_database(connection)
        _assert_no_active_runtime(_read_diagnosis(connection), current_time)
        connection.execute("ROLLBACK")
    except DoctorError:
        if connection is not None and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    except sqlite3.Error as error:
        if connection is not None and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise DoctorError("生命周期空闲检查失败，请先停止全部 Codex 任务后重试。") from error
    finally:
        if connection is not None:
            connection.close()


def _resolve_existing_database(database_path: Path) -> Path:
    if not database_path.is_absolute():
        raise DoctorError("数据库路径必须是固定绝对路径。")
    try:
        resolved_path = database_path.resolve(strict=True)
    except OSError as error:
        raise DoctorError("本地数据库不存在。") from error
    if not resolved_path.is_file():
        raise DoctorError("本地数据库不是普通文件。")
    return resolved_path


def _assert_no_pending_wal(database_path: Path) -> None:
    wal_path = database_path.with_name(f"{database_path.name}-wal")
    try:
        wal_size = wal_path.stat().st_size if wal_path.exists() else 0
    except OSError as error:
        raise DoctorError("无法确认 WAL 状态，已拒绝只读诊断。") from error
    if wal_size > 0:
        raise DoctorError("检测到未检查的 WAL；只读诊断不会创建共享内存文件，请先安全停止 worker。")


def _validate_database(connection: sqlite3.Connection) -> None:
    user_version_row = connection.execute("PRAGMA user_version").fetchone()
    if user_version_row is None or int(user_version_row[0]) != LATEST_SCHEMA_VERSION:
        raise DoctorError("数据库 schema 版本不匹配，禁止自动迁移或恢复。")
    versions = tuple(int(row[0]) for row in connection.execute("SELECT version FROM schema_migration ORDER BY version"))
    if versions != tuple(range(1, LATEST_SCHEMA_VERSION + 1)):
        raise DoctorError("数据库迁移记录不完整，禁止恢复。")
    quick_check = tuple(str(row[0]) for row in connection.execute("PRAGMA quick_check"))
    if quick_check != ("ok",):
        raise DoctorError("数据库完整性检查失败，禁止恢复。")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DoctorError("数据库外键检查失败，禁止恢复。")


def _read_diagnosis(connection: sqlite3.Connection) -> Diagnosis:
    risk = connection.execute("SELECT paused, reason_code FROM risk_state WHERE singleton_id = 1").fetchone()
    gate = connection.execute(
        f"SELECT login_paused, reason_code, {', '.join(_ACTIVE_OPERATION_COLUMNS)}, quarantine_until "
        "FROM platform_gate WHERE singleton_id = 1"
    ).fetchone()
    if risk is None or gate is None:
        raise DoctorError("安全闸门表不完整，已拒绝继续。")

    inflight_budget_count = _count(
        connection,
        "SELECT count(*) FROM budget_event WHERE outcome IN ('reserved', 'platform_called')",
    )
    active_detail_attempt_count = _count(
        connection,
        "SELECT count(*) FROM detail_attempt WHERE status IN ('reserved', 'started')",
    )
    active_seller_attempt_count = _count(
        connection,
        "SELECT count(*) FROM seller_attempt WHERE status IN ('reserved', 'started')",
    )
    active_shortlist_refresh_attempt_count = _count(
        connection,
        "SELECT count(*) FROM shortlist_refresh_attempt WHERE status IN ('reserved', 'started')",
    )
    collecting_seller_count = _count(
        connection,
        "SELECT count(*) FROM candidate_enrichment WHERE seller_status = 'collecting'",
    )
    collecting_availability_count = _count(
        connection,
        "SELECT count(*) FROM candidate_enrichment WHERE availability_status = 'collecting'",
    )
    risk_event_count = _count(connection, "SELECT count(*) FROM risk_event")
    lease = connection.execute("SELECT expires_at FROM worker_lease WHERE lease_name = 'platform'").fetchone()
    jobs = connection.execute(
        """
        SELECT
            count(*) AS nonterminal_jobs,
            coalesce(sum(CASE WHEN state = 'waiting_budget' THEN 1 ELSE 0 END), 0) AS waiting_budget_jobs,
            min(CASE WHEN state = 'waiting_budget' THEN resume_at END) AS next_resume_at
        FROM research_job
        WHERE state NOT IN ('completed', 'partial', 'failed', 'cancelled')
        """
    ).fetchone()
    if jobs is None:
        raise DoctorError("数据库任务状态查询未返回结果。")
    return Diagnosis(
        risk_paused=bool(int(risk["paused"])),
        risk_reason=_optional_text(risk["reason_code"]),
        login_paused=bool(int(gate["login_paused"])),
        login_reason=_optional_text(gate["reason_code"]),
        active_operation=any(gate[column] is not None for column in _ACTIVE_OPERATION_COLUMNS),
        inflight_budget_count=inflight_budget_count,
        active_detail_attempt_count=active_detail_attempt_count,
        active_seller_attempt_count=active_seller_attempt_count,
        active_shortlist_refresh_attempt_count=active_shortlist_refresh_attempt_count,
        collecting_seller_count=collecting_seller_count,
        collecting_availability_count=collecting_availability_count,
        risk_event_count=risk_event_count,
        worker_lease_expires_at=_parse_optional_time(None if lease is None else lease["expires_at"]),
        quarantine_until=_parse_optional_time(gate["quarantine_until"]),
        nonterminal_job_count=int(jobs["nonterminal_jobs"]),
        waiting_budget_job_count=int(jobs["waiting_budget_jobs"]),
        next_resume_at=_parse_optional_time(jobs["next_resume_at"]),
    )


def _assert_recovery_is_safe(diagnosis: Diagnosis, now: datetime) -> None:
    _assert_no_active_runtime(diagnosis, now)
    if diagnosis.quarantine_until is not None and diagnosis.quarantine_until > now:
        raise DoctorError("恢复隔离窗口尚未结束，禁止提前解除风险暂停。")


def _assert_no_active_runtime(diagnosis: Diagnosis, now: datetime) -> None:
    if diagnosis.active_operation:
        raise DoctorError("仍有活动平台操作，必须先停止 Codex/MCP 和 worker。")
    if diagnosis.inflight_budget_count:
        raise DoctorError("仍有未收敛的平台预算操作，禁止人工清除。")
    if (
        diagnosis.active_detail_attempt_count
        or diagnosis.active_seller_attempt_count
        or diagnosis.active_shortlist_refresh_attempt_count
    ):
        raise DoctorError("仍有未收敛的详情、卖家或短名单在售刷新尝试，必须先由 worker 安全收敛。")
    if diagnosis.collecting_seller_count:
        raise DoctorError("仍有卖家证据处于采集状态，必须先由 worker 安全收敛。")
    if diagnosis.collecting_availability_count:
        raise DoctorError("仍有短名单在售状态处于刷新中，必须先由 worker 安全收敛。")
    if diagnosis.worker_lease_expires_at is not None and diagnosis.worker_lease_expires_at > now:
        raise DoctorError("worker 租约仍有效，必须停止 Codex/MCP 并等待租约到期。")


def _count(connection: sqlite3.Connection, statement: str) -> int:
    row = connection.execute(statement).fetchone()
    if row is None:
        raise DoctorError("数据库计数查询未返回结果。")
    return int(row[0])


def _ensure_utc(value: datetime | None) -> datetime:
    current = datetime.now(UTC) if value is None else value
    if current.tzinfo is None or current.utcoffset() is None:
        raise DoctorError("诊断时间必须包含时区。")
    return current.astimezone(UTC)


def _parse_optional_time(value: object) -> datetime | None:
    if value is None:
        return None
    text = str(value)
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise DoctorError("数据库包含无效时间，已拒绝恢复。") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise DoctorError("数据库包含无时区时间，已拒绝恢复。")
    return parsed.astimezone(UTC)


def _format_time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _format_optional_time(value: datetime | None) -> str:
    return "无" if value is None else _format_time(value)


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="诊断闲鱼选品助手的本地安全状态。")
    parser.add_argument("--database", required=True, type=Path, help="由 doctor.ps1 传入的固定数据库路径。")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--resume-risk", action="store_true", help="按 PowerShell 双确认解除全局风险闸门。")
    actions.add_argument(
        "--assert-lifecycle-idle",
        action="store_true",
        help="供更新和卸载脚本确认 worker 与平台操作均已停止。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """运行只读诊断或显式风险恢复命令。"""
    arguments = _build_parser().parse_args(argv)
    database_path = cast(Path, arguments.database)
    should_resume = cast(bool, arguments.resume_risk)
    should_assert_idle = cast(bool, arguments.assert_lifecycle_idle)
    try:
        if should_resume:
            changed = resume_risk(database_path)
            if changed:
                print("[诊断] 风险闸门已按人工确认解除；历史风险事件、登录暂停、预算和任务状态均已保留。")
                print("[诊断] 旧风险暂停任务保持冻结；请重启 Codex，并在缓存窗口结束后发起新的研究。")
            else:
                print("[诊断] 风险闸门当前未暂停，无需恢复。")
        elif should_assert_idle:
            assert_lifecycle_idle(database_path)
            print("[诊断] 生命周期空闲检查通过，没有活动 worker 或未收敛平台操作。")
        else:
            for line in diagnose_database(database_path).lines():
                print(line)
    except DoctorError as error:
        print(f"[诊断失败] {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
