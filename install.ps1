[CmdletBinding()]
param(
    [switch]$CheckOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$PluginName = "xianyu-shopping-assistant"
$PythonVersion = "3.12.10"
$PythonInstallerUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe"
$ProjectRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
$PluginSource = Join-Path $ProjectRoot "plugin\xianyu-shopping-assistant"
$LockFile = Join-Path $ProjectRoot "requirements.lock"
$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$PythonHome = Join-Path $RuntimeRoot "python"
$PythonExe = Join-Path $PythonHome "python.exe"
$VenvRoot = Join-Path $RuntimeRoot "venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$PluginParent = Join-Path $env:USERPROFILE "plugins"
$PluginTarget = Join-Path $PluginParent $PluginName
$MarketplaceDirectory = Join-Path (Join-Path $env:USERPROFILE ".agents") "plugins"
$MarketplacePath = Join-Path $MarketplaceDirectory "marketplace.json"

function Write-Check {
    param([Parameter(Mandatory = $true)][string]$Message)

    Write-Host "[检查] $Message"
}

function Get-NormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    return [System.IO.Path]::GetFullPath($Path).TrimEnd("\", "/")
}

function Test-PathWithinRoot {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root
    )

    $normalizedCandidate = Get-NormalizedPath -Path $Candidate
    $normalizedRoot = Get-NormalizedPath -Path $Root
    $separator = [System.IO.Path]::DirectorySeparatorChar
    return $normalizedCandidate.Equals($normalizedRoot, [System.StringComparison]::OrdinalIgnoreCase) -or
        $normalizedCandidate.StartsWith(
            "$normalizedRoot$separator",
            [System.StringComparison]::OrdinalIgnoreCase
        )
}

