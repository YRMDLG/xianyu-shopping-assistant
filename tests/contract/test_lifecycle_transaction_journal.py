from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "scripts" / "lifecycle_transaction.ps1"
INSTALL_PATH = ROOT / "install.ps1"
UPDATE_PATH = ROOT / "update.ps1"
UNINSTALL_PATH = ROOT / "uninstall.ps1"
DOCTOR_PATH = ROOT / "doctor.ps1"
PLUGIN_SOURCE = ROOT / "plugin" / "xianyu-shopping-assistant"
PLUGIN_NAME = "xianyu-shopping-assistant"
PLUGIN_REFERENCE = f"{PLUGIN_NAME}@private-catalog"
OLD_VERSION = "0.1.0+codex.old"
NEW_VERSION = "0.1.0+codex.new"
OPERATION_ID = "0123456789abcdef0123456789abcdef"
POWERSHELL = shutil.which("powershell.exe")


@dataclass(frozen=True, slots=True)
class JournalSandbox:
    root: Path
    local_app_data: Path
    profile: Path
    runtime_root: Path
    lifecycle_directory: Path
    lifecycle_lock: Path
    plugin_live: Path
    venv_live: Path
    venv_stage: Path
    venv_backup: Path
    venv_failed: Path
    plugin_stage: Path
    plugin_backup: Path
    plugin_failed: Path
    codex_state: Path
    codex_command: Path
    environment: dict[str, str]


def _set_manifest_version(plugin_root: Path, version: str) -> str:
    manifest_path = plugin_root / ".codex-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    manifest["version"] = version
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return hashlib.sha256(manifest_path.read_bytes()).hexdigest()


def _create_fake_venv(path: Path, marker: str) -> str:
    scripts = path / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"fake venv python")
    marker_path = path / "pyvenv.cfg"
    marker_path.write_text(f"version = {marker}\n", encoding="utf-8")
    return hashlib.sha256(marker_path.read_bytes()).hexdigest()


def _set_environment_value(environment: dict[str, str], name: str, value: str) -> None:
    existing = next((key for key in environment if key.casefold() == name.casefold()), name)
    environment[existing] = value


