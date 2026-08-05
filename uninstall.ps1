[CmdletBinding()]
param(
    [switch]$PurgeData,
    [switch]$Confirm
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$PluginName = "xianyu-shopping-assistant"
$ProjectRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$LifecycleLockPath = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle.lock"
$LifecycleDirectory = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle"
$LifecycleHelper = Join-Path $ProjectRoot "scripts\lifecycle_transaction.ps1"
$PythonHome = Join-Path $RuntimeRoot "python"
$VenvRoot = Join-Path $RuntimeRoot "venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$VenvPythonw = Join-Path $VenvRoot "Scripts\pythonw.exe"
$CompanionAuthPath = Join-Path $RuntimeRoot "data\companion-auth.dpapi"
$DatabasePath = Join-Path $RuntimeRoot "data\research.sqlite3"
$DataDirectory = Join-Path $RuntimeRoot "data"
$UninstallReceiptPath = Join-Path $DataDirectory "uninstall-receipt.v1"
$PluginParent = Join-Path $env:USERPROFILE "plugins"
$PluginTarget = Join-Path $PluginParent $PluginName
$ManifestPath = Join-Path $PluginTarget ".codex-plugin\plugin.json"
$MarketplaceDirectory = Join-Path (Join-Path $env:USERPROFILE ".agents") "plugins"
$MarketplacePath = Join-Path $MarketplaceDirectory "marketplace.json"

function Get-NormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    return [System.IO.Path]::GetFullPath($Path).TrimEnd("\", "/")
}

function Assert-SafeFixedPath {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label,
        [switch]$RequireExact
    )

    $candidatePath = Get-NormalizedPath -Path $Candidate
    $rootPath = Get-NormalizedPath -Path $Root
    $separator = [System.IO.Path]::DirectorySeparatorChar
    $isAllowed = if ($RequireExact) {
        $candidatePath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase)
    }
    else {
        $candidatePath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase) -or
            $candidatePath.StartsWith("$rootPath$separator", [System.StringComparison]::OrdinalIgnoreCase)
    }
    if (-not $isAllowed) {
        throw "$Label 越过固定目录，已拒绝卸载。"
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
                throw "$Label 包含重解析点，已拒绝卸载：$path"
            }
        }
    }
}

function Assert-NoReparseTree {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    $pathComponent = [System.IO.Path]::GetFullPath($Path)
    while ($null -ne $pathComponent) {
        if (Test-Path -LiteralPath $pathComponent) {
            $componentItem = Get-Item -LiteralPath $pathComponent -Force
            if (($componentItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "$Label 路径包含重解析点，已拒绝卸载：$pathComponent"
            }
        }
        $parent = [System.IO.Directory]::GetParent($pathComponent)
        $pathComponent = if ($null -eq $parent) { $null } else { $parent.FullName }
    }
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push([System.IO.Path]::GetFullPath($Path))
    while ($pending.Count -gt 0) {
        $current = $pending.Pop()
        $item = Get-Item -LiteralPath $current -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "$Label 包含重解析点，已拒绝卸载：$current"
        }
        if ($item.PSIsContainer) {
            foreach ($child in Get-ChildItem -LiteralPath $current -Force) {
                $pending.Push($child.FullName)
            }
        }
    }
}

function Remove-SafeDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
        return
    }
    Assert-SafeFixedPath -Candidate $Path -Root $Root -Label $Label
    Assert-NoReparseTree -Path $Path -Label $Label
    [System.IO.Directory]::Delete($Path, $true)
}

function Get-CodexCommandPath {
    $command = Get-Command codex -ErrorAction Stop | Select-Object -First 1
    $path = if ($command.Source) { $command.Source } elseif ($command.Path) { $command.Path } else { $command.Name }
    $version = & $path --version 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Codex CLI 版本检查失败：$version"
    }
    return $path
}