function Assert-SafeFixedPath {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label
    )

    $normalizedCandidate = Get-NormalizedPath -Path $Candidate
    $normalizedRoot = Get-NormalizedPath -Path $Root
    if (-not (Test-PathWithinRoot -Candidate $normalizedCandidate -Root $normalizedRoot)) {
        throw "$Label 越过了固定目录，已拒绝继续。"
    }

    $current = $normalizedRoot
    $pathsToInspect = @($current)
    if (-not $normalizedCandidate.Equals($normalizedRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        $relative = $normalizedCandidate.Substring($normalizedRoot.Length).TrimStart("\", "/")
        foreach ($segment in $relative.Split(@("\", "/"), [System.StringSplitOptions]::RemoveEmptyEntries)) {
            $current = Join-Path $current $segment
            $pathsToInspect += $current
        }
    }

    foreach ($pathToInspect in $pathsToInspect) {
        if (Test-Path -LiteralPath $pathToInspect) {
            $item = Get-Item -LiteralPath $pathToInspect -Force
            if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "$Label 包含重解析点，已拒绝继续：$pathToInspect"
            }
        }
    }
}

function Get-CodexCommandPath {
    $command = Get-Command codex -ErrorAction Stop | Select-Object -First 1
    $commandPath = if ($command.Source) { $command.Source } elseif ($command.Path) { $command.Path } else { $command.Name }
    $versionOutput = & $commandPath --version 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Codex CLI 版本检查失败：$versionOutput"
    }
    Write-Check "Codex CLI 可用：$versionOutput"
    return $commandPath
}

function Get-ChromeExecutable {
    $candidates = @(
        (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
        (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            Write-Check "Chrome 可用：$candidate"
            return [System.IO.Path]::GetFullPath($candidate)
        }
    }

    $appPathKeys = @(
        "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe",
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe",
        "HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
    )
    foreach ($appPathKey in $appPathKeys) {
        if (Test-Path -LiteralPath $appPathKey) {
            $registered = (Get-ItemProperty -LiteralPath $appPathKey)."(default)"
            if ($registered -and (Test-Path -LiteralPath $registered -PathType Leaf)) {
                Write-Check "Chrome 可用：$registered"
                return [System.IO.Path]::GetFullPath([string]$registered)
            }
        }
    }
    throw "未找到系统 Chrome，请先安装正式版 Google Chrome。"
}

function Test-PythonDownloadEndpoint {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Method Head -Uri $PythonInstallerUrl -TimeoutSec 20
        if ([int]$response.StatusCode -lt 200 -or [int]$response.StatusCode -ge 400) {
            throw "HTTP $([int]$response.StatusCode)"
        }
    }
    catch {
        throw "Python $PythonVersion 官方下载网络检查失败：$($_.Exception.Message)"
    }
    Write-Check "网络可访问 Python $PythonVersion 官方下载端点。"
}

function Assert-PluginBundle {
    param([Parameter(Mandatory = $true)][string]$PluginRoot)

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
    if ([string]$manifest.name -ne $PluginName) {
        throw "插件清单名称与目录不一致。"
    }
    if (-not $manifest.version -or -not $manifest.interface -or -not $manifest.interface.displayName) {
        throw "插件清单缺少版本或 interface.displayName。"
    }
    if (-not $mcp.mcpServers -or -not $mcp.mcpServers.$PluginName) {
        throw "插件 MCP 配置缺少只读服务声明。"
    }
    Write-Check "插件结构与清单有效：$PluginRoot"
}

function Set-ObjectProperty {
    param(
        [Parameter(Mandatory = $true)][psobject]$Object,
        [Parameter(Mandatory = $true)][string]$Name,
        [AllowNull()]$Value
    )

    if ($null -ne $Object.PSObject.Properties[$Name]) {
        $Object.$Name = $Value
    }
    else {
        $Object | Add-Member -MemberType NoteProperty -Name $Name -Value $Value
    }
}

function Publish-AtomicFile {
    param(
        [Parameter(Mandatory = $true)][string]$TemporaryPath,
        [Parameter(Mandatory = $true)][string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $DestinationPath -PathType Leaf)) {
        [System.IO.File]::Move($TemporaryPath, $DestinationPath)
        return
    }

    $directory = Split-Path -Parent $DestinationPath
    $replaceBackupPath = Join-Path $directory (".marketplace-replace.{0}.bak" -f [guid]::NewGuid().ToString("N"))
    Assert-SafeFixedPath -Candidate $replaceBackupPath -Root $env:USERPROFILE -Label "marketplace 原子替换备份"
    $published = $false
    $restored = $false
    try {
        [System.IO.File]::Replace($TemporaryPath, $DestinationPath, $replaceBackupPath, $true)
        $published = $true
    }
    catch {
        if (-not (Test-Path -LiteralPath $DestinationPath) -and
            (Test-Path -LiteralPath $replaceBackupPath -PathType Leaf)) {
            try {
                [System.IO.File]::Move($replaceBackupPath, $DestinationPath)
                $restored = $true
            }
            catch {
                throw "marketplace 原子替换失败且旧文件无法回移；唯一备份保留在 $replaceBackupPath。"
            }
        }
        throw
    }
    finally {
        $destinationExists = Test-Path -LiteralPath $DestinationPath -PathType Leaf
        if (($published -or $restored -or $destinationExists) -and
            (Test-Path -LiteralPath $replaceBackupPath -PathType Leaf)) {
            [System.IO.File]::Delete($replaceBackupPath)
        }
    }
}

function Assert-MarketplaceShape {
    param([Parameter(Mandatory = $true)][object]$Marketplace)

    if ($Marketplace -isnot [System.Management.Automation.PSCustomObject]) {
        throw "个人 marketplace.json 的根必须是 JSON object。"
    }
    if (-not $Marketplace.name -or [string]$Marketplace.name -notmatch "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$") {
        throw "个人 marketplace 的 name 无效。"
    }
    if ($null -ne $Marketplace.PSObject.Properties["interface"] -and $null -ne $Marketplace.interface) {
        if ($Marketplace.interface -isnot [System.Management.Automation.PSCustomObject]) {
            throw "个人 marketplace 的 interface 必须是 JSON object。"
        }
        if ($null -ne $Marketplace.interface.PSObject.Properties["displayName"] -and
            -not ([string]$Marketplace.interface.displayName).Trim()) {
            throw "个人 marketplace 的 interface.displayName 不能为空。"
        }
    }
    if ($null -eq $Marketplace.PSObject.Properties["plugins"] -or $Marketplace.plugins -isnot [System.Array]) {
        throw "个人 marketplace 的 plugins 必须是 JSON array。"
    }

    $allowedInstallPolicies = @("NOT_AVAILABLE", "AVAILABLE", "INSTALLED_BY_DEFAULT")
    $allowedAuthenticationPolicies = @("ON_INSTALL", "ON_USE")
    foreach ($entry in $Marketplace.plugins) {
        if ($entry -isnot [System.Management.Automation.PSCustomObject] -or -not $entry.name) {
            throw "个人 marketplace 的每个插件条目都必须是带 name 的 JSON object。"
        }
        if ($entry.source -isnot [System.Management.Automation.PSCustomObject] -or -not $entry.source.source) {
            throw "marketplace 插件条目缺少有效 source。"
        }
        if ($entry.policy -isnot [System.Management.Automation.PSCustomObject] -or
            $allowedInstallPolicies -notcontains [string]$entry.policy.installation -or
            $allowedAuthenticationPolicies -notcontains [string]$entry.policy.authentication) {
            throw "marketplace 插件条目缺少有效 policy。"
        }
        if (-not ([string]$entry.category).Trim()) {
            throw "marketplace 插件条目缺少 category。"
        }
    }
}

function Read-PersonalMarketplace {
    try {
        $marketplace = Get-Content -Raw -Encoding UTF8 -LiteralPath $MarketplacePath | ConvertFrom-Json
    }
    catch {
        throw "个人 marketplace.json 无法解析，未进行覆盖：$($_.Exception.Message)"
    }
    Assert-MarketplaceShape -Marketplace $marketplace
    return $marketplace
}

function Assert-CompatiblePluginEntry {
    param([Parameter(Mandatory = $true)][psobject]$Marketplace)

    $matches = @($Marketplace.plugins | Where-Object { $_.name -eq $PluginName })
    if ($matches.Count -gt 1) {
        throw "个人 marketplace 中存在重复的 $PluginName 条目，已拒绝修改。"
    }
    if ($matches.Count -eq 1) {
        $expectedSourcePath = "./plugins/xianyu-shopping-assistant"
        $entry = $matches[0]
        if ([string]$entry.source.source -ne "local" -or [string]$entry.source.path -ne $expectedSourcePath) {
            throw "同名插件已指向其他来源，已拒绝覆盖。"
        }
    }
}

function Write-AtomicUtf8Json {
    param(
        [Parameter(Mandatory = $true)][psobject]$Value,
        [Parameter(Mandatory = $true)][string]$Path
    )

    $directory = Split-Path -Parent $Path
    $temporaryPath = Join-Path $directory (".marketplace.{0}.tmp" -f [guid]::NewGuid().ToString("N"))
    Assert-SafeFixedPath -Candidate $temporaryPath -Root $env:USERPROFILE -Label "marketplace 临时文件"
    Assert-MarketplaceShape -Marketplace $Value
    $json = $Value | ConvertTo-Json -Depth 100
    $encoding = [System.Text.UTF8Encoding]::new($false)
    try {
        $bytes = $encoding.GetBytes("$json`n")
        $stream = [System.IO.File]::Open(
            $temporaryPath,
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
        $roundTrip = Get-Content -Raw -Encoding UTF8 -LiteralPath $temporaryPath | ConvertFrom-Json
        Assert-MarketplaceShape -Marketplace $roundTrip
        Publish-AtomicFile -TemporaryPath $temporaryPath -DestinationPath $Path
    }
    finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            [System.IO.File]::Delete($temporaryPath)
        }
    }
}

