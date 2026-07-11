[CmdletBinding()]
param(
    [switch]$ResumeRisk,
    [switch]$Confirm
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$LifecycleLockPath = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle.lock"
$VenvRoot = Join-Path $RuntimeRoot "venv"
$VenvScripts = Join-Path $VenvRoot "Scripts"
$PythonExe = Join-Path $VenvScripts "python.exe"
$DataDirectory = Join-Path $RuntimeRoot "data"
$DatabasePath = Join-Path $DataDirectory "research.sqlite3"

if ($ResumeRisk -and -not $Confirm) {
    Write-Error "恢复风险暂停必须同时提供 -ResumeRisk 和 -Confirm。"
    exit 2
}
if ($Confirm -and -not $ResumeRisk) {
    Write-Error "-Confirm 只能与 -ResumeRisk 一起使用。"
    exit 2
}

if (-not $env:LOCALAPPDATA -or -not [System.IO.Path]::IsPathRooted($env:LOCALAPPDATA)) {
    Write-Error "LOCALAPPDATA 缺失或不是绝对路径，无法诊断。"
    exit 2
}
$normalizedRoot = [System.IO.Path]::GetFullPath($env:LOCALAPPDATA).TrimEnd("\", "/")
$normalizedRuntime = [System.IO.Path]::GetFullPath($RuntimeRoot).TrimEnd("\", "/")
$separator = [System.IO.Path]::DirectorySeparatorChar
if (-not $normalizedRuntime.StartsWith("$normalizedRoot$separator", [System.StringComparison]::OrdinalIgnoreCase)) {
    Write-Error "固定运行目录越过 LOCALAPPDATA，已拒绝诊断。"
    exit 2
}
foreach ($fixedPath in ($RuntimeRoot, $LifecycleLockPath, $VenvRoot, $VenvScripts, $PythonExe, $DataDirectory, $DatabasePath)) {
    if (Test-Path -LiteralPath $fixedPath) {
        $item = Get-Item -LiteralPath $fixedPath -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            Write-Error "诊断路径包含重解析点，已拒绝继续：$fixedPath"
            exit 2
        }
    }
}

if (-not (Test-Path -LiteralPath $DatabasePath -PathType Leaf)) {
    Write-Host "[诊断] 未找到本地数据库，闲鱼选品助手尚未安装或尚未产生运行数据。"
    exit 0
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    Write-Error "已找到数据库，但隔离 Python 运行时不存在，安装可能不完整。"
    exit 2
}

$lifecycleLock = $null
try {
    $lifecycleLock = [System.IO.File]::Open(
        $LifecycleLockPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::Read,
        [System.IO.FileShare]::Read
    )
}
catch [System.IO.IOException] {
    Write-Error "闲鱼选品助手正在安装、更新或卸载，已拒绝并发诊断。"
    exit 2
}

$arguments = @("-m", "xianyu_shopping_assistant.doctor", "--database", $DatabasePath)
if ($ResumeRisk -and $Confirm) {
    $arguments += "--resume-risk"
}
$doctorExitCode = 2
try {
    & $PythonExe @arguments
    $doctorExitCode = $LASTEXITCODE
}
finally {
    $lifecycleLock.Dispose()
}
exit $doctorExitCode
