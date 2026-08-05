from __future__ import annotations

import argparse
import asyncio
import base64
import importlib
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import JsonValue

from xianyu_shopping_assistant.companion import (
    CompanionAlreadyRunningError,
    CompanionAuthStore,
    CompanionError,
    WindowsCompanionMutex,
)
from xianyu_shopping_assistant.config import AppConfig, load_config
from xianyu_shopping_assistant.ipc import IpcError, NamedPipeClient, PipeAddress
from xianyu_shopping_assistant.session import WindowsDpapiProtector

COMPANION_START_TIMEOUT_SECONDS: Final = 15.0
COMPANION_PROBE_TIMEOUT_SECONDS: Final = 0.5
COMPANION_CALL_TIMEOUT_SECONDS: Final = 10 * 60.0
COMPANION_DIAGNOSTIC_TIMEOUT_SECONDS: Final = 2.0


class CompanionClientError(CompanionError):
    """表示 MCP stdio 代理无法连接当前用户 companion。"""


class CompanionLaunchError(CompanionClientError):
    """表示 WMI 无法按需创建脱离 stdio Job 的 companion。"""


@dataclass(frozen=True, slots=True)
class CompanionStatus:
    """不泄露认证令牌的当前用户 companion 与 Pipe 摘要。"""

    running: bool
    pipe_connected: bool
    nonterminal_job_count: int | None = None
    waiting_budget_job_count: int | None = None
    next_resume_at: datetime | None = None
    platform_operation_active: bool | None = None

    def lines(self) -> tuple[str, ...]:
        """生成 companion、Pipe 和活动任务的中文诊断行。"""
        lines = [
            f"[诊断] companion：{'运行中' if self.running else '未运行'}",
            f"[诊断] Named Pipe：{'已认证连接' if self.pipe_connected else '未连接'}",
        ]
        if self.pipe_connected:
            lines.extend(
                (
                    f"[诊断] 非终态任务：{self.nonterminal_job_count}",
                    f"[诊断] 等待预算任务：{self.waiting_budget_job_count}",
                    f"[诊断] 最早预算恢复时间：{_format_optional_time(self.next_resume_at)}",
                    f"[诊断] companion 活动平台操作：{'有' if self.platform_operation_active else '无'}",
                )
            )
        return tuple(lines)


class WmiCompanionLauncher:
    """通过 WMI 系统宿主按需创建不属于 stdio Job Object 的 companion。"""

    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def launch(self) -> int:
        """创建一个隐藏的当前用户 companion 进程并返回 PID。"""
        command_line = self._command_line()
        try:
            client = importlib.import_module("win32com.client")
            service = client.GetObject("winmgmts:{impersonationLevel=impersonate}!//./root/cimv2")
            process_class = service.Get("Win32_Process")
            method = process_class.Methods_("Create")
            input_parameters = method.InParameters.SpawnInstance_()
            input_parameters.Properties_.Item("CommandLine").Value = command_line
            output = service.ExecMethod("Win32_Process", "Create", input_parameters)
            return_value = int(output.Properties_.Item("ReturnValue").Value)
            process_id = int(output.Properties_.Item("ProcessId").Value)
        except Exception:
            raise CompanionLaunchError("无法通过 Windows WMI 按需启动 companion。") from None
        if return_value != 0 or process_id <= 0:
            raise CompanionLaunchError(f"Windows WMI 启动 companion 失败，错误码：{return_value}。")
        return process_id

    def _command_line(self) -> str:
        executable = _pythonw_executable()
        source_root = Path(__file__).resolve().parents[1]
        local_app_data = self._config.paths.root.parent
        bootstrap = (
            "import os,sys\n"
            f"os.environ['LOCALAPPDATA']={str(local_app_data)!r}\n"
            f"sys.path.insert(0,{str(source_root)!r})\n"
            "from xianyu_shopping_assistant.companion import main\n"
            "raise SystemExit(main())\n"
        )
        encoded = base64.b64encode(bootstrap.encode("utf-8")).decode("ascii")
        expression = f"import base64;exec(base64.b64decode('{encoded}'))"
        return subprocess.list2cmdline([str(executable), "-c", expression])


