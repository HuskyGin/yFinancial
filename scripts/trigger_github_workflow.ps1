<#
.SYNOPSIS
    通过 GitHub CLI (gh) 准点触发 yFinancial 的 GitHub Actions workflow_dispatch，
    绕过 GitHub Actions 免费 cron 8~13 小时延迟。
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("premarket", "postmarket")]
    [string]$Mode,
    [string]$Date = "",
    [switch]$Force,
    [switch]$DryRun,
    [switch]$IgnoreHoliday,
    [string]$Repo = "HuskyGin/yFinancial",
    [string]$Ref = "main",
    [int]$MaxRetries = 3,
    [int]$RetryDelaySeconds = 15
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$CacheDir = Join-Path $ProjectRoot "cache"
if (-not (Test-Path $CacheDir)) {
    New-Item -ItemType Directory -Path $CacheDir -Force | Out-Null
}
$LogFile = Join-Path $CacheDir "trigger_schedule.log"

$TaipeiTz = [System.TimeZoneInfo]::FindSystemTimeZoneById("Taipei Standard Time")
$NowTaipei = [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $TaipeiTz)
$Timestamp = $NowTaipei.ToString("yyyy-MM-dd HH:mm:ss")

function Write-TriggerLog {
    param([string]$Message)
    $line = "[$Timestamp TST] [$Mode] $Message"
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    Write-Output $line
}

# 1. 自动排程（未指定 -Date 且未 -IgnoreHoliday）下执行前置防呆，避免浪费 runner
if ([string]::IsNullOrWhiteSpace($Date) -and -not $IgnoreHoliday) {
    if ($NowTaipei.DayOfWeek -eq [DayOfWeek]::Saturday -or $NowTaipei.DayOfWeek -eq [DayOfWeek]::Sunday) {
        Write-TriggerLog "SKIP: 周末非交易日 ($($NowTaipei.DayOfWeek))，跳过触发。"
        exit 0
    }
    if (-not $Force) {
        if ($Mode -eq "premarket") {
            $WindowStart = $NowTaipei.Date.AddHours(6).AddMinutes(30)
            $Cutoff = $NowTaipei.Date.AddHours(8).AddMinutes(45)
            if ($NowTaipei -lt $WindowStart) {
                Write-TriggerLog "SKIP: 尚未达盘前执行视窗起始 06:30 TST（当前 $($NowTaipei.ToString('HH:mm'))），跳过触发。"
                exit 0
            }
            if ($NowTaipei -ge $Cutoff) {
                Write-TriggerLog "SKIP: 已达盘前截止 08:45 TST（当前 $($NowTaipei.ToString('HH:mm'))），跳过触发。"
                exit 0
            }
        } else {
            $WindowStart = $NowTaipei.Date.AddHours(15)
            $WindowEnd = $NowTaipei.Date.AddHours(22)
            if ($NowTaipei -lt $WindowStart) {
                Write-TriggerLog "SKIP: 尚未达盘后执行视窗起始 15:00 TST（当前 $($NowTaipei.ToString('HH:mm'))），跳过触发。"
                exit 0
            }
            if ($NowTaipei -ge $WindowEnd) {
                Write-TriggerLog "SKIP: 已达盘后执行视窗截止 22:00 TST（当前 $($NowTaipei.ToString('HH:mm'))），跳过触发。"
                exit 0
            }
        }
    }
}

# 2. 解析 gh CLI 路径
$GhExe = $null
$GhCmd = Get-Command "gh" -ErrorAction SilentlyContinue
if ($GhCmd) {
    $GhExe = $GhCmd.Source
} else {
    $Candidates = @(
        "C:\Program Files\GitHub CLI\gh.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\GitHub CLI\gh.exe")
    )
    foreach ($c in $Candidates) {
        if (Test-Path $c) { $GhExe = $c; break }
    }
}
if (-not $GhExe) {
    Write-TriggerLog "ERROR: 找不到 gh CLI，请先安装并执行 gh auth login。"
    exit 1
}

$WorkflowFile = if ($Mode -eq "premarket") { "premarket.yml" } else { "postmarket.yml" }
$ArgsList = @("workflow", "run", $WorkflowFile, "--repo", $Repo, "--ref", $Ref)
if (-not [string]::IsNullOrWhiteSpace($Date)) { $ArgsList += @("-f", "date=$Date") }
if ($Force) { $ArgsList += @("-f", "force=true") }
if ($DryRun) { $ArgsList += @("-f", "dry_run=true") }
if ($IgnoreHoliday) { $ArgsList += @("-f", "ignore_holiday=true") }

# 3. 带重试调用 gh workflow run（应对开机刚联网的短暂抖动）
$LastError = ""
for ($attempt = 1; $attempt -le $MaxRetries; $attempt++) {
    try {
        $output = & $GhExe @ArgsList 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-TriggerLog "OK (attempt $attempt): 已触发 $WorkflowFile (ref=$Ref, date=$(if($Date){$Date}else{'today'})) $($output -join ' ')"
            exit 0
        }
        $LastError = ($output -join " ").Trim()
    } catch {
        $LastError = $_.Exception.Message
    }
    Write-TriggerLog "WARN (attempt $attempt/$MaxRetries): 触发失败 - $LastError"
    if ($attempt -lt $MaxRetries) {
        Start-Sleep -Seconds $RetryDelaySeconds
    }
}

Write-TriggerLog "ERROR: 重试 $MaxRetries 次仍失败 - $LastError"
exit 1
