from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import xianyu_shopping_assistant.mcp_server as mcp_server_module
from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME, AppConfig, RuntimePaths
from xianyu_shopping_assistant.lifecycle_lock import (
    LifecycleLockBusyError,
    LifecycleLockError,
    acquire_runtime_lifecycle_lock,
)

POWERSHELL = shutil.which("powershell.exe")
ROOT = Path(__file__).resolve().parents[2]
START_MCP = ROOT / "plugin" / "xianyu-shopping-assistant" / "scripts" / "start-mcp.ps1"


@pytest.mark.skipif(os.name != "nt", reason="生命周期锁仅支持 Windows")
def test_runtime_readers_share_lock_and_block_exclusive_writer(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    lock_path = tmp_path / f"{APP_DIRECTORY_NAME}.lifecycle.lock"
    escaped = str(lock_path).replace("'", "''")
    writer_command = (
        f"$s=[IO.File]::Open('{escaped}',[IO.FileMode]::OpenOrCreate,"
        "[IO.FileAccess]::ReadWrite,[IO.FileShare]::None);$s.Dispose()"
    )

    with acquire_runtime_lifecycle_lock(lock_path), acquire_runtime_lifecycle_lock(lock_path):
        blocked = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", writer_command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert blocked.returncode != 0

    available = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", writer_command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    assert available.returncode == 0, available.stdout + available.stderr


@pytest.mark.skipif(os.name != "nt", reason="生命周期锁仅支持 Windows")
def test_exclusive_writer_blocks_new_runtime_reader(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    lock_path = tmp_path / f"{APP_DIRECTORY_NAME}.lifecycle.lock"
    escaped = str(lock_path).replace("'", "''")
    command = (
        f"$s=[IO.File]::Open('{escaped}',[IO.FileMode]::OpenOrCreate,"
        "[IO.FileAccess]::ReadWrite,[IO.FileShare]::None);"
        "[Console]::Out.WriteLine('READY');[Console]::Out.Flush();"
        "[Console]::In.ReadLine()|Out-Null;$s.Dispose()"
    )
    process = subprocess.Popen(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "READY"
        with pytest.raises(LifecycleLockBusyError):
            acquire_runtime_lifecycle_lock(lock_path)
    finally:
        if process.stdin is not None:
            process.stdin.write("\n")
            process.stdin.flush()
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == 0, stdout + stderr


def test_lifecycle_lock_rejects_nonfixed_paths(tmp_path: Path) -> None:
    with pytest.raises(LifecycleLockError):
        acquire_runtime_lifecycle_lock(Path("relative.lifecycle.lock"))
    with pytest.raises(LifecycleLockError):
        acquire_runtime_lifecycle_lock(tmp_path / "other.lifecycle.lock")


def test_mcp_main_holds_runtime_lock_before_logging_and_runtime_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = AppConfig(paths=RuntimePaths.from_local_app_data(tmp_path))
    events: list[str] = []

    class _Lock:
        def __enter__(self) -> _Lock:
            events.append("lock-enter")
            return self

        def __exit__(self, *_args: object) -> None:
            events.append("lock-exit")

    def fake_lock(path: Path) -> _Lock:
        assert path == config.paths.lifecycle_lock_path
        return _Lock()

    def fake_logging(_paths: RuntimePaths) -> object:
        events.append("logging")
        return object()

    def fake_run(_function: object, _config: AppConfig) -> None:
        events.append("runtime")

    monkeypatch.setattr(mcp_server_module, "load_config", lambda: config)
    monkeypatch.setattr(mcp_server_module, "acquire_runtime_lifecycle_lock", fake_lock)
    monkeypatch.setattr(mcp_server_module, "configure_logging", fake_logging)
    monkeypatch.setattr(mcp_server_module.anyio, "run", fake_run)

    mcp_server_module.main()

    assert events == ["lock-enter", "logging", "runtime", "lock-exit"]


@pytest.mark.skipif(os.name != "nt", reason="生命周期锁仅支持 Windows")
def test_start_mcp_wrapper_holds_shared_lock_for_entire_child_lifetime(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    local_app_data = tmp_path / "local-app-data"
    runtime_root = local_app_data / APP_DIRECTORY_NAME
    venv_root = runtime_root / "venv"
    local_app_data.mkdir(parents=True)
    created = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    fake_package_root = tmp_path / "fake-package"
    fake_package = fake_package_root / "xianyu_shopping_assistant"
    fake_package.mkdir(parents=True)
    fake_package.joinpath("__init__.py").write_text("", encoding="utf-8")
    ready_path = tmp_path / "child-ready"
    fake_package.joinpath("mcp_server.py").write_text(
        "from pathlib import Path\n"
        "import os\n"
        "import sys\n"
        "Path(os.environ['XIANYU_TEST_CHILD_READY']).write_text('ready', encoding='utf-8')\n"
        "sys.stdin.readline()\n",
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment["LOCALAPPDATA"] = str(local_app_data)
    environment["PYTHONPATH"] = str(fake_package_root)
    environment["XIANYU_TEST_CHILD_READY"] = str(ready_path)
    process = subprocess.Popen(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(START_MCP),
        ],
        cwd=ROOT,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        deadline = time.monotonic() + 20
        while not ready_path.is_file() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_path.is_file()
        lock_path = local_app_data / f"{APP_DIRECTORY_NAME}.lifecycle.lock"
        escaped = str(lock_path).replace("'", "''")
        writer = (
            f"$s=[IO.File]::Open('{escaped}',[IO.FileMode]::OpenOrCreate,"
            "[IO.FileAccess]::ReadWrite,[IO.FileShare]::None);$s.Dispose()"
        )
        blocked = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", writer],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert blocked.returncode != 0
        assert process.stdin is not None
        process.stdin.write("\n")
        process.stdin.flush()
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stdout + stderr

        available = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", writer],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        assert available.returncode == 0, available.stdout + available.stderr
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
