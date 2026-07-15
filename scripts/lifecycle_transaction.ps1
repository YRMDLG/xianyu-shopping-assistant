Set-StrictMode -Version Latest

function Get-LifecycleUtcTimestamp {
    return [DateTime]::UtcNow.ToString("o", [System.Globalization.CultureInfo]::InvariantCulture)
}

function Get-LifecycleNormalizedPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    if (-not [System.IO.Path]::IsPathRooted($Path)) {
        throw "生命周期事务路径必须是绝对路径：$Path"
    }
    return [System.IO.Path]::GetFullPath($Path).TrimEnd("\", "/")
}

function Test-LifecyclePathWithinRoot {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root
    )

    $candidatePath = Get-LifecycleNormalizedPath -Path $Candidate
    $rootPath = Get-LifecycleNormalizedPath -Path $Root
    $separator = [System.IO.Path]::DirectorySeparatorChar
    return $candidatePath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase) -or
        $candidatePath.StartsWith("$rootPath$separator", [System.StringComparison]::OrdinalIgnoreCase)
}

function Test-LifecyclePathEqual {
    param(
        [AllowNull()][string]$Left,
        [AllowNull()][string]$Right
    )

    if ($null -eq $Left -or $null -eq $Right) {
        return $null -eq $Left -and $null -eq $Right
    }
    return (Get-LifecycleNormalizedPath -Path $Left).Equals(
        (Get-LifecycleNormalizedPath -Path $Right),
        [System.StringComparison]::OrdinalIgnoreCase
    )
}

function Test-LifecycleLeafExists {
    param([Parameter(Mandatory = $true)][string]$Path)

    $fullPath = Get-LifecycleNormalizedPath -Path $Path
    $parent = [System.IO.Directory]::GetParent($fullPath)
    if ($null -eq $parent -or -not (Test-Path -LiteralPath $parent.FullName -PathType Container)) {
        return $false
    }
    foreach ($child in Get-ChildItem -LiteralPath $parent.FullName -Force) {
        if ($child.FullName.Equals($fullPath, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $true
        }
    }
    return $false
}

function Assert-LifecycleAllowedPath {
    param(
        [Parameter(Mandatory = $true)][string]$Candidate,
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Label,
        [switch]$ParentOnly
    )

    $candidatePath = Get-LifecycleNormalizedPath -Path $Candidate
    $rootPath = Get-LifecycleNormalizedPath -Path $Root
    if (-not (Test-LifecyclePathWithinRoot -Candidate $candidatePath -Root $rootPath)) {
        throw "$Label 越过固定允许根，已拒绝生命周期操作。"
    }

    $ancestor = $rootPath
    while ($null -ne $ancestor) {
        if (Test-Path -LiteralPath $ancestor) {
            $ancestorItem = Get-Item -LiteralPath $ancestor -Force
            if (($ancestorItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "$Label 的允许根或祖先包含重解析点：$ancestor"
            }
        }
        $parentInfo = [System.IO.Directory]::GetParent($ancestor)
        $ancestor = if ($null -eq $parentInfo) { $null } else { $parentInfo.FullName }
    }

    $lastPath = if ($ParentOnly) {
        $parent = [System.IO.Directory]::GetParent($candidatePath)
        if ($null -eq $parent) {
            throw "$Label 缺少可验证父目录。"
        }
        $parent.FullName
    }
    else {
        $candidatePath
    }
    if (-not (Test-LifecyclePathWithinRoot -Candidate $lastPath -Root $rootPath)) {
        throw "$Label 的父目录越过固定允许根。"
    }

    $current = $rootPath
    $paths = @($current)
    if (-not $lastPath.Equals($rootPath, [System.StringComparison]::OrdinalIgnoreCase)) {
        $relative = $lastPath.Substring($rootPath.Length).TrimStart("\", "/")
        foreach ($segment in $relative.Split(@("\", "/"), [System.StringSplitOptions]::RemoveEmptyEntries)) {
            $current = Join-Path $current $segment
            $paths += $current
        }
    }
    foreach ($pathToInspect in $paths) {
        if (Test-LifecycleLeafExists -Path $pathToInspect) {
            $item = Get-Item -LiteralPath $pathToInspect -Force
            if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "$Label 的固定路径包含重解析点：$pathToInspect"
            }
        }
    }
}

function Assert-LifecycleNoReparseTree {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-LifecycleLeafExists -Path $Path)) {
        throw "$Label 不存在：$Path"
    }
    $pending = New-Object System.Collections.Generic.Stack[string]
    $pending.Push((Get-LifecycleNormalizedPath -Path $Path))
    while ($pending.Count -gt 0) {
        $current = $pending.Pop()
        $item = Get-Item -LiteralPath $current -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "$Label 包含重解析点，目录保持不变：$current"
        }
        if ($item.PSIsContainer) {
            foreach ($child in Get-ChildItem -LiteralPath $current -Force) {
                $pending.Push($child.FullName)
            }
        }
    }
}

function Assert-LifecycleRegularFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-LifecycleLeafExists -Path $Path)) {
        throw "$Label 不存在：$Path"
    }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "$Label 不是普通文件，已拒绝继续：$Path"
    }
}

