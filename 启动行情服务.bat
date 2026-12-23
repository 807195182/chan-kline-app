@echo off
chcp 65001 >nul
title 缠论K线 · 本机行情服务
cd /d "%~dp0"

echo.
echo   目录: %CD%
echo   端口: 8443（HTTPS，唯一入口；默认监听 0.0.0.0 与 ::，局域网可达）
echo.
echo   启动后会打印：本机 / 局域网 / 远程(Tailscale，如已配置) 地址。
echo   手机同 WiFi 用「局域网」地址；外出用 Tailscale（tools\phone-link.bat 取链接）。
echo   仅本机使用：先执行 set KLINE_LAN=0 再运行本文件（只绑回环）。
echo   本地 CA 会自动装入当前用户受信任根存储，本机 https://127.0.0.1:8443 无证书警告；
echo   手机同 WiFi 首次按 https://局域网IP:8443/setup 安装 CA，之后添加到主屏幕。
echo   注意：局域网内设备都能访问，只在自家网络用；不要用公网隧道裸奔暴露。
echo.

python server.py

echo.
echo   服务已退出。按任意键关闭窗口。
pause >nul