function Write-AtomicBytes {
    param(
        [Parameter(Mandatory = $true)][byte[]]$Bytes,
        [Parameter(Mandatory = $true)][string]$Path
    )

    $directory = Split-Path -Parent $Path
    $temporaryPath = Join-Path $directory (".marketplace-restore.{0}.tmp" -f [guid]::NewGuid().ToString("N"))
    Assert-SafeFixedPath -Candidate $temporaryPath -Root $env:USERPROFILE -Label "marketplace 恢复临时文件"
    try {
        $stream = [System.IO.File]::Open(
            $temporaryPath,
            [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::None
        )
        try {
            $stream.Write($Bytes, 0, $Bytes.Length)
            $stream.Flush($true)
        }
        finally {
            $stream.Dispose()
        }
        Publish-AtomicFile -TemporaryPath $temporaryPath -DestinationPath $Path
    }
    finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            [System.IO.File]::Delete($temporaryPath)
        }
    }
}

function Get-MarketplaceBackup {
    if (Test-Path -LiteralPath $MarketplacePath -PathType Leaf) {
        return [pscustomobject]@{
            Existed = $true
            Bytes = [System.IO.File]::ReadAllBytes($MarketplacePath)
        }
    }
    return [pscustomobject]@{
        Existed = $false
        Bytes = [byte[]]@()
    }
}

