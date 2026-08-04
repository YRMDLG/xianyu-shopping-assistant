[CmdletBinding()]
param(
    [switch]$CheckOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$PluginName = "xianyu-shopping-assistant"
$ProjectRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
$InstallScript = Join-Path $ProjectRoot "install.ps1"
$PowerShellExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$LifecycleLockPath = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle.lock"
$LifecycleDirectory = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle"
$LifecycleHelper = Join-Path $ProjectRoot "scripts\lifecycle_transaction.ps1"
$PythonExe = Join-Path $RuntimeRoot "python\python.exe"
$VenvRoot = Join-Path $RuntimeRoot "venv"
$VenvPython = Join-Path $RuntimeRoot "venv\Scripts\python.exe"
$VenvPythonw = Join-Path $RuntimeRoot "venv\Scripts\pythonw.exe"
$CompanionAuthPath = Join-Path $RuntimeRoot "data\companion-auth.dpapi"
$DatabasePath = Join-Path $RuntimeRoot "data\research.sqlite3"
$LockFile = Join-Path $ProjectRoot "requirements.lock"
$PluginSource = Join-Path $ProjectRoot "plugin\xianyu-shopping-assistant"
$PluginParent = Join-Path $env:USERPROFILE "plugins"
$PluginTarget = Join-Path $PluginParent $PluginName
$ManifestPath = Join-Path $PluginTarget ".codex-plugin\plugin.json"
$MarketplacePath = Join-Path (Join-Path (Join-Path $env:USERPROFILE ".agents") "plugins") "marketplace.json"
$PluginCreatorRoot = Join-Path $env:USERPROFILE ".codex\skills\.system\plugin-creator"
$CachebusterHelper = Join-Path $PluginCreatorRoot "scripts\update_plugin_cachebuster.py"
$ValidatorHelper = Join-Path $PluginCreatorRoot "scripts\validate_plugin.py"
$MarketplaceNameHelper = Join-Path $PluginCreatorRoot "scripts\read_marketplace_name.py"
$MarketplaceHelperSource = Join-Path $ProjectRoot "src\xianyu_shopping_assistant\marketplace.py"

function Get-NormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    return [System.IO.Path]::GetFullPath($Path).TrimEnd("\", "/")
}

function Assert-SafeFixedPath {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label
    )

    $candidatePath = Get-NormalizedPath -Path $Candidate
    $rootPath = Get-NormalizedPath -Path $Root
    $separator = [System.IO.Path]::DirectorySeparatorChar
    $isInside = $candidatePath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase) -or
        $candidatePath.StartsWith("$rootPath$separator", [System.StringComparison]::OrdinalIgnoreCase)
    if (-not $isInside) {
        throw "$Label 越过固定目录，已拒绝更新。"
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
                throw "$Label 包含重解析点，已拒绝更新：$path"
            }
        }
    }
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

function Read-JsonObject {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )

    try {
        $value = Get-Content -Raw -Encoding UTF8 -LiteralPath $Path | ConvertFrom-Json
    }
    catch {
        throw "$Label 不是有效 JSON：$($_.Exception.Message)"
    }
    if ($value -isnot [System.Management.Automation.PSCustomObject]) {
        throw "$Label 的根必须是 JSON object。"
    }
    return $value
}

function Assert-InstalledSource {
    Assert-NoReparseTree -Path $PluginTarget -Label "已安装插件目录"
    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
        throw "尚未安装 $PluginName，请先运行 install.ps1。"
    }
    if (-not (Test-Path -LiteralPath $MarketplacePath -PathType Leaf)) {
        throw "个人 marketplace 不存在，请先运行 install.ps1。"
    }
    $manifest = Read-JsonObject -Path $ManifestPath -Label "已安装插件清单"
    if ([string]$manifest.name -ne $PluginName -or -not $manifest.version) {
        throw "已安装插件清单名称或版本无效。"
    }
    $marketplaceOutput = & $PythonExe $MarketplaceHelperSource inspect 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "个人 marketplace 安全检查失败：$marketplaceOutput"
    }
    try {
        $marketplace = ($marketplaceOutput | Out-String) | ConvertFrom-Json
    }
    catch {
        throw "个人 marketplace helper 返回了无效结果。"
    }
    if (-not $marketplace.name -or -not [bool]$marketplace.has_target -or
        [string]$marketplace.sha256 -notmatch "^[a-f0-9]{64}$") {
        throw "个人 marketplace 中的同名插件来源不唯一或不安全。"
    }
    return [pscustomobject]@{
        Manifest = $manifest
        MarketplaceName = [string]$marketplace.name
        MarketplaceHash = [string]$marketplace.sha256
    }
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

