# Register the kline server as a logon task.
# Safe to run again: it replaces the previous task with the same name.
#   powershell -ExecutionPolicy Bypass -File tools\service-install.ps1

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$bat  = Join-Path $root 'tools\service-run.bat'
$name = 'KlineLocalServer'

if (-not (Test-Path $bat)) { throw "launcher not found: $bat" }

Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue

$action = New-ScheduledTaskAction -Execute $bat -WorkingDirectory (Join-Path $root 'tools')
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
# 30s after logon: let the network stack and the Tailscale service come up first.
$trigger.Delay = 'PT30S'

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$settings.DisallowStartIfOnBatteries = $false
# 默认 BelowNormal 在低内存机器上会让启动链卡在换页；Normal 与手工启动一致。
$settings.Priority = 5

Register-ScheduledTask -TaskName $name `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -RunLevel Limited `
    -Description 'Kline K-line server: single https port 8443 (LAN + Tailscale + local browser).' | Out-Null

$t = Get-ScheduledTask -TaskName $name
$i = Get-ScheduledTaskInfo -TaskName $name
Write-Output ("registered : " + $t.TaskName)
Write-Output ("state      : " + $t.State)
Write-Output ("trigger    : at logon, 30s delay, user " + $me)
Write-Output ("action     : " + $bat)
Write-Output ("next run   : " + $i.NextRunTime)