function Restore-Marketplace {
    param([Parameter(Mandatory = $true)][psobject]$State)

    if ([bool]$State.Existed) {
        Write-AtomicBytes -Bytes ([byte[]]$State.Bytes) -Path $MarketplacePath
    }
    elseif (Test-Path -LiteralPath $MarketplacePath -PathType Leaf) {
        [System.IO.File]::Delete($MarketplacePath)
    }
}

function Merge-PersonalMarketplace {
    if (Test-Path -LiteralPath $MarketplacePath -PathType Leaf) {
        $marketplace = Read-PersonalMarketplace
        Assert-CompatiblePluginEntry -Marketplace $marketplace
    }
    else {
        $marketplace = [pscustomobject][ordered]@{
            name = "personal"
            interface = [pscustomobject][ordered]@{ displayName = "Personal" }
            plugins = @()
        }
    }

    if ($null -eq $marketplace.PSObject.Properties["interface"] -or $null -eq $marketplace.interface) {
        Set-ObjectProperty -Object $marketplace -Name "interface" -Value ([pscustomobject][ordered]@{ displayName = "Personal" })
    }
    elseif ($null -eq $marketplace.interface.PSObject.Properties["displayName"] -or -not $marketplace.interface.displayName) {
        Set-ObjectProperty -Object $marketplace.interface -Name "displayName" -Value "Personal"
    }

    $plugins = @($marketplace.plugins)
    $matches = @($plugins | Where-Object { $null -ne $_ -and $_.name -eq $PluginName })

    $expectedSourcePath = "./plugins/xianyu-shopping-assistant"
    if ($matches.Count -eq 1) {
        Write-Check "个人 marketplace 已包含来源一致的插件条目，保留用户现有 policy 和 category。"
    }
    else {
        $plugins += [pscustomobject][ordered]@{
            name = $PluginName
            source = [pscustomobject][ordered]@{
                source = "local"
                path = $expectedSourcePath
            }
            policy = [pscustomobject][ordered]@{
                installation = "AVAILABLE"
                authentication = "ON_INSTALL"
            }
            category = "Productivity"
        }
        Set-ObjectProperty -Object $marketplace -Name "plugins" -Value $plugins
    }

    $MarketplaceName = [string]$marketplace.name
    Write-AtomicUtf8Json -Value $marketplace -Path $MarketplacePath
    return $MarketplaceName
}

