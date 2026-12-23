@echo off
REM Double-click to register the logon task (no need to touch the execution policy).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0service-install.ps1"
echo.
pause
