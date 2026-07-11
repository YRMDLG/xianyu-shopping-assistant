[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

if (-not $env:LOCALAPPDATA -or -not [System.IO.Path]::IsPathRooted($env:LOCALAPPDATA)) {
    [Console]::Error.WriteLine("LOCALAPPDATA 缺失或不是绝对路径。")
    exit 2
}

$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$LifecycleLockPath = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle.lock"
$PythonExe = Join-Path $RuntimeRoot "venv\Scripts\python.exe"

function Assert-SafeFixedPath {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label
    )

    $candidatePath = [System.IO.Path]::GetFullPath($Candidate).TrimEnd("\", "/")
    $rootPath = [System.IO.Path]::GetFullPath($Root).TrimEnd("\", "/")
    $separator = [System.IO.Path]::DirectorySeparatorChar
    if (-not ($candidatePath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase) -or
            $candidatePath.StartsWith("$rootPath$separator", [System.StringComparison]::OrdinalIgnoreCase))) {
        throw "$Label 越过固定目录，已拒绝启动。"
    }
    $current = $rootPath
    $paths = @($current)
    if (-not $candidatePath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase)) {
        $relative = $candidatePath.Substring($rootPath.Length).TrimStart("\", "/")
        foreach ($segment in $relative.Split(@("\", "/"), [System.StringSplitOptions]::RemoveEmptyEntries)) {
            $current = Join-Path $current $segment
            $paths += $current
        }
    }
    foreach ($path in $paths) {
        if (Test-Path -LiteralPath $path) {
            $item = Get-Item -LiteralPath $path -Force
            if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "$Label 包含重解析点，已拒绝启动：$path"
            }
        }
    }
}

try {
    Assert-SafeFixedPath -Candidate $LifecycleLockPath -Root $env:LOCALAPPDATA -Label "生命周期锁"
    $lifecycleLock = [System.IO.File]::Open(
        $LifecycleLockPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::Read,
        [System.IO.FileShare]::Read
    )
    try {
        Assert-SafeFixedPath -Candidate $LifecycleLockPath -Root $env:LOCALAPPDATA -Label "生命周期锁"
        Assert-SafeFixedPath -Candidate $PythonExe -Root $env:LOCALAPPDATA -Label "运行时解释器"
        if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
            [Console]::Error.WriteLine("闲鱼选品助手运行时不存在，请先执行 install.ps1。")
            exit 2
        }
        & $PythonExe -m xianyu_shopping_assistant.mcp_server
        $exitCode = $LASTEXITCODE
    }
    finally {
        $lifecycleLock.Dispose()
    }
}
catch [System.IO.IOException] {
    [Console]::Error.WriteLine("闲鱼选品助手正在安装、更新或卸载，请稍后新建 Codex 任务。")
    exit 2
}
exit $exitCode

