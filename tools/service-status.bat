@echo off
REM Show whether the kline server is up, and what the logon task looks like.
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$n='KlineLocalServer';" ^
  "Write-Host '--- port 8443 ---' -ForegroundColor Cyan;" ^
  "$c = Get-NetTCPConnection -LocalPort 8443 -State Listen -ErrorAction SilentlyContinue;" ^
  "if ($c) { $c | Select-Object LocalAddress,LocalPort,OwningProcess | Format-Table -AutoSize | Out-String | Write-Host; $p = Get-Process -Id ($c | Select-Object -First 1 -ExpandProperty OwningProcess) -ErrorAction SilentlyContinue; if ($p) { Write-Host ('process: ' + $p.ProcessName + ' pid ' + $p.Id + ' started ' + $p.StartTime) -ForegroundColor Green } } else { Write-Host 'NOT listening - server is down' -ForegroundColor Red };" ^
  "Write-Host '--- logon task ---' -ForegroundColor Cyan;" ^
  "$t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue;" ^
  "if ($t) { $i = Get-ScheduledTaskInfo -TaskName $n; Write-Host ('state: ' + $t.State + '  last: ' + $i.LastRunTime + '  result: 0x' + ('{0:X}' -f $i.LastTaskResult)) } else { Write-Host 'task not registered' -ForegroundColor Yellow };" ^
  "Write-Host '--- tail of server.log ---' -ForegroundColor Cyan;" ^
  "if (Test-Path '%~dp0server.log') { Get-Content '%~dp0server.log' -Tail 6 }"
echo.
pause