function Invoke-CheckedCommand {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$FailureMessage
    )

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$FailureMessage，退出码：$LASTEXITCODE"
    }
}

function Assert-PythonVersion {
    param([Parameter(Mandatory = $true)][string]$Executable)

    $version = & $Executable -c "import platform; print(platform.python_version())"
    if ($LASTEXITCODE -ne 0 -or [string]$version -ne "3.12.10") {
        throw "更新只接受固定 Python 3.12.10，实际版本：$version"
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
    $fullPath = [System.IO.Path]::GetFullPath($Path)
    $pathComponent = $fullPath
    while ($null -ne $pathComponent) {
        if (Test-Path -LiteralPath $pathComponent) {
            $componentItem = Get-Item -LiteralPath $pathComponent -Force
            if (($componentItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "$Label 路径包含重解析点，已拒绝更新：$pathComponent"
            }
        }
        $parent = [System.IO.Directory]::GetParent($pathComponent)
        $pathComponent = if ($null -eq $parent) { $null } else { $parent.FullName }
    }
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push($fullPath)
    while ($pending.Count -gt 0) {
        $current = $pending.Pop()
        $item = Get-Item -LiteralPath $current -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "$Label 包含重解析点，已拒绝更新：$current"
        }
        if ($item.PSIsContainer) {
            foreach ($child in Get-ChildItem -LiteralPath $current -Force) {
                $pending.Push($child.FullName)
            }
        }
    }
}

function Assert-PluginBundle {
    param([Parameter(Mandatory = $true)][string]$PluginRoot)

    Assert-NoReparseTree -Path $PluginRoot -Label "插件目录"
    $manifestPath = Join-Path $PluginRoot ".codex-plugin\plugin.json"
    $mcpPath = Join-Path $PluginRoot ".mcp.json"
    $skillPath = Join-Path $PluginRoot "skills\xianyu-buying-assistant\SKILL.md"
    foreach ($requiredPath in ($manifestPath, $mcpPath, $skillPath)) {
        if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
            throw "插件缺少必要文件：$requiredPath"
        }
    }

    try {
        $manifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $manifestPath | ConvertFrom-Json
        $mcp = Get-Content -Raw -Encoding UTF8 -LiteralPath $mcpPath | ConvertFrom-Json
    }
    catch {
        throw "插件 JSON 无法解析：$($_.Exception.Message)"
    }
    $rootProperties = @($mcp.PSObject.Properties.Name)
    if ($mcp -isnot [System.Management.Automation.PSCustomObject] -or
        $rootProperties.Count -ne 1 -or
        -not ($rootProperties -ccontains "mcpServers") -or
        $mcp.mcpServers -isnot [System.Management.Automation.PSCustomObject]) {
        throw "插件 MCP 配置根只能包含唯一 mcpServers 对象。"
    }
    $serverNames = @($mcp.mcpServers.PSObject.Properties.Name)
    if ($serverNames.Count -ne 1 -or -not ($serverNames -ccontains $PluginName)) {
        throw "插件 MCP 配置只能声明唯一只读服务。"
    }
    if ([string]$manifest.name -ne $PluginName) {
        throw "插件清单名称与目录不一致。"
    }
    if (-not $manifest.version -or -not $manifest.interface -or -not $manifest.interface.displayName) {
        throw "插件清单缺少版本或 interface.displayName。"
    }
    if (-not $mcp.mcpServers -or -not $mcp.mcpServers.$PluginName) {
        throw "插件 MCP 配置缺少只读服务声明。"
    }
    $mcpServer = $mcp.mcpServers.$PluginName
    $serverProperties = @($mcpServer.PSObject.Properties.Name)
    $expectedServerProperties = @("command", "args", "cwd")
    if ($mcpServer -isnot [System.Management.Automation.PSCustomObject] -or
        $serverProperties.Count -ne $expectedServerProperties.Count -or
        @($expectedServerProperties | Where-Object { -not ($serverProperties -ccontains $_) }).Count -ne 0) {
        throw "插件 MCP 服务只能包含 command、args 和 cwd。"
    }
    $mcpArguments = @($mcpServer.args)
    $expectedMcpArguments = @(
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        "./scripts/start-mcp.ps1"
    )
    $mcpArgumentsMatch = $mcpArguments.Count -eq $expectedMcpArguments.Count
    if ($mcpArgumentsMatch) {
        for ($index = 0; $index -lt $expectedMcpArguments.Count; $index++) {
            if ([string]$mcpArguments[$index] -cne $expectedMcpArguments[$index]) {
                $mcpArgumentsMatch = $false
                break
            }
        }
    }
    if ([string]$mcpServer.command -cne "powershell.exe" -or
        [string]$mcpServer.cwd -cne "." -or
        $mcpServer.args -isnot [System.Array] -or
        -not $mcpArgumentsMatch) {
        throw "插件 MCP 启动声明不完整，可能污染 stdio 协议或越过插件根目录。"
    }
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
        throw "固定 venv 仍有 Python 进程运行，已拒绝替换运行时。"
    }
}