function Get-LifecycleTransactionPaths {
    param(
        [Parameter(Mandatory = $true)][ValidateSet("install-venv", "install-plugin", "update")]
        [string]$OperationKind,
        [Parameter(Mandatory = $true)][ValidatePattern("^[a-f0-9]{32}$")][string]$OperationId,
        [Parameter(Mandatory = $true)][string]$RuntimeRoot,
        [Parameter(Mandatory = $true)][string]$PluginLive,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $suffix = if ($OperationKind -eq "update") { "update" } else { "install" }
    $pluginParent = [System.IO.Directory]::GetParent((Get-LifecycleNormalizedPath -Path $PluginLive)).FullName
    return [pscustomobject][ordered]@{
        venv_live = Join-Path $RuntimeRoot "venv"
        venv_stage = Join-Path $RuntimeRoot "venv.$suffix-$OperationId"
        venv_backup = Join-Path $RuntimeRoot "venv.backup-$OperationId"
        venv_failed = Join-Path $RuntimeRoot "venv.failed-$OperationId"
        plugin_live = Get-LifecycleNormalizedPath -Path $PluginLive
        plugin_stage = Join-Path $pluginParent ".$PluginName.$suffix-$OperationId"
        plugin_backup = Join-Path $pluginParent ".$PluginName.backup-$OperationId"
        plugin_failed = Join-Path $pluginParent ".$PluginName.failed-$OperationId"
        manifest_path = Join-Path $PluginLive ".codex-plugin\plugin.json"
    }
}

function Get-LifecycleJournalPath {
    param(
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData
    )

    $expectedDirectory = Join-Path $LocalAppData "XianyuShoppingAssistant.lifecycle"
    if (-not (Test-LifecyclePathEqual -Left $LifecycleDirectory -Right $expectedDirectory)) {
        throw "生命周期 journal 目录不是固定目录。"
    }
    Assert-LifecycleAllowedPath -Candidate $LifecycleDirectory -Root $LocalAppData -Label "生命周期 journal 目录"
    return Join-Path $LifecycleDirectory "transaction.json"
}

function Get-LifecycleExpectedJournalFields {
    return @(
        "schema_version",
        "operation_id",
        "operation_kind",
        "phase",
        "updated_utc",
        "runtime_root",
        "venv_live",
        "venv_stage",
        "venv_backup",
        "venv_failed",
        "plugin_live",
        "plugin_stage",
        "plugin_backup",
        "plugin_failed",
        "manifest_path",
        "manages_venv",
        "manages_plugin",
        "manages_codex",
        "venv_had_live",
        "plugin_had_live",
        "old_codex_installed",
        "old_venv_marker_sha256",
        "new_venv_marker_sha256",
        "old_plugin_version",
        "new_plugin_version",
        "old_plugin_manifest_sha256",
        "new_plugin_manifest_sha256",
        "plugin_reference",
        "marketplace_transaction_id",
        "marketplace_sha256"
    )
}

function Assert-LifecycleOptionalHash {
    param(
        [AllowNull()][object]$Value,
        [Parameter(Mandatory = $true)][string]$Label,
        [switch]$Required
    )

    if ($null -eq $Value) {
        if ($Required) {
            throw "$Label 缺失。"
        }
        return
    }
    if ($Value -isnot [string] -or [string]$Value -notmatch "^[a-f0-9]{64}$") {
        throw "$Label 不是小写 SHA-256。"
    }
}

function Assert-LifecycleJournalObject {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $expectedFields = @(Get-LifecycleExpectedJournalFields)
    $actualFields = @($Journal.PSObject.Properties | ForEach-Object { $_.Name })
    if ($actualFields.Count -ne $expectedFields.Count -or
        @($expectedFields | Where-Object { $actualFields -cnotcontains $_ }).Count -ne 0 -or
        @($actualFields | Where-Object { $expectedFields -cnotcontains $_ }).Count -ne 0) {
        throw "生命周期 journal 字段与固定 schema 不一致。"
    }
    if ([string]$Journal.schema_version -ne "xianyu-shopping-assistant.lifecycle/v1") {
        throw "生命周期 journal schema 版本无效。"
    }
    if ($Journal.operation_id -isnot [string] -or [string]$Journal.operation_id -notmatch "^[a-f0-9]{32}$") {
        throw "生命周期 journal 操作 ID 无效。"
    }
    $operationKinds = @("install-venv", "install-plugin", "update")
    if ($Journal.operation_kind -isnot [string] -or $operationKinds -cnotcontains [string]$Journal.operation_kind) {
        throw "生命周期 journal 操作类型无效。"
    }
    $phases = @(
        "prepared",
        "venv_live_to_backup",
        "venv_stage_to_live",
        "plugin_live_to_backup",
        "plugin_stage_to_live",
        "codex_add_started",
        "codex_add_completed",
        "commit_started",
        "backup_cleanup",
        "rollback_started",
        "committed",
        "rolled_back"
    )
    if ($Journal.phase -isnot [string] -or $phases -cnotcontains [string]$Journal.phase) {
        throw "生命周期 journal 阶段无效。"
    }
    $timestamp = [DateTimeOffset]::MinValue
    if ($Journal.updated_utc -isnot [string] -or -not [DateTimeOffset]::TryParse(
        [string]$Journal.updated_utc,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind,
        [ref]$timestamp
    )) {
        throw "生命周期 journal 时间戳无效。"
    }

    $expectedRuntime = Join-Path $LocalAppData "XianyuShoppingAssistant"
    $expectedPlugin = Join-Path (Join-Path $UserProfile "plugins") $PluginName
    if (-not (Test-LifecyclePathEqual -Left ([string]$Journal.runtime_root) -Right $expectedRuntime) -or
        -not (Test-LifecyclePathEqual -Left ([string]$Journal.plugin_live) -Right $expectedPlugin)) {
        throw "生命周期 journal 固定 live 路径不一致。"
    }
    $expectedPaths = Get-LifecycleTransactionPaths `
        -OperationKind ([string]$Journal.operation_kind) `
        -OperationId ([string]$Journal.operation_id) `
        -RuntimeRoot $expectedRuntime `
        -PluginLive $expectedPlugin `
        -PluginName $PluginName
    foreach ($propertyName in @(
        "venv_live", "venv_stage", "venv_backup", "venv_failed",
        "plugin_live", "plugin_stage", "plugin_backup", "plugin_failed", "manifest_path"
    )) {
        if (-not (Test-LifecyclePathEqual -Left ([string]$Journal.$propertyName) -Right ([string]$expectedPaths.$propertyName))) {
            throw "生命周期 journal 路径 $propertyName 与操作 ID 不一致。"
        }
    }
    foreach ($runtimePath in @(
        [string]$Journal.runtime_root,
        [string]$Journal.venv_live,
        [string]$Journal.venv_stage,
        [string]$Journal.venv_backup,
        [string]$Journal.venv_failed
    )) {
        Assert-LifecycleAllowedPath -Candidate $runtimePath -Root $LocalAppData `
            -Label "生命周期运行时路径" -ParentOnly
    }
    foreach ($pluginPath in @(
        [string]$Journal.plugin_live,
        [string]$Journal.plugin_stage,
        [string]$Journal.plugin_backup,
        [string]$Journal.plugin_failed,
        [string]$Journal.manifest_path
    )) {
        Assert-LifecycleAllowedPath -Candidate $pluginPath -Root $UserProfile `
            -Label "生命周期插件路径" -ParentOnly
    }

    foreach ($booleanField in @(
        "manages_venv", "manages_plugin", "manages_codex", "venv_had_live",
        "plugin_had_live", "old_codex_installed"
    )) {
        if ($Journal.$booleanField -isnot [bool]) {
            throw "生命周期 journal 字段 $booleanField 必须是 boolean。"
        }
    }
    $kind = [string]$Journal.operation_kind
    if ($kind -eq "install-venv") {
        if (-not [bool]$Journal.manages_venv -or [bool]$Journal.manages_plugin -or
            [bool]$Journal.manages_codex) {
            throw "初装 venv journal 的管理范围矛盾。"
        }
        if (@(
            "prepared",
            "venv_live_to_backup",
            "venv_stage_to_live",
            "commit_started",
            "backup_cleanup",
            "committed"
        ) -cnotcontains [string]$Journal.phase) {
            throw "安装 venv journal 包含不适用阶段。"
        }
    }
    elseif ($kind -eq "install-plugin") {
        if ([bool]$Journal.manages_venv -or -not [bool]$Journal.manages_plugin -or
            -not [bool]$Journal.manages_codex) {
            throw "初装插件 journal 的管理范围矛盾。"
        }
        if (@(
            "prepared",
            "plugin_live_to_backup",
            "plugin_stage_to_live",
            "codex_add_started",
            "codex_add_completed",
            "commit_started",
            "backup_cleanup",
            "rollback_started",
            "committed",
            "rolled_back"
        ) -cnotcontains [string]$Journal.phase) {
            throw "安装插件 journal 包含不适用阶段。"
        }
    }
    else {
        if (-not [bool]$Journal.manages_venv -or -not [bool]$Journal.manages_plugin -or
            -not [bool]$Journal.manages_codex -or -not [bool]$Journal.venv_had_live -or
            -not [bool]$Journal.plugin_had_live -or -not [bool]$Journal.old_codex_installed) {
            throw "更新 journal 的管理范围矛盾。"
        }
    }
    if ([bool]$Journal.old_codex_installed -and -not [bool]$Journal.plugin_had_live) {
        throw "生命周期 journal 的旧 Codex 与旧插件证据矛盾。"
    }

    Assert-LifecycleOptionalHash -Value $Journal.old_venv_marker_sha256 `
        -Label "旧 venv 标记哈希" -Required:([bool]$Journal.venv_had_live)
    Assert-LifecycleOptionalHash -Value $Journal.new_venv_marker_sha256 `
        -Label "新 venv 标记哈希" -Required:([bool]$Journal.manages_venv)
    Assert-LifecycleOptionalHash -Value $Journal.old_plugin_manifest_sha256 `
        -Label "旧插件清单哈希" -Required:([bool]$Journal.plugin_had_live)
    Assert-LifecycleOptionalHash -Value $Journal.new_plugin_manifest_sha256 `
        -Label "新插件清单哈希" -Required:([bool]$Journal.manages_plugin)
    if (-not [bool]$Journal.manages_venv -and
        ($null -ne $Journal.old_venv_marker_sha256 -or $null -ne $Journal.new_venv_marker_sha256)) {
        throw "未管理 venv 的 journal 不得携带 venv 哈希。"
    }
    if ([bool]$Journal.plugin_had_live) {
        if ($Journal.old_plugin_version -isnot [string] -or -not ([string]$Journal.old_plugin_version).Trim()) {
            throw "旧插件版本证据缺失。"
        }
    }
    elseif ($null -ne $Journal.old_plugin_version -or $null -ne $Journal.old_plugin_manifest_sha256) {
        throw "无旧插件的 journal 携带了旧插件证据。"
    }
    if ([bool]$Journal.manages_plugin) {
        if ($Journal.new_plugin_version -isnot [string] -or -not ([string]$Journal.new_plugin_version).Trim() -or
            $Journal.plugin_reference -isnot [string] -or
            [string]$Journal.plugin_reference -notmatch "^$([regex]::Escape($PluginName))@[A-Za-z0-9][A-Za-z0-9._-]{0,63}$") {
            throw "新插件版本或 plugin reference 证据无效。"
        }
    }
    elseif ($null -ne $Journal.new_plugin_version -or $null -ne $Journal.new_plugin_manifest_sha256 -or
        $null -ne $Journal.plugin_reference) {
        throw "未管理插件的 journal 携带了插件证据。"
    }
    if (($null -eq $Journal.marketplace_transaction_id) -ne ($null -eq $Journal.marketplace_sha256)) {
        throw "marketplace 事务 ID 与哈希必须同时存在或同时为空。"
    }
    if ($null -ne $Journal.marketplace_transaction_id -and
        ($Journal.marketplace_transaction_id -isnot [string] -or
            [string]$Journal.marketplace_transaction_id -notmatch "^[a-f0-9]{32}$")) {
        throw "marketplace 事务 ID 无效。"
    }
    Assert-LifecycleOptionalHash -Value $Journal.marketplace_sha256 -Label "marketplace 目标哈希"
}

function Write-LifecycleJournalObject {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    Assert-LifecycleJournalObject -Journal $Journal -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    $journalPath = Get-LifecycleJournalPath -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData
    if (-not (Test-LifecycleLeafExists -Path $LifecycleDirectory)) {
        $parent = [System.IO.Directory]::GetParent((Get-LifecycleNormalizedPath -Path $LifecycleDirectory)).FullName
        Assert-LifecycleAllowedPath -Candidate $parent -Root $LocalAppData -Label "生命周期 journal 父目录"
        [System.IO.Directory]::CreateDirectory($LifecycleDirectory) | Out-Null
    }
    Assert-LifecycleAllowedPath -Candidate $LifecycleDirectory -Root $LocalAppData -Label "生命周期 journal 目录"

    $json = ($Journal | ConvertTo-Json -Depth 4 -Compress) + "`n"
    $encoding = New-Object System.Text.UTF8Encoding($false, $true)
    $bytes = $encoding.GetBytes($json)
    $temporaryPath = Join-Path $LifecycleDirectory (".transaction.{0}.tmp" -f [guid]::NewGuid().ToString("N"))
    $previousPath = Join-Path $LifecycleDirectory (".transaction.{0}.previous" -f [guid]::NewGuid().ToString("N"))
    Assert-LifecycleAllowedPath -Candidate $temporaryPath -Root $LocalAppData -Label "生命周期 journal 临时文件" -ParentOnly
    Assert-LifecycleAllowedPath -Candidate $previousPath -Root $LocalAppData -Label "生命周期 journal 替换备份" -ParentOnly
    $stream = $null
    try {
        $stream = New-Object System.IO.FileStream(
            $temporaryPath,
            [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::None,
            4096,
            [System.IO.FileOptions]::WriteThrough
        )
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush($true)
        $stream.Dispose()
        $stream = $null
        Assert-LifecycleRegularFile -Path $temporaryPath -Label "生命周期 journal 临时文件"
        if (Test-LifecycleLeafExists -Path $journalPath) {
            Assert-LifecycleRegularFile -Path $journalPath -Label "生命周期 journal"
            [System.IO.File]::Replace($temporaryPath, $journalPath, $previousPath, $true)
        }
        else {
            [System.IO.File]::Move($temporaryPath, $journalPath)
        }
        Assert-LifecycleRegularFile -Path $journalPath -Label "生命周期 journal"
        $published = [System.IO.File]::ReadAllBytes($journalPath)
        if ([Convert]::ToBase64String($published) -cne [Convert]::ToBase64String($bytes)) {
            throw "生命周期 journal 原子发布后的内容不一致。"
        }
        if (Test-LifecycleLeafExists -Path $previousPath) {
            try {
                Assert-LifecycleRegularFile -Path $previousPath -Label "生命周期 journal 替换备份"
                [System.IO.File]::Delete($previousPath)
            }
            catch {
                Write-Warning "生命周期 journal 已发布，但旧 journal 收据保留供人工检查：$previousPath"
            }
        }
    }
    finally {
        if ($null -ne $stream) {
            $stream.Dispose()
        }
        if (Test-LifecycleLeafExists -Path $temporaryPath) {
            try {
                Assert-LifecycleRegularFile -Path $temporaryPath -Label "生命周期 journal 临时文件"
                [System.IO.File]::Delete($temporaryPath)
            }
            catch {
                Write-Warning "生命周期 journal 临时文件无法安全清理，已保留：$temporaryPath"
            }
        }
    }
}

function Read-LifecycleJournalObject {
    param(
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $journalPath = Join-Path $LifecycleDirectory "transaction.json"
    $expectedDirectory = Join-Path $LocalAppData "XianyuShoppingAssistant.lifecycle"
    if (-not (Test-LifecyclePathEqual -Left $LifecycleDirectory -Right $expectedDirectory)) {
        throw "生命周期 journal 目录不是固定目录。"
    }
    if (-not (Test-LifecycleLeafExists -Path $LifecycleDirectory)) {
        return $null
    }
    Assert-LifecycleAllowedPath -Candidate $LifecycleDirectory -Root $LocalAppData -Label "生命周期 journal 目录"
    if (-not (Test-LifecycleLeafExists -Path $journalPath)) {
        return $null
    }
    Assert-LifecycleRegularFile -Path $journalPath -Label "生命周期 journal"
    $encoding = New-Object System.Text.UTF8Encoding($false, $true)
    try {
        $text = $encoding.GetString([System.IO.File]::ReadAllBytes($journalPath))
    }
    catch {
        throw "生命周期 journal 不是有效 UTF-8：$($_.Exception.Message)"
    }
    if ($text.Length -eq 0 -or $text[0] -eq [char]0xFEFF -or $text -match "\\u[0-9a-fA-F]{4}") {
        throw "生命周期 journal 编码或转义形式不符合固定 schema。"
    }
    foreach ($field in @(Get-LifecycleExpectedJournalFields)) {
        $pattern = '"' + [regex]::Escape($field) + '"\s*:'
        if ([regex]::Matches($text, $pattern).Count -ne 1) {
            throw "生命周期 journal 字段 $field 缺失或重复。"
        }
    }
    try {
        $journal = $text | ConvertFrom-Json
    }
    catch {
        throw "生命周期 journal 不是有效 JSON：$($_.Exception.Message)"
    }
    if ($journal -isnot [System.Management.Automation.PSCustomObject]) {
        throw "生命周期 journal 根必须是 JSON object。"
    }
    Assert-LifecycleJournalObject -Journal $journal -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    return $journal
}

function New-LifecycleTransactionJournal {
    param(
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName,
        [Parameter(Mandatory = $true)][ValidateSet("install-venv", "install-plugin", "update")]
        [string]$OperationKind,
        [Parameter(Mandatory = $true)][ValidatePattern("^[a-f0-9]{32}$")][string]$OperationId,
        [Parameter(Mandatory = $true)][string]$RuntimeRoot,
        [Parameter(Mandatory = $true)][string]$PluginLive,
        [Parameter(Mandatory = $true)][bool]$VenvHadLive,
        [Parameter(Mandatory = $true)][bool]$PluginHadLive,
        [Parameter(Mandatory = $true)][bool]$OldCodexInstalled,
        [AllowNull()][string]$OldVenvMarkerSha256,
        [AllowNull()][string]$NewVenvMarkerSha256,
        [AllowNull()][string]$OldPluginVersion,
        [AllowNull()][string]$NewPluginVersion,
        [AllowNull()][string]$OldPluginManifestSha256,
        [AllowNull()][string]$NewPluginManifestSha256,
        [AllowNull()][string]$PluginReference,
        [AllowNull()][string]$MarketplaceTransactionId,
        [AllowNull()][string]$MarketplaceSha256
    )

    if ($null -ne (Read-LifecycleJournalObject -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName)) {
        throw "存在未收敛生命周期 journal，已拒绝创建第二个事务。"
    }
    $normalizedOldVenvMarker = if ([string]::IsNullOrEmpty($OldVenvMarkerSha256)) { $null } else { $OldVenvMarkerSha256 }
    $normalizedNewVenvMarker = if ([string]::IsNullOrEmpty($NewVenvMarkerSha256)) { $null } else { $NewVenvMarkerSha256 }
    $normalizedOldPluginVersion = if ([string]::IsNullOrEmpty($OldPluginVersion)) { $null } else { $OldPluginVersion }
    $normalizedNewPluginVersion = if ([string]::IsNullOrEmpty($NewPluginVersion)) { $null } else { $NewPluginVersion }
    $normalizedOldPluginHash = if ([string]::IsNullOrEmpty($OldPluginManifestSha256)) { $null } else { $OldPluginManifestSha256 }
    $normalizedNewPluginHash = if ([string]::IsNullOrEmpty($NewPluginManifestSha256)) { $null } else { $NewPluginManifestSha256 }
    $normalizedPluginReference = if ([string]::IsNullOrEmpty($PluginReference)) { $null } else { $PluginReference }
    $normalizedMarketplaceTransaction = if ([string]::IsNullOrEmpty($MarketplaceTransactionId)) { $null } else { $MarketplaceTransactionId }
    $normalizedMarketplaceHash = if ([string]::IsNullOrEmpty($MarketplaceSha256)) { $null } else { $MarketplaceSha256 }
    $paths = Get-LifecycleTransactionPaths -OperationKind $OperationKind -OperationId $OperationId `
        -RuntimeRoot $RuntimeRoot -PluginLive $PluginLive -PluginName $PluginName
    $managesVenv = $OperationKind -in @("install-venv", "update")
    $managesPlugin = $OperationKind -in @("install-plugin", "update")
    $journal = [pscustomobject][ordered]@{
        schema_version = "xianyu-shopping-assistant.lifecycle/v1"
        operation_id = $OperationId
        operation_kind = $OperationKind
        phase = "prepared"
        updated_utc = Get-LifecycleUtcTimestamp
        runtime_root = Get-LifecycleNormalizedPath -Path $RuntimeRoot
        venv_live = [string]$paths.venv_live
        venv_stage = [string]$paths.venv_stage
        venv_backup = [string]$paths.venv_backup
        venv_failed = [string]$paths.venv_failed
        plugin_live = [string]$paths.plugin_live
        plugin_stage = [string]$paths.plugin_stage
        plugin_backup = [string]$paths.plugin_backup
        plugin_failed = [string]$paths.plugin_failed
        manifest_path = [string]$paths.manifest_path
        manages_venv = [bool]$managesVenv
        manages_plugin = [bool]$managesPlugin
        manages_codex = [bool]$managesPlugin
        venv_had_live = $VenvHadLive
        plugin_had_live = $PluginHadLive
        old_codex_installed = $OldCodexInstalled
        old_venv_marker_sha256 = $normalizedOldVenvMarker
        new_venv_marker_sha256 = $normalizedNewVenvMarker
        old_plugin_version = $normalizedOldPluginVersion
        new_plugin_version = $normalizedNewPluginVersion
        old_plugin_manifest_sha256 = $normalizedOldPluginHash
        new_plugin_manifest_sha256 = $normalizedNewPluginHash
        plugin_reference = $normalizedPluginReference
        marketplace_transaction_id = $normalizedMarketplaceTransaction
        marketplace_sha256 = $normalizedMarketplaceHash
    }
    Write-LifecycleJournalObject -Journal $journal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName
    return $journal
}

function Set-LifecycleTransactionPhase {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][ValidateSet(
            "prepared",
            "venv_live_to_backup",
            "venv_stage_to_live",
            "plugin_live_to_backup",
            "plugin_stage_to_live",
            "codex_add_started",
            "codex_add_completed",
            "commit_started",
            "backup_cleanup",
            "rollback_started",
            "committed",
            "rolled_back"
        )][string]$Phase,
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $Journal.phase = $Phase
    $Journal.updated_utc = Get-LifecycleUtcTimestamp
    Write-LifecycleJournalObject -Journal $Journal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName
}

function Remove-LifecycleTransactionJournal {
    param(
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData
    )

    $journalPath = Get-LifecycleJournalPath -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData
    if (Test-LifecycleLeafExists -Path $journalPath) {
        Assert-LifecycleRegularFile -Path $journalPath -Label "生命周期 journal"
        [System.IO.File]::Delete($journalPath)
    }
}

function Assert-NoPendingLifecycleTransaction {
    param(
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $pending = Read-LifecycleJournalObject -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName
    if ($null -ne $pending) {
        throw "检测到未收敛生命周期事务 $($pending.operation_id)（阶段 $($pending.phase)）；只读检查不会恢复，请运行 install.ps1 或 update.ps1。"
    }
}

function Get-LifecycleFileSha256 {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Label
    )

    Assert-LifecycleRegularFile -Path $Path -Label $Label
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

function Assert-LifecycleVenvBundle {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ExpectedMarkerSha256,
        [Parameter(Mandatory = $true)][string]$Label
    )

    Assert-LifecycleNoReparseTree -Path $Path -Label $Label
    $pythonPath = Join-Path $Path "Scripts\python.exe"
    $markerPath = Join-Path $Path "pyvenv.cfg"
    Assert-LifecycleRegularFile -Path $pythonPath -Label "$Label Python"
    $markerHash = Get-LifecycleFileSha256 -Path $markerPath -Label "$Label pyvenv.cfg"
    if ($markerHash -cne $ExpectedMarkerSha256) {
        throw "$Label 的 pyvenv.cfg 哈希与 journal 证据不一致。"
    }
}

function Assert-LifecyclePluginBundle {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ExpectedVersion,
        [Parameter(Mandatory = $true)][string]$ExpectedManifestSha256,
        [Parameter(Mandatory = $true)][string]$PluginName,
        [Parameter(Mandatory = $true)][string]$Label
    )

    Assert-LifecycleNoReparseTree -Path $Path -Label $Label
    $manifestPath = Join-Path $Path ".codex-plugin\plugin.json"
    foreach ($requiredPath in @(
        $manifestPath,
        (Join-Path $Path ".mcp.json"),
        (Join-Path $Path "skills\xianyu-buying-assistant\SKILL.md")
    )) {
        Assert-LifecycleRegularFile -Path $requiredPath -Label "$Label 必需文件"
    }
    $manifestHash = Get-LifecycleFileSha256 -Path $manifestPath -Label "$Label 清单"
    if ($manifestHash -cne $ExpectedManifestSha256) {
        throw "$Label 清单哈希与 journal 证据不一致。"
    }
    try {
        $manifest = Get-Content -Raw -Encoding UTF8 -LiteralPath $manifestPath | ConvertFrom-Json
    }
    catch {
        throw "$Label 清单不是有效 JSON：$($_.Exception.Message)"
    }
    if ([string]$manifest.name -cne $PluginName -or [string]$manifest.version -cne $ExpectedVersion) {
        throw "$Label 名称或版本与 journal 证据不一致。"
    }
}

function Move-LifecycleRootToFailed {
    param(
        [Parameter(Mandatory = $true)][string]$LivePath,
        [Parameter(Mandatory = $true)][string]$FailedPath,
        [Parameter(Mandatory = $true)][string]$AllowedRoot,
        [Parameter(Mandatory = $true)][string]$Label
    )

    Assert-LifecycleAllowedPath -Candidate $LivePath -Root $AllowedRoot -Label "$Label live" -ParentOnly
    Assert-LifecycleAllowedPath -Candidate $FailedPath -Root $AllowedRoot -Label "$Label failed" -ParentOnly
    if (Test-LifecycleLeafExists -Path $FailedPath) {
        throw "$Label 隔离目录已经存在，证据矛盾；所有目录均已保留：$FailedPath"
    }
    if (-not (Test-LifecycleLeafExists -Path $LivePath)) {
        return $false
    }
    [System.IO.Directory]::Move($LivePath, $FailedPath)
    return $true
}

function Move-LifecycleVerifiedDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination,
        [Parameter(Mandatory = $true)][string]$AllowedRoot,
        [Parameter(Mandatory = $true)][string]$Label
    )

    Assert-LifecycleAllowedPath -Candidate $Source -Root $AllowedRoot -Label "$Label 来源" -ParentOnly
    Assert-LifecycleAllowedPath -Candidate $Destination -Root $AllowedRoot -Label "$Label 目标" -ParentOnly
    if (Test-LifecycleLeafExists -Path $Destination) {
        throw "$Label 目标目录已存在，已拒绝覆盖。"
    }
    [System.IO.Directory]::Move($Source, $Destination)
}

function Remove-LifecycleVerifiedDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$AllowedRoot,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-LifecycleLeafExists -Path $Path)) {
        return
    }
    Assert-LifecycleAllowedPath -Candidate $Path -Root $AllowedRoot -Label $Label -ParentOnly
    Remove-LifecycleOwnedTreeEntry -Path $Path -AllowedRoot $AllowedRoot -Label $Label
    if (Test-LifecycleLeafExists -Path $Path) {
        throw "$Label 清理后仍存在，生命周期事务保持未收敛：$Path"
    }
}

function Remove-LifecycleOwnedTreeEntry {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$AllowedRoot,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (-not (Test-LifecycleLeafExists -Path $Path)) {
        return
    }
    Assert-LifecycleAllowedPath -Candidate $Path -Root $AllowedRoot -Label $Label -ParentOnly
    $item = Get-Item -LiteralPath $Path -Force
    $isReparsePoint = ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
    if ($isReparsePoint) {
        if ($item.PSIsContainer) {
            [System.IO.Directory]::Delete($Path, $false)
        }
        else {
            [System.IO.File]::Delete($Path)
        }
        return
    }
    if (-not $item.PSIsContainer) {
        [System.IO.File]::Delete($Path)
        return
    }

    foreach ($child in @(Get-ChildItem -LiteralPath $Path -Force)) {
        Remove-LifecycleOwnedTreeEntry -Path $child.FullName -AllowedRoot $AllowedRoot -Label $Label
    }

    if (-not (Test-LifecycleLeafExists -Path $Path)) {
        return
    }
    Assert-LifecycleAllowedPath -Candidate $Path -Root $AllowedRoot -Label $Label -ParentOnly
    $current = Get-Item -LiteralPath $Path -Force
    if (($current.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        if ($current.PSIsContainer) {
            [System.IO.Directory]::Delete($Path, $false)
        }
        else {
            [System.IO.File]::Delete($Path)
        }
        return
    }
    if (-not $current.PSIsContainer) {
        [System.IO.File]::Delete($Path)
        return
    }
    [System.IO.Directory]::Delete($Path, $false)
}

function Get-LifecycleCodexState {
    param(
        [Parameter(Mandatory = $true)][string]$CodexCommandPath,
        [Parameter(Mandatory = $true)][string]$PluginReference,
        [Parameter(Mandatory = $true)][string]$PluginLive
    )

    $output = & $CodexCommandPath "plugin" "list" "--json" 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "生命周期恢复无法读取 Codex 插件状态：$output"
    }
    try {
        $pluginList = ($output | Out-String) | ConvertFrom-Json
    }
    catch {
        throw "生命周期恢复收到无效 Codex JSON。"
    }
    $matches = @($pluginList.installed | Where-Object { $_.pluginId -eq $PluginReference -and $_.installed })
    if ($matches.Count -gt 1) {
        throw "Codex 返回重复插件记录，生命周期恢复已停止。"
    }
    if ($matches.Count -eq 0) {
        return [pscustomobject]@{ installed = $false; version = $null }
    }
    $match = $matches[0]
    if ([string]$match.source.source -cne "local" -or
        -not (Test-LifecyclePathEqual -Left ([string]$match.source.path) -Right $PluginLive)) {
        throw "Codex 插件来源与 journal 固定路径矛盾，生命周期恢复已停止。"
    }
    return [pscustomobject]@{ installed = $true; version = [string]$match.version }
}

function Test-LifecycleCodexExpected {
    param(
        [Parameter(Mandatory = $true)][psobject]$State,
        [Parameter(Mandatory = $true)][bool]$Installed,
        [AllowNull()][string]$Version
    )

    if ([bool]$State.installed -ne $Installed) {
        return $false
    }
    if (-not $Installed) {
        return $true
    }
    return [string]$State.version -ceq $Version
}

function Invoke-LifecycleCodexAddAndVerify {
    param(
        [Parameter(Mandatory = $true)][string]$CodexCommandPath,
        [Parameter(Mandatory = $true)][string]$PluginReference,
        [Parameter(Mandatory = $true)][string]$PluginLive,
        [Parameter(Mandatory = $true)][string]$ExpectedVersion
    )

    $output = & $CodexCommandPath "plugin" "add" $PluginReference 2>&1
    $exitCode = $LASTEXITCODE
    $state = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
        -PluginReference $PluginReference -PluginLive $PluginLive
    if (-not (Test-LifecycleCodexExpected -State $state -Installed $true -Version $ExpectedVersion)) {
        throw "Codex 未确认 journal 版本已安装；add 退出码：$exitCode；输出：$output"
    }
}

function Invoke-LifecycleCodexRemoveAndVerify {
    param(
        [Parameter(Mandatory = $true)][string]$CodexCommandPath,
        [Parameter(Mandatory = $true)][string]$PluginReference,
        [Parameter(Mandatory = $true)][string]$PluginLive
    )

    $state = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
        -PluginReference $PluginReference -PluginLive $PluginLive
    if (-not [bool]$state.installed) {
        return
    }
    $output = & $CodexCommandPath "plugin" "remove" $PluginReference "--json" 2>&1
    $exitCode = $LASTEXITCODE
    $after = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
        -PluginReference $PluginReference -PluginLive $PluginLive
    if ([bool]$after.installed) {
        throw "Codex 部分安装未清除；remove 退出码：$exitCode；输出：$output"
    }
}

function Invoke-LifecycleMarketplaceAction {
    param(
        [Parameter(Mandatory = $true)][ValidateSet("commit", "recover")][string]$Action,
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [AllowNull()][string]$MarketplacePython,
        [Parameter(Mandatory = $true)][string]$MarketplaceModule
    )

    if ($null -eq $Journal.marketplace_transaction_id) {
        return
    }
    if ($MarketplaceModule -cne "xianyu_shopping_assistant.marketplace") {
        throw "生命周期恢复只允许调用固定 marketplace helper 模块。"
    }
    if (-not $MarketplacePython) {
        throw "生命周期 journal 需要 marketplace 恢复，但固定 Python 不可用。"
    }
    $expectedMarketplacePython = Join-Path ([string]$Journal.venv_live) "Scripts\python.exe"
    if (-not (Test-LifecyclePathEqual -Left $MarketplacePython -Right $expectedMarketplacePython)) {
        throw "marketplace 恢复 Python 不是 journal 固定 venv。"
    }
    Assert-LifecycleRegularFile -Path $MarketplacePython -Label "marketplace 恢复 Python"
    $arguments = @(
        "-m", $MarketplaceModule, $Action,
        "--transaction-id", [string]$Journal.marketplace_transaction_id
    )
    if ($Action -eq "commit") {
        $arguments += @("--expected-sha256", [string]$Journal.marketplace_sha256)
    }
    $output = & $MarketplacePython @arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "marketplace 生命周期事务无法$Action：$output"
    }
}

function Restore-LifecyclePluginVersion {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $live = [string]$Journal.plugin_live
    $backup = [string]$Journal.plugin_backup
    $failed = [string]$Journal.plugin_failed
    if ([bool]$Journal.plugin_had_live) {
        if (Test-LifecycleLeafExists -Path $backup) {
            Assert-LifecyclePluginBundle -Path $backup `
                -ExpectedVersion ([string]$Journal.old_plugin_version) `
                -ExpectedManifestSha256 ([string]$Journal.old_plugin_manifest_sha256) `
                -PluginName $PluginName -Label "旧插件备份"
            if (Test-LifecycleLeafExists -Path $live) {
                $null = Move-LifecycleRootToFailed -LivePath $live -FailedPath $failed `
                    -AllowedRoot $UserProfile -Label "插件"
            }
            Move-LifecycleVerifiedDirectory -Source $backup -Destination $live `
                -AllowedRoot $UserProfile -Label "旧插件恢复"
        }
        Assert-LifecyclePluginBundle -Path $live `
            -ExpectedVersion ([string]$Journal.old_plugin_version) `
            -ExpectedManifestSha256 ([string]$Journal.old_plugin_manifest_sha256) `
            -PluginName $PluginName -Label "已恢复插件"
    }
    else {
        if (Test-LifecycleLeafExists -Path $backup) {
            throw "journal 声明无旧插件，但出现了插件 backup；所有目录均已保留。"
        }
        if (Test-LifecycleLeafExists -Path $live) {
            $null = Move-LifecycleRootToFailed -LivePath $live -FailedPath $failed `
                -AllowedRoot $UserProfile -Label "初装插件"
        }
    }
}

function Restore-LifecycleVenvVersion {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$LocalAppData
    )

    $live = [string]$Journal.venv_live
    $backup = [string]$Journal.venv_backup
    $failed = [string]$Journal.venv_failed
    if (-not [bool]$Journal.venv_had_live) {
        if (Test-LifecycleLeafExists -Path $backup) {
            throw "journal 声明无旧 venv，但出现了 venv backup；所有目录均已保留。"
        }
        if (Test-LifecycleLeafExists -Path $live) {
            $null = Move-LifecycleRootToFailed -LivePath $live -FailedPath $failed `
                -AllowedRoot $LocalAppData -Label "初装 venv"
        }
        return
    }
    if (Test-LifecycleLeafExists -Path $backup) {
        Assert-LifecycleVenvBundle -Path $backup `
            -ExpectedMarkerSha256 ([string]$Journal.old_venv_marker_sha256) -Label "旧 venv 备份"
        if (Test-LifecycleLeafExists -Path $live) {
            $null = Move-LifecycleRootToFailed -LivePath $live -FailedPath $failed `
                -AllowedRoot $LocalAppData -Label "venv"
        }
        Move-LifecycleVerifiedDirectory -Source $backup -Destination $live `
            -AllowedRoot $LocalAppData -Label "旧 venv 恢复"
    }
    Assert-LifecycleVenvBundle -Path $live `
        -ExpectedMarkerSha256 ([string]$Journal.old_venv_marker_sha256) -Label "已恢复 venv"
}

function Complete-LifecycleInstallVenv {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName
    )

    $phaseAtEntry = [string]$Journal.phase
    $cleanupMayHaveStarted = $phaseAtEntry -in @("backup_cleanup", "committed")
    $preSwitchPhases = @("prepared", "venv_live_to_backup")
    $newLivePhases = @("venv_stage_to_live", "commit_started", "backup_cleanup", "committed")
    $live = [string]$Journal.venv_live
    $stage = [string]$Journal.venv_stage
    $backup = [string]$Journal.venv_backup
    $failed = [string]$Journal.venv_failed
    $liveExists = Test-LifecycleLeafExists -Path $live
    $stageExists = Test-LifecycleLeafExists -Path $stage
    $installBackupExists = Test-LifecycleLeafExists -Path $backup
    $installFailedExists = Test-LifecycleLeafExists -Path ([string]$Journal.venv_failed)
    if ($installFailedExists) {
        throw "安装 venv 出现 failed 隔离目录，已拒绝猜测：$failed"
    }
    if ($installBackupExists) {
        if (-not [bool]$Journal.venv_had_live) {
            throw "journal 声明无旧 venv，但出现了 backup。"
        }
        Assert-LifecycleVenvBundle -Path $backup `
            -ExpectedMarkerSha256 ([string]$Journal.old_venv_marker_sha256) -Label "安装旧 venv 备份"
    }
    if ($stageExists) {
        if ($phaseAtEntry -notin @("prepared", "venv_live_to_backup", "venv_stage_to_live")) {
            throw "安装 venv stage 与 journal 阶段矛盾。"
        }
        Assert-LifecycleVenvBundle -Path $stage `
            -ExpectedMarkerSha256 ([string]$Journal.new_venv_marker_sha256) -Label "安装 venv stage"
    }
    if ($liveExists) {
        Assert-LifecycleNoReparseTree -Path $live -Label "安装 venv live"
        $liveMarker = Get-LifecycleFileSha256 -Path (Join-Path $live "pyvenv.cfg") -Label "安装 venv live 标记"
        $liveIsNew = $liveMarker -ceq [string]$Journal.new_venv_marker_sha256
        $liveIsOld = [bool]$Journal.venv_had_live -and
            $liveMarker -ceq [string]$Journal.old_venv_marker_sha256
        if (-not $liveIsNew -and -not $liveIsOld) {
            throw "安装 venv live 与 journal 的新旧哈希均不一致。"
        }
        if ($liveIsNew -and $liveIsOld) {
            throw "安装 venv 新旧标记哈希相同，无法安全区分版本。"
        }
        if ($liveIsOld) {
            if ($preSwitchPhases -cnotcontains $phaseAtEntry) {
                throw "安装 venv 处于后续阶段但固定 live 仍是旧版。"
            }
            if (-not $stageExists -or $installBackupExists) {
                throw "安装 venv 的旧 live、stage 与 backup 拓扑矛盾。"
            }
            Set-LifecycleTransactionPhase -Journal $Journal -Phase "venv_live_to_backup" `
                -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
                -UserProfile $UserProfile -PluginName $PluginName
            Move-LifecycleVerifiedDirectory -Source $live -Destination $backup `
                -AllowedRoot $LocalAppData -Label "安装旧 venv 备份"
            $liveExists = $false
            $installBackupExists = $true
        }
        else {
            if ($newLivePhases -cnotcontains $phaseAtEntry) {
                throw "安装 venv 新 live 出现在 stage 激活阶段之前。"
            }
            if ($stageExists) {
                throw "安装 venv 的新 live 与 stage 同时存在，证据矛盾。"
            }
            if ([bool]$Journal.venv_had_live -and -not $installBackupExists -and -not $cleanupMayHaveStarted) {
                throw "安装 venv 新 live 已激活，但旧 backup 在清理阶段前缺失。"
            }
        }
    }
    if ($stageExists) {
        if ($liveExists) {
            throw "安装 venv stage 激活前固定 live 仍存在。"
        }
        Set-LifecycleTransactionPhase -Journal $Journal -Phase "venv_stage_to_live" `
            -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
            -UserProfile $UserProfile -PluginName $PluginName
        Move-LifecycleVerifiedDirectory -Source $stage -Destination $live `
            -AllowedRoot $LocalAppData -Label "安装 venv 激活"
    }
    elseif (-not $liveExists) {
        throw "安装 venv 的 live 与 stage 均缺失，已拒绝猜测。"
    }
    Assert-LifecycleVenvBundle -Path $live `
        -ExpectedMarkerSha256 ([string]$Journal.new_venv_marker_sha256) -Label "安装 venv live"
    if (-not $cleanupMayHaveStarted) {
        Set-LifecycleTransactionPhase -Journal $Journal -Phase "commit_started" `
            -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
            -UserProfile $UserProfile -PluginName $PluginName
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase "backup_cleanup" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    if ($installBackupExists) {
        Remove-LifecycleVerifiedDirectory -Path $backup -AllowedRoot $LocalAppData -Label "安装旧 venv 备份"
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase "committed" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    Remove-LifecycleTransactionJournal -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData
}

function Complete-LifecyclePluginTransaction {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName,
        [Parameter(Mandatory = $true)][string]$CodexCommandPath,
        [AllowNull()][string]$MarketplacePython,
        [Parameter(Mandatory = $true)][string]$MarketplaceModule,
        [switch]$ReapplyCodex
    )

    $phaseAtEntry = [string]$Journal.phase
    $cleanupMayHaveStarted = $phaseAtEntry -in @("backup_cleanup", "committed")
    if ([bool]$Journal.manages_venv) {
        Assert-LifecycleVenvBundle -Path ([string]$Journal.venv_live) `
            -ExpectedMarkerSha256 ([string]$Journal.new_venv_marker_sha256) -Label "待提交新 venv"
    }
    Assert-LifecyclePluginBundle -Path ([string]$Journal.plugin_live) `
        -ExpectedVersion ([string]$Journal.new_plugin_version) `
        -ExpectedManifestSha256 ([string]$Journal.new_plugin_manifest_sha256) `
        -PluginName $PluginName -Label "待提交新插件"
    if ($ReapplyCodex) {
        Invoke-LifecycleCodexAddAndVerify -CodexCommandPath $CodexCommandPath `
            -PluginReference ([string]$Journal.plugin_reference) `
            -PluginLive ([string]$Journal.plugin_live) `
            -ExpectedVersion ([string]$Journal.new_plugin_version)
    }
    else {
        $codexState = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
            -PluginReference ([string]$Journal.plugin_reference) -PluginLive ([string]$Journal.plugin_live)
        if (-not (Test-LifecycleCodexExpected -State $codexState -Installed $true `
            -Version ([string]$Journal.new_plugin_version))) {
            throw "Codex 状态无法证明新插件已完成安装。"
        }
    }
    foreach ($stagePath in @([string]$Journal.venv_stage, [string]$Journal.plugin_stage)) {
        if (Test-LifecycleLeafExists -Path $stagePath) {
            throw "提交证据中仍存在 stage，已拒绝删除或猜测：$stagePath"
        }
    }
    $venvFailedExists = Test-LifecycleLeafExists -Path ([string]$Journal.venv_failed)
    $pluginFailedExists = Test-LifecycleLeafExists -Path ([string]$Journal.plugin_failed)
    if ($venvFailedExists -or $pluginFailedExists) {
        throw "提交证据中出现 failed 隔离目录，已拒绝清理。"
    }
    $pluginBackupExists = Test-LifecycleLeafExists -Path ([string]$Journal.plugin_backup)
    if ([bool]$Journal.plugin_had_live -and -not $pluginBackupExists -and -not $cleanupMayHaveStarted) {
        throw "提交前旧插件 backup 无故缺失，已拒绝猜测。"
    }
    if ([bool]$Journal.plugin_had_live -and $pluginBackupExists) {
        Assert-LifecyclePluginBundle -Path ([string]$Journal.plugin_backup) `
            -ExpectedVersion ([string]$Journal.old_plugin_version) `
            -ExpectedManifestSha256 ([string]$Journal.old_plugin_manifest_sha256) `
            -PluginName $PluginName -Label "待清理旧插件备份"
    }
    elseif (-not [bool]$Journal.plugin_had_live -and $pluginBackupExists) {
        throw "无旧插件的提交出现 backup，已拒绝清理。"
    }
    $venvBackupExists = Test-LifecycleLeafExists -Path ([string]$Journal.venv_backup)
    if ([bool]$Journal.venv_had_live -and -not $venvBackupExists -and -not $cleanupMayHaveStarted) {
        throw "提交前旧 venv backup 无故缺失，已拒绝猜测。"
    }
    if ([bool]$Journal.venv_had_live -and $venvBackupExists) {
        Assert-LifecycleVenvBundle -Path ([string]$Journal.venv_backup) `
            -ExpectedMarkerSha256 ([string]$Journal.old_venv_marker_sha256) -Label "待清理旧 venv 备份"
    }
    elseif (-not [bool]$Journal.venv_had_live -and $venvBackupExists) {
        throw "无旧 venv 的提交出现 backup，已拒绝清理。"
    }
    if (-not $cleanupMayHaveStarted) {
        Set-LifecycleTransactionPhase -Journal $Journal -Phase "commit_started" `
            -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
            -UserProfile $UserProfile -PluginName $PluginName
    }
    Invoke-LifecycleMarketplaceAction -Action "commit" -Journal $Journal `
        -MarketplacePython $MarketplacePython -MarketplaceModule $MarketplaceModule

    Set-LifecycleTransactionPhase -Journal $Journal -Phase "backup_cleanup" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    if ([bool]$Journal.plugin_had_live -and $pluginBackupExists) {
        Remove-LifecycleVerifiedDirectory -Path ([string]$Journal.plugin_backup) `
            -AllowedRoot $UserProfile -Label "旧插件备份"
    }
    if ([bool]$Journal.venv_had_live -and $venvBackupExists) {
        Remove-LifecycleVerifiedDirectory -Path ([string]$Journal.venv_backup) `
            -AllowedRoot $LocalAppData -Label "旧 venv 备份"
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase "committed" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    Remove-LifecycleTransactionJournal -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData
}

function Rollback-LifecyclePluginTransaction {
    param(
        [Parameter(Mandatory = $true)][psobject]$Journal,
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName,
        [Parameter(Mandatory = $true)][string]$CodexCommandPath,
        [AllowNull()][string]$MarketplacePython,
        [Parameter(Mandatory = $true)][string]$MarketplaceModule
    )

    $entryPhase = [string]$Journal.phase
    $codexState = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
        -PluginReference ([string]$Journal.plugin_reference) -PluginLive ([string]$Journal.plugin_live)
    $codexIsOld = Test-LifecycleCodexExpected -State $codexState `
        -Installed ([bool]$Journal.old_codex_installed) -Version ([string]$Journal.old_plugin_version)
    $codexIsNew = Test-LifecycleCodexExpected -State $codexState -Installed $true `
        -Version ([string]$Journal.new_plugin_version)
    if (-not $codexIsOld -and -not $codexIsNew) {
        throw "Codex 当前版本既不是 journal 旧版也不是新版，已拒绝覆盖第三版本。"
    }
    $addCouldHaveStarted = $entryPhase -in @(
        "codex_add_started",
        "codex_add_completed",
        "commit_started",
        "backup_cleanup",
        "rollback_started",
        "committed",
        "rolled_back"
    )
    if (-not $addCouldHaveStarted -and -not $codexIsOld) {
        throw "Codex 在 add 开始前已经偏离 journal 旧状态，已拒绝猜测。"
    }
    if (-not [bool]$Journal.plugin_had_live -and
        (Test-LifecycleLeafExists -Path ([string]$Journal.plugin_live)) -and
        [string]$Journal.phase -notin @("plugin_stage_to_live", "codex_add_started", "codex_add_completed", `
            "commit_started", "backup_cleanup", "rollback_started", "committed", "rolled_back")) {
        throw "无旧插件事务在激活阶段前出现固定 live，已拒绝隔离可能的并发目录。"
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase "rollback_started" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    if (-not [bool]$Journal.old_codex_installed) {
        Invoke-LifecycleCodexRemoveAndVerify -CodexCommandPath $CodexCommandPath `
            -PluginReference ([string]$Journal.plugin_reference) -PluginLive ([string]$Journal.plugin_live)
    }
    Restore-LifecyclePluginVersion -Journal $Journal -UserProfile $UserProfile -PluginName $PluginName
    if ([bool]$Journal.manages_venv) {
        Restore-LifecycleVenvVersion -Journal $Journal -LocalAppData $LocalAppData
    }
    Invoke-LifecycleMarketplaceAction -Action "recover" -Journal $Journal `
        -MarketplacePython $MarketplacePython -MarketplaceModule $MarketplaceModule
    if ([bool]$Journal.old_codex_installed) {
        Invoke-LifecycleCodexAddAndVerify -CodexCommandPath $CodexCommandPath `
            -PluginReference ([string]$Journal.plugin_reference) `
            -PluginLive ([string]$Journal.plugin_live) `
            -ExpectedVersion ([string]$Journal.old_plugin_version)
    }
    else {
        $state = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
            -PluginReference ([string]$Journal.plugin_reference) -PluginLive ([string]$Journal.plugin_live)
        if ([bool]$state.installed) {
            throw "Codex 仍报告无旧版事务的插件已安装。"
        }
    }
    Set-LifecycleTransactionPhase -Journal $Journal -Phase "rolled_back" `
        -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData `
        -UserProfile $UserProfile -PluginName $PluginName
    if ([bool]$Journal.manages_plugin) {
        Remove-LifecycleVerifiedDirectory -Path ([string]$Journal.plugin_stage) `
            -AllowedRoot $UserProfile -Label "回滚插件暂存目录"
        Remove-LifecycleVerifiedDirectory -Path ([string]$Journal.plugin_failed) `
            -AllowedRoot $UserProfile -Label "回滚插件失败版本"
    }
    if ([bool]$Journal.manages_venv) {
        Remove-LifecycleVerifiedDirectory -Path ([string]$Journal.venv_stage) `
            -AllowedRoot $LocalAppData -Label "回滚 venv 暂存目录"
        Remove-LifecycleVerifiedDirectory -Path ([string]$Journal.venv_failed) `
            -AllowedRoot $LocalAppData -Label "回滚 venv 失败版本"
    }
    Remove-LifecycleTransactionJournal -LifecycleDirectory $LifecycleDirectory -LocalAppData $LocalAppData
}

function Invoke-LifecycleTransactionRecovery {
    param(
        [Parameter(Mandatory = $true)][string]$LifecycleDirectory,
        [Parameter(Mandatory = $true)][string]$LocalAppData,
        [Parameter(Mandatory = $true)][string]$UserProfile,
        [Parameter(Mandatory = $true)][string]$PluginName,
        [AllowNull()][string]$CodexCommandPath,
        [AllowNull()][string]$MarketplacePython,
        [Parameter(Mandatory = $true)][string]$MarketplaceModule,
        [switch]$ForceRollback
    )

    $journal = Read-LifecycleJournalObject -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName
    if ($null -eq $journal) {
        return $null
    }
    if ([string]$journal.operation_kind -eq "install-venv") {
        if ($ForceRollback) {
            throw "初装 venv 事务没有旧版，不能强制猜测回滚；请重新运行正常恢复。"
        }
        Complete-LifecycleInstallVenv -Journal $journal -LifecycleDirectory $LifecycleDirectory `
            -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName
        return [pscustomobject]@{ operation_id = [string]$journal.operation_id; resolution = "committed" }
    }
    if (-not $CodexCommandPath) {
        throw "待恢复事务涉及 Codex，但 Codex CLI 不可用。"
    }
    if ($ForceRollback) {
        Rollback-LifecyclePluginTransaction -Journal $journal -LifecycleDirectory $LifecycleDirectory `
            -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName `
            -CodexCommandPath $CodexCommandPath -MarketplacePython $MarketplacePython `
            -MarketplaceModule $MarketplaceModule
        return [pscustomobject]@{ operation_id = [string]$journal.operation_id; resolution = "rolled_back" }
    }

    $commitPhases = @("codex_add_completed", "commit_started", "backup_cleanup", "committed")
    $shouldCommit = $commitPhases -ccontains [string]$journal.phase
    $reapplyCodex = $false
    if ([string]$journal.phase -eq "codex_add_started") {
        $state = Get-LifecycleCodexState -CodexCommandPath $CodexCommandPath `
            -PluginReference ([string]$journal.plugin_reference) -PluginLive ([string]$journal.plugin_live)
        $newState = Test-LifecycleCodexExpected -State $state -Installed $true `
            -Version ([string]$journal.new_plugin_version)
        $oldState = Test-LifecycleCodexExpected -State $state `
            -Installed ([bool]$journal.old_codex_installed) -Version ([string]$journal.old_plugin_version)
        if ($newState) {
            $shouldCommit = $true
            $reapplyCodex = $oldState
        }
        elseif (-not $oldState) {
            throw "Codex add 中断后的状态既不是 journal 新版也不是旧版，已保留全部目录。"
        }
    }
    if ($shouldCommit) {
        Complete-LifecyclePluginTransaction -Journal $journal -LifecycleDirectory $LifecycleDirectory `
            -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName `
            -CodexCommandPath $CodexCommandPath -MarketplacePython $MarketplacePython `
            -MarketplaceModule $MarketplaceModule -ReapplyCodex:$reapplyCodex
        return [pscustomobject]@{ operation_id = [string]$journal.operation_id; resolution = "committed" }
    }
    Rollback-LifecyclePluginTransaction -Journal $journal -LifecycleDirectory $LifecycleDirectory `
        -LocalAppData $LocalAppData -UserProfile $UserProfile -PluginName $PluginName `
        -CodexCommandPath $CodexCommandPath -MarketplacePython $MarketplacePython `
        -MarketplaceModule $MarketplaceModule
    return [pscustomobject]@{ operation_id = [string]$journal.operation_id; resolution = "rolled_back" }
}
