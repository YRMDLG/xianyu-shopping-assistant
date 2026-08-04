from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from xianyu_shopping_assistant.config import APP_DIRECTORY_NAME
from xianyu_shopping_assistant.doctor import CLEAR_CONFIRMATION, DoctorError, diagnose_database, resume_risk
from xianyu_shopping_assistant.storage import initialize_database

ROOT = Path(__file__).resolve().parents[2]
INSTALL_PATH = ROOT / "install.ps1"
UPDATE_PATH = ROOT / "update.ps1"
DOCTOR_PATH = ROOT / "doctor.ps1"
DOCTOR_MODULE_PATH = ROOT / "src" / "xianyu_shopping_assistant" / "doctor.py"
MARKETPLACE_MODULE_PATH = ROOT / "src" / "xianyu_shopping_assistant" / "marketplace.py"
LOCK_PATH = ROOT / "requirements.lock"
PLUGIN_ROOT = ROOT / "plugin" / "xianyu-shopping-assistant"
PLUGIN_MANIFEST_PATH = PLUGIN_ROOT / ".codex-plugin" / "plugin.json"
PLUGIN_MCP_PATH = PLUGIN_ROOT / ".mcp.json"
TOOL_MANIFEST_PATH = ROOT / "generated" / "tool_manifest.json"
PLUGIN_NAME = "xianyu-shopping-assistant"
PYTHON_VERSION = "3.12.10"
PYTHON_INSTALLER_URL = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe"
POWERSHELL = shutil.which("powershell.exe")


@dataclass(frozen=True, slots=True)
class IsolatedProfile:
    root: Path
    profile: Path
    local_app_data: Path
    temp: Path
    marketplace: Path
    runtime_root: Path
    plugin_target: Path
    codex_log: Path
    system_python_log: Path
    environment: dict[str, str]


def _script_text(path: Path) -> str:
    assert path.is_file(), f"缺少脚本：{path.name}"
    return path.read_text(encoding="utf-8-sig")


def _json_mapping(path: Path) -> dict[str, Any]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _powershell_parse(path: Path) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "仅在 Windows PowerShell 环境运行安装脚本契约测试"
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