def _prepare_sandbox(tmp_path: Path) -> JournalSandbox:
    root = tmp_path / "sandbox"
    local_app_data = root / "local-app-data"
    profile = root / "profile"
    runtime_root = local_app_data / "XianyuShoppingAssistant"
    lifecycle_directory = local_app_data / "XianyuShoppingAssistant.lifecycle"
    lifecycle_lock = local_app_data / "XianyuShoppingAssistant.lifecycle.lock"
    plugin_live = profile / "plugins" / PLUGIN_NAME
    plugin_stage = profile / "plugins" / f".{PLUGIN_NAME}.update-{OPERATION_ID}"
    plugin_backup = profile / "plugins" / f".{PLUGIN_NAME}.backup-{OPERATION_ID}"
    venv_live = runtime_root / "venv"
    venv_stage = runtime_root / f"venv.update-{OPERATION_ID}"
    venv_backup = runtime_root / f"venv.backup-{OPERATION_ID}"
    venv_failed = runtime_root / f"venv.failed-{OPERATION_ID}"
    plugin_failed = profile / "plugins" / f".{PLUGIN_NAME}.failed-{OPERATION_ID}"
    local_app_data.mkdir(parents=True)
    profile.mkdir(parents=True)
    shutil.copytree(PLUGIN_SOURCE, plugin_live)
    shutil.copytree(PLUGIN_SOURCE, plugin_stage)
    old_plugin_hash = _set_manifest_version(plugin_live, OLD_VERSION)
    new_plugin_hash = _set_manifest_version(plugin_stage, NEW_VERSION)
    old_venv_hash = _create_fake_venv(venv_live, "old")
    new_venv_hash = _create_fake_venv(venv_stage, "new")

    codex_state = root / "codex-state.txt"
    codex_state.write_text(OLD_VERSION, encoding="utf-8")
    codex_driver = root / "fake_codex.py"
    codex_driver.write_text(
        """
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_CODEX_STATE"])
live = Path(os.environ["FAKE_PLUGIN_LIVE"])
reference = os.environ["FAKE_PLUGIN_REFERENCE"]
args = sys.argv[1:]
if args == ["plugin", "list", "--json"]:
    installed = []
    if state.exists() and state.read_text(encoding="utf-8").strip():
        installed.append({
            "pluginId": reference,
            "installed": True,
            "version": state.read_text(encoding="utf-8").strip(),
            "source": {"source": "local", "path": str(live)},
        })
    print(json.dumps({"installed": installed}, ensure_ascii=False))
    raise SystemExit(0)
if len(args) == 3 and args[:2] == ["plugin", "add"]:
    manifest = json.loads((live / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8-sig"))
    state.write_text(str(manifest["version"]), encoding="utf-8")
    print('{"installed":true}')
    raise SystemExit(0)
if len(args) >= 3 and args[:2] == ["plugin", "remove"]:
    state.unlink(missing_ok=True)
    print('{"removed":true}')
    raise SystemExit(0)
raise SystemExit(90)
""".lstrip(),
        encoding="utf-8",
    )
    codex_command = root / "codex.cmd"
    codex_command.write_text(
        '@echo off\r\n"%FAKE_PYTHON%" "%FAKE_CODEX_DRIVER%" %*\r\nexit /b %errorlevel%\r\n',
        encoding="ascii",
    )
    environment = dict(os.environ)
    for name, value in {
        "LOCALAPPDATA": str(local_app_data),
        "USERPROFILE": str(profile),
        "FAKE_PYTHON": sys.executable,
        "FAKE_CODEX_DRIVER": str(codex_driver),
        "FAKE_CODEX_STATE": str(codex_state),
        "FAKE_PLUGIN_LIVE": str(plugin_live),
        "FAKE_PLUGIN_REFERENCE": PLUGIN_REFERENCE,
        "JOURNAL_HELPER": str(HELPER_PATH),
        "JOURNAL_CODEX": str(codex_command),
        "JOURNAL_OLD_VENV_HASH": old_venv_hash,
        "JOURNAL_NEW_VENV_HASH": new_venv_hash,
        "JOURNAL_OLD_PLUGIN_HASH": old_plugin_hash,
        "JOURNAL_NEW_PLUGIN_HASH": new_plugin_hash,
    }.items():
        _set_environment_value(environment, name, value)
    current_path = next((value for key, value in environment.items() if key.casefold() == "path"), "")
    _set_environment_value(environment, "PATH", f"{root}{os.pathsep}{current_path}")
    return JournalSandbox(
        root=root,
        local_app_data=local_app_data,
        profile=profile,
        runtime_root=runtime_root,
        lifecycle_directory=lifecycle_directory,
        lifecycle_lock=lifecycle_lock,
        plugin_live=plugin_live,
        venv_live=venv_live,
        venv_stage=venv_stage,
        venv_backup=venv_backup,
        venv_failed=venv_failed,
        plugin_stage=plugin_stage,
        plugin_backup=plugin_backup,
        plugin_failed=plugin_failed,
        codex_state=codex_state,
        codex_command=codex_command,
        environment=environment,
    )


def _run_powershell(script: str, sandbox: JournalSandbox) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None
    return subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        cwd=ROOT,
        env=sandbox.environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        check=False,
    )


