@echo off
REM =====================================================================
REM  Restart the local kline server (run this after server.py changed).
REM 1) kill whatever listens on 8443  2) start via scheduled task
REM 3) wait & verify.  No blanket "taskkill /im pythonw.exe": that would
REM take down unrelated python scripts of yours.
REM  Everything below is plain ASCII on purpose: cmd.exe garbles UTF-8
REM  batch files on a GBK console, and a garbled status line is worse
REM  than no status line.
REM =====================================================================
setlocal
cd /d "%~dp0.."
set KLINE_LAN=1

echo [1/3] stopping whatever listens on 8443 ...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /c:":8443 " ^| findstr /i "LISTENING"') do (
  echo       kill pid %%p
  taskkill /f /pid %%p >nul 2>&1
)
ping -n 3 127.0.0.1 >nul

echo [2/3] starting via scheduled task "KlineLocalServer" ...
echo [service] %DATE% %TIME% restart-by-bat >> "tools\server.log"
schtasks /run /tn "KlineLocalServer" >nul 2>&1
if errorlevel 1 (
  echo       task run failed, fallback to direct start
  start "" "C:\PYTHON313\pythonw.exe" server.py
)

echo [3/3] waiting for https://127.0.0.1:8443/ ...
set /a TRIES=0
:wait
ping -n 2 127.0.0.1 >nul
netstat -ano | findstr /c:":8443 " | findstr /i "LISTENING" >nul
if not errorlevel 1 goto ok
set /a TRIES+=1
if %TRIES% lss 25 goto wait
echo.
echo [FAILED] port 8443 is still closed. Last 20 log lines:
echo ---------------------------------------------------------
powershell -NoProfile -Command "if (Test-Path 'tools\server.log') { Get-Content 'tools\server.log' -Tail 20 }"
echo ---------------------------------------------------------
if /i not "%~1"=="nopause" pause
exit /b 1

:ok
echo.
echo [OK] server is up, current addresses (no stale IP):
"C:\PYTHON313\python.exe" server.py --lan-urls
echo      check    https://127.0.0.1:8443/api/version
echo.
echo You can close this window.
if /i not "%~1"=="nopause" timeout /t 12 >nul
exit /b 0
