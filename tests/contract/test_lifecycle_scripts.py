from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from xianyu_shopping_assistant.companion import CompanionAuthStore, CompanionError
from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME
from xianyu_shopping_assistant.ipc import IpcError, NamedPipeClient, PipeAddress
from xianyu_shopping_assistant.lifecycle_lock import acquire_runtime_lifecycle_lock
from xianyu_shopping_assistant.session import WindowsDpapiProtector
from xianyu_shopping_assistant.storage import initialize_database

ROOT = Path(__file__).resolve().parents[2]
UPDATE_PATH = ROOT / "update.ps1"
UNINSTALL_PATH = ROOT / "uninstall.ps1"
INSTALL_PATH = ROOT / "install.ps1"
DOCTOR_PATH = ROOT / "doctor.ps1"
PLUGIN_SOURCE = ROOT / "plugin" / "xianyu-shopping-assistant"
PLUGIN_NAME = "xianyu-shopping-assistant"
MARKETPLACE_NAME = "private-catalog"
PLUGIN_REFERENCE = f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"
PLUGIN_CREATOR_SCRIPTS = Path.home() / ".codex" / "skills" / ".system" / "plugin-creator" / "scripts"
CACHEBUSTER_HELPER = PLUGIN_CREATOR_SCRIPTS / "update_plugin_cachebuster.py"
MARKETPLACE_NAME_HELPER = PLUGIN_CREATOR_SCRIPTS / "read_marketplace_name.py"
VALIDATE_HELPER = PLUGIN_CREATOR_SCRIPTS / "validate_plugin.py"
POWERSHELL = shutil.which("powershell.exe")
PRESERVED_RUNTIME_DIRECTORIES = ("data", "logs", "exports", "images")


@dataclass(frozen=True, slots=True)
class LifecycleSandbox:
    root: Path
    profile: Path
    local_app_data: Path
    runtime_root: Path
    plugin_target: Path
    other_plugin_target: Path
    marketplace: Path
    codex_log: Path
    system_python_log: Path
    environment: dict[str, str]
    marketplace_before: dict[str, Any]


def _script_text(path: Path) -> str:
    assert path.is_file(), f"缺少脚本：{path.name}"
    return path.read_text(encoding="utf-8-sig")


def _json_mapping(path: Path) -> dict[str, Any]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _powershell_parse(path: Path) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "生命周期脚本仅支持 Windows PowerShell"
    escaped_path = str(path).replace("'", "''")
    command = (
        "$tokens = $null; $errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{escaped_path}', "
        "[ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { $_.Message }; exit 1 }"
    )
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _run_reparse_tree_guard(path: Path, candidate: Path) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "重解析点回归仅支持 Windows PowerShell"
    escaped_path = str(path).replace("'", "''")
    escaped_candidate = str(candidate).replace("'", "''")
    command = (
        "$tokens = $null; $errors = $null; "
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{escaped_path}', "
        "[ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { exit 21 }; "
        "$guard = $ast.Find({ param($node) "
        "$node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and "
        "$node.Name -eq 'Assert-NoReparseTree' }, $true); "
        "if ($null -eq $guard) { exit 22 }; "
        "Invoke-Expression $guard.Extent.Text; "
        f"try {{ Assert-NoReparseTree -Path '{escaped_candidate}' -Label '测试目录'; exit 0 }} "
        "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 23 }"
    )
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _run_restore_function(
    script_path: Path,
    *,
    live: Path,
    backup: Path,
    failed: Path,
    root: Path,
) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "回滚函数回归仅支持 Windows PowerShell"

    def quote(value: str | Path) -> str:
        return str(value).replace("'", "''")

    if script_path == INSTALL_PATH:
        function_names = (
            "Write-Check",
            "Assert-NoReparseTree",
            "Assert-PluginBundle",
            "Restore-PluginFiles",
        )
        setup_and_invoke = (
            f"$PluginName = '{PLUGIN_NAME}'; "
            f"$PluginTarget = '{quote(live)}'; "
            "$state = [pscustomobject]@{ "
            "HadExistingPlugin = $true; BackupCreated = $true; NewActivated = $true; "
            f"BackupPath = '{quote(backup)}'; FailedPath = '{quote(failed)}' }}; "
            "Restore-PluginFiles -State $state"
        )
    else:
        function_names = (
            "Get-NormalizedPath",
            "Assert-SafeFixedPath",
            "Assert-NoReparseTree",
            "Remove-SafeDirectory",
            "Restore-FixedDirectory",
        )
        setup_and_invoke = (
            f"Restore-FixedDirectory -LivePath '{quote(live)}' -BackupPath '{quote(backup)}' "
            f"-FailedPath '{quote(failed)}' -Root '{quote(root)}' -Label '插件' "
            "-NewActivated $true -RejectReparseTree"
        )

    names = ", ".join(f"'{name}'" for name in function_names)
    command = (
        "$tokens = $null; $errors = $null; "
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{quote(script_path)}', "
        "[ref]$tokens, [ref]$errors); "
        "if ($errors.Count -gt 0) { exit 21 }; "
        f"$definitions = foreach ($name in @({names})) {{ "
        "$definition = $ast.Find({ param($node) "
        "$node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and "
        "$node.Name -eq $name }, $true); "
        "if ($null -eq $definition) { exit 22 }; $definition.Extent.Text }; "
        "Invoke-Expression ($definitions -join [Environment]::NewLine); "
        "$ErrorActionPreference = 'Stop'; "
        f"try {{ {setup_and_invoke}; exit 0 }} "
        "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 23 }"
    )
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _set_environment_value(environment: dict[str, str], name: str, value: str) -> None:
    existing = next((key for key in environment if key.casefold() == name.casefold()), name)
    environment[existing] = value