function Enter-ExclusiveLifecycleLock {
    param([Parameter(Mandatory = $true)][string]$Path)

    for ($attempt = 1; $attempt -le 20; $attempt++) {
        $stream = $null
        try {
            Assert-SafeFixedPath -Candidate $Path -Root $env:LOCALAPPDATA -Label "生命周期锁"
            $stream = [System.IO.File]::Open(
                $Path,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
            try {
                Assert-SafeFixedPath -Candidate $Path -Root $env:LOCALAPPDATA -Label "生命周期锁"
            }
            catch {
                $stream.Dispose()
                throw
            }
            return $stream
        }
        catch [System.IO.IOException] {
            if ($null -ne $stream) {
                $stream.Dispose()
            }
            if ($attempt -eq 20) {
                throw "另一个 Codex 任务、安装、更新或卸载仍在使用闲鱼选品助手，请关闭后重试。"
            }
            Start-Sleep -Milliseconds 100
        }
    }
    throw "生命周期独占锁无法取得。"
}

function Get-CodexPluginList {
    param([Parameter(Mandatory = $true)][string]$CodexCommandPath)

    $output = & $CodexCommandPath "plugin" "list" "--json" 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Codex 插件列表读取失败：$output"
    }
    try {
        return ($output | Out-String) | ConvertFrom-Json
    }
    catch {
        throw "Codex 插件列表不是有效 JSON。"
    }
}

function Invoke-MarketplaceHelper {
    param(
        [Parameter(Mandatory = $true)][ValidateSet("inspect", "remove", "commit", "rollback", "recover", "recover-orphans")][string]$Action,
        [string]$TransactionId,
        [string]$ExpectedHash
    )

    $arguments = @("-m", "xianyu_shopping_assistant.marketplace", $Action)
    if ($TransactionId) {
        $arguments += @("--transaction-id", $TransactionId)
    }
    if ($ExpectedHash) {
        $arguments += @("--expected-sha256", $ExpectedHash)
    }
    $output = & $VenvPython @arguments 2>$null
    if ($LASTEXITCODE -ne 0 -and $Action -eq "commit") {
        $output = & $VenvPython @arguments 2>$null
    }
    if ($LASTEXITCODE -ne 0) {
        throw "个人 marketplace $Action 事务失败：$output"
    }
    if ($Action -in @("inspect", "remove")) {
        try {
            return (($output | Out-String) | ConvertFrom-Json)
        }
        catch {
            throw "个人 marketplace helper 返回了无效结果。"
        }
    }
}

function Assert-LifecycleIdle {
    Assert-NoFixedRuntimeProcess
    if (Test-Path -LiteralPath $DatabasePath -PathType Leaf) {
        if ((Test-Path -LiteralPath $VenvRoot -PathType Container) -and
            -not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
            throw "保留数据库存在但诊断运行时缺失，无法安全确认 worker 已停止。"
        }
        if (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
            & $VenvPython -m xianyu_shopping_assistant.doctor --database $DatabasePath --assert-lifecycle-idle
            if ($LASTEXITCODE -ne 0) {
                throw "检测到活动 worker 或未收敛平台操作，已拒绝卸载。"
            }
        }
    }
}

function Stop-InstalledCompanion {
    if (-not (Test-Path -LiteralPath $CompanionAuthPath -PathType Leaf)) {
        return
    }
    if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        if (-not (Test-Path -LiteralPath $PluginTarget) -and (Test-ValidUninstallReceipt)) {
            return
        }
        throw "检测到 companion 认证态，但固定 venv 不可用，已拒绝卸载。"
    }
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $stopOutput = & $VenvPython -m xianyu_shopping_assistant.companion_client stop --confirm 2>&1
        $stopExitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    if ($stopExitCode -ne 0) {
        throw "companion 无法安全停止：$($stopOutput | Out-String)"
    }
    Write-Host "[维护] $stopOutput"
}