function Stop-InstalledCompanion {
    if (-not (Test-Path -LiteralPath $CompanionAuthPath -PathType Leaf)) {
        return
    }
    if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        throw "检测到 companion 认证态，但固定 venv 不可用，已拒绝更新。"
    }
    $stopOutput = & $VenvPython -m xianyu_shopping_assistant.companion_client stop --confirm 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "companion 无法安全停止：$stopOutput"
    }
    Write-Host "[维护] $stopOutput"
}

function Assert-LifecycleIdle {
    Assert-NoFixedRuntimeProcess
    if (Test-Path -LiteralPath $DatabasePath -PathType Leaf) {
        & $VenvPython -m xianyu_shopping_assistant.doctor --database $DatabasePath --assert-lifecycle-idle
        if ($LASTEXITCODE -ne 0) {
            throw "检测到活动 worker 或未收敛平台操作，已拒绝更新。"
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

function Switch-FixedDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$LivePath,
        [Parameter(Mandatory = $true)][string]$StagePath,
        [Parameter(Mandatory = $true)][string]$BackupPath,
        [Parameter(Mandatory = $true)][ref]$BackupCreated,
        [Parameter(Mandatory = $true)][ref]$NewActivated,
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][ValidateSet("venv_live_to_backup", "plugin_live_to_backup")]
        [string]$LiveToBackupPhase,
        [Parameter(Mandatory = $true)][ValidateSet("venv_stage_to_live", "plugin_stage_to_live")]
        [string]$StageToLivePhase,
        [switch]$RejectReparseTree
    )

    if ($RejectReparseTree) {
        Assert-NoReparseTree -Path $LivePath -Label "待切换现有目录"
        Assert-NoReparseTree -Path $StagePath -Label "待切换暂存目录"
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase $LiveToBackupPhase `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    [System.IO.Directory]::Move($LivePath, $BackupPath)
    $BackupCreated.Value = $true
    if ($RejectReparseTree) {
        Assert-NoReparseTree -Path $StagePath -Label "待启用暂存目录"
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase $StageToLivePhase `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    [System.IO.Directory]::Move($StagePath, $LivePath)
    $NewActivated.Value = $true
}

function Restore-FixedDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$LivePath,
        [Parameter(Mandatory = $true)][string]$BackupPath,
        [Parameter(Mandatory = $true)][string]$FailedPath,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][bool]$NewActivated,
        [switch]$RejectReparseTree
    )

    if (-not (Test-Path -LiteralPath $BackupPath -PathType Container)) {
        throw "$Label 回滚备份目录不存在，已保留当前可用目录。"
    }
    if ($RejectReparseTree) {
        Assert-NoReparseTree -Path $BackupPath -Label "$Label 回滚备份"
    }
    $failedVersionMoved = $false
    if ($NewActivated) {
        if (-not (Test-Path -LiteralPath $LivePath -PathType Container)) {
            throw "$Label 新版本目录在回滚前丢失；旧版本备份保留在 $BackupPath。"
        }
        if (Test-Path -LiteralPath $FailedPath) {
            throw "$Label 失败版本隔离目录已存在，未覆盖任何目录：$FailedPath"
        }
        [System.IO.Directory]::Move($LivePath, $FailedPath)
        $failedVersionMoved = $true
    }
    elseif (Test-Path -LiteralPath $LivePath) {
        throw "$Label 切换失败后固定目录被并发创建；旧版本备份保留在 $BackupPath。"
    }
    try {
        [System.IO.Directory]::Move($BackupPath, $LivePath)
    }
    catch {
        if ($failedVersionMoved -and -not (Test-Path -LiteralPath $LivePath)) {
            [System.IO.Directory]::Move($FailedPath, $LivePath)
        }
        throw
    }
    if ($failedVersionMoved) {
        try {
            Remove-SafeDirectory -Path $FailedPath -Root $Root -Label "$Label 失败版本"
        }
        catch {
            Write-Warning "$Label 旧版本已经恢复，但失败版本目录未能清理：$FailedPath"
        }
    }
}

