@echo off
REM 手工启动用（会留一个控制台窗口，方便看报错）。
REM 开机自启走的是 tools\service-run.bat（计划任务 KlineLocalServer，pythonw 无窗口）。
REM Logs go to tools\server.log (append).
REM 只有一个端口：8443（https），本机 / 局域网 / Tailscale 都走它。
chcp 65001 >nul
cd /d "%~dp0.."
set KLINE_LAN=1

REM 8443 已在监听就认为服务在跑，别起第二份。
netstat -ano | findstr /c:":8443 " | findstr /i "LISTENING" >nul
if not errorlevel 1 (
  echo [start-lan] port 8443 already in use, skip.
  exit /b 0
)

REM Tailscale 真证书 90 天到期且不会自动续，启动前先续一次（失败就沿用旧证书）。
call "%~dp0renew-cert.bat" >> tools\server.log 2>&1

echo [start-lan] %DATE% %TIME% starting server ... >> tools\server.log
"C:\PYTHON313\python.exe" server.py >> tools\server.log 2>&1
