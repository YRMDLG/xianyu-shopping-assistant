[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$GenerateLock
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$RuntimeDir = Join-Path $ProjectRoot ".runtime"
$PythonExe = Join-Path $RuntimeDir "python.exe"
$LockFile = Join-Path $ProjectRoot "requirements.lock"
$PythonVersion = "3.12.10"
$InstallerUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe"

function Assert-ProjectPython {
    if (-not (Test-Path -LiteralPath $PythonExe)) {
        throw "未找到项目 Python：$PythonExe"
    }

    $actual = & $PythonExe -c "import platform; print(platform.python_version())"
    if ($LASTEXITCODE -ne 0 -or $actual.Trim() -ne $PythonVersion) {
        throw "项目 Python 版本不正确：期望 $PythonVersion，实际 $actual"
    }
}

function Remove-ProjectPythonRegistration {
    $versionKey = "HKCU:\Software\Python\PythonCore\3.12"
    $installKey = Join-Path $versionKey "InstallPath"
    if (-not (Test-Path -LiteralPath $installKey)) {
        return
    }

    $registeredPath = (Get-Item -LiteralPath $installKey).GetValue("")
    if (-not $registeredPath) {
        return
    }

    $registeredFullPath = [System.IO.Path]::GetFullPath($registeredPath).TrimEnd("\")
    $runtimeFullPath = [System.IO.Path]::GetFullPath($RuntimeDir).TrimEnd("\")
    if ($registeredFullPath -eq $runtimeFullPath) {
        Remove-Item -LiteralPath $versionKey -Recurse -Force
        Write-Host "已移除项目 Python 的 py launcher 注册，不影响现有 Python。"
    }
}

function Install-ProjectPython {
    New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
    $installer = Join-Path ([System.IO.Path]::GetTempPath()) "python-$PythonVersion-amd64.exe"

    Write-Host "正在下载 Python $PythonVersion 官方安装器..."
    Invoke-WebRequest -Uri $InstallerUrl -OutFile $installer -UseBasicParsing

    $signature = Get-AuthenticodeSignature -LiteralPath $installer
    if ($signature.Status -ne "Valid") {
        throw "Python 安装器签名无效：$($signature.Status)"
    }
    if ($signature.SignerCertificate.Subject -notmatch "Python Software Foundation") {
        throw "Python 安装器签名者不是 Python Software Foundation。"
    }

    $arguments = @(
        "/quiet"
        "InstallAllUsers=0"
        "TargetDir=$RuntimeDir"
        "Include_launcher=0"
        "Include_pip=1"
        "Include_test=0"
        "AssociateFiles=0"
        "Shortcuts=0"
        "PrependPath=0"
    )
    $process = Start-Process -FilePath $installer -ArgumentList $arguments -Wait -PassThru -WindowStyle Hidden
    if ($process.ExitCode -ne 0) {
        throw "Python 安装失败，退出码：$($process.ExitCode)"
    }
    Assert-ProjectPython
}

if ($Check) {
    Assert-ProjectPython
    if (-not (Test-Path -LiteralPath $LockFile)) {
        throw "缺少依赖锁文件：$LockFile"
    }
    & $PythonExe -m pip check
    if ($LASTEXITCODE -ne 0) {
        throw "项目依赖完整性检查失败。"
    }
    Write-Host "项目 Python $PythonVersion 与依赖检查通过。"
    exit 0
}

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Install-ProjectPython
} else {
    Assert-ProjectPython
}
Remove-ProjectPythonRegistration

& $PythonExe -m pip install --disable-pip-version-check --upgrade "pip==25.1.1"
if ($LASTEXITCODE -ne 0) {
    throw "pip 安装失败。"
}

if ($GenerateLock) {
    & $PythonExe -m pip install --disable-pip-version-check "pip-tools==7.5.0"
    if ($LASTEXITCODE -ne 0) {
        throw "pip-tools 安装失败。"
    }
    Push-Location $ProjectRoot
    try {
        & $PythonExe -m piptools compile pyproject.toml --extra dev --generate-hashes --allow-unsafe --strip-extras --quiet --resolver backtracking --output-file requirements.lock
        if ($LASTEXITCODE -ne 0) {
            throw "依赖锁生成失败。"
        }
    } finally {
        Pop-Location
    }
}

if (-not (Test-Path -LiteralPath $LockFile)) {
    throw "缺少 requirements.lock；首次运行请添加 -GenerateLock。"
}

& $PythonExe -m pip install --disable-pip-version-check --require-hashes -r $LockFile
if ($LASTEXITCODE -ne 0) {
    throw "锁定依赖安装失败。"
}

Write-Host "项目 Python $PythonVersion 与锁定依赖已准备完成。"