def _run_plugin_bundle_validator(script_path: Path, plugin_root: Path) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "仅在 Windows PowerShell 环境运行插件校验测试"
    escaped_script = str(script_path).replace("'", "''")
    escaped_plugin = str(plugin_root).replace("'", "''")
    command = (
        "$tokens = $null; $errors = $null; "
        f"$ast = [System.Management.Automation.Language.Parser]::ParseFile('{escaped_script}', "
        "[ref]$tokens, [ref]$errors); "
        "$definition = $ast.Find({ param($node) "
        "$node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and "
        "$node.Name -ceq 'Assert-PluginBundle' }, $true); "
        "if ($null -eq $definition) { exit 90 }; "
        "function Assert-NoReparseTree { param([string]$Path, [string]$Label) }; "
        "function Write-Check { param([string]$Message) }; "
        f"$PluginName = '{PLUGIN_NAME}'; "
        "Invoke-Expression $definition.Extent.Text; "
        f"Assert-PluginBundle -PluginRoot '{escaped_plugin}'"
    )
    return subprocess.run(
        [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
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


def _prepare_isolated_profile(tmp_path: Path) -> IsolatedProfile:
    root = tmp_path / "sandbox"
    profile = root / "profile"
    local_app_data = root / "local-app-data"
    temp = root / "temp"
    fake_bin = root / "fake-bin"
    program_files = root / "Program Files"
    program_files_x86 = root / "Program Files (x86)"
    app_data = profile / "AppData" / "Roaming"
    for directory in (
        profile,
        local_app_data,
        app_data,
        temp,
        fake_bin,
        program_files,
        program_files_x86,
    ):
        directory.mkdir(parents=True)

    for base in (program_files, program_files_x86):
        chrome = base / "Google" / "Chrome" / "Application" / "chrome.exe"
        chrome.parent.mkdir(parents=True)
        chrome.write_bytes(b"check-only chrome sentinel")

    marketplace = profile / ".agents" / "plugins" / "marketplace.json"
    marketplace.parent.mkdir(parents=True)
    marketplace_payload = {
        "name": "private-catalog",
        "interface": {"displayName": "用户自定义市场", "unknownTheme": "keep-me"},
        "unknownRoot": {"keep": True},
        "plugins": [
            {
                "name": "existing-plugin",
                "source": {"source": "local", "path": "./plugins/existing-plugin"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
                "category": "Other",
                "unknownEntry": "keep-me",
            }
        ],
    }
    marketplace.write_text(
        json.dumps(marketplace_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    codex_log = root / "codex-calls.log"
    system_python_log = root / "system-python-calls.log"
    codex_log.write_text("", encoding="utf-8")
    system_python_log.write_text("", encoding="utf-8")
    (fake_bin / "codex.cmd").write_text(
        "@echo off\r\n"
        '>>"%FAKE_CODEX_LOG%" echo %*\r\n'
        'if /I "%~1"=="--version" (echo codex-cli 0.0-test& exit /b 0)\r\n'
        'if /I "%~1"=="version" (echo codex-cli 0.0-test& exit /b 0)\r\n'
        "exit /b 91\r\n",
        encoding="ascii",
    )
    trap = '@echo off\r\n>>"%FAKE_SYSTEM_PYTHON_LOG%" echo %~nx0 %*\r\nexit /b 92\r\n'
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
        "ProgramFiles": str(program_files),
        "ProgramFiles(x86)": str(program_files_x86),
        "FAKE_CODEX_LOG": str(codex_log),
        "FAKE_SYSTEM_PYTHON_LOG": str(system_python_log),
    }.items():
        _set_environment_value(environment, name, value)
    current_path = next((value for key, value in environment.items() if key.casefold() == "path"), "")
    _set_environment_value(environment, "PATH", f"{fake_bin}{os.pathsep}{current_path}")

    return IsolatedProfile(
        root=root,
        profile=profile,
        local_app_data=local_app_data,
        temp=temp,
        marketplace=marketplace,
        runtime_root=local_app_data / APP_DIRECTORY_NAME,
        plugin_target=profile / "plugins" / PLUGIN_NAME,
        codex_log=codex_log,
        system_python_log=system_python_log,
        environment=environment,
    )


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


def _registry_environment_snapshot() -> tuple[int, str, str] | None:
    reg = shutil.which("reg.exe")
    if reg is None:
        return None
    result = subprocess.run(
        [reg, "query", r"HKCU\Environment"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    return result.returncode, result.stdout, result.stderr


def _run_script(
    path: Path,
    arguments: list[str],
    *,
    environment: dict[str, str],
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None, "仅在 Windows PowerShell 环境运行安装脚本契约测试"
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


def _prepare_doctor_runtime(sandbox: IsolatedProfile) -> Path:
    venv_root = sandbox.runtime_root / "venv"
    result = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv_root)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    current_pythonpath = next(
        (value for key, value in sandbox.environment.items() if key.casefold() == "pythonpath"),
        "",
    )
    pythonpath = str(ROOT / "src")
    if current_pythonpath:
        pythonpath = f"{pythonpath}{os.pathsep}{current_pythonpath}"
    _set_environment_value(sandbox.environment, "PYTHONPATH", pythonpath)
    _set_environment_value(sandbox.environment, "PYTHONDONTWRITEBYTECODE", "1")
    (sandbox.local_app_data / f"{APP_DIRECTORY_NAME}.lifecycle.lock").write_bytes(b"")

    database_path = sandbox.runtime_root / "data" / "research.sqlite3"
    database_path.parent.mkdir(parents=True)
    connection = initialize_database(database_path)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    return database_path


def _compact_powershell(text: str) -> str:
    return re.sub(r"\s+", " ", text)


@pytest.mark.skipif(os.name != "nt", reason="安装器仅支持 Windows")
def test_scripts_parse_and_expose_checkonly_and_explicit_doctor_confirmation() -> None:
    install = _script_text(INSTALL_PATH)
    doctor = _script_text(DOCTOR_PATH)

    for path in (INSTALL_PATH, DOCTOR_PATH):
        parsed = _powershell_parse(path)
        assert parsed.returncode == 0, parsed.stdout + parsed.stderr

    assert re.search(r"(?i)\[switch\]\s*\$CheckOnly\b", install)
    install_param_prefix = install[: install.find("$ErrorActionPreference")]
    for unsafe_parameter in ("InstallPath", "RuntimePath", "PluginPath", "MarketplacePath"):
        assert not re.search(rf"\${unsafe_parameter}\b", install_param_prefix, flags=re.IGNORECASE)

    doctor_switches = set(re.findall(r"(?i)\[switch\]\s*\$([A-Za-z][A-Za-z0-9]*)", doctor))
    confirmation_switches = {name for name in doctor_switches if "confirm" in name.casefold()}
    risk_action_switches = {
        name
        for name in doctor_switches
        if "risk" in name.casefold() and any(action in name.casefold() for action in ("resume", "reset", "clear"))
    }
    assert confirmation_switches, "doctor 风控恢复必须要求独立 Confirm switch"
    assert risk_action_switches, "doctor 必须用显式 Resume/Reset/ClearRisk switch 触发恢复"
    assert any(
        re.search(
            rf"(?is)\${re.escape(action)}.{{0,300}}-not\s+\${re.escape(confirm)}"
            rf"|\${re.escape(confirm)}.{{0,300}}-not\s+\${re.escape(action)}",
            doctor,
        )
        for action in risk_action_switches
        for confirm in confirmation_switches
    ), "doctor 必须拒绝缺少确认的风险恢复请求"


@pytest.mark.skipif(os.name != "nt", reason="安装器仅支持 Windows")
def test_install_checkonly_is_side_effect_free_in_an_isolated_profile(tmp_path: Path) -> None:
    sandbox = _prepare_isolated_profile(tmp_path)
    marketplace_before = sandbox.marketplace.read_bytes()
    registry_before = _registry_environment_snapshot()
    environment_before = dict(os.environ)
    snapshot_before = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})

    result = _run_script(INSTALL_PATH, ["-CheckOnly"], environment=sandbox.environment)

    assert result.returncode == 0, result.stdout + result.stderr
    snapshot_after = _tree_snapshot(sandbox.root, ignored={sandbox.codex_log})
    assert snapshot_after == snapshot_before
    assert sandbox.marketplace.read_bytes() == marketplace_before
    assert not sandbox.runtime_root.exists()
    assert not sandbox.plugin_target.exists()
    assert sandbox.system_python_log.read_text(encoding="utf-8") == ""
    assert _registry_environment_snapshot() == registry_before
    assert dict(os.environ) == environment_before

    codex_calls = sandbox.codex_log.read_text(encoding="utf-8", errors="replace").casefold()
    assert "plugin add" not in codex_calls
    assert "marketplace add" not in codex_calls
    assert not list(sandbox.temp.glob("python-*-amd64.exe"))
    output = (result.stdout + result.stderr).casefold()
    for expected in ("codex", "chrome", "网络", PYTHON_VERSION.casefold()):
        assert expected in output


def test_install_checks_codex_chrome_network_and_signed_official_python() -> None:
    install = _script_text(INSTALL_PATH)
    compact = _compact_powershell(install)

    assert re.search(r"(?i)Get-Command\s+[^\r\n]*codex", install)
    assert "Google\\Chrome\\Application\\chrome.exe" in install
    assert "ProgramFiles" in install and "ProgramFiles(x86)" in install
    assert "App Paths\\chrome.exe" in install
    assert re.search(r"(?i)HKLM:|HKEY_LOCAL_MACHINE", install)
    assert re.search(r"(?i)HKCU:|HKEY_CURRENT_USER", install)
    assert re.search(r"(?i)Invoke-WebRequest|System\.Net\.Http\.HttpClient|Test-NetConnection", install)
    assert re.search(r"(?i)-Method\s+Head|HttpMethod\]::Head", install), "网络前置检查只能做轻量 HEAD"

    assert f'$PythonVersion = "{PYTHON_VERSION}"' in install
    assert (
        PYTHON_INSTALLER_URL in install
        or "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe" in install
    )
    assert "Get-AuthenticodeSignature" in install
    assert re.search(r"(?i)\.Status\s+-ne\s+[\"']Valid[\"']", compact)
    assert "SignerCertificate.Subject" in install
    assert "Python Software Foundation" in install
    for component, digest in {
        "core": "0075FE3C252B2AF487443A7FBF666C8055E2D111CE7A75DE7DF0A5D45EFB8794",
        "exe": "64BEF9BFC893CCE8C697020FD4564A4E62C7F06E8F4B8AC3C5DFEC37BDC56458",
        "lib": "699B862A3A0330114F8DDAE9B92E394B4EE93341BA90E19710982CAE62CD4079",
    }.items():
        assert f'"{component}" = "{digest}"' in install
    assert "$PythonComponentBaseUrl/$componentName.msi" in install
    assert "Get-FileHash" not in install
    assert "[System.Security.Cryptography.SHA256]::Create()" in install
    assert ".ComputeHash($stream)" in install
    assert "$sha256.Dispose()" in install and "$stream.Dispose()" in install
    assert "$InstallerPath.download-" in install
    assert re.search(
        r"(?is)Invoke-WebRequest.+?\$temporaryInstaller.+?Assert-PythonInstallerSignature.+?Move-Item.+?\$InstallerPath",
        install,
    )


def test_install_uses_fixed_user_paths_without_mutating_path_launcher_or_system_python() -> None:
    install = _script_text(INSTALL_PATH)
    lower = install.casefold()

    assert re.search(
        rf"(?i)Join-Path\s+\$env:LOCALAPPDATA\s+[\"']{APP_DIRECTORY_NAME}[\"']",
        install,
    )
    assert "$env:USERPROFILE" in install
    assert "plugins\\xianyu-shopping-assistant" in install or ('"plugins"' in install and PLUGIN_NAME in install)
    assert ".agents\\plugins\\marketplace.json" in install or (
        '".agents"' in install and '"marketplace.json"' in install
    )
    for administrative_install_marker in (
        "msiexec.exe",
        '"/a"',
        '"TARGETDIR=',
        '"/qn"',
        '"/norestart"',
        "python.install-",
    ):
        assert administrative_install_marker in install
    for unsafe_argument in (
        "InstallAllUsers=1",
        "Include_launcher=1",
        "PrependPath=1",
        "Save-PythonRegistration",
        "Restore-PythonRegistration",
        "Remove-OwnedPythonRegistration",
    ):
        assert unsafe_argument not in install

    assert "setx " not in lower
    assert "setenvironmentvariable" not in lower
    assert not re.search(r"(?i)\$env:PATH\s*=", install)
    assert not re.search(r"(?im)^\s*&?\s*(?:py|python|python3)(?:\.exe)?\s+", install)
    assert re.search(r"(?i)\$PythonExe\s*=", install)
    for fixed_child in ("$PythonHome", "$PythonExe", "$VenvRoot", "$VenvPython"):
        assert re.search(
            rf"(?i)Assert-SafeFixedPath\s+-Candidate\s+{re.escape(fixed_child)}\b",
            install,
        )
    assert "HKCU:\\Software\\Python\\PythonCore\\3.12" not in install
    assert "reg.exe export" not in lower and "reg.exe import" not in lower


def test_install_and_update_stop_companion_before_runtime_switch() -> None:
    for script_path in (INSTALL_PATH, UPDATE_PATH):
        script = _script_text(script_path)
        stop_call = re.search(r"(?im)^\s*Stop-InstalledCompanion\s*$", script)
        assert stop_call is not None
        lock_position = script.index("Enter-ExclusiveLifecycleLock")
        recovery_position = script.index("Invoke-LifecycleTransactionRecovery", stop_call.start())
        assert lock_position < stop_call.start() < recovery_position
        assert script.index("Assert-NoFixedRuntimeProcess", stop_call.end()) < recovery_position
        assert "xianyu_shopping_assistant.companion_client stop --confirm" in script
        assert "companion-auth.dpapi" in script
        assert "$VenvPythonw" in script and "pythonw.exe" in script
        assert "Name = 'python.exe' OR Name = 'pythonw.exe'" in script


def test_lifecycle_scripts_install_no_service_scheduled_task_or_autostart() -> None:
    combined = "\n".join(_script_text(path) for path in (INSTALL_PATH, UPDATE_PATH))
    for forbidden in (
        r"(?i)\bNew-Service\b",
        r"(?i)\bsc(?:\.exe)?\s+create\b",
        r"(?i)\bRegister-ScheduledTask\b",
        r"(?i)\bschtasks(?:\.exe)?\b",
        r"(?i)CurrentVersion\\Run(?:Once)?\b",
        r"(?i)Start Menu\\Programs\\Startup",
    ):
        assert re.search(forbidden, combined) is None


def test_update_rollback_after_companion_stop_uses_existing_transaction_recovery() -> None:
    update = _script_text(UPDATE_PATH)
    stop_call = re.search(r"(?im)^\s*Stop-InstalledCompanion\s*$", update)
    assert stop_call is not None
    journal_position = update.index("New-LifecycleTransactionJournal", stop_call.end())
    switch_position = update.index("Switch-FixedDirectory -LivePath $VenvRoot", journal_position)
    catch_position = update.index("catch {", switch_position)
    rollback_position = update.index("Invoke-LifecycleTransactionRecovery", catch_position)
    assert stop_call.start() < journal_position < switch_position < catch_position < rollback_position
    assert "-ForceRollback" in update[rollback_position : rollback_position + 700]
    assert not re.search(r"(?i)Remove-(?:Item|SafeDirectory)[^\r\n]*CompanionAuthPath", update)


def test_install_requires_hash_locked_dependencies_and_no_deps_project_install() -> None:
    install = _script_text(INSTALL_PATH)
    lock = LOCK_PATH.read_text(encoding="utf-8")

    assert "requirements.lock" in install
    assert "--require-hashes" in install
    assert "--no-deps" in install
    assert "requirements.lock" in "\n".join(lock.splitlines()[:8])

    package_starts = [
        index for index, line in enumerate(lock.splitlines()) if re.match(r"^[A-Za-z0-9_.-]+==[^\s\\]+", line)
    ]
    assert len(package_starts) >= 20
    lines = lock.splitlines()
    for position, start in enumerate(package_starts):
        end = package_starts[position + 1] if position + 1 < len(package_starts) else len(lines)
        block = "\n".join(lines[start:end])
        assert "--hash=sha256:" in block, f"锁文件条目缺少哈希：{lines[start]}"


def test_plugin_mcp_launcher_is_silent_and_root_relative() -> None:
    mcp = _json_mapping(PLUGIN_MCP_PATH)
    servers = cast(dict[str, Any], mcp["mcpServers"])
    server = cast(dict[str, Any], servers[PLUGIN_NAME])
    arguments = cast(list[str], server["args"])

    assert server["command"] == "powershell.exe"
    assert server["cwd"] == "."
    assert arguments == [
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        "./scripts/start-mcp.ps1",
    ]

    update = _script_text(UPDATE_PATH)
    copy_index = update.index(
        "Get-ChildItem -LiteralPath $PluginSource -Force | Copy-Item -Destination $pluginStage -Recurse -Force"
    )
    validate_index = update.index("Assert-PluginBundle -PluginRoot $pluginStage", copy_index)
    switch_index = update.index("Switch-FixedDirectory -LivePath $PluginTarget", validate_index)
    assert copy_index < validate_index < switch_index
    final_validate_index = update.rindex("Assert-PluginBundle -PluginRoot $pluginStage", validate_index)
    journal_index = update.index("New-LifecycleTransactionJournal", final_validate_index)
    assert validate_index < final_validate_index < journal_index < switch_index
    for required in ("$expectedMcpArguments", "$mcpArgumentsMatch", "-NoLogo", "./scripts/start-mcp.ps1"):
        assert required in update


@pytest.mark.parametrize("script_path", [INSTALL_PATH, UPDATE_PATH], ids=["install", "update"])
@pytest.mark.parametrize("mutation", [None, "extra_root", "extra_server", "extra_server_field"])
def test_plugin_bundle_validator_enforces_exact_mcp_shape(
    tmp_path: Path,
    script_path: Path,
    mutation: str | None,
) -> None:
    plugin_root = tmp_path / f"plugin-{script_path.stem}-{mutation or 'valid'}"
    shutil.copytree(PLUGIN_ROOT, plugin_root)
    mcp_path = plugin_root / ".mcp.json"
    mcp = _json_mapping(mcp_path)
    servers = cast(dict[str, Any], mcp["mcpServers"])
    server = cast(dict[str, Any], servers[PLUGIN_NAME])
    if mutation == "extra_root":
        mcp["unexpected"] = True
    elif mutation == "extra_server":
        servers["unexpected-server"] = dict(server)
    elif mutation == "extra_server_field":
        server["env"] = {"UNEXPECTED": "1"}
    mcp_path.write_text(json.dumps(mcp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    result = _run_plugin_bundle_validator(script_path, plugin_root)

    if mutation is None:
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode != 0


def test_marketplace_merge_contract_preserves_unknown_data_and_rejects_unsafe_paths() -> None:
    install = _script_text(INSTALL_PATH)
    marketplace_helper = _script_text(MARKETPLACE_MODULE_PATH)
    plugin_manifest = _json_mapping(PLUGIN_MANIFEST_PATH)

    assert plugin_manifest["name"] == PLUGIN_NAME
    for token in (
        "displayName",
        "plugins",
        "source",
        "policy",
        "installation",
        "authentication",
        "category",
        "AVAILABLE",
        "ON_USE",
        f"./plugins/{PLUGIN_NAME}",
    ):
        assert token in marketplace_helper

    assert "ConvertTo-Json" not in install
    assert "ReplaceFileW" in marketplace_helper
    assert "rollback_marketplace_transaction" in marketplace_helper
    assert "parse_float=Decimal" in marketplace_helper
    assert "GetFullPath" in install
    assert re.search(r"(?i)StartsWith|IsRelativeTo|GetRelativePath", install)
    assert "ReparsePoint" in install
    assert re.search(r"(?i)Copy-Item[^\r\n]*-Recurse", install)

    assert "Assert-MarketplaceShape" in install
    assert "Recover-MarketplaceTransaction" in install
    assert "Restore-PluginFiles" in install
    assert 'open("xb")' in marketplace_helper


@pytest.mark.skipif(os.name != "nt", reason="安装器仅支持 Windows")
def test_install_checkonly_rejects_malformed_marketplace_without_writes(tmp_path: Path) -> None:
    sandbox = _prepare_isolated_profile(tmp_path)
    sandbox.marketplace.write_text('{"name":"broken","plugins":{}}', encoding="utf-8")
    before = _tree_snapshot(sandbox.root)
    result = _run_script(INSTALL_PATH, ["-CheckOnly"], environment=sandbox.environment)
    assert result.returncode != 0
    assert _tree_snapshot(sandbox.root) == before
    assert "plugins" in result.stdout + result.stderr


def test_real_install_uses_personal_marketplace_name_without_marketplace_add_and_prompts_new_task() -> None:
    install = _script_text(INSTALL_PATH)
    compact = _compact_powershell(install)

    assert re.search(r"(?i)\$MarketplaceName\s*=\s*[^\r\n]*\.name", install)
    add_match = re.search(
        r"(?is)(?:&\s*)?(?:\$Codex[A-Za-z0-9]*|codex(?:\.exe)?)"
        r".{0,120}[\"']?plugin[\"']?.{0,80}[\"']?add[\"']?",
        install,
    )
    assert add_match is not None
    assert re.search(r"(?i)\$PluginName@\$MarketplaceName|xianyu-shopping-assistant@\$MarketplaceName", install)
    assert not re.search(r"(?i)plugin\s+[\"']?marketplace[\"']?\s+[\"']?add", compact)

    validator_names = re.findall(
        r"(?im)^function\s+([A-Za-z]+-(?:Assert|Test|Validate)[A-Za-z0-9-]*Plugin[A-Za-z0-9-]*)", install
    )
    if not validator_names:
        validator_names = re.findall(
            r"(?im)^function\s+((?:Assert|Test|Validate)-[A-Za-z0-9-]*Plugin[A-Za-z0-9-]*)",
            install,
        )
    assert validator_names, "codex plugin add 前必须有独立插件验证函数"
    add_position = add_match.start()
    assert any(install.rfind(name, 0, add_position) > 0 for name in validator_names)
    after_add = install[add_position:]
    assert re.search(r"新建.{0,30}(?:Codex\s*)?(?:任务|对话)|新(?:任务|对话)", after_add)


@pytest.mark.skipif(os.name != "nt", reason="诊断脚本仅支持 Windows")
def test_doctor_default_diagnostics_are_read_only_in_an_uninstalled_profile(tmp_path: Path) -> None:
    sandbox = _prepare_isolated_profile(tmp_path)
    before = _tree_snapshot(sandbox.root)

    result = _run_script(DOCTOR_PATH, [], environment=sandbox.environment, timeout=30)

    assert result.returncode in {0, 1, 2}, result.stdout + result.stderr
    assert _tree_snapshot(sandbox.root) == before
    assert not sandbox.runtime_root.exists()
    assert not (sandbox.local_app_data / APP_DIRECTORY_NAME / "data" / "research.sqlite3").exists()
    output = result.stdout + result.stderr
    assert any(term in output for term in ("诊断", "未安装", "不存在", "未找到"))


def test_doctor_can_only_clear_fixed_sqlite_gates_and_is_not_exposed_through_mcp() -> None:
    doctor = _script_text(DOCTOR_PATH)
    doctor_module = _script_text(DOCTOR_MODULE_PATH)
    mcp = _json_mapping(PLUGIN_MCP_PATH)
    tool_manifest = _json_mapping(TOOL_MANIFEST_PATH)

    assert re.search(
        rf"(?i)Join-Path\s+\$env:LOCALAPPDATA\s+[\"']{APP_DIRECTORY_NAME}[\"']",
        doctor,
    )
    assert "data\\research.sqlite3" in doctor or ('"data"' in doctor and '"research.sqlite3"' in doctor)
    assert '"-m", "xianyu_shopping_assistant.doctor"' in doctor
    assert re.search(r"(?i)&\s*\$PythonExe\s+@arguments", doctor)
    assert not re.search(r"(?i)\$PythonExe\s+-c\b", doctor)
    assert re.search(r"(?i)SELECT[^;]*(?:risk_state|platform_gate)", doctor_module)
    assert re.search(r"(?i)UPDATE\s+risk_state\b", doctor_module)
    assert re.search(r"(?i)UPDATE\s+platform_gate\b", doctor_module)
    assert "clear_confirmation" in doctor_module
    assert "BEGIN IMMEDIATE" in doctor_module
    assert "PRAGMA quick_check" in doctor_module
    assert "PRAGMA foreign_key_check" in doctor_module
    assert "mode=ro&immutable=1" in doctor_module
    assert re.search(
        r"(?is)SELECT\s+count\(\*\)\s+FROM\s+shortlist_refresh_attempt\s+"
        r"WHERE\s+status\s+IN\s*\(\s*'reserved'\s*,\s*'started'\s*\)",
        doctor_module,
    )
    assert "active_shortlist_refresh_attempt_count" in doctor_module

    write_targets = {
        match.group(1).casefold()
        for match in re.finditer(
            r"(?i)\b(?:UPDATE|INSERT\s+INTO|REPLACE\s+INTO|DELETE\s+FROM|DROP\s+TABLE)\s+([A-Za-z_]+)",
            doctor_module,
        )
    }
    assert write_targets == {"risk_state", "platform_gate"}
    assert "Remove-Item" not in doctor
    assert not re.search(r"(?i)\b(?:unlink|rmtree|remove)\s*\(", doctor_module)

    mcp_text = json.dumps(mcp, ensure_ascii=False).casefold()
    tool_names = {str(tool["name"]) for tool in cast(list[dict[str, Any]], tool_manifest["tools"])}
    assert "doctor" not in mcp_text
    assert all("doctor" not in name.casefold() and "risk_resume" not in name.casefold() for name in tool_names)
    assert "mcp_server" not in doctor_module


@pytest.mark.skipif(os.name != "nt", reason="诊断脚本仅支持 Windows")
def test_doctor_reads_real_database_without_file_changes_and_clears_only_risk_gate(tmp_path: Path) -> None:
    sandbox = _prepare_isolated_profile(tmp_path)
    database_path = _prepare_doctor_runtime(sandbox)
    connection = sqlite3.connect(database_path)
    timestamp = "2026-07-12T02:30:00Z"
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'challenge', detected_at = ?,
            cleared_at = NULL, clear_confirmation = NULL, updated_at = ?
        WHERE singleton_id = 1
        """,
        (timestamp, timestamp),
    )
    connection.execute(
        """
        UPDATE platform_gate
        SET login_paused = 1, reason_code = 'login_required', detected_at = ?, updated_at = ?
        WHERE singleton_id = 1
        """,
        (timestamp, timestamp),
    )
    connection.execute(
        "INSERT INTO risk_event(job_id, event_kind, detected_at) VALUES (NULL, 'challenge', ?)",
        (timestamp,),
    )
    connection.commit()
    connection.close()

    before = _tree_snapshot(sandbox.root)
    diagnosis = _run_script(DOCTOR_PATH, [], environment=sandbox.environment, timeout=30)
    assert diagnosis.returncode == 0, diagnosis.stdout + diagnosis.stderr
    assert "风险闸门" in diagnosis.stdout and "已暂停" in diagnosis.stdout
    assert _tree_snapshot(sandbox.root) == before
    assert not database_path.with_name(f"{database_path.name}-shm").exists()

    resumed = _run_script(
        DOCTOR_PATH,
        ["-ResumeRisk", "-Confirm"],
        environment=sandbox.environment,
        timeout=30,
    )
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    check = sqlite3.connect(database_path)
    risk = check.execute(
        "SELECT paused, reason_code, detected_at, cleared_at, clear_confirmation FROM risk_state"
    ).fetchone()
    gate = check.execute("SELECT login_paused, reason_code FROM platform_gate").fetchone()
    event_count = check.execute("SELECT count(*) FROM risk_event").fetchone()
    job_count = check.execute("SELECT count(*) FROM research_job").fetchone()
    check.close()
    assert risk is not None and risk[0:3] == (0, None, None)
    assert risk[3] is not None and risk[4] == CLEAR_CONFIRMATION
    assert gate == (1, "login_required")
    assert event_count == (1,)
    assert job_count == (0,)


@pytest.mark.skipif(os.name != "nt", reason="junction 祖先回归仅支持 Windows")
@pytest.mark.parametrize("linked_root", ("local_app_data", "profile"), ids=("localappdata", "userprofile"))
def test_doctor_resume_risk_rejects_reparse_ancestor_without_database_changes(
    tmp_path: Path,
    linked_root: str,
) -> None:
    sandbox = _prepare_isolated_profile(tmp_path)
    database_path = _prepare_doctor_runtime(sandbox)
    connection = sqlite3.connect(database_path)
    timestamp = "2026-07-12T04:00:00Z"
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'challenge', detected_at = ?,
            cleared_at = NULL, clear_confirmation = NULL, updated_at = ?
        WHERE singleton_id = 1
        """,
        (timestamp, timestamp),
    )
    connection.commit()
    connection.close()

    target = sandbox.local_app_data if linked_root == "local_app_data" else sandbox.profile
    junction = sandbox.root / f"linked-{linked_root}"
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip("当前 Windows 环境无法创建目录 junction")

    environment = dict(sandbox.environment)
    if linked_root == "local_app_data":
        _set_environment_value(environment, "LOCALAPPDATA", str(junction))
    else:
        _set_environment_value(environment, "HOME", str(junction))
        _set_environment_value(environment, "USERPROFILE", str(junction))
        _set_environment_value(environment, "HOMEDRIVE", junction.drive or "F:")
        _set_environment_value(environment, "HOMEPATH", str(junction)[2:] if junction.drive else str(junction))

    try:
        result = _run_script(
            DOCTOR_PATH,
            ["-ResumeRisk", "-Confirm"],
            environment=environment,
            timeout=30,
        )

        assert result.returncode != 0
        assert "重解析点" in result.stdout + result.stderr
        verify = sqlite3.connect(database_path)
        risk = verify.execute("SELECT paused, reason_code, cleared_at, clear_confirmation FROM risk_state").fetchone()
        verify.close()
        assert risk == (1, "challenge", None, None)
    finally:
        if junction.exists():
            junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="诊断脚本仅支持 Windows")
def test_doctor_refuses_exclusive_maintenance_lock_without_database_changes(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    sandbox = _prepare_isolated_profile(tmp_path)
    _prepare_doctor_runtime(sandbox)
    lock_path = sandbox.local_app_data / f"{APP_DIRECTORY_NAME}.lifecycle.lock"
    escaped = str(lock_path).replace("'", "''")
    command = (
        f"$s=[IO.File]::Open('{escaped}',[IO.FileMode]::OpenOrCreate,"
        "[IO.FileAccess]::ReadWrite,[IO.FileShare]::None);"
        "[Console]::Out.WriteLine('READY');[Console]::Out.Flush();"
        "[Console]::In.ReadLine()|Out-Null;$s.Dispose()"
    )
    holder = subprocess.Popen(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READY"
        before = _tree_snapshot(sandbox.root, ignored={lock_path})
        result = _run_script(DOCTOR_PATH, [], environment=sandbox.environment, timeout=30)
        assert result.returncode != 0
        assert _tree_snapshot(sandbox.root, ignored={lock_path}) == before
    finally:
        if holder.stdin is not None:
            holder.stdin.write("\n")
            holder.stdin.flush()
        stdout, stderr = holder.communicate(timeout=15)
        assert holder.returncode == 0, stdout + stderr


def test_doctor_refuses_live_worker_and_pending_wal_without_clearing_risk(tmp_path: Path) -> None:
    database_path = tmp_path / "data" / "research.sqlite3"
    database_path.parent.mkdir(parents=True)
    connection = initialize_database(database_path)
    now = datetime(2026, 7, 12, 3, 0, tzinfo=UTC)
    timestamp = now.isoformat().replace("+00:00", "Z")
    expires_at = (now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    connection.execute(
        """
        UPDATE risk_state
        SET paused = 1, reason_code = 'http_429', detected_at = ?, updated_at = ?
        WHERE singleton_id = 1
        """,
        (timestamp, timestamp),
    )
    connection.execute(
        """
        INSERT INTO worker_lease(lease_name, owner_id, acquired_at, heartbeat_at, expires_at, fencing_token)
        VALUES ('platform', 'worker-live', ?, ?, ?, 1)
        """,
        (timestamp, timestamp, expires_at),
    )
    connection.commit()
    connection.close()

    with pytest.raises(DoctorError, match="租约仍有效"):
        resume_risk(database_path, now=now)
    verify = sqlite3.connect(database_path)
    assert verify.execute("SELECT paused FROM risk_state").fetchone() == (1,)
    verify.close()

    pending_wal = database_path.with_name(f"{database_path.name}-wal")
    pending_wal.write_bytes(b"pending-wal")
    with pytest.raises(DoctorError, match="WAL"):
        diagnose_database(database_path)
    assert not database_path.with_name(f"{database_path.name}-shm").exists()