def _fault_script(fault: str) -> str:
    helper = "$env:JOURNAL_HELPER"
    return f"""
. {helper}
$local = $env:LOCALAPPDATA
$profile = $env:USERPROFILE
$runtime = Join-Path $local 'XianyuShoppingAssistant'
$plugin = Join-Path (Join-Path $profile 'plugins') '{PLUGIN_NAME}'
$lifecycle = Join-Path $local 'XianyuShoppingAssistant.lifecycle'
$lockPath = Join-Path $local 'XianyuShoppingAssistant.lifecycle.lock'
$lock = [System.IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
$journal = New-LifecycleTransactionJournal -LifecycleDirectory $lifecycle `
    -LocalAppData $local -UserProfile $profile -PluginName '{PLUGIN_NAME}' `
    -OperationKind 'update' -OperationId '{OPERATION_ID}' -RuntimeRoot $runtime `
    -PluginLive $plugin -VenvHadLive $true -PluginHadLive $true -OldCodexInstalled $true `
    -OldVenvMarkerSha256 $env:JOURNAL_OLD_VENV_HASH -NewVenvMarkerSha256 $env:JOURNAL_NEW_VENV_HASH `
    -OldPluginVersion '{OLD_VERSION}' -NewPluginVersion '{NEW_VERSION}' `
    -OldPluginManifestSha256 $env:JOURNAL_OLD_PLUGIN_HASH `
    -NewPluginManifestSha256 $env:JOURNAL_NEW_PLUGIN_HASH -PluginReference '{PLUGIN_REFERENCE}'
function Set-Phase([string]$phase) {{
    Set-LifecycleTransactionPhase -Journal $journal -Phase $phase -LifecycleDirectory $lifecycle `
        -LocalAppData $local -UserProfile $profile -PluginName '{PLUGIN_NAME}'
}}
function Crash([string]$name) {{
    if ($name -ceq '{fault}') {{ [Environment]::Exit(97) }}
}}
$paths = Get-LifecycleTransactionPaths -OperationKind 'update' -OperationId '{OPERATION_ID}' `
    -RuntimeRoot $runtime -PluginLive $plugin -PluginName '{PLUGIN_NAME}'
Set-Phase 'venv_live_to_backup'
[System.IO.Directory]::Move($paths.venv_live, $paths.venv_backup)
Crash 'venv_live_to_backup'
Set-Phase 'venv_stage_to_live'
[System.IO.Directory]::Move($paths.venv_stage, $paths.venv_live)
Crash 'venv_stage_to_live'
Set-Phase 'plugin_live_to_backup'
[System.IO.Directory]::Move($paths.plugin_live, $paths.plugin_backup)
Crash 'plugin_live_to_backup'
Set-Phase 'plugin_stage_to_live'
[System.IO.Directory]::Move($paths.plugin_stage, $paths.plugin_live)
Crash 'plugin_stage_to_live'
Set-Phase 'codex_add_started'
Crash 'codex_add_started_before'
& $env:JOURNAL_CODEX 'plugin' 'add' '{PLUGIN_REFERENCE}' | Out-Null
if ($LASTEXITCODE -ne 0) {{ exit 88 }}
Crash 'codex_add_started_after'
Set-Phase 'codex_add_completed'
Crash 'codex_add_completed'
Set-Phase 'commit_started'
Crash 'commit_started'
Set-Phase 'backup_cleanup'
if (Test-Path -LiteralPath $paths.plugin_backup) {{
    [System.IO.Directory]::Delete($paths.plugin_backup, $true)
}}
Crash 'backup_cleanup'
if (Test-Path -LiteralPath $paths.venv_backup) {{
    [System.IO.Directory]::Delete($paths.venv_backup, $true)
}}
Set-Phase 'committed'
Crash 'committed'
exit 89
"""


def _recovery_script() -> str:
    return f"""
. $env:JOURNAL_HELPER
$local = $env:LOCALAPPDATA
$profile = $env:USERPROFILE
$lifecycle = Join-Path $local 'XianyuShoppingAssistant.lifecycle'
$lockPath = Join-Path $local 'XianyuShoppingAssistant.lifecycle.lock'
$lock = [System.IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
try {{
    $result = Invoke-LifecycleTransactionRecovery -LifecycleDirectory $lifecycle `
        -LocalAppData $local -UserProfile $profile -PluginName '{PLUGIN_NAME}' `
        -CodexCommandPath $env:JOURNAL_CODEX -MarketplaceModule 'xianyu_shopping_assistant.marketplace'
    if ($null -eq $result) {{ exit 83 }}
    Write-Output "$($result.operation_id):$($result.resolution)"
}}
finally {{
    $lock.Dispose()
}}
"""


