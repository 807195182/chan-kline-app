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
set "PY=C:\PYTHON313\python.exe"
if not exist "%PY%" set "PY=python"

REM 所有外部命令的短超时与快速失败回退都在 make_cert.py 里；
REM 证书还有 30 天以上有效期时直接跳过，不阻塞服务启动。
"%PY%" "%HERE%make_cert.py" --renew-ts
exit /b %errorlevel%
