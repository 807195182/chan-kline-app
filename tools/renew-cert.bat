@echo off
REM =====================================================================
REM  Renew the Tailscale (Let's Encrypt) cert used by the :8443 listener.
REM
REM  Why: the real cert is what lets phones install the page as a PWA
REM  without a self-signed warning. Tailscale issues it for 90 days and
REM  does NOT auto-renew it, so this runs on every service start.
REM
REM  Silent failure is fine: the listener falls back to the local CA cert
REM  (phones that installed ca.crt keep working).
REM =====================================================================
setlocal
set "HERE=%~dp0"
set "CRT=%HERE%certs\tailscale.crt"
set "KEY=%HERE%certs\tailscale.key"
set "TS=%ProgramFiles%\Tailscale\tailscale.exe"
if not exist "%TS%" (
  where /q tailscale
  if errorlevel 1 (
    echo [renew] tailscale.exe not found, keep current cert.
    exit /b 1
  )
  set "TS=tailscale"
)

REM Detect this node's MagicDNS name at runtime (no hostname hardcoded).
set "PY=C:\PYTHON313\python.exe"
if not exist "%PY%" set "PY=python"
set "NAME="
for /f "usebackq delims=" %%N in (`""%PY%" "%HERE%make_cert.py" --ts-name"`) do set "NAME=%%N"
if not defined NAME (
  echo [renew] cannot detect this node's MagicDNS name, keep current cert.
  exit /b 1
)

"%TS%" cert --cert-file="%CRT%" --key-file="%KEY%" %NAME% >nul 2>&1
if errorlevel 1 (
  echo [renew] tailscale cert failed ^(not logged in / HTTPS certs off / cert not yet due^), keep current cert.
  exit /b 1
)
echo [renew] tailscale cert refreshed: %NAME%
exit /b 0