def _initial_venv_fault_script(*, move_completed: bool) -> str:
    move_statement = "[System.IO.Directory]::Move($paths.venv_stage, $paths.venv_live)" if move_completed else ""
    return f"""
. $env:JOURNAL_HELPER
$local = $env:LOCALAPPDATA
$profile = $env:USERPROFILE
$runtime = Join-Path $local 'XianyuShoppingAssistant'
$plugin = Join-Path (Join-Path $profile 'plugins') '{PLUGIN_NAME}'
$lifecycle = Join-Path $local 'XianyuShoppingAssistant.lifecycle'
$lock = [System.IO.File]::Open((Join-Path $local 'XianyuShoppingAssistant.lifecycle.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
$journal = New-LifecycleTransactionJournal -LifecycleDirectory $lifecycle `
    -LocalAppData $local -UserProfile $profile -PluginName '{PLUGIN_NAME}' `
    -OperationKind 'install-venv' -OperationId '{OPERATION_ID}' -RuntimeRoot $runtime `
    -PluginLive $plugin -VenvHadLive $false -PluginHadLive $false -OldCodexInstalled $false `
    -NewVenvMarkerSha256 $env:JOURNAL_NEW_VENV_HASH
Set-LifecycleTransactionPhase -Journal $journal -Phase 'venv_stage_to_live' `
    -LifecycleDirectory $lifecycle -LocalAppData $local -UserProfile $profile -PluginName '{PLUGIN_NAME}'
$paths = Get-LifecycleTransactionPaths -OperationKind 'install-venv' -OperationId '{OPERATION_ID}' `
    -RuntimeRoot $runtime -PluginLive $plugin -PluginName '{PLUGIN_NAME}'
{move_statement}
[Environment]::Exit(97)
"""