function Assert-NoFixedRuntimeProcess {
    $fixedExecutables = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::OrdinalIgnoreCase
    )
    foreach ($executable in ($VenvPython, $VenvPythonw)) {
        $null = $fixedExecutables.Add([System.IO.Path]::GetFullPath($executable))
    }
    $runningPython = @(
        Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction Stop |
            Where-Object {
                $_.ExecutablePath -and $fixedExecutables.Contains(
                    [System.IO.Path]::GetFullPath([string]$_.ExecutablePath)
                )
            }
    )
    if ($runningPython.Count -gt 0) {
        throw "固定 venv 仍有 Python 进程运行，请先关闭全部 Codex 任务。"
    }
}

function Remove-OwnedPythonRegistration {
    $versionKey = "HKCU:\Software\Python\PythonCore\3.12"
    $installKey = Join-Path $versionKey "InstallPath"
    if (-not (Test-Path -LiteralPath $installKey)) {
        return
    }
    $registeredPath = (Get-Item -LiteralPath $installKey).GetValue("")
    if (-not $registeredPath) {
        return
    }
    $registered = [System.IO.Path]::GetFullPath([string]$registeredPath).TrimEnd("\")
    $owned = [System.IO.Path]::GetFullPath($PythonHome).TrimEnd("\")
    if ($registered.Equals($owned, [System.StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $versionKey -Recurse -Force
    }
}

function Write-UninstallReceipt {
    param([Parameter(Mandatory = $true)][string]$MarketplaceHash)

    if ($MarketplaceHash -notmatch "^[a-fA-F0-9]{64}$") {
        throw "卸载收据的 marketplace 哈希无效。"
    }
    if (-not (Test-Path -LiteralPath $DataDirectory -PathType Container)) {
        New-Item -ItemType Directory -Path $DataDirectory -Force | Out-Null
    }
    Assert-SafeFixedPath -Candidate $UninstallReceiptPath -Root $RuntimeRoot -Label "卸载收据"
    $temporary = Join-Path $DataDirectory (".uninstall-receipt.{0}.tmp" -f [guid]::NewGuid().ToString("N"))
    $replaceBackup = Join-Path $DataDirectory (".uninstall-receipt.{0}.backup" -f [guid]::NewGuid().ToString("N"))
    Assert-SafeFixedPath -Candidate $temporary -Root $RuntimeRoot -Label "卸载收据临时文件"
    Assert-SafeFixedPath -Candidate $replaceBackup -Root $RuntimeRoot -Label "卸载收据替换备份"
    $bytes = [System.Text.UTF8Encoding]::new($false).GetBytes(
        "XIANYU-UNINSTALL-RECEIPT-V1`n$($MarketplaceHash.ToLowerInvariant())`n"
    )
    try {
        $stream = [System.IO.File]::Open(
            $temporary,
            [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::None
        )
        try {
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        }
        finally {
            $stream.Dispose()
        }
        if (Test-Path -LiteralPath $UninstallReceiptPath -PathType Leaf) {
            try {
                [System.IO.File]::Replace($temporary, $UninstallReceiptPath, $replaceBackup, $true)
            }
            catch {
                $replaceError = $_.Exception.Message
                $published = $false
                if (Test-Path -LiteralPath $UninstallReceiptPath -PathType Leaf) {
                    $publishedBytes = [System.IO.File]::ReadAllBytes($UninstallReceiptPath)
                    $published = [System.Convert]::ToBase64String($publishedBytes) -eq
                        [System.Convert]::ToBase64String($bytes)
                }
                if ($published) {
                    Write-Warning "卸载收据替换命令返回异常，但目标内容已经完整发布：$replaceError"
                }
                elseif (-not (Test-Path -LiteralPath $UninstallReceiptPath) -and
                    (Test-Path -LiteralPath $replaceBackup -PathType Leaf)) {
                    [System.IO.File]::Move($replaceBackup, $UninstallReceiptPath)
                    throw
                }
                else {
                    throw
                }
            }
        }
        else {
            [System.IO.File]::Move($temporary, $UninstallReceiptPath)
        }
    }
    finally {
        if (Test-Path -LiteralPath $temporary -PathType Leaf) {
            try {
                [System.IO.File]::Delete($temporary)
            }
            catch {
                Write-Warning "卸载收据临时文件未能清理：$temporary"
            }
        }
        if ((Test-Path -LiteralPath $UninstallReceiptPath -PathType Leaf) -and
            (Test-Path -LiteralPath $replaceBackup -PathType Leaf)) {
            try {
                [System.IO.File]::Delete($replaceBackup)
            }
            catch {
                Write-Warning "卸载收据已经发布，但旧收据备份未能清理：$replaceBackup"
            }
        }
    }
}

function Test-ValidUninstallReceipt {
    if (-not (Test-Path -LiteralPath $UninstallReceiptPath -PathType Leaf)) {
        return $false
    }
    Assert-SafeFixedPath -Candidate $UninstallReceiptPath -Root $RuntimeRoot -Label "卸载收据"
    $lines = @([System.IO.File]::ReadAllLines($UninstallReceiptPath, [System.Text.Encoding]::UTF8))
    if ($lines.Count -ne 2 -or $lines[0] -ne "XIANYU-UNINSTALL-RECEIPT-V1" -or
        $lines[1] -notmatch "^[a-f0-9]{64}$") {
        return $false
    }
    return $true
}

function Test-ActiveMarketplaceJournal {
    if (-not (Test-Path -LiteralPath $MarketplaceDirectory)) {
        return $false
    }
    if (-not (Test-Path -LiteralPath $MarketplaceDirectory -PathType Container)) {
        throw "个人 marketplace 目录路径不是目录，已拒绝按卸载收据续跑。"
    }
    Assert-SafeFixedPath -Candidate $MarketplaceDirectory -Root $env:USERPROFILE -Label "个人 marketplace 目录"
    $pending = @(
        Get-ChildItem -LiteralPath $MarketplaceDirectory -File -Force | Where-Object {
            $_.Name -cmatch '^\.xianyu-marketplace-[a-f0-9]{32}\.rollback$'
        }
    )
    if ($pending.Count -ne 0) {
        return $true
    }
    return $false
}

function Assert-NoInstalledAssistantRecord {
    param([Parameter(Mandatory = $true)][string]$CodexCommandPath)

    $pluginList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $prefix = "$PluginName@"
    $matches = @(
        $pluginList.installed | Where-Object {
            $_.installed -and [string]$_.pluginId -and
            ([string]$_.pluginId).StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
        }
    )
    if ($matches.Count -ne 0) {
        throw "Codex 仍报告闲鱼选品助手已安装，无法把当前状态视为已卸载。"
    }
}

function Remove-OwnedPurgeQuarantines {
    $prefix = ".XianyuShoppingAssistant.purge-"
    $removed = 0
    foreach ($owner in Get-ChildItem -LiteralPath $env:LOCALAPPDATA -File -Filter "$prefix*.owner") {
        $token = $owner.Name.Substring($prefix.Length, $owner.Name.Length - $prefix.Length - ".owner".Length)
        if ($token -notmatch "^[a-f0-9]{32}$") {
            continue
        }
        Assert-SafeFixedPath -Candidate $owner.FullName -Root $env:LOCALAPPDATA -Label "遗留数据清除所有权标记"
        if ([System.IO.File]::ReadAllText($owner.FullName, [System.Text.Encoding]::UTF8) -ne
                "XIANYU-PURGE-V1:$token") {
            continue
        }
        $quarantine = Join-Path $env:LOCALAPPDATA "$prefix$token"
        Assert-SafeFixedPath -Candidate $quarantine -Root $env:LOCALAPPDATA -Label "遗留数据清除隔离目录"
        if (Test-Path -LiteralPath $quarantine -PathType Container) {
            Assert-NoReparseTree -Path $quarantine -Label "遗留数据清除隔离目录"
            [System.IO.Directory]::Delete($quarantine, $true)
        }
        [System.IO.File]::Delete($owner.FullName)
        $removed += 1
    }
    return $removed
}

function Remove-RuntimeRootWithQuarantine {
    if (-not (Test-Path -LiteralPath $RuntimeRoot -PathType Container)) {
        return
    }
    $token = [guid]::NewGuid().ToString("N")
    $owner = Join-Path $env:LOCALAPPDATA (".XianyuShoppingAssistant.purge-$token.owner")
    Assert-SafeFixedPath -Candidate $owner -Root $env:LOCALAPPDATA -Label "数据清除所有权标记"
    [System.IO.File]::WriteAllText(
        $owner,
        "XIANYU-PURGE-V1:$token",
        [System.Text.UTF8Encoding]::new($false)
    )
    $quarantine = Join-Path $env:LOCALAPPDATA (".XianyuShoppingAssistant.purge-$token")
    Assert-SafeFixedPath -Candidate $quarantine -Root $env:LOCALAPPDATA -Label "数据清除隔离目录"
    [System.IO.Directory]::Move($RuntimeRoot, $quarantine)
    try {
        Assert-NoReparseTree -Path $quarantine -Label "数据清除隔离目录"
        [System.IO.Directory]::Delete($quarantine, $true)
        [System.IO.File]::Delete($owner)
    }
    catch {
        throw "数据清除未完成；隔离目录与同级所有权标记已保留，可安全重试：$quarantine"
    }
}

if ($PurgeData -and -not $Confirm) {
    Write-Error "删除登录态与缓存必须同时提供 -PurgeData 和 -Confirm。"
    exit 2
}
if ($Confirm -and -not $PurgeData) {
    Write-Error "-Confirm 只能与 -PurgeData 一起使用。"
    exit 2
}
if (-not $env:LOCALAPPDATA -or -not [System.IO.Path]::IsPathRooted($env:LOCALAPPDATA)) {
    throw "LOCALAPPDATA 缺失或不是绝对路径。"
}
if (-not $env:USERPROFILE -or -not [System.IO.Path]::IsPathRooted($env:USERPROFILE)) {
    throw "USERPROFILE 缺失或不是绝对路径。"
}
if (-not (Test-Path -LiteralPath $LifecycleHelper -PathType Leaf)) {
    throw "项目缺少生命周期事务 helper：$LifecycleHelper"
}
Assert-NoReparseTree -Path $LifecycleHelper -Label "生命周期事务 helper"
. $LifecycleHelper

Assert-SafeFixedPath -Candidate $RuntimeRoot -Root $env:LOCALAPPDATA -Label "运行目录"
Assert-SafeFixedPath -Candidate $LifecycleLockPath -Root $env:LOCALAPPDATA -Label "生命周期锁"
Assert-SafeFixedPath -Candidate $LifecycleDirectory -Root $env:LOCALAPPDATA -Label "生命周期 journal 目录"
Assert-SafeFixedPath -Candidate $VenvPythonw -Root $env:LOCALAPPDATA -Label "venv 无窗口解释器"
Assert-SafeFixedPath -Candidate $CompanionAuthPath -Root $env:LOCALAPPDATA -Label "companion 认证态"
Assert-SafeFixedPath -Candidate $PluginTarget -Root $env:USERPROFILE -Label "插件源码目录"
Assert-SafeFixedPath -Candidate $MarketplaceDirectory -Root $env:USERPROFILE -Label "个人 marketplace 目录"
Assert-SafeFixedPath -Candidate $MarketplacePath -Root $env:USERPROFILE -Label "个人 marketplace"
$lifecycleLock = Enter-ExclusiveLifecycleLock -Path $LifecycleLockPath
try {
Stop-InstalledCompanion
Assert-NoFixedRuntimeProcess
Assert-NoPendingLifecycleTransaction -LifecycleDirectory $LifecycleDirectory `
    -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName
if ((Test-Path -LiteralPath $PluginTarget) -and -not (Test-Path -LiteralPath $PluginTarget -PathType Container)) {
    throw "插件固定路径存在但不是目录，已拒绝卸载。"
}
if ((Test-Path -LiteralPath $RuntimeRoot) -and -not (Test-Path -LiteralPath $RuntimeRoot -PathType Container)) {
    throw "固定运行路径存在但不是目录，已拒绝卸载。"
}
$runtimeCodePaths = @(
    $VenvRoot,
    $PythonHome,
    (Join-Path $RuntimeRoot "downloads"),
    (Join-Path $RuntimeRoot "build")
)
if ($PurgeData) {
    $removedQuarantines = Remove-OwnedPurgeQuarantines
    if (-not (Test-Path -LiteralPath $RuntimeRoot) -and -not (Test-Path -LiteralPath $PluginTarget)) {
        $CodexCommandPath = Get-CodexCommandPath
        Assert-NoInstalledAssistantRecord -CodexCommandPath $CodexCommandPath
        if ($removedQuarantines -gt 0) {
            Write-Host "[完成] 已清理上次遗留的带所有权标记数据目录。"
        }
        else {
            Write-Host "[完成] 插件与固定运行目录已经不存在，无需重复清理。"
        }
        exit 0
    }
    if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        if (Test-Path -LiteralPath $PluginTarget) {
            throw "插件源码仍存在但诊断运行时缺失，无法执行纯数据清理。"
        }
        if (-not (Test-ValidUninstallReceipt)) {
            throw "缺少有效卸载收据，无法绕过插件卸载步骤。"
        }
        $CodexCommandPath = Get-CodexCommandPath
        Assert-NoInstalledAssistantRecord -CodexCommandPath $CodexCommandPath
        Assert-NoFixedRuntimeProcess
        Assert-NoReparseTree -Path $RuntimeRoot -Label "完整运行目录"
        Remove-OwnedPythonRegistration
        Remove-RuntimeRootWithQuarantine
        Write-Host "[完成] 已按卸载收据删除固定运行目录，登录态、SQLite、图片、日志和导出均已清除。"
        exit 0
    }
}
if (-not $PurgeData -and -not (Test-Path -LiteralPath $PluginTarget) -and (Test-ValidUninstallReceipt)) {
    $hasActiveMarketplaceJournal = Test-ActiveMarketplaceJournal
    if ($hasActiveMarketplaceJournal -and -not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        throw "检测到未提交 marketplace 事务且恢复 venv 不可用，已拒绝猜测卸载状态。"
    }
    if (-not $hasActiveMarketplaceJournal) {
        $CodexCommandPath = Get-CodexCommandPath
        Assert-NoInstalledAssistantRecord -CodexCommandPath $CodexCommandPath
        Assert-NoFixedRuntimeProcess
        foreach ($runtimeCodePath in $runtimeCodePaths) {
            Remove-SafeDirectory -Path $runtimeCodePath -Root $env:LOCALAPPDATA -Label "运行代码目录"
        }
        Remove-OwnedPythonRegistration
        Write-Host "[完成] 已按卸载收据收敛运行代码清理；登录态、SQLite、图片、日志和导出仍保留在 $RuntimeRoot。"
        exit 0
    }
}
if (-not (Test-Path -LiteralPath $MarketplacePath -PathType Leaf)) {
    throw "个人 marketplace 不存在，无法确认插件来源。"
}
if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    throw "隔离 Python 运行时不存在，无法安全检查 marketplace。"
}
Invoke-MarketplaceHelper -Action "recover-orphans"
$marketplaceState = Invoke-MarketplaceHelper -Action "inspect"
if (Test-Path -LiteralPath $PluginTarget -PathType Container) {
    Assert-NoReparseTree -Path $PluginTarget -Label "插件源码目录"
    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
        throw "插件源码目录缺少 plugin.json，已拒绝删除。"
    }
    $manifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $ManifestPath | ConvertFrom-Json
    if ([string]$manifest.name -ne $PluginName) {
        throw "插件源码目录不属于 $PluginName，已拒绝删除。"
    }
}

if ($PurgeData) {
    Assert-SafeFixedPath -Candidate $RuntimeRoot -Root $RuntimeRoot -Label "完整运行目录" -RequireExact
    Assert-NoReparseTree -Path $RuntimeRoot -Label "完整运行目录"
}
else {
    foreach ($runtimeCodePath in $runtimeCodePaths) {
        Assert-SafeFixedPath -Candidate $runtimeCodePath -Root $env:LOCALAPPDATA -Label "运行代码目录"
        Assert-NoReparseTree -Path $runtimeCodePath -Label "运行代码目录"
    }
}
Assert-LifecycleIdle

$CodexCommandPath = Get-CodexCommandPath
$PluginReference = "$PluginName@$($marketplaceState.name)"
$pluginList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
$installedMatches = @(
    $pluginList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
)
if ($installedMatches.Count -gt 1) {
    throw "Codex 返回重复的精确插件安装记录。"
}
$pluginWasInstalled = $installedMatches.Count -eq 1
if ($pluginWasInstalled) {
    if (-not [bool]$marketplaceState.has_target -or -not (Test-Path -LiteralPath $PluginTarget -PathType Container)) {
        throw "Codex 安装记录缺少对应的固定 marketplace 条目或插件源码目录。"
    }
    $installedRecord = $installedMatches[0]
    $installedVersion = [string]$installedRecord.version
    if (-not $installedVersion -or [string]$installedRecord.source.source -ne "local" -or
        -not [System.IO.Path]::GetFullPath([string]$installedRecord.source.path).Equals(
            [System.IO.Path]::GetFullPath($PluginTarget),
            [System.StringComparison]::OrdinalIgnoreCase
        ) -or [string]$manifest.version -ne $installedVersion) {
        throw "Codex 安装记录的版本或源码路径与固定安装不一致，已拒绝卸载。"
    }
}
else {
    $installedVersion = $null
}
$marketplaceHash = [string]$marketplaceState.sha256
$marketplaceTransactionId = [guid]::NewGuid().ToString("N")
$marketplaceResult = $null
$token = [guid]::NewGuid().ToString("N")
$pluginBackup = Join-Path $PluginParent ".$PluginName.uninstall-$token"
Assert-SafeFixedPath -Candidate $pluginBackup -Root $env:USERPROFILE -Label "插件卸载备份"
$pluginMoved = $false
$marketplaceChanged = $false
$marketplaceChangedHash = $null
$codexRemoveAttempted = $false
$receiptWritten = $false
try {
    if ($pluginWasInstalled) {
        $codexRemoveAttempted = $true
        $removeOutput = & $CodexCommandPath "plugin" "remove" $PluginReference "--json" 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "Codex 插件移除失败：$removeOutput"
        }
    }
    Assert-LifecycleIdle
    if (Test-Path -LiteralPath $PluginTarget -PathType Container) {
        [System.IO.Directory]::Move($PluginTarget, $pluginBackup)
        $pluginMoved = $true
    }
    if ([bool]$marketplaceState.has_target) {
        $marketplaceResult = Invoke-MarketplaceHelper -Action "remove" `
            -TransactionId $marketplaceTransactionId -ExpectedHash $marketplaceHash
        $marketplaceChangedHash = [string]$marketplaceResult.sha256
        $marketplaceChanged = [bool]$marketplaceResult.changed
    }
    $afterList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $stillInstalled = @(
        $afterList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($stillInstalled.Count -ne 0) {
        throw "Codex 仍报告精确插件已安装。"
    }
    if ($marketplaceChanged -and
        (Get-LifecycleFileSha256 -Path $MarketplacePath -Label "卸载验证 marketplace") -ne $marketplaceChangedHash) {
        throw "marketplace 在卸载验证期间被并发修改，未覆盖用户变更。"
    }
    if (-not $PurgeData) {
        $receiptHash = Get-LifecycleFileSha256 -Path $MarketplacePath -Label "卸载收据 marketplace"
        Write-UninstallReceipt -MarketplaceHash $receiptHash
        $receiptWritten = $true
    }
    if ($marketplaceChanged -and $marketplaceResult.rollback_token) {
            Invoke-MarketplaceHelper -Action "commit" -TransactionId ([string]$marketplaceResult.rollback_token) `
                -ExpectedHash $marketplaceChangedHash
    }
}
catch {
    $uninstallError = $_.Exception.Message
    $rollbackErrors = New-Object System.Collections.Generic.List[string]
    if ($receiptWritten -and (Test-Path -LiteralPath $UninstallReceiptPath -PathType Leaf)) {
        try {
            [System.IO.File]::Delete($UninstallReceiptPath)
        }
        catch {
            Write-Warning "卸载收据未能清理，但不会阻止插件状态回滚：$($_.Exception.Message)"
        }
    }
    try {
        Invoke-MarketplaceHelper -Action "recover" -TransactionId $marketplaceTransactionId
    }
    catch {
        $rollbackErrors.Add($_.Exception.Message) | Out-Null
    }
    if ($pluginMoved) {
        try {
            if (Test-Path -LiteralPath $PluginTarget) {
                throw "插件固定目录被并发创建，未覆盖用户文件。"
            }
            [System.IO.Directory]::Move($pluginBackup, $PluginTarget)
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($codexRemoveAttempted -and $rollbackErrors.Count -eq 0) {
        try {
            $rollbackList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
            $rollbackMatches = @(
                $rollbackList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
            )
            if ($rollbackMatches.Count -gt 1) {
                throw "Codex 返回重复的精确插件安装记录，无法确认回滚状态。"
            }
            if ($rollbackMatches.Count -eq 1 -and
                ([string]$rollbackMatches[0].version -ne $installedVersion -or
                [string]$rollbackMatches[0].source.source -ne "local" -or
                -not [System.IO.Path]::GetFullPath([string]$rollbackMatches[0].source.path).Equals(
                    [System.IO.Path]::GetFullPath($PluginTarget),
                    [System.StringComparison]::OrdinalIgnoreCase
                ))) {
                throw "Codex 现有插件记录与待恢复版本不一致，未覆盖该记录。"
            }
            if ($rollbackMatches.Count -eq 0) {
                $addOutput = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
                $addExitCode = $LASTEXITCODE
                $restoredList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
                $restoredMatches = @(
                    $restoredList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
                )
                if ($restoredMatches.Count -ne 1 -or
                    [string]$restoredMatches[0].version -ne $installedVersion -or
                    [string]$restoredMatches[0].source.source -ne "local" -or
                    -not [System.IO.Path]::GetFullPath([string]$restoredMatches[0].source.path).Equals(
                        [System.IO.Path]::GetFullPath($PluginTarget),
                        [System.StringComparison]::OrdinalIgnoreCase
                    )) {
                    throw "Codex 未确认原插件已恢复；add 退出码：$addExitCode；输出：$addOutput"
                }
            }
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($rollbackErrors.Count -gt 0) {
        throw "卸载失败且回滚不完整：$uninstallError；$($rollbackErrors -join '；')"
    }
    throw "卸载失败，插件、marketplace 和 Codex 状态已恢复：$uninstallError"
}

if ($pluginMoved) {
    try {
        Remove-SafeDirectory -Path $pluginBackup -Root $env:USERPROFILE -Label "插件卸载备份"
    }
    catch {
        Write-Warning "插件已卸载，但旧源码备份未能清理：$pluginBackup"
    }
}

if ($PurgeData -and $Confirm) {
    Assert-LifecycleIdle
    if (Test-Path -LiteralPath $RuntimeRoot -PathType Container) {
        Remove-OwnedPythonRegistration
        Remove-RuntimeRootWithQuarantine
    }
    Write-Host "[完成] 插件与固定运行目录已删除，登录态、SQLite、图片、日志和导出均已清除。"
    exit 0
}

Remove-OwnedPythonRegistration
Assert-LifecycleIdle
foreach ($runtimeCodePath in $runtimeCodePaths) {
    Remove-SafeDirectory -Path $runtimeCodePath -Root $env:LOCALAPPDATA -Label "运行代码目录"
}
Write-Host "[完成] 插件已卸载；登录态、SQLite、图片、日志和导出仍保留在 $RuntimeRoot。"
Write-Host "[信息] 重新安装可复用这些数据；只有 -PurgeData -Confirm 会删除。"
}
finally {
    $lifecycleLock.Dispose()
}