function Assert-UpdateProjectPrerequisites {
    if (-not (Test-Path -LiteralPath $PluginSource -PathType Container)) {
        throw "项目插件源码不存在：$PluginSource"
    }
    Assert-NoReparseTree -Path $PluginSource -Label "项目插件源码"
    foreach ($requiredFile in (
        $InstallScript,
        $PowerShellExe,
        $LockFile,
        $CachebusterHelper,
        $ValidatorHelper,
        $MarketplaceNameHelper,
        $MarketplaceHelperSource
    )) {
        if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
            throw "更新所需文件不存在：$requiredFile"
        }
    }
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
if ($CheckOnly) {
    Assert-NoPendingLifecycleTransaction -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName
}
Assert-SafeFixedPath -Candidate $RuntimeRoot -Root $env:LOCALAPPDATA -Label "运行目录"
Assert-SafeFixedPath -Candidate $LifecycleLockPath -Root $env:LOCALAPPDATA -Label "生命周期锁"
Assert-SafeFixedPath -Candidate $LifecycleDirectory -Root $env:LOCALAPPDATA -Label "生命周期 journal 目录"
Assert-SafeFixedPath -Candidate $PythonExe -Root $env:LOCALAPPDATA -Label "固定 Python"
Assert-SafeFixedPath -Candidate $VenvRoot -Root $env:LOCALAPPDATA -Label "当前 venv"
Assert-SafeFixedPath -Candidate $VenvPython -Root $env:LOCALAPPDATA -Label "venv 解释器"
Assert-SafeFixedPath -Candidate $VenvPythonw -Root $env:LOCALAPPDATA -Label "venv 无窗口解释器"
Assert-SafeFixedPath -Candidate $CompanionAuthPath -Root $env:LOCALAPPDATA -Label "companion 认证态"
Assert-SafeFixedPath -Candidate $DatabasePath -Root $env:LOCALAPPDATA -Label "研究数据库"
Assert-SafeFixedPath -Candidate $PluginTarget -Root $env:USERPROFILE -Label "插件源码目录"
Assert-SafeFixedPath -Candidate $MarketplacePath -Root $env:USERPROFILE -Label "个人 marketplace"

if ($CheckOnly) {
    Assert-UpdateProjectPrerequisites
    $CodexCommandPath = Get-CodexCommandPath
    foreach ($runtimeFile in ($PythonExe, $VenvPython)) {
        if (-not (Test-Path -LiteralPath $runtimeFile -PathType Leaf)) {
            throw "更新运行时文件不存在：$runtimeFile"
        }
    }
    Assert-PythonVersion -Executable $PythonExe
    Assert-PythonVersion -Executable $VenvPython
    $null = Assert-InstalledSource
    & $PowerShellExe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $InstallScript -CheckOnly
    if ($LASTEXITCODE -ne 0) {
        throw "install.ps1 只读前置检查失败。"
    }
    Write-Host "[完成] 更新只读检查通过；未修改运行时、插件源码、marketplace 或 Codex 缓存。"
    exit 0
}

