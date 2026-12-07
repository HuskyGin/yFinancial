param(
    [switch]$Mock,
    [switch]$DryRun,
    [switch]$Force,
    [switch]$IgnoreHoliday,
    [string]$Date = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$env:PYTHONUTF8 = "1"
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Host "[ERROR] 找不到虛擬環境 $VenvPython，請先執行 setup-yFinancial.ps1。" -ForegroundColor Red
    exit 1
}

$ArgsList = @("-m", "src.main", "--mode", "premarket")
if ($Mock) { $ArgsList += "--mock" }
if ($DryRun) { $ArgsList += "--dry-run" }
if ($Force) { $ArgsList += "--force" }
if ($IgnoreHoliday) { $ArgsList += "--ignore-holiday" }
if ($Date -ne "") { $ArgsList += @("--date", $Date) }

Write-Host ">>> 啟動 Google ADK 台股盤前早報管線..." -ForegroundColor Cyan
& $VenvPython @ArgsList
exit $LASTEXITCODE
