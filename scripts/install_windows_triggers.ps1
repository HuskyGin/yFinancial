<#
.SYNOPSIS
    在 Windows Task Scheduler 注册 yFinancial 盘前 (07:20) 与盘后 (16:25) 准点触发任务，
    通过本机 gh CLI 秒级触发 GitHub Actions workflow_dispatch。
#>
param(
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$TriggerScript = Join-Path $PSScriptRoot "trigger_github_workflow.ps1"
if (-not (Test-Path $TriggerScript)) {
    throw "找不到触发脚本：$TriggerScript"
}

$Tasks = @(
    @{
        Name = "yFinancial-Premarket-Trigger"
        Mode = "premarket"
        Time = "07:20"
        Desc = "周一至周五 07:20 TST 通过 gh workflow run 准点触发 yFinancial 盘前早报"
    },
    @{
        Name = "yFinancial-Postmarket-Trigger"
        Mode = "postmarket"
        Time = "16:25"
        Desc = "周一至周五 16:25 TST 通过 gh workflow run 准点触发 yFinancial 盘后总结"
    }
)

if ($Unregister) {
    foreach ($t in $Tasks) {
        Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false -ErrorAction SilentlyContinue
        Write-Output "已注销任务：$($t.Name)"
    }
    exit 0
}

$Days = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RunOnlyIfNetworkAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -MultipleInstances IgnoreNew

foreach ($t in $Tasks) {
    $ArgString = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$TriggerScript`" -Mode $($t.Mode)"
    $Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $ArgString -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
    $Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Days -At $t.Time
    Register-ScheduledTask `
        -TaskName $t.Name `
        -Action $Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Description $t.Desc `
        -Force | Out-Null
    Write-Output "已注册任务：$($t.Name) (周一至周五 $($t.Time) TST)"
}