def _enable_runtime_dependencies(sandbox: LifecycleSandbox) -> None:
    runtime_site_packages = Path(sysconfig.get_path("purelib")).resolve()
    sandbox_site_packages = sandbox.runtime_root / "venv" / "Lib" / "site-packages"
    assert runtime_site_packages.is_dir()
    assert sandbox_site_packages.is_dir()
    runtime_import_paths: list[Path] = []
    for entry in sys.path:
        if not entry:
            continue
        path = Path(entry).resolve()
        if (
            path.is_dir()
            and (path == runtime_site_packages or runtime_site_packages in path.parents)
            and path not in runtime_import_paths
        ):
            runtime_import_paths.append(path)
    assert runtime_site_packages in runtime_import_paths
    (sandbox_site_packages / "xianyu-test-runtime.pth").write_text(
        "\n".join([*(str(path) for path in runtime_import_paths), "import pywin32_bootstrap", ""]),
        encoding="utf-8",
    )
    probe = subprocess.run(
        [
            str(sandbox.runtime_root / "venv" / "Scripts" / "python.exe"),
            "-c",
            "import win32api; import xianyu_shopping_assistant.companion_client",
        ],
        env=sandbox.environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr


def _prepare_sandbox(tmp_path: Path) -> LifecycleSandbox:
    root = tmp_path / "sandbox"
    profile = root / "profile"
    local_app_data = root / "local-app-data"
    app_data = profile / "AppData" / "Roaming"
    temp = root / "temp"
    fake_bin = root / "fake-bin"
    for directory in (profile, local_app_data, app_data, temp, fake_bin):
        directory.mkdir(parents=True)

    plugin_target = profile / "plugins" / PLUGIN_NAME
    other_plugin_target = profile / "plugins" / "existing-plugin"
    shutil.copytree(PLUGIN_SOURCE, plugin_target)
    other_plugin_target.mkdir(parents=True)
    (other_plugin_target / "keep.txt").write_text("保留其他插件", encoding="utf-8")
    installed_manifest = _json_mapping(plugin_target / ".codex-plugin" / "plugin.json")
    installed_manifest["version"] = "0.1.0+codex.previous"
    installed_manifest["unknownInstalledField"] = "keep-on-rollback"
    (plugin_target / ".codex-plugin" / "plugin.json").write_text(
        json.dumps(installed_manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    runtime_root = local_app_data / APP_DIRECTORY_NAME
    preserved_contents = {
        "data/storage-state.dpapi": b"encrypted-login-state",
        "logs/assistant.log": b"local-log-sentinel",
        "exports/results.jsonl": b"export-sentinel",
        "images/item-1.webp": b"image-cache-sentinel",
    }
    for relative_name, contents in preserved_contents.items():
        target = runtime_root / relative_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
    for relative_name in (
        "python/python.exe",
        "downloads/python-installer.exe",
        "build/old.whl",
    ):
        target = runtime_root / relative_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"removable-runtime-program")
    venv_result = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(runtime_root / "venv")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert venv_result.returncode == 0, venv_result.stdout + venv_result.stderr
    database_path = runtime_root / "data" / "research.sqlite3"
    database = initialize_database(database_path)
    database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    database.close()
    unrelated_local = local_app_data / "UnrelatedApplication" / "keep.txt"
    unrelated_local.parent.mkdir(parents=True)
    unrelated_local.write_text("不得删除", encoding="utf-8")

    marketplace = profile / ".agents" / "plugins" / "marketplace.json"
    marketplace.parent.mkdir(parents=True)
    marketplace_before: dict[str, Any] = {
        "name": MARKETPLACE_NAME,
        "interface": {"displayName": "用户自定义市场", "unknownTheme": "keep-me"},
        "unknownRoot": {"keep": [1, 2, 3]},
        "plugins": [
            {
                "name": "first-plugin",
                "source": {"source": "local", "path": "./plugins/first-plugin"},
                "policy": {
                    "installation": "NOT_AVAILABLE",
                    "authentication": "ON_USE",
                    "products": ["codex"],
                },
                "category": "Other",
                "unknownEntry": {"keep": True},
            },
            {
                "name": PLUGIN_NAME,
                "source": {"source": "local", "path": f"./plugins/{PLUGIN_NAME}"},
                "policy": {
                    "installation": "INSTALLED_BY_DEFAULT",
                    "authentication": "ON_USE",
                    "products": ["codex"],
                },
                "category": "Custom",
                "unknownTargetField": "removed-with-target",
            },
            {
                "name": "last-plugin",
                "source": {"source": "local", "path": "./plugins/last-plugin"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Productivity",
            },
        ],
    }
    marketplace.write_text(
        json.dumps(marketplace_before, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    codex_log = root / "codex-calls.log"
    codex_state = root / "codex-installed-state.txt"
    system_python_log = root / "system-python-calls.log"
    codex_log.write_text("", encoding="utf-8")
    codex_state.write_text("1", encoding="ascii")
    system_python_log.write_text("", encoding="utf-8")
    (local_app_data / f"{APP_DIRECTORY_NAME}.lifecycle.lock").write_bytes(b"")
    (fake_bin / "codex.cmd").write_text(
        "@echo off\r\n"
        '>>"%FAKE_CODEX_LOG%" echo %*\r\n'
        'if /I "%~1"=="--version" goto version\r\n'
        'if /I "%~1"=="version" goto version\r\n'
        'if /I "%~1"=="plugin" if /I "%~2"=="list" goto list\r\n'
        'if /I "%~1"=="plugin" if /I "%~2"=="remove" goto remove\r\n'
        'if /I "%~1"=="plugin" if /I "%~2"=="add" goto add\r\n'
        "exit /b 90\r\n"
        ":version\r\n"
        "echo codex-cli 0.0-test\r\n"
        "exit /b 0\r\n"
        ":list\r\n"
        'if /I "%FAKE_CODEX_MUTATE_MARKETPLACE_ON_LIST%"=="1" '
        'copy /Y "%FAKE_MARKETPLACE_MUTATION%" "%FAKE_MARKETPLACE_PATH%" >nul\r\n'
        "if defined FAKE_CODEX_LIST_JSON (echo %FAKE_CODEX_LIST_JSON%& exit /b 0)\r\n"
        'set /p INSTALLED=<"%FAKE_CODEX_STATE%"\r\n'
        f'if "%INSTALLED%"=="1" echo {{"installed":[{{"pluginId":"{PLUGIN_REFERENCE}",'
        '"installed":true,"version":"%FAKE_PLUGIN_VERSION%",'
        '"source":{"source":"local","path":"%FAKE_PLUGIN_SOURCE%"}}]}\r\n'
        'if not "%INSTALLED%"=="1" echo {"installed":[]}\r\n'
        "exit /b 0\r\n"
        ":remove\r\n"
        'if /I "%FAKE_CODEX_FAIL_REMOVE%"=="1" exit /b 91\r\n'
        'if /I "%FAKE_CODEX_FAIL_REMOVE_AFTER_COMMIT%"=="1" (\r\n'
        '>"%FAKE_CODEX_STATE%" echo 0\r\n'
        "exit /b 91\r\n"
        ")\r\n"
        '>"%FAKE_CODEX_STATE%" echo 0\r\n'
        'echo {"removed":true}\r\n'
        "exit /b 0\r\n"
        ":add\r\n"
        'if /I "%FAKE_CODEX_FAIL_ADD%"=="1" exit /b 92\r\n'
        '>"%FAKE_CODEX_STATE%" echo 1\r\n'
        'if /I "%FAKE_CODEX_FAIL_ADD_AFTER_COMMIT%"=="1" exit /b 92\r\n'
        'echo {"installed":true}\r\n'
        "exit /b 0\r\n",
        encoding="ascii",
    )
    trap = '@echo off\r\n>>"%FAKE_SYSTEM_PYTHON_LOG%" echo %~nx0 %*\r\nexit /b 93\r\n'
    for executable in ("python.cmd", "python3.cmd", "py.cmd", "pip.cmd"):
        (fake_bin / executable).write_text(trap, encoding="ascii")

    environment = dict(os.environ)
    for name, value in {
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "HOMEDRIVE": profile.drive or "F:",
        "HOMEPATH": str(profile)[2:] if profile.drive else str(profile),
        "LOCALAPPDATA": str(local_app_data),
        "APPDATA": str(app_data),
        "TEMP": str(temp),
        "TMP": str(temp),
        "FAKE_CODEX_LOG": str(codex_log),
        "FAKE_CODEX_STATE": str(codex_state),
        "FAKE_MARKETPLACE_PATH": str(marketplace),
        "FAKE_MARKETPLACE_MUTATION": str(root / "unused-marketplace-mutation.json"),
        "FAKE_SYSTEM_PYTHON_LOG": str(system_python_log),
        "FAKE_CODEX_FAIL_REMOVE": "0",
        "FAKE_CODEX_FAIL_REMOVE_AFTER_COMMIT": "0",
        "FAKE_CODEX_FAIL_ADD": "0",
        "FAKE_CODEX_FAIL_ADD_AFTER_COMMIT": "0",
        "FAKE_CODEX_LIST_JSON": "",
        "FAKE_CODEX_MUTATE_MARKETPLACE_ON_LIST": "0",
        "FAKE_PLUGIN_VERSION": "0.1.0+codex.previous",
        "FAKE_PLUGIN_SOURCE": plugin_target.as_posix(),
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }.items():
        _set_environment_value(environment, name, value)
    current_path = next((value for key, value in environment.items() if key.casefold() == "path"), "")
    _set_environment_value(environment, "PATH", f"{fake_bin}{os.pathsep}{current_path}")

    return LifecycleSandbox(
        root=root,
        profile=profile,
        local_app_data=local_app_data,
        runtime_root=runtime_root,
        plugin_target=plugin_target,
        other_plugin_target=other_plugin_target,
        marketplace=marketplace,
        codex_log=codex_log,
        system_python_log=system_python_log,
        environment=environment,
        marketplace_before=marketplace_before,
    )


def _run_script(
    path: Path,
    arguments: list[str],
    *,
    environment: dict[str, str],
    timeout: int = 45,
) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "生命周期脚本仅支持 Windows PowerShell"
    assert path.is_file(), f"缺少脚本：{path.name}"
    return subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(path),
            *arguments,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _start_test_companion(
    sandbox: LifecycleSandbox,
    tmp_path: Path,
) -> tuple[subprocess.Popen[bytes], NamedPipeClient]:
    helper = tmp_path / "test_companion.py"
    helper.write_text(
        """
import asyncio
from datetime import UTC, datetime

from xianyu_shopping_assistant.companion import (
    CompanionAuthStore,
    CompanionHost,
    WindowsCompanionMutex,
)
from xianyu_shopping_assistant.config import load_config
from xianyu_shopping_assistant.ipc import NamedPipeServer, PipeAddress
from xianyu_shopping_assistant.runtime import RuntimeActivitySnapshot
from xianyu_shopping_assistant.session import WindowsDpapiProtector


class TestRuntime:
    def __init__(self):
        self.stopped = asyncio.Event()

    async def start(self):
        return None

    async def wait_failed(self):
        await self.stopped.wait()

    async def stop(self):
        self.stopped.set()

    def companion_activity(self):
        return RuntimeActivitySnapshot(
            nonterminal_jobs=2,
            waiting_budget_jobs=1,
            waiting_search_jobs=0,
            next_resume_at=datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC),
            platform_operation_active=False,
        )

    async def release_idle_platform(self):
        return None

    async def invoke_tool(self, name, arguments):
        raise AssertionError("测试 companion 不接受工具调用")


config = load_config()
config.paths.ensure_directories()
auth_store = CompanionAuthStore(config.paths.companion_auth_path, WindowsDpapiProtector())
host = CompanionHost(
    runtime_factory=TestRuntime,
    auth_provider=auth_store,
    singleton=WindowsCompanionMutex(),
    server_factory=lambda address, token: NamedPipeServer(address, token, timeout_seconds=2),
    address=PipeAddress.for_current_user(),
    idle_timeout_seconds=600,
    monitor_interval_seconds=0.01,
)
asyncio.run(host.run())
""".lstrip(),
        encoding="utf-8",
    )
    auth_path = sandbox.runtime_root / "data" / "companion-auth.dpapi"
    auth_path.unlink(missing_ok=True)
    process = subprocess.Popen(
        [sys.executable, str(helper)],
        cwd=ROOT,
        env=sandbox.environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    store = CompanionAuthStore(auth_path, WindowsDpapiProtector())
    deadline = time.monotonic() + 10
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"测试 companion 提前退出：{process.returncode}")
        try:
            token = store.load()
            if token is not None:
                client = NamedPipeClient(PipeAddress.for_current_user(), token, timeout_seconds=1)
                if client.call("ping", {}).get("status") == "running":
                    return process, client
        except (CompanionError, IpcError) as error:
            last_error = error
        time.sleep(0.05)
    process.terminate()
    process.wait(timeout=5)
    raise AssertionError(f"测试 companion 未就绪：{type(last_error).__name__ if last_error else '无响应'}")


def _stop_test_companion(process: subprocess.Popen[bytes], client: NamedPipeClient) -> None:
    if process.poll() is None:
        with suppress(IpcError):
            client.call("stop", {"confirm": True})
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        process.wait(timeout=5)


def _tree_snapshot(root: Path, *, ignored: set[Path] | None = None) -> dict[str, str]:
    ignored_resolved = {path.resolve(strict=False) for path in (ignored or set())}
    snapshot: dict[str, str] = {}
    for path in sorted(root.rglob("*"), key=lambda candidate: str(candidate).casefold()):
        if path.resolve(strict=False) in ignored_resolved:
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = f"link:{os.readlink(path)}"
        elif path.is_dir():
            snapshot[relative] = "directory"
        else:
            snapshot[relative] = f"file:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    return snapshot


def _expected_marketplace_after_uninstall(original: dict[str, Any]) -> dict[str, Any]:
    expected: object = json.loads(json.dumps(original, ensure_ascii=False))
    assert isinstance(expected, dict)
    typed = cast(dict[str, Any], expected)
    plugins = typed["plugins"]
    assert isinstance(plugins, list)
    typed["plugins"] = [plugin for plugin in cast(list[dict[str, Any]], plugins) if plugin["name"] != PLUGIN_NAME]
    return typed


def _assert_preserved_runtime_data(sandbox: LifecycleSandbox, before: dict[str, str]) -> None:
    assert sandbox.runtime_root.is_dir()
    for directory in PRESERVED_RUNTIME_DIRECTORIES:
        prefix = f"{directory}/"
        expected = {key: value for key, value in before.items() if key == directory or key.startswith(prefix)}
        actual = _tree_snapshot(sandbox.runtime_root / directory)
        if directory == "data":
            actual.pop("uninstall-receipt.v1", None)
        normalized_actual = {f"{directory}/{key}" if key else directory: value for key, value in actual.items()}
        assert normalized_actual == {key: value for key, value in expected.items() if key != directory}


def _codex_calls(sandbox: LifecycleSandbox) -> str:
    return sandbox.codex_log.read_text(encoding="utf-8", errors="replace").casefold()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_lifecycle_scripts_parse_and_use_only_fixed_user_paths() -> None:
    update = _script_text(UPDATE_PATH)
    uninstall = _script_text(UNINSTALL_PATH)

    for path in (UPDATE_PATH, UNINSTALL_PATH):
        parsed = _powershell_parse(path)
        assert parsed.returncode == 0, parsed.stdout + parsed.stderr

    for script in (update, uninstall):
        assert re.search(
            rf"(?i)Join-Path\s+\$env:LOCALAPPDATA\s+[\"']{APP_DIRECTORY_NAME}[\"']",
            script,
        )
        assert "$env:USERPROFILE" in script
        assert PLUGIN_NAME in script
        assert ".agents" in script and "marketplace.json" in script
        assert "GetFullPath" in script
        assert "ReparsePoint" in script
        parameter_prefix = script[: script.find("$ErrorActionPreference")]
        for unsafe_parameter in ("RuntimePath", "PluginPath", "MarketplacePath", "InstallPath"):
            assert not re.search(rf"\${unsafe_parameter}\b", parameter_prefix, flags=re.IGNORECASE)

    assert re.search(r"(?i)\[switch\]\s*\$PurgeData\b", uninstall)
    assert re.search(r"(?i)\[switch\]\s*\$Confirm\b", uninstall)


@pytest.mark.skipif(os.name != "nt", reason="companion 与 Named Pipe 诊断仅支持 Windows")
def test_doctor_reports_companion_pipe_and_task_status_without_starting_companion(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    _enable_runtime_dependencies(sandbox)
    (sandbox.runtime_root / "data" / "companion-auth.dpapi").write_bytes(b"encrypted-auth-sentinel")
    database_path = sandbox.runtime_root / "data" / "research.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        INSERT INTO research_job(
            job_id, normalized_request_hash, original_keyword, state, created_at, updated_at
        ) VALUES (?, ?, ?, 'queued', ?, ?)
        """,
        ("a" * 32, "b" * 64, "测试关键词", "2030-01-02T03:04:05.000Z", "2030-01-02T03:04:05.000Z"),
    )
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    before = _tree_snapshot(sandbox.root)

    result = _run_script(DOCTOR_PATH, [], environment=sandbox.environment)

    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "companion：未运行" in output
    assert "Named Pipe：未连接" in output
    assert "非终态任务：1" in output
    assert "等待预算任务：0" in output
    assert _tree_snapshot(sandbox.root) == before
    assert "CompanionClientManager" not in _script_text(ROOT / "src/xianyu_shopping_assistant/doctor.py")
    uninstall = _script_text(UNINSTALL_PATH)
    assert "pythonw.exe" in uninstall
    assert "Name = 'python.exe' OR Name = 'pythonw.exe'" in uninstall


@pytest.mark.skipif(os.name != "nt", reason="companion 与 Named Pipe 诊断仅支持 Windows")
def test_doctor_reads_running_companion_pipe_status_without_touching_active_database(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    _enable_runtime_dependencies(sandbox)
    process, client = _start_test_companion(sandbox, tmp_path)
    try:
        database_path = sandbox.runtime_root / "data" / "research.sqlite3"
        wal_path = database_path.with_name(f"{database_path.name}-wal")
        wal_path.write_bytes(b"active-wal-sentinel")
        before = _tree_snapshot(sandbox.root)

        result = _run_script(DOCTOR_PATH, [], environment=sandbox.environment)

        assert result.returncode == 0, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "companion：运行中" in output
        assert "Named Pipe：已认证连接" in output
        assert "非终态任务：2" in output
        assert "等待预算任务：1" in output
        assert "2030-01-02T03:04:05.000Z" in output
        assert _tree_snapshot(sandbox.root) == before
    finally:
        _stop_test_companion(process, client)


@pytest.mark.skipif(os.name != "nt", reason="companion 与 Named Pipe 生命周期仅支持 Windows")
def test_uninstall_stops_authenticated_companion_pipe_before_mutation(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    _enable_runtime_dependencies(sandbox)
    process, client = _start_test_companion(sandbox, tmp_path)
    auth_path = sandbox.runtime_root / "data" / "companion-auth.dpapi"
    auth_before = auth_path.read_bytes()
    try:
        result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

        assert result.returncode == 0, result.stdout + result.stderr
        assert process.wait(timeout=5) == 0
        with pytest.raises(IpcError):
            client.call("ping", {})
        assert auth_path.read_bytes() == auth_before
        assert not sandbox.plugin_target.exists()
    finally:
        _stop_test_companion(process, client)


@pytest.mark.skipif(os.name != "nt", reason="companion 与 Named Pipe 生命周期仅支持 Windows")
def test_uninstall_companion_pipe_stop_failure_precedes_all_mutation(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    auth_path = sandbox.runtime_root / "data" / "companion-auth.dpapi"
    auth_path.write_bytes(b"encrypted-auth-sentinel")
    stub_root = tmp_path / "failing-stop"
    package = stub_root / "xianyu_shopping_assistant"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "companion_client.py").write_text("raise SystemExit(41)\n", encoding="utf-8")
    environment = dict(sandbox.environment)
    _set_environment_value(environment, "PYTHONPATH", f"{stub_root}{os.pathsep}{ROOT / 'src'}")
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(UNINSTALL_PATH, [], environment=environment)

    assert result.returncode != 0
    assert "companion 无法安全停止" in result.stdout + result.stderr
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert _codex_calls(sandbox).strip() == ""
    assert sandbox.plugin_target.is_dir()


@pytest.mark.skipif(os.name != "nt", reason="companion 数据清理仅支持 Windows")
def test_default_uninstall_preserves_companion_auth_until_confirmed_purge(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    _enable_runtime_dependencies(sandbox)
    auth_path = sandbox.runtime_root / "data" / "companion-auth.dpapi"
    auth_path.write_bytes(b"encrypted-auth-sentinel")

    default_result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert default_result.returncode == 0, default_result.stdout + default_result.stderr
    assert auth_path.read_bytes() == b"encrypted-auth-sentinel"

    purge_result = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )

    assert purge_result.returncode == 0, purge_result.stdout + purge_result.stderr
    assert not sandbox.runtime_root.exists()


@pytest.mark.skipif(os.name != "nt", reason="重解析点回归仅适用于 Windows")
@pytest.mark.parametrize("script_path", (INSTALL_PATH, UPDATE_PATH), ids=("install", "update"))
def test_plugin_tree_guard_rejects_nested_junction(
    tmp_path: Path,
    script_path: Path,
) -> None:
    outside = tmp_path / "outside"
    guarded = tmp_path / "guarded"
    junction = guarded / "nested" / "linked"
    outside.mkdir()
    junction.parent.mkdir(parents=True)
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("不得读取或修改", encoding="utf-8")
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建目录 junction")
    try:
        result = _run_reparse_tree_guard(script_path, guarded)
        assert result.returncode == 23, result.stdout + result.stderr
        assert "重解析点" in result.stdout + result.stderr
        assert sentinel.read_text(encoding="utf-8") == "不得读取或修改"
    finally:
        if junction.exists():
            junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="重解析点回归仅适用于 Windows")
@pytest.mark.parametrize("script_path", (INSTALL_PATH, UPDATE_PATH), ids=("install", "update"))
def test_plugin_tree_guard_rejects_project_root_junction_ancestor(
    tmp_path: Path,
    script_path: Path,
) -> None:
    real_project = tmp_path / "real-project"
    plugin_source = real_project / "plugin" / PLUGIN_NAME
    plugin_source.mkdir(parents=True)
    project_link = tmp_path / "project-root"
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(project_link), str(real_project)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建目录 junction")
    try:
        linked_plugin_source = project_link / "plugin" / PLUGIN_NAME
        assert not (linked_plugin_source.stat().st_file_attributes & 0x400)
        result = _run_reparse_tree_guard(script_path, linked_plugin_source)
        assert result.returncode == 23, result.stdout + result.stderr
        assert "重解析点" in result.stdout + result.stderr
    finally:
        if project_link.exists():
            project_link.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="回滚 junction 回归仅适用于 Windows")
@pytest.mark.parametrize("script_path", (INSTALL_PATH, UPDATE_PATH), ids=("install", "update"))
def test_restore_isolates_live_with_nested_junction_before_validating_tree(
    tmp_path: Path,
    script_path: Path,
) -> None:
    root = tmp_path / script_path.stem
    live = root / "live"
    backup = root / "backup"
    failed = root / "failed"
    outside = root / "outside"
    junction = live / "nested" / "linked"
    live.mkdir(parents=True)
    outside.mkdir()
    junction.parent.mkdir()
    (live / "new-version.txt").write_text("失败的新版本", encoding="utf-8")
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("不得读取或修改", encoding="utf-8")
    if script_path == INSTALL_PATH:
        shutil.copytree(PLUGIN_SOURCE, backup)
    else:
        backup.mkdir()
    (backup / "old-version.txt").write_text("应恢复的旧版本", encoding="utf-8")

    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建目录 junction")

    try:
        result = _run_restore_function(
            script_path,
            live=live,
            backup=backup,
            failed=failed,
            root=root,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (live / "old-version.txt").read_text(encoding="utf-8") == "应恢复的旧版本"
        assert not (live / "new-version.txt").exists()
        assert not backup.exists()
        assert failed.is_dir()
        assert (failed / "new-version.txt").read_text(encoding="utf-8") == "失败的新版本"
        moved_junction = failed / "nested" / "linked"
        assert moved_junction.lstat().st_file_attributes & 0x400
        assert sentinel.read_text(encoding="utf-8") == "不得读取或修改"
    finally:
        for junction_candidate in (failed / "nested" / "linked", junction):
            if junction_candidate.exists():
                junction_candidate.rmdir()


def test_install_and_update_guard_plugin_source_stage_and_switch_trees() -> None:
    install = _script_text(INSTALL_PATH)
    update = _script_text(UPDATE_PATH)

    install_copy = install.index(
        "Get-ChildItem -LiteralPath $PluginSource -Force | Copy-Item -Destination $stagePath -Recurse -Force"
    )
    assert install.rfind("Assert-NoReparseTree -Path $PluginSource", 0, install_copy) >= 0
    install_stage_guard = install.index("Assert-NoReparseTree -Path $stagePath", install_copy)
    install_stage_read = install.index("Assert-PluginBundle -PluginRoot $stagePath", install_copy)
    assert install_copy < install_stage_guard < install_stage_read
    install_switch = install.index("[System.IO.Directory]::Move($stagePath, $PluginTarget)", install_copy)
    assert install.rfind("Assert-NoReparseTree -Path $stagePath", install_copy, install_switch) >= 0
    assert install.rfind("Assert-NoReparseTree -Path $PluginSource", install_copy, install_switch) >= 0

    update_copy = update.index(
        "Get-ChildItem -LiteralPath $PluginSource -Force | Copy-Item -Destination $pluginStage -Recurse -Force"
    )
    assert update.rfind("Assert-NoReparseTree -Path $PluginSource", 0, update_copy) >= 0
    update_stage_guard = update.index("Assert-NoReparseTree -Path $pluginStage", update_copy)
    update_stage_read = update.index("$stageManifestBefore = Read-JsonObject", update_copy)
    assert update_copy < update_stage_guard < update_stage_read
    switch_start = update.index("function Switch-FixedDirectory")
    switch_end = update.index("function Restore-FixedDirectory", switch_start)
    switch_body = update[switch_start:switch_end]
    first_move = switch_body.index("[System.IO.Directory]::Move($LivePath, $BackupPath)")
    second_move = switch_body.index("[System.IO.Directory]::Move($StagePath, $LivePath)")
    assert switch_body.index("Assert-NoReparseTree -Path $LivePath") < first_move
    assert switch_body.index("Assert-NoReparseTree -Path $StagePath") < first_move
    assert switch_body.rfind("Assert-NoReparseTree -Path $StagePath", first_move, second_move) >= 0
    plugin_switch = update.index("Switch-FixedDirectory -LivePath $PluginTarget", update_copy)
    plugin_switch_end = update.index("$codexAddAttempted", plugin_switch)
    assert "-RejectReparseTree" in update[plugin_switch:plugin_switch_end]


def test_update_uses_official_helpers_and_direct_personal_marketplace_reinstall() -> None:
    update = _script_text(UPDATE_PATH)

    for helper_name in (
        CACHEBUSTER_HELPER.name,
        MARKETPLACE_NAME_HELPER.name,
        VALIDATE_HELPER.name,
    ):
        assert helper_name in update
    assert "plugin-creator" in update and ".codex" in update
    assert "venv.update-" in update and "--require-hashes" in update
    assert "pluginStage" in update and "marketplaceHash" in update
    lifecycle_checks = re.findall(r"(?im)^\s*Assert-LifecycleIdle\s*$", update)
    assert len(lifecycle_checks) >= 2
    assert "--cachebuster" not in update, "常规更新必须使用官方 helper 的默认 UTC cachebuster"
    assert not re.search(r"(?im)^\s*&?\s*(?:py|python|python3)(?:\.exe)?\s+", update)
    assert re.search(r"(?i)\$(?:VenvPython|PythonExe|RuntimePython)\s*=", update)

    assert re.search(r"(?is)&\s+\$[A-Za-z0-9]+\s+\$[A-Za-z0-9]*Cachebuster[A-Za-z0-9]*", update)
    assert re.search(r"(?is)&\s+\$[A-Za-z0-9]+\s+\$[A-Za-z0-9]*Marketplace[A-Za-z0-9]*Helper", update)
    assert re.search(r"(?is)&\s+\$[A-Za-z0-9]+\s+\$[A-Za-z0-9]*Validat[A-Za-z0-9]*", update)

    add_calls = list(
        re.finditer(
            r"(?im)^.*&\s+\$Codex[A-Za-z0-9]*\s+[\"']plugin[\"']\s+[\"']add[\"']",
            update,
        )
    )
    assert add_calls, "更新必须直接执行 codex plugin add"
    assert not re.search(r"(?i)[\"']plugin[\"']\s+[\"']remove[\"']", update)
    assert not re.search(r"(?i)plugin\s+[\"']?marketplace[\"']?\s+[\"']?add", update)
    assert re.search(r"(?i)\$PluginName@\$MarketplaceName|xianyu-shopping-assistant@\$MarketplaceName", update)

    for forbidden_marketplace_write in (
        "ConvertTo-Json",
        "Set-Content",
        "WriteAllText",
        "Merge-PersonalMarketplace",
    ):
        assert forbidden_marketplace_write not in update


def test_update_backs_up_manifest_and_restores_then_readds_on_cachebuster_or_add_failure() -> None:
    update = _script_text(UPDATE_PATH)
    lower = update.casefold()

    assert "install.ps1" in update
    assert "backup" in lower or "备份" in update
    assert "try" in lower and "catch" in lower
    assert re.search(r"(?i)Copy-Item|ReadAllBytes", update)
    assert "[System.IO.Directory]::Move" in update
    assert re.search(r"(?i)恢复|restore|rollback|回滚", update)

    add_calls = list(
        re.finditer(
            r"(?im)^.*&\s+\$Codex[A-Za-z0-9]*\s+[\"']plugin[\"']\s+[\"']add[\"']",
            update,
        )
    )
    assert len(add_calls) >= 2, "失败路径必须在恢复旧 manifest 后重新 add 旧版本"
    cachebuster_use = update.rfind("update_plugin_cachebuster.py")
    marketplace_name_use = update.rfind("read_marketplace_name.py")
    validate_use = update.rfind("validate_plugin.py")
    assert min(cachebuster_use, marketplace_name_use, validate_use) >= 0
    assert max(cachebuster_use, marketplace_name_use, validate_use) < add_calls[0].start()
    assert re.search(r"新建.{0,30}(?:Codex\s*)?(?:任务|对话)|新(?:任务|对话)", update[add_calls[0].start() :])


def test_update_records_partial_directory_switch_and_does_not_block_codex_restore_on_cleanup() -> None:
    update = _script_text(UPDATE_PATH)

    assert "BackupCreated" in update
    assert "NewActivated" in update
    assert re.search(r"(?i)\[ref\]\s*\$BackupCreated", update)
    assert re.search(r"(?i)\[ref\]\s*\$NewActivated", update)
    assert re.search(r"(?i)\$BackupCreated\.Value\s*=\s*\$true", update)
    assert re.search(r"(?i)\$NewActivated\.Value\s*=\s*\$true", update)
    assert "旧版本已经恢复，但失败版本目录未能清理" in update


@pytest.mark.skipif(
    not CACHEBUSTER_HELPER.is_file(),
    reason="需要本机 Codex plugin-creator 集成环境及官方 cachebuster helper",
)
def test_official_cachebuster_helper_replaces_instead_of_stacking_suffixes(tmp_path: Path) -> None:
    copied_plugin = tmp_path / PLUGIN_NAME
    shutil.copytree(PLUGIN_SOURCE, copied_plugin)
    manifest_path = copied_plugin / ".codex-plugin" / "plugin.json"
    original = _json_mapping(manifest_path)
    original_version = str(original["version"])

    first = subprocess.run(
        [sys.executable, str(CACHEBUSTER_HELPER), str(copied_plugin)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    second = subprocess.run(
        [sys.executable, str(CACHEBUSTER_HELPER), str(copied_plugin)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    updated_version = str(_json_mapping(manifest_path)["version"])
    assert updated_version.startswith(f"{original_version.split('+', 1)[0]}+codex.")
    assert updated_version.count("+") == 1
    assert updated_version.count("codex.") == 1


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
@pytest.mark.parametrize("arguments", [["-PurgeData"], ["-Confirm"]])
def test_uninstall_rejects_incomplete_purge_confirmation_before_any_mutation(
    tmp_path: Path,
    arguments: list[str],
) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(UNINSTALL_PATH, arguments, environment=sandbox.environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert _codex_calls(sandbox).strip() == ""
    assert any(term in result.stdout + result.stderr for term in ("Confirm", "PurgeData", "确认"))


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_default_uninstall_removes_plugin_but_preserves_user_data_and_other_marketplace_entries(
    tmp_path: Path,
) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    runtime_before = _tree_snapshot(sandbox.runtime_root)
    expected_marketplace = _expected_marketplace_after_uninstall(sandbox.marketplace_before)

    result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not sandbox.plugin_target.exists()
    assert sandbox.other_plugin_target.joinpath("keep.txt").read_text(encoding="utf-8") == "保留其他插件"
    _assert_preserved_runtime_data(sandbox, runtime_before)
    assert _json_mapping(sandbox.marketplace) == expected_marketplace
    assert (sandbox.local_app_data / "UnrelatedApplication" / "keep.txt").read_text(encoding="utf-8") == "不得删除"
    calls = _codex_calls(sandbox)
    assert f"plugin remove {PLUGIN_REFERENCE}" in calls
    assert "marketplace add" not in calls
    assert sandbox.system_python_log.read_text(encoding="utf-8") == ""


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_default_uninstall_atomically_replaces_existing_receipt(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    receipt = sandbox.runtime_root / "data" / "uninstall-receipt.v1"
    receipt.write_text("旧收据必须被原子替换", encoding="utf-8")

    result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode == 0, result.stdout + result.stderr
    lines = receipt.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "XIANYU-UNINSTALL-RECEIPT-V1"
    assert re.fullmatch(r"[a-f0-9]{64}", lines[1])


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_default_uninstall_is_idempotent_while_preserving_user_data(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    runtime_before = _tree_snapshot(sandbox.runtime_root)

    first = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)
    second = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert "卸载收据" in second.stdout
    assert not sandbox.plugin_target.exists()
    _assert_preserved_runtime_data(sandbox, runtime_before)
    assert sandbox.other_plugin_target.joinpath("keep.txt").read_text(encoding="utf-8") == "保留其他插件"


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_default_uninstall_resumes_after_hard_interrupt_during_runtime_cleanup(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    runtime_before = _tree_snapshot(sandbox.runtime_root)
    fault_root = tmp_path / "faulting-uninstall"
    helper_target = fault_root / "scripts" / "lifecycle_transaction.ps1"
    helper_target.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "lifecycle_transaction.ps1", helper_target)
    fault_script = fault_root / "uninstall.ps1"
    source = _script_text(UNINSTALL_PATH)
    cleanup_line = '    Remove-SafeDirectory -Path $runtimeCodePath -Root $env:LOCALAPPDATA -Label "运行代码目录"'
    cleanup_index = source.rfind(cleanup_line)
    assert cleanup_index >= 0
    cleanup_end = cleanup_index + len(cleanup_line)
    source = (
        source[:cleanup_end]
        + "\n"
        + "    if ($runtimeCodePath -eq $VenvRoot) { [Environment]::Exit(97) }"
        + source[cleanup_end:]
    )
    fault_script.write_text(source, encoding="utf-8-sig")

    interrupted = _run_script(fault_script, [], environment=sandbox.environment)

    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    assert not sandbox.plugin_target.exists()
    assert not sandbox.runtime_root.joinpath("venv").exists()
    assert sandbox.runtime_root.joinpath("python").is_dir()
    assert sandbox.runtime_root.joinpath("data", "uninstall-receipt.v1").is_file()

    resumed = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    for removable in ("venv", "python", "downloads", "build"):
        assert not sandbox.runtime_root.joinpath(removable).exists()
    _assert_preserved_runtime_data(sandbox, runtime_before)
    assert sandbox.other_plugin_target.joinpath("keep.txt").read_text(encoding="utf-8") == "保留其他插件"


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_default_uninstall_recovers_hard_interrupt_before_marketplace_commit(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    runtime_before = _tree_snapshot(sandbox.runtime_root)
    fault_root = tmp_path / "faulting-marketplace-commit"
    helper_target = fault_root / "scripts" / "lifecycle_transaction.ps1"
    helper_target.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "lifecycle_transaction.ps1", helper_target)
    fault_script = fault_root / "uninstall.ps1"
    source = _script_text(UNINSTALL_PATH)
    commit_guard = "    if ($marketplaceChanged -and $marketplaceResult.rollback_token) {"
    commit_index = source.index(commit_guard)
    source = source[:commit_index] + "    [Environment]::Exit(97)\n" + source[commit_index:]
    fault_script.write_text(source, encoding="utf-8-sig")

    interrupted = _run_script(fault_script, [], environment=sandbox.environment)

    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    assert not sandbox.plugin_target.exists()
    assert sandbox.runtime_root.joinpath("venv", "Scripts", "python.exe").is_file()
    assert sandbox.runtime_root.joinpath("data", "uninstall-receipt.v1").is_file()
    assert len(tuple(sandbox.marketplace.parent.glob(".xianyu-marketplace-*.rollback"))) == 1

    resumed = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert not tuple(sandbox.marketplace.parent.glob(".xianyu-marketplace-*.rollback"))
    assert _json_mapping(sandbox.marketplace) == _expected_marketplace_after_uninstall(sandbox.marketplace_before)
    assert not sandbox.plugin_target.exists()
    _assert_preserved_runtime_data(sandbox, runtime_before)


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_confirmed_purge_removes_only_fixed_runtime_root_and_target_plugin(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    expected_marketplace = _expected_marketplace_after_uninstall(sandbox.marketplace_before)

    result = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not sandbox.runtime_root.exists()
    assert not sandbox.plugin_target.exists()
    assert sandbox.other_plugin_target.exists()
    assert (sandbox.local_app_data / "UnrelatedApplication" / "keep.txt").is_file()
    assert _json_mapping(sandbox.marketplace) == expected_marketplace
    assert f"plugin remove {PLUGIN_REFERENCE}" in _codex_calls(sandbox)


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_default_uninstall_then_confirmed_purge_is_idempotent(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    first = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)
    assert first.returncode == 0, first.stdout + first.stderr
    assert sandbox.runtime_root.joinpath("data", "research.sqlite3").is_file()

    second = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert not sandbox.runtime_root.exists()
    assert not sandbox.plugin_target.exists()
    assert sandbox.other_plugin_target.exists()

    third = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )
    assert third.returncode == 0, third.stdout + third.stderr
    assert not sandbox.runtime_root.exists()
    assert not sandbox.plugin_target.exists()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
@pytest.mark.parametrize("marketplace_action", ["modify", "delete"])
def test_purge_after_default_uninstall_ignores_unrelated_marketplace_changes(
    tmp_path: Path,
    marketplace_action: str,
) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    first = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)
    assert first.returncode == 0, first.stdout + first.stderr
    if marketplace_action == "delete":
        sandbox.marketplace.unlink()
    else:
        marketplace = _json_mapping(sandbox.marketplace)
        plugins = cast(list[dict[str, Any]], marketplace["plugins"])
        plugins.append(
            {
                "name": "installed-later",
                "source": {"source": "local", "path": "./plugins/installed-later"},
            }
        )
        sandbox.marketplace.write_text(json.dumps(marketplace, ensure_ascii=False) + "\n", encoding="utf-8")

    purged = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )

    assert purged.returncode == 0, purged.stdout + purged.stderr
    assert not sandbox.runtime_root.exists()
    assert sandbox.other_plugin_target.exists()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_confirmed_purge_recovers_owned_quarantine_left_by_previous_failure(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    first = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)
    assert first.returncode == 0, first.stdout + first.stderr
    token = "b" * 32
    quarantine = sandbox.local_app_data / f".XianyuShoppingAssistant.purge-{token}"
    sandbox.runtime_root.rename(quarantine)
    owner = sandbox.local_app_data / f".XianyuShoppingAssistant.purge-{token}.owner"
    owner.write_text(
        f"XIANYU-PURGE-V1:{token}",
        encoding="utf-8",
    )

    second = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )

    assert second.returncode == 0, second.stdout + second.stderr
    assert not quarantine.exists()
    assert not owner.exists()
    assert not sandbox.runtime_root.exists()
    assert sandbox.other_plugin_target.exists()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_confirmed_purge_recovers_owner_left_after_quarantine_was_deleted(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    first = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)
    assert first.returncode == 0, first.stdout + first.stderr
    token = "c" * 32
    quarantine = sandbox.local_app_data / f".XianyuShoppingAssistant.purge-{token}"
    sandbox.runtime_root.rename(quarantine)
    shutil.rmtree(quarantine)
    owner = sandbox.local_app_data / f".XianyuShoppingAssistant.purge-{token}.owner"
    owner.write_text(f"XIANYU-PURGE-V1:{token}", encoding="utf-8")

    second = _run_script(
        UNINSTALL_PATH,
        ["-PurgeData", "-Confirm"],
        environment=sandbox.environment,
    )

    assert second.returncode == 0, second.stdout + second.stderr
    assert not owner.exists()
    assert not sandbox.runtime_root.exists()
    assert sandbox.other_plugin_target.exists()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_preserves_deep_and_large_unknown_marketplace_values(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    marketplace = _json_mapping(sandbox.marketplace)
    marketplace["huge"] = 123456789012345678901234567890
    deep: dict[str, Any] = {}
    cursor = deep
    for index in range(120):
        child: dict[str, Any] = {"level": index}
        cursor["next"] = child
        cursor = child
    marketplace["deep"] = deep
    sandbox.marketplace.write_text(
        json.dumps(marketplace, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode == 0, result.stdout + result.stderr
    after = _json_mapping(sandbox.marketplace)
    assert after["huge"] == marketplace["huge"]
    assert after["deep"] == marketplace["deep"]


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_refuses_live_worker_before_codex_or_file_mutation(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    database_path = sandbox.runtime_root / "data" / "research.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        INSERT INTO worker_lease(lease_name, owner_id, acquired_at, heartbeat_at, expires_at, fencing_token)
        VALUES ('platform', 'still-running', '2026-07-12T00:00:00Z',
                '2026-07-12T00:00:00Z', '2999-01-01T00:00:00Z', 1)
        """
    )
    connection.commit()
    connection.close()
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert _codex_calls(sandbox).strip() == ""


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_refuses_runtime_reader_lock_before_codex_or_file_mutation(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    lock_path = sandbox.local_app_data / f"{APP_DIRECTORY_NAME}.lifecycle.lock"
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    with acquire_runtime_lifecycle_lock(lock_path):
        result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert _codex_calls(sandbox).strip() == ""


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_codex_remove_failure_leaves_files_marketplace_and_data_unchanged(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    environment = dict(sandbox.environment)
    _set_environment_value(environment, "FAKE_CODEX_FAIL_REMOVE", "1")
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(UNINSTALL_PATH, [], environment=environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert f"plugin remove {PLUGIN_REFERENCE}" in _codex_calls(sandbox)


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_restores_codex_when_remove_commits_before_returning_failure(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    environment = dict(sandbox.environment)
    _set_environment_value(environment, "FAKE_CODEX_FAIL_REMOVE_AFTER_COMMIT", "1")
    codex_state = sandbox.root / "codex-installed-state.txt"
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log, codex_state})

    result = _run_script(UNINSTALL_PATH, [], environment=environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log, codex_state}) == before
    assert codex_state.read_text(encoding="ascii").strip() == "1"
    calls = _codex_calls(sandbox)
    assert f"plugin remove {PLUGIN_REFERENCE}" in calls
    assert f"plugin add {PLUGIN_REFERENCE}" in calls


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_accepts_codex_add_committed_before_nonzero_rollback_result(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    environment = dict(sandbox.environment)
    _set_environment_value(environment, "FAKE_CODEX_FAIL_REMOVE_AFTER_COMMIT", "1")
    _set_environment_value(environment, "FAKE_CODEX_FAIL_ADD_AFTER_COMMIT", "1")
    codex_state = sandbox.root / "codex-installed-state.txt"
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log, codex_state})

    result = _run_script(UNINSTALL_PATH, [], environment=environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log, codex_state}) == before
    assert codex_state.read_text(encoding="ascii").strip() == "1"
    assert "回滚不完整" not in result.stdout + result.stderr


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_rejects_duplicate_codex_records_before_mutation(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    environment = dict(sandbox.environment)
    records = {
        "installed": [
            {
                "pluginId": PLUGIN_REFERENCE,
                "installed": True,
                "version": "0.1.0+codex.previous",
                "source": {"source": "local", "path": sandbox.plugin_target.as_posix()},
            },
            {
                "pluginId": PLUGIN_REFERENCE,
                "installed": True,
                "version": "0.1.0+codex.stale",
                "source": {"source": "local", "path": sandbox.plugin_target.as_posix()},
            },
        ]
    }
    _set_environment_value(environment, "FAKE_CODEX_LIST_JSON", json.dumps(records, separators=(",", ":")))
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(UNINSTALL_PATH, [], environment=environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert "plugin remove" not in _codex_calls(sandbox)


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_recovers_orphan_marketplace_transaction_before_inspection(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    token = "6" * 32
    expected_hash = hashlib.sha256(sandbox.marketplace.read_bytes()).hexdigest()
    helper = subprocess.run(
        [
            str(sandbox.runtime_root / "venv" / "Scripts" / "python.exe"),
            "-m",
            "xianyu_shopping_assistant.marketplace",
            "remove",
            "--transaction-id",
            token,
            "--expected-sha256",
            expected_hash,
        ],
        cwd=ROOT,
        env=sandbox.environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert helper.returncode == 0, helper.stdout + helper.stderr
    journal = sandbox.marketplace.parent / f".xianyu-marketplace-{token}.rollback"
    assert journal.is_file()

    result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not journal.exists()
    assert not sandbox.plugin_target.exists()
    assert _json_mapping(sandbox.marketplace) == _expected_marketplace_after_uninstall(sandbox.marketplace_before)


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_preserves_marketplace_change_racing_with_initial_codex_list(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    changed_marketplace: object = json.loads(json.dumps(sandbox.marketplace_before, ensure_ascii=False))
    assert isinstance(changed_marketplace, dict)
    changed_mapping = cast(dict[str, Any], changed_marketplace)
    changed_plugins_raw = changed_mapping["plugins"]
    assert isinstance(changed_plugins_raw, list)
    changed_plugins = cast(list[Any], changed_plugins_raw)
    changed_plugins.append(
        {
            "name": "concurrent-plugin",
            "source": {"source": "local", "path": "./plugins/concurrent-plugin"},
            "unknownConcurrentField": {"keep": True},
        }
    )
    mutation_path = sandbox.root / "marketplace-concurrent.json"
    mutation_path.write_text(
        json.dumps(changed_marketplace, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    environment = dict(sandbox.environment)
    _set_environment_value(environment, "FAKE_CODEX_MUTATE_MARKETPLACE_ON_LIST", "1")
    _set_environment_value(environment, "FAKE_MARKETPLACE_MUTATION", str(mutation_path))

    result = _run_script(UNINSTALL_PATH, [], environment=environment)

    assert result.returncode != 0
    assert _json_mapping(sandbox.marketplace) == changed_marketplace
    assert sandbox.plugin_target.is_dir()
    assert sandbox.root.joinpath("codex-installed-state.txt").read_text(encoding="ascii").strip() == "1"
    calls = _codex_calls(sandbox)
    assert f"plugin remove {PLUGIN_REFERENCE}" in calls
    assert f"plugin add {PLUGIN_REFERENCE}" in calls


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_refuses_same_name_foreign_source_without_touching_codex_or_files(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    marketplace = _json_mapping(sandbox.marketplace)
    plugins = cast(list[dict[str, Any]], marketplace["plugins"])
    target_entry = next(plugin for plugin in plugins if plugin["name"] == PLUGIN_NAME)
    target_entry["source"] = {"source": "local", "path": "../outside"}
    sandbox.marketplace.write_text(
        json.dumps(marketplace, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(UNINSTALL_PATH, [], environment=sandbox.environment)

    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root, ignored={sandbox.codex_log}) == before
    assert _codex_calls(sandbox).strip() == ""
