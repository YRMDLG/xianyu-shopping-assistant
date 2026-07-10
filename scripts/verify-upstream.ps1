[CmdletBinding()]
param(
    [switch]$VerifyRecorded
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$ProjectPython = Join-Path $ProjectRoot ".runtime\python.exe"
$ReportPath = Join-Path $ProjectRoot "docs\UPSTREAM_BASELINE.md"
$Commit = "dd65adff42b31aaa6271069445d9d798dd3f61bd"
$Repository = "https://github.com/fancyboi999/goofish-cli.git"
$Checkout = Join-Path ([System.IO.Path]::GetTempPath()) "xianyu-shopping-assistant-upstream\goofish-cli"
$VenvPython = Join-Path $Checkout ".venv\Scripts\python.exe"

if ($VerifyRecorded) {
    if (-not (Test-Path -LiteralPath $ReportPath)) {
        throw "缺少上游基线报告：$ReportPath"
    }
    $report = Get-Content -LiteralPath $ReportPath -Raw -Encoding UTF8
    $required = @(
        $Commit,
        "python -m pytest -q",
        "python -m ruff check src tests",
        "python -m build",
        "安装退出码",
        "pytest 退出码",
        "ruff 退出码",
        "build 退出码"
    )
    foreach ($text in $required) {
        if (-not $report.Contains($text)) {
            throw "上游基线报告缺少字段：$text"
        }
    }
    Write-Host "上游基线报告字段验证通过。"
    exit 0
}

if (-not (Test-Path -LiteralPath $ProjectPython)) {
    throw "缺少项目 Python，请先执行 scripts\bootstrap-dev.ps1。"
}

New-Item -ItemType Directory -Force -Path $Checkout | Out-Null
if (-not (Test-Path -LiteralPath (Join-Path $Checkout ".git"))) {
    & git -C $Checkout init | Out-Null
    & git -C $Checkout remote add origin $Repository
}
& git -C $Checkout fetch --depth 1 origin $Commit
if ($LASTEXITCODE -ne 0) {
    throw "无法获取 goofish-cli 固定提交。"
}
& git -C $Checkout checkout --detach $Commit
if ($LASTEXITCODE -ne 0) {
    throw "无法检出 goofish-cli 固定提交。"
}

if (-not (Test-Path -LiteralPath $VenvPython)) {
    & $ProjectPython -m venv (Join-Path $Checkout ".venv")
    if ($LASTEXITCODE -ne 0) {
        throw "无法创建上游隔离虚拟环境。"
    }
}

function Invoke-CapturedCommand {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )

    $stdoutPath = Join-Path ([System.IO.Path]::GetTempPath()) "goofish-$Name-stdout.log"
    $stderrPath = Join-Path ([System.IO.Path]::GetTempPath()) "goofish-$Name-stderr.log"
    $process = Start-Process `
        -FilePath $VenvPython `
        -ArgumentList $Arguments `
        -WorkingDirectory $Checkout `
        -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath `
        -Wait `
        -PassThru `
        -WindowStyle Hidden

    $output = @()
    if (Test-Path -LiteralPath $stdoutPath) {
        $output += Get-Content -LiteralPath $stdoutPath -Encoding UTF8 -Tail 120
    }
    if (Test-Path -LiteralPath $stderrPath) {
        $output += Get-Content -LiteralPath $stderrPath -Encoding UTF8 -Tail 120
    }
    return [PSCustomObject]@{
        Name = $Name
        ExitCode = $process.ExitCode
        Output = ($output -join [Environment]::NewLine)
    }
}

$install = Invoke-CapturedCommand -Name "install" -Arguments @(
    "-m", "pip", "install", "--disable-pip-version-check", "-e", "$Checkout[dev]", "build"
)
$pytest = Invoke-CapturedCommand -Name "pytest" -Arguments @("-m", "pytest", "-q")
$ruff = Invoke-CapturedCommand -Name "ruff" -Arguments @("-m", "ruff", "check", "src", "tests")
$build = Invoke-CapturedCommand -Name "build" -Arguments @("-m", "build")
$pythonVersion = & $VenvPython -c "import platform; print(platform.python_version())"
$recordedAt = Get-Date -Format "yyyy-MM-dd HH:mm:ss zzz"

function Format-ResultBlock {
    param([Parameter(Mandatory = $true)]$Result)
    $safeOutput = if ([string]::IsNullOrWhiteSpace($Result.Output)) { "（无输出）" } else { $Result.Output }
    return @"
### $($Result.Name)

- 退出码：$($Result.ExitCode)

``````text
$safeOutput
``````
"@
}

$report = @"
# goofish-cli 固定版本原始基线

> 记录时间：$recordedAt  
> 仓库：$Repository  
> 固定提交：$Commit  
> Python：$pythonVersion  
> 工作目录：系统临时目录（不属于本项目源码）

## 执行命令

- 安装：python -m pip install -e ".[dev]" build
- pytest：python -m pytest -q
- ruff：python -m ruff check src tests
- build：python -m build

## 结果摘要

- 安装退出码：$($install.ExitCode)
- pytest 退出码：$($pytest.ExitCode)
- ruff 退出码：$($ruff.ExitCode)
- build 退出码：$($build.ExitCode)

上游命令失败时仍按真实结果保留。本报告只建立参考基线，不把上游失败解释为本项目通过或失败。

$(Format-ResultBlock $install)
$(Format-ResultBlock $pytest)
$(Format-ResultBlock $ruff)
$(Format-ResultBlock $build)
"@

[System.IO.File]::WriteAllText($ReportPath, $report, [System.Text.UTF8Encoding]::new($false))
Write-Host "上游基线已写入：$ReportPath"