class CompanionClientManager:
    """为每次 MCP 工具调用确认 companion 存活并建立独立 IPC 连接。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        launcher: WmiCompanionLauncher | None = None,
        start_timeout_seconds: float = COMPANION_START_TIMEOUT_SECONDS,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        if start_timeout_seconds <= 0 or poll_interval_seconds <= 0:
            raise ValueError("companion 启动超时和轮询间隔必须大于零。")
        self._config = config
        self._address = PipeAddress.for_current_user()
        self._auth_store = CompanionAuthStore(config.paths.companion_auth_path, WindowsDpapiProtector())
        self._launcher = WmiCompanionLauncher(config) if launcher is None else launcher
        self._start_timeout_seconds = start_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._startup_lock = asyncio.Lock()

    async def ensure_running(self) -> bytes:
        """复用现有 companion；不存在时只启动一个并等待认证 Pipe 就绪。"""
        async with self._startup_lock:
            token = await asyncio.to_thread(self._auth_store.load)
            if token is not None and await self._ping(token):
                return token
            if await asyncio.to_thread(is_companion_running):
                if token is not None:
                    return token
                return await self._wait_for_existing_token()
            await asyncio.to_thread(self._launcher.launch)
            return await self._wait_until_ready()

    async def call(self, method: str, params: Mapping[str, object]) -> dict[str, JsonValue]:
        """确认宿主存在后执行一次有界 IPC 调用，不对结果不明的调用自动重试。"""
        token = await self.ensure_running()
        client = NamedPipeClient(
            self._address,
            token,
            timeout_seconds=COMPANION_CALL_TIMEOUT_SECONDS,
        )
        try:
            return await asyncio.to_thread(client.call, method, params)
        except IpcError as error:
            raise CompanionClientError("companion IPC 调用失败，未自动重试结果不明的操作。") from error

    async def _ping(self, token: bytes) -> bool:
        client = NamedPipeClient(
            self._address,
            token,
            timeout_seconds=COMPANION_PROBE_TIMEOUT_SECONDS,
        )
        try:
            result = await asyncio.to_thread(client.call, "ping", {})
        except IpcError:
            return False
        return result.get("status") == "running"

    async def _wait_for_existing_token(self) -> bytes:
        deadline = time.monotonic() + self._start_timeout_seconds
        while time.monotonic() < deadline:
            token = await asyncio.to_thread(self._auth_store.load)
            if token is not None:
                return token
            await asyncio.sleep(self._poll_interval_seconds)
        raise CompanionClientError("companion 正在启动，但认证令牌未在固定时间内就绪。")

    async def _wait_until_ready(self) -> bytes:
        deadline = time.monotonic() + self._start_timeout_seconds
        last_token: bytes | None = None
        while time.monotonic() < deadline:
            last_token = await asyncio.to_thread(self._auth_store.load)
            if last_token is not None and await self._ping(last_token):
                return last_token
            await asyncio.sleep(self._poll_interval_seconds)
        if last_token is not None and await asyncio.to_thread(is_companion_running):
            return last_token
        raise CompanionClientError("companion 未在固定时间内建立当前用户 Named Pipe。")


async def stop_existing_companion(
    config: AppConfig,
    *,
    confirm: bool,
    shutdown_timeout_seconds: float = 30.0,
) -> bool:
    """只停止已经运行的 companion；不存在时不创建新进程。"""
    if not confirm:
        raise CompanionClientError("停止 companion 必须显式确认。")
    if shutdown_timeout_seconds <= 0:
        raise ValueError("companion 关闭超时必须大于零。")
    if not await asyncio.to_thread(is_companion_running):
        return False
    auth_store = CompanionAuthStore(config.paths.companion_auth_path, WindowsDpapiProtector())
    deadline = time.monotonic() + shutdown_timeout_seconds
    token = await asyncio.to_thread(auth_store.load)
    while token is None and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        token = await asyncio.to_thread(auth_store.load)
    if token is None:
        raise CompanionClientError("运行中的 companion 未提供可验证认证令牌。")
    client = NamedPipeClient(
        PipeAddress.for_current_user(),
        token,
        timeout_seconds=COMPANION_CALL_TIMEOUT_SECONDS,
    )
    try:
        result = await asyncio.to_thread(client.call, "stop", {"confirm": True})
    except IpcError as error:
        raise CompanionClientError("companion 未能完成认证关闭。") from error
    if result.get("stopping") is not True:
        raise CompanionClientError("companion 返回了无效的关闭确认。")
    while await asyncio.to_thread(is_companion_running):
        if time.monotonic() >= deadline:
            raise CompanionClientError("companion 已确认关闭，但未在固定时间内完成收尾。")
        await asyncio.sleep(0.05)
    return True


def _pythonw_executable() -> Path:
    executable = Path(sys.executable).resolve()
    pythonw = executable.with_name("pythonw.exe")
    return pythonw if pythonw.is_file() else executable


def is_companion_running() -> bool:
    """只检查当前用户 companion mutex，不创建进程、Pipe 或运行目录。"""
    try:
        mutex = WindowsCompanionMutex()
    except IpcError as error:
        raise CompanionClientError("无法确认当前用户 companion 单实例状态。") from error
    try:
        mutex.acquire()
    except CompanionAlreadyRunningError:
        return True
    finally:
        mutex.release()
    return False


def diagnose_existing_companion(config: AppConfig) -> CompanionStatus:
    """只探测现有 companion；不会调用按需启动器或创建认证态。"""
    if not is_companion_running():
        return CompanionStatus(running=False, pipe_connected=False)
    auth_store = CompanionAuthStore(config.paths.companion_auth_path, WindowsDpapiProtector())
    try:
        token = auth_store.load()
    except CompanionError:
        return CompanionStatus(running=True, pipe_connected=False)
    if token is None:
        return CompanionStatus(running=True, pipe_connected=False)
    client = NamedPipeClient(
        PipeAddress.for_current_user(),
        token,
        timeout_seconds=COMPANION_DIAGNOSTIC_TIMEOUT_SECONDS,
    )
    try:
        payload = client.call("ping", {})
    except IpcError:
        return CompanionStatus(running=True, pipe_connected=False)
    try:
        if payload.get("status") != "running":
            raise ValueError
        nonterminal_jobs = _nonnegative_int(payload.get("nonterminal_jobs"))
        waiting_budget_jobs = _nonnegative_int(payload.get("waiting_budget_jobs"))
        active_operation = payload.get("platform_operation_active")
        if type(active_operation) is not bool:
            raise ValueError
        next_resume_at = _parse_optional_time(payload.get("next_resume_at"))
    except (TypeError, ValueError):
        return CompanionStatus(running=True, pipe_connected=False)
    return CompanionStatus(
        running=True,
        pipe_connected=True,
        nonterminal_job_count=nonterminal_jobs,
        waiting_budget_job_count=waiting_budget_jobs,
        next_resume_at=next_resume_at,
        platform_operation_active=active_operation,
    )


def _nonnegative_int(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("companion 任务计数无效。")
    return value


def _parse_optional_time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("companion 恢复时间格式无效。")
    text = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("companion 恢复时间缺少时区。")
    return parsed.astimezone(UTC)


def _format_optional_time(value: datetime | None) -> str:
    if value is None:
        return "无"
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def main(argv: list[str] | None = None) -> int:
    """提供安装、升级和卸载脚本使用的显式 companion 生命周期入口。"""
    parser = argparse.ArgumentParser(prog="xianyu-companion-client")
    parser.add_argument("command", choices=("status", "stop"))
    parser.add_argument("--confirm", action="store_true")
    arguments = parser.parse_args(argv)
    if arguments.command == "stop" and not arguments.confirm:
        parser.error("停止 companion 必须提供 --confirm。")
    try:
        config = load_config()
        if arguments.command == "status":
            status = diagnose_existing_companion(config)
            for line in status.lines():
                print(line)
            return 0 if status.pipe_connected else 3
        stopped = asyncio.run(stop_existing_companion(config, confirm=True))
    except CompanionError:
        print("companion 生命周期操作失败，内部异常内容已隐藏。", file=sys.stderr)
        return 1
    print("companion 已安全停止。" if stopped else "companion 当前未运行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
