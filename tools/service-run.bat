@echo off
REM =====================================================================
REM  Kline local server launcher.
REM  Called by scheduled task "KlineLocalServer" at every logon.
REM  Can also be double-clicked to start it by hand.
REM
REM  Serves https://<host>:8443 for the phone (LAN + Tailscale).
REM  Single port: 8443 (https) for LAN + Tailscale. Nothing else is opened.
REM =====================================================================
setlocal
cd /d "%~dp0.."
set KLINE_LAN=1

REM 外盘期货源顺序（可选，不设就用 sina,yfinance,fba）：
REM   set KLINE_HF_SOURCES=yfinance,fba,sina
REM   set KLINE_HF_CACHE_TTL=300
REM 单项强制可在浏览器里加 &src=yfinance / &src=fba / &src=sina

REM Already listening on 8443 -> another instance owns the port, do nothing.
netstat -ano | findstr /c:":8443 " | findstr /i "LISTENING" >nul
if not errorlevel 1 (
  echo [service] 8443 already in use, skip.
  exit /b 0
)

REM Refresh the Tailscale real cert first: it expires every 90 days and
REM Tailscale does not renew it by itself. Failure keeps the old cert.
call "%~dp0renew-cert.bat" >> "tools\server.log" 2>&1

REM Rotate the log once it passes 5 MB, so it never grows without bound.
if exist "tools\server.log" (
  for %%A in ("tools\server.log") do if %%~zA GTR 5242880 (
    move /y "tools\server.log" "tools\server.1.log" >nul 2>&1
  )
)

echo [service] %DATE% %TIME% start >> "tools\server.log"

REM pythonw = no console window; stdout/stderr still land in the log file.
"C:\PYTHON313\pythonw.exe" server.py >> "tools\server.log" 2>&1
