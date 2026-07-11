from __future__ import annotations

import ctypes
import os
import stat
from contextlib import AbstractContextManager
from ctypes import wintypes
from pathlib import Path
from types import TracebackType
from typing import Final, cast

from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME

_GENERIC_READ: Final = 0x80000000
_FILE_SHARE_READ: Final = 0x00000001
_OPEN_ALWAYS: Final = 4
_FILE_ATTRIBUTE_NORMAL: Final = 0x00000080
_FILE_FLAG_OPEN_REPARSE_POINT: Final = 0x00200000
_ERROR_SHARING_VIOLATION: Final = 32
_ERROR_LOCK_VIOLATION: Final = 33
_INVALID_HANDLE_VALUE: Final = cast(int, ctypes.c_void_p(-1).value)


class LifecycleLockError(RuntimeError):
    """表示固定生命周期锁无法安全使用。"""


class LifecycleLockBusyError(LifecycleLockError):
    """表示更新或卸载正在独占运行目录。"""


class RuntimeLifecycleLock(AbstractContextManager["RuntimeLifecycleLock"]):
    """持有允许多个 MCP 共存的 Windows 共享读句柄。"""

    def __init__(self, handle: int) -> None:
        self._handle: int | None = handle

    def close(self) -> None:
        """幂等释放内核句柄；锁文件本身作为固定哨兵保留。"""
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        if not close_handle(handle):
            raise LifecycleLockError("生命周期共享锁释放失败。")

    def __enter__(self) -> RuntimeLifecycleLock:
        return self

    def __exit__(
        self,
        _exception_type: type[BaseException] | None,
        _exception: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()


def acquire_runtime_lifecycle_lock(lock_path: Path) -> RuntimeLifecycleLock:
    """在创建日志、数据库、worker 或浏览器前取得共享生命周期锁。"""
    _validate_lock_path(lock_path)
    if os.name != "nt":
        raise LifecycleLockError("生命周期共享锁仅支持 Windows。")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise LifecycleLockError("生命周期锁父目录无法创建。") from error
    _assert_not_reparse(lock_path.parent)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    handle = cast(
        int,
        create_file(
            str(lock_path),
            _GENERIC_READ,
            _FILE_SHARE_READ,
            None,
            _OPEN_ALWAYS,
            _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        ),
    )
    if handle == _INVALID_HANDLE_VALUE:
        error_code = ctypes.get_last_error()
        if error_code in {_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION}:
            raise LifecycleLockBusyError("闲鱼选品助手正在更新或卸载，请稍后新建 Codex 任务。")
        raise LifecycleLockError(f"生命周期共享锁打开失败，Windows 错误码：{error_code}。")

    try:
        _assert_handle_matches_path(handle, lock_path)
        _assert_not_reparse(lock_path.parent)
        _assert_not_reparse(lock_path)
    except Exception:
        RuntimeLifecycleLock(handle).close()
        raise
    return RuntimeLifecycleLock(handle)


def _validate_lock_path(lock_path: Path) -> None:
    if not lock_path.is_absolute():
        raise LifecycleLockError("生命周期锁路径必须是固定绝对路径。")
    if lock_path.name != f"{APP_DIRECTORY_NAME}.lifecycle.lock":
        raise LifecycleLockError("生命周期锁文件名不符合固定配置。")
    _assert_not_reparse(lock_path.parent)
    _assert_not_reparse(lock_path)


def _assert_not_reparse(path: Path) -> None:
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise LifecycleLockError("生命周期锁路径包含重解析点，已拒绝启动。")
    except FileNotFoundError:
        return
    except OSError as error:
        raise LifecycleLockError("生命周期锁路径无法安全检查。") from error


def _assert_handle_matches_path(handle: int, expected_path: Path) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_final_path = kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_final_path(handle, buffer, len(buffer), 0)
    if length == 0 or length >= len(buffer):
        raise LifecycleLockError("生命周期锁句柄路径无法验证。")
    actual = buffer.value
    if actual.startswith("\\\\?\\UNC\\"):
        actual = "\\\\" + actual[8:]
    elif actual.startswith("\\\\?\\"):
        actual = actual[4:]
    expected = os.path.normcase(os.path.abspath(expected_path))
    if os.path.normcase(os.path.abspath(actual)) != expected:
        raise LifecycleLockError("生命周期锁实际句柄越过固定路径，已拒绝启动。")