function Assert-PythonInstallerSignature {
    param([Parameter(Mandatory = $true)][string]$InstallerPath)

    $signature = Get-AuthenticodeSignature -LiteralPath $InstallerPath
    if ($signature.Status -ne "Valid") {
        throw "Python 安装器 Authenticode 签名无效：$($signature.Status)"
    }
    if (-not $signature.SignerCertificate -or
        $signature.SignerCertificate.Subject -notmatch "Python Software Foundation") {
        throw "Python 安装器签名者不是 Python Software Foundation。"
    }
    Write-Check "Python 安装器签名有效且签名者正确。"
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

    $actualVersion = & $Executable -c "import platform; print(platform.python_version())"
    if ($LASTEXITCODE -ne 0 -or [string]$actualVersion -ne $PythonVersion) {
        throw "隔离 Python 版本不正确，期望 $PythonVersion，实际 $actualVersion。"
    }
}

function Save-PythonRegistration {
    param([Parameter(Mandatory = $true)][string]$BackupPath)

    $versionKey = "HKCU:\Software\Python\PythonCore\3.12"
    if (-not (Test-Path -LiteralPath $versionKey)) {
        return $false
    }
    & reg.exe export "HKCU\Software\Python\PythonCore\3.12" $BackupPath /y | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $BackupPath -PathType Leaf)) {
        throw "无法备份现有 Python 3.12 用户注册，已拒绝安装。"
    }
    return $true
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
    $registeredFullPath = [System.IO.Path]::GetFullPath([string]$registeredPath).TrimEnd("\")
    $pythonHomeFullPath = [System.IO.Path]::GetFullPath($PythonHome).TrimEnd("\")
    if ($registeredFullPath.Equals($pythonHomeFullPath, [System.StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $versionKey -Recurse -Force
        Write-Check "已移除本应用 Python 的 py launcher 注册。"
    }
}

function Restore-PythonRegistration {
    param(
        [Parameter(Mandatory = $true)][bool]$Existed,
        [Parameter(Mandatory = $true)][string]$BackupPath
    )

    $versionKey = "HKCU:\Software\Python\PythonCore\3.12"
    if ($Existed) {
        if (Test-Path -LiteralPath $versionKey) {
            Remove-Item -LiteralPath $versionKey -Recurse -Force
        }
        & reg.exe import $BackupPath | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "恢复原有 Python 3.12 用户注册失败；备份保留在 $BackupPath。"
        }
    }
    else {
        Remove-OwnedPythonRegistration
    }
    if (Test-Path -LiteralPath $BackupPath -PathType Leaf) {
        [System.IO.File]::Delete($BackupPath)
    }
}

function Install-PluginFiles {
    New-Item -ItemType Directory -Path $PluginParent -Force | Out-Null
    $stagePath = Join-Path $PluginParent (".$PluginName.install-{0}" -f [guid]::NewGuid().ToString("N"))
    $backupPath = Join-Path $PluginParent (".$PluginName.backup-{0}" -f [guid]::NewGuid().ToString("N"))
    $hadExistingPlugin = Test-Path -LiteralPath $PluginTarget -PathType Container
    Assert-SafeFixedPath -Candidate $stagePath -Root $env:USERPROFILE -Label "插件暂存目录"
    Assert-SafeFixedPath -Candidate $backupPath -Root $env:USERPROFILE -Label "插件备份目录"

    New-Item -ItemType Directory -Path $stagePath | Out-Null
    try {
        Get-ChildItem -LiteralPath $PluginSource -Force | Copy-Item -Destination $stagePath -Recurse -Force
        Assert-PluginBundle -PluginRoot $stagePath
        if ($hadExistingPlugin) {
            Assert-SafeFixedPath -Candidate $PluginTarget -Root $env:USERPROFILE -Label "插件安装目录"
            Move-Item -LiteralPath $PluginTarget -Destination $backupPath
        }
        try {
            Move-Item -LiteralPath $stagePath -Destination $PluginTarget
            Assert-PluginBundle -PluginRoot $PluginTarget
        }
        catch {
            if (Test-Path -LiteralPath $PluginTarget -PathType Container) {
                [System.IO.Directory]::Delete($PluginTarget, $true)
            }
            if (Test-Path -LiteralPath $backupPath -PathType Container) {
                Move-Item -LiteralPath $backupPath -Destination $PluginTarget
            }
            throw
        }
        return [pscustomobject]@{
            HadExistingPlugin = $hadExistingPlugin
            BackupPath = $backupPath
        }
    }
    finally {
        if (Test-Path -LiteralPath $stagePath -PathType Container) {
            [System.IO.Directory]::Delete($stagePath, $true)
        }
    }
}

function Complete-PluginFileInstall {
    param([Parameter(Mandatory = $true)][psobject]$State)

    $backupPath = [string]$State.BackupPath
    if (Test-Path -LiteralPath $backupPath -PathType Container) {
        [System.IO.Directory]::Delete($backupPath, $true)
    }
}

function Restore-PluginFiles {
    param([Parameter(Mandatory = $true)][psobject]$State)

    $backupPath = [string]$State.BackupPath
    if (Test-Path -LiteralPath $PluginTarget -PathType Container) {
        [System.IO.Directory]::Delete($PluginTarget, $true)
    }
    if ([bool]$State.HadExistingPlugin) {
        if (-not (Test-Path -LiteralPath $backupPath -PathType Container)) {
            throw "插件备份目录不存在，无法完成回滚。"
        }
        Move-Item -LiteralPath $backupPath -Destination $PluginTarget
        Assert-PluginBundle -PluginRoot $PluginTarget
    }
}

function Get-CodexPluginList {
    param([Parameter(Mandatory = $true)][string]$CodexCommandPath)

    $output = & $CodexCommandPath "plugin" "list" "--json" 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Codex 插件列表验证失败：$output"
    }
    try {
        return ($output | Out-String) | ConvertFrom-Json
    }
    catch {
        throw "Codex 插件列表不是有效 JSON：$($_.Exception.Message)"
    }
}

if (-not $env:LOCALAPPDATA -or -not [System.IO.Path]::IsPathRooted($env:LOCALAPPDATA)) {
    throw "LOCALAPPDATA 缺失或不是绝对路径。"
}
if (-not $env:USERPROFILE -or -not [System.IO.Path]::IsPathRooted($env:USERPROFILE)) {
    throw "USERPROFILE 缺失或不是绝对路径。"
}

Assert-SafeFixedPath -Candidate $RuntimeRoot -Root $env:LOCALAPPDATA -Label "运行目录"
Assert-SafeFixedPath -Candidate $PythonHome -Root $env:LOCALAPPDATA -Label "Python 安装目录"
Assert-SafeFixedPath -Candidate $PythonExe -Root $env:LOCALAPPDATA -Label "Python 解释器"
Assert-SafeFixedPath -Candidate $VenvRoot -Root $env:LOCALAPPDATA -Label "venv 目录"
Assert-SafeFixedPath -Candidate $VenvPython -Root $env:LOCALAPPDATA -Label "venv 解释器"
Assert-SafeFixedPath -Candidate $PluginTarget -Root $env:USERPROFILE -Label "插件安装目录"
Assert-SafeFixedPath -Candidate $MarketplacePath -Root $env:USERPROFILE -Label "个人 marketplace"
if (-not (Test-Path -LiteralPath $LockFile -PathType Leaf)) {
    throw "项目缺少 requirements.lock。"
}
$lockContent = Get-Content -Raw -Encoding UTF8 -LiteralPath $LockFile
if ($lockContent -notmatch "--hash=sha256:") {
    throw "requirements.lock 未包含依赖哈希。"
}
Assert-PluginBundle -PluginRoot $PluginSource
if (Test-Path -LiteralPath $MarketplacePath -PathType Leaf) {
    $existingMarketplace = Read-PersonalMarketplace
    Assert-CompatiblePluginEntry -Marketplace $existingMarketplace
    Write-Check "现有个人 marketplace 结构与同名来源检查通过。"
}
else {
    Write-Check "尚无个人 marketplace，实际安装时将创建 personal 清单。"
}
$CodexCommandPath = Get-CodexCommandPath
$ChromeExecutable = Get-ChromeExecutable
Test-PythonDownloadEndpoint

if ($CheckOnly) {
    Write-Host "[完成] 只读检查通过；未下载、未创建目录、未修改 marketplace，也未安装插件。"
    Write-Host "[信息] 实际安装将使用 Chrome：$ChromeExecutable"
    exit 0
}

New-Item -ItemType Directory -Path $RuntimeRoot -Force | Out-Null
$DownloadDirectory = Join-Path $RuntimeRoot "downloads"
Assert-SafeFixedPath -Candidate $DownloadDirectory -Root $env:LOCALAPPDATA -Label "下载目录"
New-Item -ItemType Directory -Path $DownloadDirectory -Force | Out-Null
$InstallerPath = Join-Path $DownloadDirectory "python-$PythonVersion-amd64.exe"
Assert-SafeFixedPath -Candidate $InstallerPath -Root $env:LOCALAPPDATA -Label "Python 安装器"

if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    if (-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) {
        Write-Host "[安装] 正在下载 Python $PythonVersion 官方安装器。"
        Invoke-WebRequest -UseBasicParsing -Uri $PythonInstallerUrl -OutFile $InstallerPath -TimeoutSec 180
    }
    Assert-PythonInstallerSignature -InstallerPath $InstallerPath
    New-Item -ItemType Directory -Path $PythonHome -Force | Out-Null
    $installerArguments = @(
        "/quiet",
        "InstallAllUsers=0",
        "TargetDir=`"$PythonHome`"",
        "Include_launcher=0",
        "InstallLauncherAllUsers=0",
        "AssociateFiles=0",
        "Shortcuts=0",
        "Include_test=0",
        "Include_doc=0",
        "PrependPath=0",
        "AppendPath=0",
        "CompileAll=0"
    )
    $registrationBackupPath = Join-Path $DownloadDirectory (
        "python-registration-{0}.reg" -f [guid]::NewGuid().ToString("N")
    )
    Assert-SafeFixedPath -Candidate $registrationBackupPath -Root $env:LOCALAPPDATA -Label "Python 注册备份"
    $registrationExisted = Save-PythonRegistration -BackupPath $registrationBackupPath
    try {
        $installerProcess = Start-Process -FilePath $InstallerPath -ArgumentList $installerArguments -Wait -PassThru -WindowStyle Hidden
        if ($installerProcess.ExitCode -ne 0) {
            throw "Python 安装失败，退出码：$($installerProcess.ExitCode)"
        }
        Assert-PythonVersion -Executable $PythonExe
    }
    finally {
        Restore-PythonRegistration -Existed $registrationExisted -BackupPath $registrationBackupPath
    }
}
Assert-PythonVersion -Executable $PythonExe
Remove-OwnedPythonRegistration

if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    if (Test-Path -LiteralPath $VenvRoot) {
        throw "venv 目录已存在但不完整，请先运行 doctor.ps1 检查本地安装。"
    }
    $venvStage = Join-Path $RuntimeRoot ("venv.install-{0}" -f [guid]::NewGuid().ToString("N"))
    $venvStagePython = Join-Path $venvStage "Scripts\python.exe"
    Assert-SafeFixedPath -Candidate $venvStage -Root $env:LOCALAPPDATA -Label "venv 暂存目录"
    try {
        Invoke-CheckedCommand -FilePath $PythonExe -Arguments @("-m", "venv", $venvStage) -FailureMessage "创建隔离 venv 失败"
        Assert-PythonVersion -Executable $venvStagePython
        Move-Item -LiteralPath $venvStage -Destination $VenvRoot
    }
    finally {
        if (Test-Path -LiteralPath $venvStage -PathType Container) {
            [System.IO.Directory]::Delete($venvStage, $true)
        }
    }
}
Assert-PythonVersion -Executable $VenvPython

Write-Host "[安装] 正在按哈希锁文件安装依赖。"
Invoke-CheckedCommand -FilePath $VenvPython -Arguments @(
    "-m", "pip", "install", "--disable-pip-version-check", "--require-hashes", "-r", $LockFile
) -FailureMessage "依赖安装失败"

$BuildOutput = Join-Path $RuntimeRoot ("build\{0}" -f [guid]::NewGuid().ToString("N"))
Assert-SafeFixedPath -Candidate $BuildOutput -Root $env:LOCALAPPDATA -Label "构建目录"
New-Item -ItemType Directory -Path $BuildOutput -Force | Out-Null
Invoke-CheckedCommand -FilePath $VenvPython -Arguments @(
    "-m", "build", "--wheel", "--no-isolation", "--outdir", $BuildOutput, $ProjectRoot
) -FailureMessage "项目 wheel 构建失败"
$wheels = @(Get-ChildItem -LiteralPath $BuildOutput -Filter "*.whl" -File)
if ($wheels.Count -ne 1) {
    throw "wheel 构建产物数量异常：$($wheels.Count)"
}
Invoke-CheckedCommand -FilePath $VenvPython -Arguments @(
    "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", "--force-reinstall", $wheels[0].FullName
) -FailureMessage "项目 wheel 安装失败"

$marketplaceBackup = Get-MarketplaceBackup
$pluginFileState = $null
$PluginReference = $null
$pluginWasInstalled = $false
$codexAddAttempted = $false
try {
    $pluginFileState = Install-PluginFiles
    New-Item -ItemType Directory -Path $MarketplaceDirectory -Force | Out-Null
    $MarketplaceName = Merge-PersonalMarketplace
    $PluginReference = "$PluginName@$MarketplaceName"

    $pluginListBefore = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $pluginWasInstalled = @(
        $pluginListBefore.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    ).Count -eq 1
    Assert-PluginBundle -PluginRoot $PluginTarget
    $codexAddAttempted = $true
    & $CodexCommandPath "plugin" "add" $PluginReference
    if ($LASTEXITCODE -ne 0) {
        throw "Codex 插件安装失败，退出码：$LASTEXITCODE"
    }
    $pluginList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $installedMatches = @(
        $pluginList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($installedMatches.Count -ne 1) {
        throw "Codex 未报告插件已安装：$PluginReference"
    }
    Complete-PluginFileInstall -State $pluginFileState
}
catch {
    $installationError = $_.Exception.Message
    $rollbackErrors = New-Object System.Collections.Generic.List[string]

    if ($codexAddAttempted -and $PluginReference -and -not $pluginWasInstalled) {
        try {
            $currentList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
            $partialInstall = @(
                $currentList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
            ).Count -eq 1
            if ($partialInstall) {
                $removeOutput = & $CodexCommandPath "plugin" "remove" $PluginReference "--json" 2>&1
                if ($LASTEXITCODE -ne 0) {
                    throw "Codex 部分安装清理失败：$removeOutput"
                }
            }
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($null -ne $pluginFileState) {
        try {
            Restore-PluginFiles -State $pluginFileState
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    try {
        Restore-Marketplace -State $marketplaceBackup
    }
    catch {
        $rollbackErrors.Add($_.Exception.Message) | Out-Null
    }
    if ($codexAddAttempted -and $PluginReference -and $pluginWasInstalled -and $rollbackErrors.Count -eq 0) {
        $restoreOutput = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
        if ($LASTEXITCODE -ne 0) {
            $rollbackErrors.Add("恢复原 Codex 插件失败：$restoreOutput") | Out-Null
        }
    }

    if ($rollbackErrors.Count -gt 0) {
        throw "安装失败且回滚不完整：$installationError；$($rollbackErrors -join '；')"
    }
    throw "安装失败，插件与 marketplace 已回滚：$installationError"
}

Write-Host "[完成] 闲鱼选品助手已安装。请新建 Codex 任务后再开始首次登录与研究。"
