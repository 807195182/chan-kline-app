# Remove the logon task. The running server is NOT stopped by this.
#   powershell -ExecutionPolicy Bypass -File tools\service-uninstall.ps1
$name = 'KlineLocalServer'
$t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if (-not $t) { Write-Output 'task is not registered, nothing to do'; exit 0 }
Unregister-ScheduledTask -TaskName $name -Confirm:$false
Write-Output ('removed scheduled task: ' + $name)
Write-Output 'the server process itself is still running; kill it with:'
Write-Output '  Get-NetTCPConnection -LocalPort 8443 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }'
