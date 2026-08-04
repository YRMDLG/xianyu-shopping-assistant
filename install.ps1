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
$PythonComponentBaseUrl = "https://www.python.org/ftp/python/$PythonVersion/amd64"
$PythonComponents = [ordered]@{
    "core" = "0075FE3C252B2AF487443A7FBF666C8055E2D111CE7A75DE7DF0A5D45EFB8794"
    "exe" = "64BEF9BFC893CCE8C697020FD4564A4E62C7F06E8F4B8AC3C5DFEC37BDC56458"
    "lib" = "699B862A3A0330114F8DDAE9B92E394B4EE93341BA90E19710982CAE62CD4079"
}
$ProjectRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
$PluginSource = Join-Path $ProjectRoot "plugin\xianyu-shopping-assistant"
$LockFile = Join-Path $ProjectRoot "requirements.lock"
$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$LifecycleLockPath = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle.lock"
$LifecycleDirectory = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant.lifecycle"
$LifecycleHelper = Join-Path $ProjectRoot "scripts\lifecycle_transaction.ps1"
$PythonHome = Join-Path $RuntimeRoot "python"
$PythonExe = Join-Path $PythonHome "python.exe"
$VenvRoot = Join-Path $RuntimeRoot "venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$VenvPythonw = Join-Path $VenvRoot "Scripts\pythonw.exe"
$CompanionAuthPath = Join-Path $RuntimeRoot "data\companion-auth.dpapi"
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
                throw "$Label 路径包含重解析点，已拒绝安装：$pathComponent"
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
            throw "$Label 包含重解析点，已拒绝安装：$current"
        }
        if ($item.PSIsContainer) {
            foreach ($child in Get-ChildItem -LiteralPath $current -Force) {
                $pending.Push($child.FullName)
            }
        }
    }
}

function Get-InstallFileSha256 {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "$Label 不是可读取的普通文件：$Path"
    }
    Assert-NoReparseTree -Path $Path -Label $Label
    $stream = $null
    $sha256 = $null
    try {
        $stream = [System.IO.File]::Open(
            $Path,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::Read
        )
        $sha256 = [System.Security.Cryptography.SHA256]::Create()
        $hashBytes = $sha256.ComputeHash($stream)
        $hex = [System.BitConverter]::ToString($hashBytes)
        return $hex.Replace("-", "").ToLowerInvariant()
    }
    finally {
        if ($null -ne $sha256) {
            $sha256.Dispose()
        }
        if ($null -ne $stream) {
            $stream.Dispose()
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
        $downloadUrls = @($PythonInstallerUrl)
        foreach ($componentName in $PythonComponents.Keys) {
            $downloadUrls += "$PythonComponentBaseUrl/$componentName.msi"
        }
        foreach ($downloadUrl in $downloadUrls) {
            $response = Invoke-WebRequest -UseBasicParsing -Method Head -Uri $downloadUrl -TimeoutSec 20
            if ([int]$response.StatusCode -lt 200 -or [int]$response.StatusCode -ge 400) {
                throw "HTTP $([int]$response.StatusCode)：$downloadUrl"
            }
        }
    }
    catch {
        throw "Python $PythonVersion 官方下载网络检查失败：$($_.Exception.Message)"
    }
    Write-Check "网络可访问 Python $PythonVersion 官方下载端点。"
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
    Write-Check "插件结构与清单有效：$PluginRoot"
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

function Merge-PersonalMarketplace {
    param([Parameter(Mandatory = $true)][string]$TransactionId)

    $output = & $VenvPython -m xianyu_shopping_assistant.marketplace merge --transaction-id $TransactionId 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "个人 marketplace 安全合并失败：$output"
    }
    try {
        $result = ($output | Out-String) | ConvertFrom-Json
    }
    catch {
        throw "个人 marketplace helper 返回了无效结果。"
    }
    if (-not $result.name -or [string]$result.sha256 -notmatch "^[a-f0-9]{64}$") {
        throw "个人 marketplace helper 结果缺少名称或哈希。"
    }
    return $result
}

function Complete-MarketplaceTransaction {
    param(
        [Parameter(Mandatory = $true)][string]$TransactionId,
        [Parameter(Mandatory = $true)][string]$ExpectedHash
    )

    for ($attempt = 1; $attempt -le 2; $attempt++) {
        $null = & $VenvPython -m xianyu_shopping_assistant.marketplace commit `
            --transaction-id $TransactionId --expected-sha256 $ExpectedHash 2>$null
        if ($LASTEXITCODE -eq 0) {
            return
        }
    }
    throw "个人 marketplace 事务提交失败，重复确认也未找到已提交收据。"
}

function Recover-MarketplaceTransaction {
    param([Parameter(Mandatory = $true)][string]$TransactionId)

    $null = & $VenvPython -m xianyu_shopping_assistant.marketplace recover `
        --transaction-id $TransactionId 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "个人 marketplace 未知事务无法安全收敛，未覆盖并发变更。"
    }
}

