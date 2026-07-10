[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

$RuntimeRoot = Join-Path $env:LOCALAPPDATA "XianyuShoppingAssistant"
$PythonExe = Join-Path $RuntimeRoot "venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    [Console]::Error.WriteLine("闲鱼选品助手运行时不存在，请先执行 install.ps1。")
    exit 2
}

& $PythonExe -m xianyu_shopping_assistant.mcp_server
exit $LASTEXITCODE