$installedState = $null
$PluginReference = $null
$previousVersion = $null
$marketplaceHash = $null
$token = [guid]::NewGuid().ToString("N")
$venvStage = Join-Path $RuntimeRoot "venv.update-$token"
$venvBackup = Join-Path $RuntimeRoot "venv.backup-$token"
$venvFailed = Join-Path $RuntimeRoot "venv.failed-$token"
$pluginStage = Join-Path $PluginParent ".$PluginName.update-$token"
$pluginBackup = Join-Path $PluginParent ".$PluginName.backup-$token"
$pluginFailed = Join-Path $PluginParent ".$PluginName.failed-$token"
$buildOutput = Join-Path $RuntimeRoot "build\update-$token"
foreach ($runtimePath in ($venvStage, $venvBackup, $venvFailed, $buildOutput)) {
    Assert-SafeFixedPath -Candidate $runtimePath -Root $env:LOCALAPPDATA -Label "运行时更新暂存路径"
}
foreach ($pluginPath in ($pluginStage, $pluginBackup, $pluginFailed)) {
    Assert-SafeFixedPath -Candidate $pluginPath -Root $env:USERPROFILE -Label "插件更新暂存路径"
}

$venvBackupCreated = $false
$venvNewActivated = $false
$pluginBackupCreated = $false
$pluginNewActivated = $false
$codexAddAttempted = $false
$lifecycleJournal = $null
$CodexCommandPath = $null
$maintenanceLock = $null
try {
    $maintenanceLock = Enter-ExclusiveLifecycleLock -Path $LifecycleLockPath
    Stop-InstalledCompanion
    Assert-NoFixedRuntimeProcess
    $pendingLifecycle = Read-LifecycleJournalObject -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName
    if ($null -ne $pendingLifecycle -and [string]$pendingLifecycle.operation_kind -ne "install-venv") {
        $CodexCommandPath = Get-CodexCommandPath
    }
    $recoveredLifecycle = Invoke-LifecycleTransactionRecovery -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName `
        -CodexCommandPath $CodexCommandPath -MarketplacePython $VenvPython `
        -MarketplaceModule "xianyu_shopping_assistant.marketplace"
    if ($null -ne $recoveredLifecycle) {
        Write-Host "[恢复] 已收敛生命周期事务 $($recoveredLifecycle.operation_id)：$($recoveredLifecycle.resolution)"
    }
    Assert-UpdateProjectPrerequisites
    if ([string]::IsNullOrEmpty([string]$CodexCommandPath)) {
        $CodexCommandPath = Get-CodexCommandPath
    }
    foreach ($runtimeFile in ($PythonExe, $VenvPython)) {
        if (-not (Test-Path -LiteralPath $runtimeFile -PathType Leaf)) {
            throw "生命周期恢复后更新运行时文件仍不存在：$runtimeFile"
        }
    }
    Assert-PythonVersion -Executable $PythonExe
    Assert-PythonVersion -Executable $VenvPython
    $recoveryOutput = & $PythonExe $MarketplaceHelperSource recover-orphans 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "遗留 marketplace 事务恢复失败：$recoveryOutput"
    }
    $installedState = Assert-InstalledSource
    Assert-LifecycleIdle
    $installedList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $PluginReference = "$PluginName@$($installedState.MarketplaceName)"
    $installedMatches = @(
        $installedList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($installedMatches.Count -ne 1) {
        throw "Codex 当前未唯一安装 $PluginReference，请先运行 install.ps1。"
    }
    $previousVersion = [string]$installedState.Manifest.version
    Assert-NoReparseTree -Path $VenvRoot -Label "当前 venv"
    $oldVenvMarkerHash = Get-LifecycleFileSha256 -Path (Join-Path $VenvRoot "pyvenv.cfg") `
        -Label "现有 venv pyvenv.cfg"
    $oldPluginManifestHash = Get-LifecycleFileSha256 -Path $ManifestPath -Label "现有插件清单"
    if ([string]$installedMatches[0].version -ne $previousVersion -or
        [string]$installedMatches[0].source.source -ne "local" -or
        -not [System.IO.Path]::GetFullPath([string]$installedMatches[0].source.path).Equals(
            [System.IO.Path]::GetFullPath($PluginTarget),
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
        throw "Codex 缓存版本或源码路径与固定安装目录不一致，已拒绝更新。"
    }
    $marketplaceHash = [string]$installedState.MarketplaceHash
    Invoke-CheckedCommand -FilePath $PythonExe -Arguments @("-m", "venv", $venvStage) -FailureMessage "创建更新 venv 失败"
    $venvStagePython = Join-Path $venvStage "Scripts\python.exe"
    Assert-PythonVersion -Executable $venvStagePython
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-m", "pip", "install", "--disable-pip-version-check", "--require-hashes", "-r", $LockFile
    ) -FailureMessage "更新 venv 的哈希依赖安装失败"
    New-Item -ItemType Directory -Path $buildOutput -Force | Out-Null
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-m", "build", "--wheel", "--no-isolation", "--outdir", $buildOutput, $ProjectRoot
    ) -FailureMessage "更新 wheel 构建失败"
    $wheels = @(Get-ChildItem -LiteralPath $buildOutput -Filter "*.whl" -File)
    if ($wheels.Count -ne 1) {
        throw "更新 wheel 构建产物数量异常：$($wheels.Count)"
    }
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", $wheels[0].FullName
    ) -FailureMessage "更新 wheel 安装失败"
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @("-m", "pip", "check") -FailureMessage "更新 venv 依赖检查失败"
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-c", "import xianyu_shopping_assistant.doctor"
    ) -FailureMessage "更新包导入检查失败"
    Assert-NoReparseTree -Path $venvStage -Label "已验证更新 venv"
    $newVenvMarkerHash = Get-LifecycleFileSha256 -Path (Join-Path $venvStage "pyvenv.cfg") `
        -Label "暂存 venv pyvenv.cfg"

    Assert-NoReparseTree -Path $PluginSource -Label "项目插件源码"
    New-Item -ItemType Directory -Path $pluginStage | Out-Null
    Assert-NoReparseTree -Path $PluginSource -Label "项目插件源码"
    Get-ChildItem -LiteralPath $PluginSource -Force | Copy-Item -Destination $pluginStage -Recurse -Force
    Assert-NoReparseTree -Path $pluginStage -Label "插件更新暂存目录"
    Assert-PluginBundle -PluginRoot $pluginStage
    $stageManifestBefore = Read-JsonObject `
        -Path (Join-Path $pluginStage ".codex-plugin\plugin.json") `
        -Label "暂存插件清单"
    $stageBaseVersion = ([string]$stageManifestBefore.version).Split("+", 2)[0]
    if (-not $stageBaseVersion) {
        throw "暂存插件缺少可更新的基础版本。"
    }
    Assert-NoReparseTree -Path $pluginStage -Label "cachebuster 前插件暂存目录"
    & $venvStagePython $CachebusterHelper $pluginStage
    if ($LASTEXITCODE -ne 0) {
        throw "官方 cachebuster helper 执行失败。"
    }
    Assert-NoReparseTree -Path $pluginStage -Label "cachebuster 后插件暂存目录"
    & $venvStagePython $ValidatorHelper $pluginStage
    if ($LASTEXITCODE -ne 0) {
        throw "cachebuster 后的插件校验失败。"
    }
    Assert-NoReparseTree -Path $pluginStage -Label "校验后插件暂存目录"
    $updatedManifestPath = Join-Path $pluginStage ".codex-plugin\plugin.json"
    $updatedManifest = Read-JsonObject -Path $updatedManifestPath -Label "更新后的插件清单"
    $updatedVersion = [string]$updatedManifest.version
    if ($updatedVersion -eq $previousVersion) {
        Start-Sleep -Seconds 1
        Assert-NoReparseTree -Path $pluginStage -Label "二次 cachebuster 前插件暂存目录"
        & $venvStagePython $CachebusterHelper $pluginStage
        if ($LASTEXITCODE -ne 0) {
            throw "官方 cachebuster helper 无法生成新的版本。"
        }
        Assert-NoReparseTree -Path $pluginStage -Label "二次 cachebuster 后插件暂存目录"
        $updatedManifest = Read-JsonObject -Path $updatedManifestPath -Label "二次更新后的插件清单"
        $updatedVersion = [string]$updatedManifest.version
    }
    if ($updatedVersion -eq $previousVersion -or
        $updatedVersion -notmatch "^$([regex]::Escape($stageBaseVersion))\+codex\.[a-z0-9-]+$") {
        throw "官方 helper 未生成新的单一 Codex cachebuster 版本。"
    }
    $newPluginManifestHash = Get-LifecycleFileSha256 -Path $updatedManifestPath -Label "更新后的插件清单"

    $MarketplaceName = (& $venvStagePython $MarketplaceNameHelper 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $MarketplaceName -ne [string]$installedState.MarketplaceName) {
        throw "官方 marketplace name helper 返回了不一致的名称。"
    }
    $PluginReference = "$PluginName@$MarketplaceName"
    if ((Get-LifecycleFileSha256 -Path $MarketplacePath -Label "更新准备 marketplace") -ne $marketplaceHash) {
        throw "更新准备期间 marketplace 已被其他进程修改，未切换目录。"
    }
    Assert-LifecycleIdle
    $lockedInstalledState = Assert-InstalledSource
    if ([string]$lockedInstalledState.Manifest.version -ne $previousVersion -or
        [string]$lockedInstalledState.MarketplaceName -ne [string]$installedState.MarketplaceName -or
        [string]$lockedInstalledState.MarketplaceHash -ne $marketplaceHash) {
        throw "取得生命周期锁前安装状态已经变化，请重新运行更新。"
    }
    $lockedList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $lockedMatches = @(
        $lockedList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($lockedMatches.Count -ne 1 -or [string]$lockedMatches[0].version -ne $previousVersion -or
        [string]$lockedMatches[0].source.source -ne "local" -or
        -not [System.IO.Path]::GetFullPath([string]$lockedMatches[0].source.path).Equals(
            [System.IO.Path]::GetFullPath($PluginTarget),
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
        throw "取得生命周期锁前 Codex 安装状态已经变化，请重新运行更新。"
    }

    Assert-NoReparseTree -Path $PluginSource -Label "项目插件源码"
    Assert-NoReparseTree -Path $PluginTarget -Label "已安装插件目录"
    Assert-NoReparseTree -Path $pluginStage -Label "插件更新暂存目录"
    Assert-PluginBundle -PluginRoot $pluginStage
    $lifecycleJournal = New-LifecycleTransactionJournal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName `
        -OperationKind "update" -OperationId $token -RuntimeRoot $RuntimeRoot -PluginLive $PluginTarget `
        -VenvHadLive $true -PluginHadLive $true -OldCodexInstalled $true `
        -OldVenvMarkerSha256 $oldVenvMarkerHash -NewVenvMarkerSha256 $newVenvMarkerHash `
        -OldPluginVersion $previousVersion -NewPluginVersion $updatedVersion `
        -OldPluginManifestSha256 $oldPluginManifestHash `
        -NewPluginManifestSha256 $newPluginManifestHash -PluginReference $PluginReference
    Switch-FixedDirectory -LivePath $VenvRoot -StagePath $venvStage -BackupPath $venvBackup `
        -BackupCreated ([ref]$venvBackupCreated) -NewActivated ([ref]$venvNewActivated) `
        -Journal $lifecycleJournal -LiveToBackupPhase "venv_live_to_backup" `
        -StageToLivePhase "venv_stage_to_live"
    Switch-FixedDirectory -LivePath $PluginTarget -StagePath $pluginStage -BackupPath $pluginBackup `
        -BackupCreated ([ref]$pluginBackupCreated) -NewActivated ([ref]$pluginNewActivated) `
        -Journal $lifecycleJournal -LiveToBackupPhase "plugin_live_to_backup" `
        -StageToLivePhase "plugin_stage_to_live" -RejectReparseTree
    $codexAddAttempted = $true
    Set-LifecycleTransactionPhase -Journal $lifecycleJournal -Phase "codex_add_started" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    $addOutput = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
    $addExitCode = $LASTEXITCODE
    $pluginList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $matches = @(
        $pluginList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($matches.Count -ne 1 -or [string]$matches[0].version -ne $updatedVersion -or
        [string]$matches[0].source.source -ne "local" -or
        -not [System.IO.Path]::GetFullPath([string]$matches[0].source.path).Equals(
            [System.IO.Path]::GetFullPath($PluginTarget),
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
        throw "Codex 未报告唯一 cachebuster 版本已安装；add 退出码：$addExitCode；输出：$addOutput"
    }
    if ((Get-LifecycleFileSha256 -Path $MarketplacePath -Label "更新完成 marketplace") -ne $marketplaceHash) {
        throw "Codex 重装期间 marketplace 被并发修改，已拒绝完成更新。"
    }
    Set-LifecycleTransactionPhase -Journal $lifecycleJournal -Phase "codex_add_completed" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    Complete-LifecyclePluginTransaction -Journal $lifecycleJournal `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName -CodexCommandPath $CodexCommandPath `
        -MarketplacePython $VenvPython -MarketplaceModule "xianyu_shopping_assistant.marketplace"
}
catch {
    $updateError = $_.Exception.Message
    $rollbackErrors = New-Object System.Collections.Generic.List[string]
    if ($null -ne $lifecycleJournal) {
        try {
            $null = Invoke-LifecycleTransactionRecovery -LifecycleDirectory $LifecycleDirectory `
                -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName `
                -CodexCommandPath $CodexCommandPath -MarketplacePython $VenvPython `
                -MarketplaceModule "xianyu_shopping_assistant.marketplace" -ForceRollback
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    else {
        if ($pluginBackupCreated) {
            try {
                Restore-FixedDirectory -LivePath $PluginTarget -BackupPath $pluginBackup -FailedPath $pluginFailed `
                    -Root $env:USERPROFILE -Label "插件" -NewActivated $pluginNewActivated -RejectReparseTree
            }
            catch {
                $rollbackErrors.Add($_.Exception.Message) | Out-Null
            }
        }
        if ($venvBackupCreated) {
            try {
                Restore-FixedDirectory -LivePath $VenvRoot -BackupPath $venvBackup -FailedPath $venvFailed `
                    -Root $env:LOCALAPPDATA -Label "venv" -NewActivated $venvNewActivated
            }
            catch {
                $rollbackErrors.Add($_.Exception.Message) | Out-Null
            }
        }
        if ($codexAddAttempted -and $rollbackErrors.Count -eq 0) {
            $restoreOutput = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
            $restoreExitCode = $LASTEXITCODE
            try {
                $restoredList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
                $restoredMatches = @(
                    $restoredList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
                )
                if ($restoredMatches.Count -ne 1 -or
                    [string]$restoredMatches[0].version -ne $previousVersion -or
                    [string]$restoredMatches[0].source.source -ne "local" -or
                    -not [System.IO.Path]::GetFullPath([string]$restoredMatches[0].source.path).Equals(
                        [System.IO.Path]::GetFullPath($PluginTarget),
                        [System.StringComparison]::OrdinalIgnoreCase
                    )) {
                    throw "Codex 未确认旧插件版本和固定源码路径已恢复；add 退出码：$restoreExitCode；输出：$restoreOutput"
                }
            }
            catch {
                $rollbackErrors.Add($_.Exception.Message) | Out-Null
            }
        }
    }
    foreach ($cleanup in @(
        [pscustomobject]@{ Path = $pluginStage; Root = $env:USERPROFILE; Label = "插件暂存目录" },
        [pscustomobject]@{ Path = $venvStage; Root = $env:LOCALAPPDATA; Label = "venv 暂存目录" },
        [pscustomobject]@{ Path = $buildOutput; Root = $env:LOCALAPPDATA; Label = "构建暂存目录" }
    )) {
        try {
            Remove-SafeDirectory -Path $cleanup.Path -Root $cleanup.Root -Label $cleanup.Label
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($rollbackErrors.Count -gt 0) {
        throw "更新失败且回滚不完整：$updateError；$($rollbackErrors -join '；')"
    }
    throw "更新失败，旧 venv、插件源码与 Codex 版本已恢复：$updateError"
}
finally {
    if ($null -ne $maintenanceLock) {
        $maintenanceLock.Dispose()
    }
}

foreach ($cleanup in @(
    [pscustomobject]@{ Path = $pluginBackup; Root = $env:USERPROFILE; Label = "旧插件备份" },
    [pscustomobject]@{ Path = $venvBackup; Root = $env:LOCALAPPDATA; Label = "旧 venv 备份" },
    [pscustomobject]@{ Path = $buildOutput; Root = $env:LOCALAPPDATA; Label = "构建暂存目录" }
)) {
    try {
        Remove-SafeDirectory -Path $cleanup.Path -Root $cleanup.Root -Label $cleanup.Label
    }
    catch {
        Write-Warning "$($cleanup.Label) 未能清理，已保留供人工检查：$($cleanup.Path)"
    }
}

Write-Host "[完成] 闲鱼选品助手已更新。请新建 Codex 任务以加载新的 Skill 和 MCP。"