function Assert-PythonInstallerSignature {
    param([Parameter(Mandatory = $true)][string]$InstallerPath)

    Assert-PythonFoundationSignature -ArtifactPath $InstallerPath -ArtifactLabel "Python 安装器"
    Write-Check "Python 安装器签名有效且签名者正确。"
}

function Assert-PythonFoundationSignature {
    param(
        [Parameter(Mandatory = $true)][string]$ArtifactPath,
        [Parameter(Mandatory = $true)][string]$ArtifactLabel
    )

    $signature = Get-AuthenticodeSignature -LiteralPath $ArtifactPath
    if ($signature.Status -ne "Valid") {
        throw "$ArtifactLabel Authenticode 签名无效：$($signature.Status)"
    }
    if (-not $signature.SignerCertificate -or
        $signature.SignerCertificate.Subject -notmatch "Python Software Foundation") {
        throw "$ArtifactLabel 签名者不是 Python Software Foundation。"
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

    $actualVersion = & $Executable -c "import platform; print(platform.python_version())"
    if ($LASTEXITCODE -ne 0 -or [string]$actualVersion -ne $PythonVersion) {
        throw "隔离 Python 版本不正确，期望 $PythonVersion，实际 $actualVersion。"
    }
}

function Stop-InstalledCompanion {
    if (-not (Test-Path -LiteralPath $CompanionAuthPath -PathType Leaf)) {
        return
    }
    if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        throw "检测到 companion 认证态，但固定 venv 不可用，已拒绝替换运行时。"
    }
    $stopOutput = & $VenvPython -m xianyu_shopping_assistant.companion_client stop --confirm 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "companion 无法安全停止：$stopOutput"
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
        throw "固定 venv 仍有 Python 进程运行，已拒绝替换运行时。"
    }
}

