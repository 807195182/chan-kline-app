@echo off
REM Double-click to remove the logon task. The running server keeps running.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service-uninstall.ps1"
echo.
pause