def _installed_plugin_version(path: Path) -> str:
    manifest = json.loads((path / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8-sig"))
    return str(manifest["version"])


@pytest.mark.skipif(os.name != "nt", reason="生命周期哈希兼容性仅支持 Windows PowerShell 5.1")
def test_lifecycle_sha256_does_not_require_powershell_module_autoload(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    target = tmp_path / "sha256-input.bin"
    target.write_bytes(b"xianyu-lifecycle-sha256\x00\xff")
    empty_module_path = tmp_path / "empty-powershell-modules"
    empty_module_path.mkdir()
    environment = dict(os.environ)
    _set_environment_value(environment, "XIANYU_EMPTY_PS_MODULE_PATH", str(empty_module_path))
    helper = str(HELPER_PATH).replace("'", "''")
    target_path = str(target).replace("'", "''")
    command = f"""
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Management/Microsoft.PowerShell.Management.psd1') `
    -ErrorAction Stop
$env:PSModulePath = $env:XIANYU_EMPTY_PS_MODULE_PATH
Remove-Module Microsoft.PowerShell.Utility -Force -ErrorAction SilentlyContinue
$PSModuleAutoloadingPreference = 'None'
if ($null -ne (Get-Command Get-FileHash -ErrorAction SilentlyContinue)) {{
    throw '测试前置条件失败：Get-FileHash 仍然可用'
}}
. '{helper}'
[Console]::Out.Write((Get-LifecycleFileSha256 -Path '{target_path}' -Label '测试哈希文件'))
"""

    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == hashlib.sha256(target.read_bytes()).hexdigest()
    assert result.stdout == result.stdout.lower()


@pytest.mark.skipif(os.name != "nt", reason="目录 journal 原子恢复仅支持 Windows")
@pytest.mark.parametrize(
    ("fault", "expected_resolution", "expected_version"),
    [
        ("venv_live_to_backup", "rolled_back", OLD_VERSION),
        ("venv_stage_to_live", "rolled_back", OLD_VERSION),
        ("plugin_live_to_backup", "rolled_back", OLD_VERSION),
        ("plugin_stage_to_live", "rolled_back", OLD_VERSION),
        ("codex_add_started_before", "rolled_back", OLD_VERSION),
        ("codex_add_started_after", "committed", NEW_VERSION),
        ("codex_add_completed", "committed", NEW_VERSION),
        ("commit_started", "committed", NEW_VERSION),
        ("backup_cleanup", "committed", NEW_VERSION),
        ("committed", "committed", NEW_VERSION),
    ],
)
def test_real_subprocess_faults_converge_fixed_venv_plugin_and_codex(
    tmp_path: Path,
    fault: str,
    expected_resolution: str,
    expected_version: str,
) -> None:
    sandbox = _prepare_sandbox(tmp_path)

    interrupted = _run_powershell(_fault_script(fault), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    recovered = _run_powershell(_recovery_script(), sandbox)

    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert f"{OPERATION_ID}:{expected_resolution}" in recovered.stdout
    assert sandbox.venv_live.is_dir(), "固定 venv 缺失必须由 journal 恢复或完成激活"
    expected_marker = "old" if expected_version == OLD_VERSION else "new"
    assert (sandbox.venv_live / "pyvenv.cfg").read_text(encoding="utf-8") == f"version = {expected_marker}\n"
    assert _installed_plugin_version(sandbox.plugin_live) == expected_version
    assert sandbox.codex_state.read_text(encoding="utf-8").strip() == expected_version
    assert not (sandbox.lifecycle_directory / "transaction.json").exists()
    for operation_residue in (
        sandbox.venv_stage,
        sandbox.venv_failed,
        sandbox.plugin_stage,
        sandbox.plugin_failed,
    ):
        assert not operation_residue.exists(), f"已收敛事务仍残留 {operation_residue.name}"
    if expected_resolution == "committed":
        assert not sandbox.venv_backup.exists()
        assert not sandbox.plugin_backup.exists()


@pytest.mark.skipif(os.name != "nt", reason="junction 清理回归仅支持 Windows")
def test_rollback_cleanup_removes_owned_junction_without_touching_target(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    interrupted = _run_powershell(_fault_script("plugin_stage_to_live"), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr

    outside = sandbox.root / "outside-junction-target"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("不得删除", encoding="utf-8")
    junction = sandbox.plugin_live / "nested-junction"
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
        recovered = _run_powershell(_recovery_script(), sandbox)

        assert recovered.returncode == 0, recovered.stdout + recovered.stderr
        assert sentinel.read_text(encoding="utf-8") == "不得删除"
        assert not sandbox.plugin_failed.exists()
        assert not sandbox.venv_failed.exists()
        assert not (sandbox.lifecycle_directory / "transaction.json").exists()
    finally:
        for junction_candidate in (sandbox.plugin_failed / "nested-junction", junction):
            if junction_candidate.exists():
                junction_candidate.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="目录 journal 原子恢复仅支持 Windows")
@pytest.mark.parametrize("conflict", ("third_codex_version", "missing_venv_backup"))
def test_recovery_fails_closed_on_contradictory_commit_evidence(tmp_path: Path, conflict: str) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    fault = "plugin_stage_to_live" if conflict == "third_codex_version" else "codex_add_completed"
    interrupted = _run_powershell(_fault_script(fault), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    if conflict == "third_codex_version":
        sandbox.codex_state.write_text("0.1.0+codex.third", encoding="utf-8")
    else:
        shutil.rmtree(sandbox.venv_backup)

    recovered = _run_powershell(_recovery_script(), sandbox)

    assert recovered.returncode != 0
    assert (sandbox.lifecycle_directory / "transaction.json").is_file()
    if conflict == "third_codex_version":
        assert "既不是 journal 旧版也不是新版" in recovered.stdout + recovered.stderr
        assert sandbox.codex_state.read_text(encoding="utf-8").strip() == "0.1.0+codex.third"
        assert _installed_plugin_version(sandbox.plugin_live) == NEW_VERSION
        assert sandbox.plugin_backup.is_dir()
    else:
        assert "backup 无故缺失" in recovered.stdout + recovered.stderr
        assert sandbox.codex_state.read_text(encoding="utf-8").strip() == NEW_VERSION
        assert sandbox.plugin_backup.is_dir()


@pytest.mark.skipif(os.name != "nt", reason="目录 journal 原子恢复仅支持 Windows")
def test_recovery_rejects_journal_path_outside_operation_roots_without_touching_it(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    interrupted = _run_powershell(_fault_script("venv_live_to_backup"), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    outside = sandbox.root / "outside" / "sentinel.txt"
    outside.parent.mkdir()
    outside.write_text("不得修改", encoding="utf-8")
    journal_path = sandbox.lifecycle_directory / "transaction.json"
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    journal["venv_backup"] = str(outside.parent)
    journal_path.write_text(json.dumps(journal, ensure_ascii=False) + "\n", encoding="utf-8")

    recovered = _run_powershell(_recovery_script(), sandbox)

    assert recovered.returncode != 0
    assert "路径 venv_backup 与操作 ID 不一致" in recovered.stdout + recovered.stderr
    assert outside.read_text(encoding="utf-8") == "不得修改"
    assert sandbox.venv_backup.is_dir()
    assert not sandbox.venv_live.exists()


@pytest.mark.skipif(os.name != "nt", reason="初装 venv journal 恢复仅支持 Windows")
@pytest.mark.parametrize("move_completed", [False, True], ids=("stage-ready", "live-activated"))
def test_initial_venv_fault_commits_complete_stage_without_old_version(
    tmp_path: Path,
    move_completed: bool,
) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    shutil.rmtree(sandbox.venv_live)
    install_stage = sandbox.runtime_root / f"venv.install-{OPERATION_ID}"
    sandbox.venv_stage.rename(install_stage)

    interrupted = _run_powershell(_initial_venv_fault_script(move_completed=move_completed), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    recovered = _run_powershell(_recovery_script(), sandbox)

    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert f"{OPERATION_ID}:committed" in recovered.stdout
    assert (sandbox.venv_live / "pyvenv.cfg").read_text(encoding="utf-8") == "version = new\n"
    assert not (sandbox.lifecycle_directory / "transaction.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
@pytest.mark.parametrize("script_path", (INSTALL_PATH, UPDATE_PATH), ids=("install", "update"))
def test_normal_scripts_recover_initial_venv_before_unrelated_prerequisite_failure(
    tmp_path: Path,
    script_path: Path,
) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    shutil.rmtree(sandbox.venv_live)
    install_stage = sandbox.runtime_root / f"venv.install-{OPERATION_ID}"
    sandbox.venv_stage.rename(install_stage)
    interrupted = _run_powershell(_initial_venv_fault_script(move_completed=False), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr

    resumed = subprocess.run(
        [
            POWERSHELL or "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
        ],
        cwd=ROOT,
        env=sandbox.environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        check=False,
    )

    assert resumed.returncode != 0, "隔离 profile 故意缺少后续 Codex/plugin-creator 前置条件"
    assert "[恢复]" in resumed.stdout + resumed.stderr
    assert sandbox.venv_live.is_dir()
    assert (sandbox.venv_live / "pyvenv.cfg").read_text(encoding="utf-8") == "version = new\n"
    assert not (sandbox.lifecycle_directory / "transaction.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="生命周期脚本仅支持 Windows")
def test_uninstall_and_doctor_fail_closed_while_lifecycle_journal_is_pending(tmp_path: Path) -> None:
    sandbox = _prepare_sandbox(tmp_path)
    interrupted = _run_powershell(_fault_script("venv_live_to_backup"), sandbox)
    assert interrupted.returncode == 97, interrupted.stdout + interrupted.stderr
    journal = sandbox.lifecycle_directory / "transaction.json"
    assert journal.is_file()
    plugin_hash_before = hashlib.sha256(
        (sandbox.plugin_live / ".codex-plugin" / "plugin.json").read_bytes()
    ).hexdigest()

    uninstall = subprocess.run(
        [
            POWERSHELL or "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(UNINSTALL_PATH),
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
    doctor = subprocess.run(
        [
            POWERSHELL or "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(DOCTOR_PATH),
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

    assert uninstall.returncode != 0
    assert "未收敛生命周期事务" in uninstall.stdout + uninstall.stderr
    assert doctor.returncode != 0
    assert "未收敛 lifecycle journal" in doctor.stdout + doctor.stderr
    assert journal.is_file()
    assert hashlib.sha256((sandbox.plugin_live / ".codex-plugin" / "plugin.json").read_bytes()).hexdigest() == (
        plugin_hash_before
    )
    assert sandbox.codex_state.read_text(encoding="utf-8").strip() == OLD_VERSION


def test_scripts_share_fixed_journal_and_recover_before_runtime_consistency_checks() -> None:
    helper = HELPER_PATH.read_text(encoding="utf-8-sig")
    install = INSTALL_PATH.read_text(encoding="utf-8-sig")
    update = UPDATE_PATH.read_text(encoding="utf-8-sig")
    uninstall = UNINSTALL_PATH.read_text(encoding="utf-8-sig")
    doctor = DOCTOR_PATH.read_text(encoding="utf-8-sig")

    for phase in (
        "venv_live_to_backup",
        "venv_stage_to_live",
        "plugin_live_to_backup",
        "plugin_stage_to_live",
        "codex_add_started",
        "codex_add_completed",
        "commit_started",
        "backup_cleanup",
    ):
        assert phase in helper
    assert "xianyu-shopping-assistant.lifecycle/v1" in helper
    assert "transaction.json" in helper
    assert "UTF8Encoding" in helper
    assert "[System.IO.File]::Replace" in helper
    assert "[System.IO.File]::Move" in helper
    for source in (helper, install, update, uninstall):
        assert "Get-FileHash" not in source
    assert "[System.Security.Cryptography.SHA256]::Create()" in helper
    assert ".ComputeHash($stream)" in helper
    assert "$sha256.Dispose()" in helper and "$stream.Dispose()" in helper

    for script in (install, update):
        lock_index = script.index("Enter-ExclusiveLifecycleLock")
        recovery_index = script.index("Invoke-LifecycleTransactionRecovery", lock_index)
        assert recovery_index > lock_index
        assert script.index("Assert-PythonVersion -Executable $VenvPython", recovery_index) > recovery_index
        assert "Assert-NoPendingLifecycleTransaction" in script
        helper_load = script.index(". $LifecycleHelper")
        assert script.rfind("Assert-NoReparseTree -Path $LifecycleHelper", 0, helper_load) >= 0
    install_build = install.index('"-m", "pip", "install"')
    install_check = install.index('"-m", "pip", "check"', install_build)
    install_import = install.index('"import xianyu_shopping_assistant.doctor"', install_check)
    install_journal = install.index("New-LifecycleTransactionJournal", install_import)
    install_first_switch = install.index("[System.IO.Directory]::Move($VenvRoot", install_journal)
    assert install_build < install_check < install_import < install_journal < install_first_switch
    update_journal = update.index("New-LifecycleTransactionJournal")
    assert update_journal < update.index("Switch-FixedDirectory -LivePath $VenvRoot", update_journal)
    assert install.index("Assert-NoPendingLifecycleTransaction") < install.index(
        "$CodexCommandPath = Get-CodexCommandPath"
    )
    assert update.index("Assert-NoPendingLifecycleTransaction") < update.index(
        "$CodexCommandPath = Get-CodexCommandPath"
    )
    assert "Assert-NoPendingLifecycleTransaction" in uninstall
    assert "未收敛 lifecycle journal" in doctor


@pytest.mark.skipif(os.name != "nt", reason="junction 祖先检查仅支持 Windows")
def test_lifecycle_helper_rejects_allowed_root_with_reparse_ancestor(tmp_path: Path) -> None:
    real_root = tmp_path / "real-root"
    real_root.mkdir()
    linked_root = tmp_path / "linked-root"
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(linked_root), str(real_root)],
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
        local_app_data = linked_root / "local"
        profile = linked_root / "profile"
        local_app_data.mkdir()
        profile.mkdir()
        environment = dict(os.environ)
        environment["LOCALAPPDATA"] = str(local_app_data)
        environment["USERPROFILE"] = str(profile)
        command = f"""
. '{str(HELPER_PATH).replace("'", "''")}'
$runtime = Join-Path $env:LOCALAPPDATA 'XianyuShoppingAssistant'
$plugin = Join-Path (Join-Path $env:USERPROFILE 'plugins') '{PLUGIN_NAME}'
$lifecycle = Join-Path $env:LOCALAPPDATA 'XianyuShoppingAssistant.lifecycle'
try {{
    New-LifecycleTransactionJournal -LifecycleDirectory $lifecycle -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName '{PLUGIN_NAME}' -OperationKind 'install-venv' `
        -OperationId '{OPERATION_ID}' -RuntimeRoot $runtime -PluginLive $plugin `
        -VenvHadLive $false -PluginHadLive $false -OldCodexInstalled $false `
        -NewVenvMarkerSha256 ('a' * 64) | Out-Null
    exit 81
}}
catch {{
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 82
}}
"""
        result = subprocess.run(
            [POWERSHELL or "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert result.returncode == 82, result.stdout + result.stderr
        assert "重解析点" in result.stdout + result.stderr
    finally:
        if linked_root.exists():
            linked_root.rmdir()