function Install-IsolatedPython {
    param(
        [Parameter(Mandatory = $true)][string]$DownloadDirectory,
        [Parameter(Mandatory = $true)][string]$TargetDirectory
    )

    $componentDirectory = Join-Path $DownloadDirectory "python-$PythonVersion-components"
    Assert-SafeFixedPath -Candidate $componentDirectory -Root $env:LOCALAPPDATA -Label "Python 组件目录"
    New-Item -ItemType Directory -Path $componentDirectory -Force | Out-Null
    foreach ($component in $PythonComponents.GetEnumerator()) {
        $componentName = [string]$component.Key
        $expectedHash = [string]$component.Value
        $componentPath = Join-Path $componentDirectory "$componentName.msi"
        Assert-SafeFixedPath -Candidate $componentPath -Root $env:LOCALAPPDATA -Label "Python 组件"
        if (-not (Test-Path -LiteralPath $componentPath -PathType Leaf)) {
            $temporaryDownload = "$componentPath.download-$([guid]::NewGuid().ToString("N")).tmp"
            Assert-SafeFixedPath -Candidate $temporaryDownload -Root $env:LOCALAPPDATA -Label "Python 组件下载"
            try {
                Invoke-WebRequest -UseBasicParsing -Uri "$PythonComponentBaseUrl/$componentName.msi" `
                    -OutFile $temporaryDownload -TimeoutSec 180
                Assert-PythonFoundationSignature -ArtifactPath $temporaryDownload `
                    -ArtifactLabel "Python $componentName 组件"
                $temporaryHash = Get-InstallFileSha256 -Path $temporaryDownload `
                    -Label "Python $componentName 临时组件"
                if (-not $temporaryHash.Equals($expectedHash, [System.StringComparison]::OrdinalIgnoreCase)) {
                    throw "Python $componentName 组件 SHA-256 不匹配。"
                }
                Move-Item -LiteralPath $temporaryDownload -Destination $componentPath
            }
            finally {
                if (Test-Path -LiteralPath $temporaryDownload -PathType Leaf) {
                    [System.IO.File]::Delete($temporaryDownload)
                }
            }
        }
        Assert-PythonFoundationSignature -ArtifactPath $componentPath `
            -ArtifactLabel "Python $componentName 组件"
        $actualHash = Get-InstallFileSha256 -Path $componentPath -Label "Python $componentName 组件"
        if (-not $actualHash.Equals($expectedHash, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Python $componentName 组件 SHA-256 不匹配。"
        }
    }

    $pythonStage = Join-Path $RuntimeRoot ("python.install-{0}" -f [guid]::NewGuid().ToString("N"))
    Assert-SafeFixedPath -Candidate $pythonStage -Root $env:LOCALAPPDATA -Label "Python 暂存目录"
    New-Item -ItemType Directory -Path $pythonStage | Out-Null
    try {
        foreach ($componentName in $PythonComponents.Keys) {
            $componentPath = Join-Path $componentDirectory "$componentName.msi"
            $msiArguments = @(
                "/a",
                "`"$componentPath`"",
                "TARGETDIR=`"$pythonStage`"",
                "/qn",
                "/norestart"
            )
            $msiProcess = Start-Process -FilePath "$env:WINDIR\System32\msiexec.exe" `
                -ArgumentList $msiArguments -Wait -PassThru -WindowStyle Hidden
            if ($msiProcess.ExitCode -ne 0) {
                throw "Python $componentName 组件展开失败，退出码：$($msiProcess.ExitCode)"
            }
        }
        foreach ($componentName in $PythonComponents.Keys) {
            $administrativePackage = Join-Path $pythonStage "$componentName.msi"
            if (Test-Path -LiteralPath $administrativePackage -PathType Leaf) {
                [System.IO.File]::Delete($administrativePackage)
            }
        }
        $stagePython = Join-Path $pythonStage "python.exe"
        foreach ($requiredPath in @(
            $stagePython,
            (Join-Path $pythonStage "python312.dll"),
            (Join-Path $pythonStage "Lib\venv"),
            (Join-Path $pythonStage "Lib\ensurepip")
        )) {
            if (-not (Test-Path -LiteralPath $requiredPath)) {
                throw "Python 行政映像缺少必需文件：$requiredPath"
            }
        }
        Assert-PythonVersion -Executable $stagePython
        if (Test-Path -LiteralPath $TargetDirectory) {
            if (-not (Test-Path -LiteralPath $TargetDirectory -PathType Container) -or
                @(Get-ChildItem -Force -LiteralPath $TargetDirectory).Count -ne 0) {
                throw "Python 目录已存在但不完整，请先运行 doctor.ps1 检查本地安装。"
            }
            [System.IO.Directory]::Delete($TargetDirectory, $false)
        }
        Move-Item -LiteralPath $pythonStage -Destination $TargetDirectory
    }
    finally {
        if (Test-Path -LiteralPath $pythonStage -PathType Container) {
            Assert-SafeFixedPath -Candidate $pythonStage -Root $RuntimeRoot -Label "Python 暂存清理目录"
            [System.IO.Directory]::Delete($pythonStage, $true)
        }
    }
}

function Install-PluginFiles {
    param(
        [Parameter(Mandatory = $true)][ref]$State,
        [Parameter(Mandatory = $true)][psobject]$Journal
    )

    New-Item -ItemType Directory -Path $PluginParent -Force | Out-Null
    $stagePath = [string]$Journal.plugin_stage
    $backupPath = [string]$Journal.plugin_backup
    $failedPath = [string]$Journal.plugin_failed
    $hadExistingPlugin = Test-Path -LiteralPath $PluginTarget -PathType Container
    if ($hadExistingPlugin -ne [bool]$Journal.plugin_had_live) {
        throw "插件 live 状态与已发布 lifecycle journal 不一致。"
    }
    Assert-SafeFixedPath -Candidate $stagePath -Root $env:USERPROFILE -Label "插件暂存目录"
    Assert-SafeFixedPath -Candidate $backupPath -Root $env:USERPROFILE -Label "插件备份目录"
    Assert-SafeFixedPath -Candidate $failedPath -Root $env:USERPROFILE -Label "插件失败版本目录"
    $installState = [pscustomobject]@{
        HadExistingPlugin = $hadExistingPlugin
        BackupPath = $backupPath
        FailedPath = $failedPath
        BackupCreated = $false
        NewActivated = $false
    }
    $State.Value = $installState

    Assert-NoReparseTree -Path $PluginSource -Label "插件源码"
    New-Item -ItemType Directory -Path $stagePath | Out-Null
    try {
        Assert-NoReparseTree -Path $PluginSource -Label "插件源码"
        Get-ChildItem -LiteralPath $PluginSource -Force | Copy-Item -Destination $stagePath -Recurse -Force
        Assert-NoReparseTree -Path $stagePath -Label "插件暂存目录"
        Assert-PluginBundle -PluginRoot $stagePath
        if ($hadExistingPlugin) {
            Assert-SafeFixedPath -Candidate $PluginTarget -Root $env:USERPROFILE -Label "插件安装目录"
            Assert-NoReparseTree -Path $PluginSource -Label "插件源码"
            Assert-NoReparseTree -Path $stagePath -Label "插件暂存目录"
            Assert-NoReparseTree -Path $PluginTarget -Label "现有插件目录"
            Set-LifecycleTransactionPhase -Journal $Journal -Phase "plugin_live_to_backup" `
                -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
                -UserProfile $env:USERPROFILE -PluginName $PluginName
            [System.IO.Directory]::Move($PluginTarget, $backupPath)
            $installState.BackupCreated = $true
        }
        Assert-NoReparseTree -Path $PluginSource -Label "插件源码"
        Assert-NoReparseTree -Path $stagePath -Label "插件暂存目录"
        Set-LifecycleTransactionPhase -Journal $Journal -Phase "plugin_stage_to_live" `
            -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
            -UserProfile $env:USERPROFILE -PluginName $PluginName
        [System.IO.Directory]::Move($stagePath, $PluginTarget)
        $installState.NewActivated = $true
        Assert-PluginBundle -PluginRoot $PluginTarget
    }
    finally {
        if (Test-Path -LiteralPath $stagePath -PathType Container) {
            try {
                Assert-NoReparseTree -Path $stagePath -Label "插件暂存清理目录"
                [System.IO.Directory]::Delete($stagePath, $true)
            }
            catch {
                Write-Warning "插件暂存目录未能清理，已保留供人工检查：$stagePath"
            }
        }
    }
}

function Complete-PluginFileInstall {
    param([Parameter(Mandatory = $true)][psobject]$State)

    $backupPath = [string]$State.BackupPath
    if (Test-Path -LiteralPath $backupPath -PathType Container) {
        try {
            Assert-NoReparseTree -Path $backupPath -Label "旧插件备份"
            [System.IO.Directory]::Delete($backupPath, $true)
        }
        catch {
            Write-Warning "插件已经安装，但旧源码备份未能清理：$backupPath"
        }
    }
}

function Restore-PluginFiles {
    param([Parameter(Mandatory = $true)][psobject]$State)

    $backupPath = [string]$State.BackupPath
    $failedPath = [string]$State.FailedPath
    if ([bool]$State.HadExistingPlugin -and [bool]$State.BackupCreated) {
        if (-not (Test-Path -LiteralPath $backupPath -PathType Container)) {
            throw "插件备份目录不存在，已保留当前可用插件目录。"
        }
        Assert-NoReparseTree -Path $backupPath -Label "插件回滚备份"
        Assert-PluginBundle -PluginRoot $backupPath
    }
    $newVersionMoved = $false
    if ([bool]$State.NewActivated) {
        if (-not (Test-Path -LiteralPath $PluginTarget -PathType Container)) {
            throw "新插件目录在回滚前丢失；旧源码备份保留在 $backupPath。"
        }
        if (Test-Path -LiteralPath $failedPath) {
            throw "插件失败版本隔离目录已存在，未覆盖任何目录：$failedPath"
        }
        [System.IO.Directory]::Move($PluginTarget, $failedPath)
        $newVersionMoved = $true
    }
    elseif ((Test-Path -LiteralPath $PluginTarget) -and [bool]$State.BackupCreated) {
        throw "插件切换失败后固定目录被并发创建；旧源码备份保留在 $backupPath。"
    }
    try {
        if ([bool]$State.HadExistingPlugin -and [bool]$State.BackupCreated) {
            Assert-NoReparseTree -Path $backupPath -Label "插件回滚备份"
            [System.IO.Directory]::Move($backupPath, $PluginTarget)
        }
    }
    catch {
        if ($newVersionMoved -and -not (Test-Path -LiteralPath $PluginTarget)) {
            [System.IO.Directory]::Move($failedPath, $PluginTarget)
        }
        throw
    }
    if ($newVersionMoved -and (Test-Path -LiteralPath $failedPath -PathType Container)) {
        try {
            Assert-NoReparseTree -Path $failedPath -Label "插件失败版本清理目录"
            [System.IO.Directory]::Delete($failedPath, $true)
        }
        catch {
            Write-Warning "插件旧版本已经恢复，但失败版本目录未能清理：$failedPath"
        }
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

function Get-InstallPrerequisiteState {
    param([AllowNull()][string]$ExistingCodexCommandPath)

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
    $codexPath = if ([string]::IsNullOrEmpty($ExistingCodexCommandPath)) {
        Get-CodexCommandPath
    }
    else {
        $ExistingCodexCommandPath
    }
    $chromePath = Get-ChromeExecutable
    Test-PythonDownloadEndpoint
    return [pscustomobject]@{
        CodexCommandPath = $codexPath
        ChromeExecutable = $chromePath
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

Assert-SafeFixedPath -Candidate $RuntimeRoot -Root $env:LOCALAPPDATA -Label "运行目录"
Assert-SafeFixedPath -Candidate $LifecycleLockPath -Root $env:LOCALAPPDATA -Label "生命周期锁"
Assert-SafeFixedPath -Candidate $LifecycleDirectory -Root $env:LOCALAPPDATA -Label "生命周期 journal 目录"
Assert-SafeFixedPath -Candidate $PythonHome -Root $env:LOCALAPPDATA -Label "Python 安装目录"
Assert-SafeFixedPath -Candidate $PythonExe -Root $env:LOCALAPPDATA -Label "Python 解释器"
Assert-SafeFixedPath -Candidate $VenvRoot -Root $env:LOCALAPPDATA -Label "venv 目录"
Assert-SafeFixedPath -Candidate $VenvPython -Root $env:LOCALAPPDATA -Label "venv 解释器"
Assert-SafeFixedPath -Candidate $VenvPythonw -Root $env:LOCALAPPDATA -Label "venv 无窗口解释器"
Assert-SafeFixedPath -Candidate $CompanionAuthPath -Root $env:LOCALAPPDATA -Label "companion 认证态"
Assert-SafeFixedPath -Candidate $PluginTarget -Root $env:USERPROFILE -Label "插件安装目录"
Assert-SafeFixedPath -Candidate $MarketplacePath -Root $env:USERPROFILE -Label "个人 marketplace"
if ($CheckOnly) {
    Assert-NoPendingLifecycleTransaction -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName
    $prerequisites = Get-InstallPrerequisiteState
    $CodexCommandPath = [string]$prerequisites.CodexCommandPath
    $ChromeExecutable = [string]$prerequisites.ChromeExecutable
    Write-Host "[完成] 只读检查通过；未下载、未创建目录、未修改 marketplace，也未安装插件。"
    Write-Host "[信息] 实际安装将使用 Chrome：$ChromeExecutable"
    exit 0
}

$lifecycleLock = Enter-ExclusiveLifecycleLock -Path $LifecycleLockPath
try {
Stop-InstalledCompanion
Assert-NoFixedRuntimeProcess
$pendingLifecycle = Read-LifecycleJournalObject -LifecycleDirectory $LifecycleDirectory `
    -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName
$CodexCommandPath = $null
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
$prerequisites = Get-InstallPrerequisiteState -ExistingCodexCommandPath $CodexCommandPath
$CodexCommandPath = [string]$prerequisites.CodexCommandPath
$ChromeExecutable = [string]$prerequisites.ChromeExecutable
New-Item -ItemType Directory -Path $RuntimeRoot -Force | Out-Null
$DownloadDirectory = Join-Path $RuntimeRoot "downloads"
Assert-SafeFixedPath -Candidate $DownloadDirectory -Root $env:LOCALAPPDATA -Label "下载目录"
New-Item -ItemType Directory -Path $DownloadDirectory -Force | Out-Null
$InstallerPath = Join-Path $DownloadDirectory "python-$PythonVersion-amd64.exe"
Assert-SafeFixedPath -Candidate $InstallerPath -Root $env:LOCALAPPDATA -Label "Python 安装器"

if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    $installerVerified = $false
    if (Test-Path -LiteralPath $InstallerPath -PathType Leaf) {
        try {
            Assert-PythonInstallerSignature -InstallerPath $InstallerPath
            $installerVerified = $true
        }
        catch {
            Write-Host "[安装] Python 安装器缓存无效，将重新下载并验证。"
        }
    }
    if (-not $installerVerified) {
        $temporaryInstaller = "$InstallerPath.download-$([guid]::NewGuid().ToString("N")).tmp"
        Assert-SafeFixedPath -Candidate $temporaryInstaller -Root $env:LOCALAPPDATA -Label "Python 安装器下载"
        Write-Host "[安装] 正在下载 Python $PythonVersion 官方安装器。"
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $PythonInstallerUrl -OutFile $temporaryInstaller -TimeoutSec 180
            Assert-PythonInstallerSignature -InstallerPath $temporaryInstaller
            if (Test-Path -LiteralPath $InstallerPath) {
                if (-not (Test-Path -LiteralPath $InstallerPath -PathType Leaf)) {
                    throw "Python 安装器缓存路径不是普通文件。"
                }
                [System.IO.File]::Delete($InstallerPath)
            }
            Move-Item -LiteralPath $temporaryInstaller -Destination $InstallerPath
        }
        finally {
            if (Test-Path -LiteralPath $temporaryInstaller -PathType Leaf) {
                [System.IO.File]::Delete($temporaryInstaller)
            }
        }
    }
    Install-IsolatedPython -DownloadDirectory $DownloadDirectory -TargetDirectory $PythonHome
}
Assert-PythonVersion -Executable $PythonExe

$venvOperationId = [guid]::NewGuid().ToString("N")
$venvPaths = Get-LifecycleTransactionPaths -OperationKind "install-venv" `
    -OperationId $venvOperationId -RuntimeRoot $RuntimeRoot -PluginLive $PluginTarget -PluginName $PluginName
$venvStage = [string]$venvPaths.venv_stage
$venvBackup = [string]$venvPaths.venv_backup
$venvStagePython = Join-Path $venvStage "Scripts\python.exe"
$venvHadLive = Test-Path -LiteralPath $VenvRoot -PathType Container
if ((Test-Path -LiteralPath $VenvRoot) -and -not $venvHadLive) {
    throw "venv 固定路径存在但不是目录，请先运行 doctor.ps1。"
}
if ($venvHadLive -and -not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    throw "venv 目录已存在但不完整，请先运行 doctor.ps1 检查本地安装。"
}
if ($venvHadLive) {
    Assert-NoReparseTree -Path $VenvRoot -Label "现有 venv"
    Assert-PythonVersion -Executable $VenvPython
    $oldVenvMarkerHash = Get-InstallFileSha256 -Path (Join-Path $VenvRoot "pyvenv.cfg") `
        -Label "现有 venv pyvenv.cfg"
}
else {
    $oldVenvMarkerHash = $null
}
Assert-SafeFixedPath -Candidate $venvStage -Root $env:LOCALAPPDATA -Label "venv 暂存目录"
Assert-SafeFixedPath -Candidate $venvBackup -Root $env:LOCALAPPDATA -Label "venv 备份目录"
$BuildOutput = Join-Path $RuntimeRoot ("build\install-$venvOperationId")
Assert-SafeFixedPath -Candidate $BuildOutput -Root $env:LOCALAPPDATA -Label "构建目录"
$venvLifecycleJournal = $null
try {
    Invoke-CheckedCommand -FilePath $PythonExe -Arguments @("-m", "venv", $venvStage) `
        -FailureMessage "创建隔离 venv 失败"
    Assert-NoReparseTree -Path $venvStage -Label "venv 暂存目录"
    Assert-PythonVersion -Executable $venvStagePython
    Write-Host "[安装] 正在 stage 中按哈希锁文件安装依赖。"
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-m", "pip", "install", "--disable-pip-version-check", "--require-hashes", "-r", $LockFile
    ) -FailureMessage "依赖安装失败"
    New-Item -ItemType Directory -Path $BuildOutput -Force | Out-Null
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-m", "build", "--wheel", "--no-isolation", "--outdir", $BuildOutput, $ProjectRoot
    ) -FailureMessage "项目 wheel 构建失败"
    $wheels = @(Get-ChildItem -LiteralPath $BuildOutput -Filter "*.whl" -File)
    if ($wheels.Count -ne 1) {
        throw "wheel 构建产物数量异常：$($wheels.Count)"
    }
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", "--force-reinstall", $wheels[0].FullName
    ) -FailureMessage "项目 wheel 安装失败"
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @("-m", "pip", "check") `
        -FailureMessage "stage venv 依赖检查失败"
    Invoke-CheckedCommand -FilePath $venvStagePython -Arguments @(
        "-c", "import xianyu_shopping_assistant.doctor"
    ) -FailureMessage "stage venv 项目导入检查失败"
    Assert-NoReparseTree -Path $venvStage -Label "已验证 venv 暂存目录"
    $newVenvMarkerHash = Get-InstallFileSha256 -Path (Join-Path $venvStage "pyvenv.cfg") `
        -Label "暂存 venv pyvenv.cfg"
    $venvLifecycleJournal = New-LifecycleTransactionJournal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName `
        -OperationKind "install-venv" -OperationId $venvOperationId -RuntimeRoot $RuntimeRoot `
        -PluginLive $PluginTarget -VenvHadLive $venvHadLive -PluginHadLive $false `
        -OldCodexInstalled $false -OldVenvMarkerSha256 $oldVenvMarkerHash `
        -NewVenvMarkerSha256 $newVenvMarkerHash
    if ($venvHadLive) {
        Set-LifecycleTransactionPhase -Journal $venvLifecycleJournal -Phase "venv_live_to_backup" `
            -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
            -UserProfile $env:USERPROFILE -PluginName $PluginName
        Assert-NoReparseTree -Path $VenvRoot -Label "待备份现有 venv"
        Assert-NoReparseTree -Path $venvStage -Label "待激活 venv stage"
        [System.IO.Directory]::Move($VenvRoot, $venvBackup)
    }
    Set-LifecycleTransactionPhase -Journal $venvLifecycleJournal -Phase "venv_stage_to_live" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    Assert-NoReparseTree -Path $venvStage -Label "待激活 venv stage"
    [System.IO.Directory]::Move($venvStage, $VenvRoot)
    Complete-LifecycleInstallVenv -Journal $venvLifecycleJournal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName
}
finally {
    if ($null -eq $venvLifecycleJournal -and (Test-Path -LiteralPath $venvStage -PathType Container)) {
        Assert-NoReparseTree -Path $venvStage -Label "未发布事务的 venv 暂存目录"
        [System.IO.Directory]::Delete($venvStage, $true)
    }
}
Assert-PythonVersion -Executable $VenvPython

$marketplaceTransactionId = [guid]::NewGuid().ToString("N")
$marketplaceResult = $null
$pluginFileState = $null
$PluginReference = $null
$pluginWasInstalled = $false
$previousCodexVersion = $null
$codexAddAttempted = $false
$pluginLifecycleJournal = $null
try {
    New-Item -ItemType Directory -Path $MarketplaceDirectory -Force | Out-Null
    $marketplaceResult = Merge-PersonalMarketplace -TransactionId $marketplaceTransactionId
    $MarketplaceName = [string]$marketplaceResult.name
    $PluginReference = "$PluginName@$MarketplaceName"

    $pluginListBefore = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $beforeMatches = @(
        $pluginListBefore.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($beforeMatches.Count -gt 1) {
        throw "Codex 返回重复的精确插件安装记录。"
    }
    $pluginWasInstalled = $beforeMatches.Count -eq 1
    $pluginHadLive = Test-Path -LiteralPath $PluginTarget -PathType Container
    if ((Test-Path -LiteralPath $PluginTarget) -and -not $pluginHadLive) {
        throw "插件固定路径存在但不是目录。"
    }
    if ($pluginHadLive) {
        Assert-PluginBundle -PluginRoot $PluginTarget
        $previousManifestPath = Join-Path $PluginTarget ".codex-plugin\plugin.json"
        $previousManifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $previousManifestPath | ConvertFrom-Json
        $previousPluginVersion = [string]$previousManifest.version
        $previousPluginManifestHash = Get-InstallFileSha256 -Path $previousManifestPath `
            -Label "现有插件清单"
    }
    else {
        $previousPluginVersion = $null
        $previousPluginManifestHash = $null
    }
    if ($pluginWasInstalled) {
        if (-not $pluginHadLive) {
            throw "Codex 已安装插件，但固定源码目录不存在。"
        }
        $previousCodexVersion = [string]$beforeMatches[0].version
        if (-not $previousCodexVersion -or [string]$previousManifest.version -ne $previousCodexVersion -or
            [string]$beforeMatches[0].source.source -ne "local" -or
            -not [System.IO.Path]::GetFullPath([string]$beforeMatches[0].source.path).Equals(
                [System.IO.Path]::GetFullPath($PluginTarget),
                [System.StringComparison]::OrdinalIgnoreCase
            )) {
            throw "Codex 旧安装记录的版本或源码路径与固定安装不一致。"
        }
    }
    $sourceManifestPath = Join-Path $PluginSource ".codex-plugin\plugin.json"
    $sourceManifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $sourceManifestPath | ConvertFrom-Json
    $newVersion = [string]$sourceManifest.version
    $newPluginManifestHash = Get-InstallFileSha256 -Path $sourceManifestPath -Label "新插件清单"
    $pluginOperationId = [guid]::NewGuid().ToString("N")
    $pluginLifecycleJournal = New-LifecycleTransactionJournal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $env:LOCALAPPDATA -UserProfile $env:USERPROFILE -PluginName $PluginName `
        -OperationKind "install-plugin" -OperationId $pluginOperationId -RuntimeRoot $RuntimeRoot `
        -PluginLive $PluginTarget -VenvHadLive $false -PluginHadLive $pluginHadLive `
        -OldCodexInstalled $pluginWasInstalled -OldPluginVersion $previousPluginVersion `
        -NewPluginVersion $newVersion -OldPluginManifestSha256 $previousPluginManifestHash `
        -NewPluginManifestSha256 $newPluginManifestHash -PluginReference $PluginReference `
        -MarketplaceTransactionId ([string]$marketplaceResult.rollback_token) `
        -MarketplaceSha256 $(if ($marketplaceResult.rollback_token) { [string]$marketplaceResult.sha256 } else { $null })
    Install-PluginFiles -State ([ref]$pluginFileState) -Journal $pluginLifecycleJournal
    Assert-PluginBundle -PluginRoot $PluginTarget
    $installedManifest = Get-Content -Raw -Encoding UTF8 -LiteralPath `
        (Join-Path $PluginTarget ".codex-plugin\plugin.json") | ConvertFrom-Json
    if ([string]$installedManifest.version -cne $newVersion) {
        throw "激活后的插件版本与 lifecycle journal 不一致。"
    }
    $codexAddAttempted = $true
    Set-LifecycleTransactionPhase -Journal $pluginLifecycleJournal -Phase "codex_add_started" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    $addOutput = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
    $addExitCode = $LASTEXITCODE
    $pluginList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
    $installedMatches = @(
        $pluginList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
    )
    if ($installedMatches.Count -ne 1 -or [string]$installedMatches[0].version -ne $newVersion -or
        [string]$installedMatches[0].source.source -ne "local" -or
        -not [System.IO.Path]::GetFullPath([string]$installedMatches[0].source.path).Equals(
            [System.IO.Path]::GetFullPath($PluginTarget),
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
        throw "Codex 未确认插件版本与固定源码路径已安装；add 退出码：$addExitCode；输出：$addOutput"
    }
    Set-LifecycleTransactionPhase -Journal $pluginLifecycleJournal -Phase "codex_add_completed" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName
    Complete-LifecyclePluginTransaction -Journal $pluginLifecycleJournal `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $env:LOCALAPPDATA `
        -UserProfile $env:USERPROFILE -PluginName $PluginName -CodexCommandPath $CodexCommandPath `
        -MarketplacePython $VenvPython -MarketplaceModule "xianyu_shopping_assistant.marketplace"
}
catch {
    $installationError = $_.Exception.Message
    $rollbackErrors = New-Object System.Collections.Generic.List[string]

    if ($null -ne $pluginLifecycleJournal) {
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
    elseif ($codexAddAttempted -and $PluginReference -and -not $pluginWasInstalled) {
        try {
            $currentList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
            $partialMatches = @(
                $currentList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
            )
            if ($partialMatches.Count -gt 1) {
                throw "Codex 返回重复的部分安装记录。"
            }
            if ($partialMatches.Count -eq 1) {
                $removeOutput = & $CodexCommandPath "plugin" "remove" $PluginReference "--json" 2>&1
                $removeExitCode = $LASTEXITCODE
                $afterRemove = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
                $remaining = @(
                    $afterRemove.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
                )
                if ($remaining.Count -ne 0) {
                    throw "Codex 部分安装清理失败；remove 退出码：$removeExitCode；输出：$removeOutput"
                }
            }
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($null -eq $pluginLifecycleJournal -and $null -ne $pluginFileState) {
        try {
            Restore-PluginFiles -State $pluginFileState
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($null -eq $pluginLifecycleJournal) {
        try {
            Recover-MarketplaceTransaction -TransactionId $marketplaceTransactionId
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }
    if ($null -eq $pluginLifecycleJournal -and $codexAddAttempted -and $PluginReference -and
        $pluginWasInstalled -and $rollbackErrors.Count -eq 0) {
        $restoreOutput = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
        $restoreExitCode = $LASTEXITCODE
        try {
            $restoredList = Get-CodexPluginList -CodexCommandPath $CodexCommandPath
            $restoredMatches = @(
                $restoredList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed }
            )
            if ($restoredMatches.Count -ne 1 -or
                [string]$restoredMatches[0].version -ne $previousCodexVersion -or
                [string]$restoredMatches[0].source.source -ne "local" -or
                -not [System.IO.Path]::GetFullPath([string]$restoredMatches[0].source.path).Equals(
                    [System.IO.Path]::GetFullPath($PluginTarget),
                    [System.StringComparison]::OrdinalIgnoreCase
                )) {
                throw "恢复原 Codex 插件失败；add 退出码：$restoreExitCode；输出：$restoreOutput"
            }
        }
        catch {
            $rollbackErrors.Add($_.Exception.Message) | Out-Null
        }
    }

    if ($rollbackErrors.Count -gt 0) {
        throw "安装失败且回滚不完整：$installationError；$($rollbackErrors -join '；')"
    }
    throw "安装失败，插件与 marketplace 已回滚：$installationError"
}

Write-Host "[完成] 闲鱼选品助手已安装。请新建 Codex 任务后再开始首次登录与研究。"
}
finally {
    $lifecycleLock.Dispose()
}
