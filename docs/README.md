# chan-kline-app 项目说明与运维手册

缠论 K 线应用：本机 `server.py` 提供 HTTPS（8443）、行情历史/实时接口、持仓账本、企业微信通知与 PWA 静态资源；前端算法在 `chan.js` / `strategy.js` / `app.js`。

## 目录结构

| 路径 | 用途 | 是否入库 |
|---|---|---|
| `server.py`、`source_adapters.py`、`dispatcher.py` | 本机 HTTPS 服务、行情源适配、企业微信调度 | 是 |
| `kline.html`、`app.js`、`chan.js`、`strategy.js`、`boot.js`、`sw.js` | 页面骨架、交互与渲染、缠论引擎、策略、首帧主题、PWA Service Worker | 是 |
| `style.css`、`index.html`、`go.html`、`invest-tutorial.html`、`*.webmanifest`、`icon-*.png` | 样式、入口跳转、教程与 PWA 清单/图标 | 是 |
| `tests/` | 回归测试、隔离冒烟/安全回归、黄金样本（`chan.test.js`、`fixtures/`、`smoke.py`、`sectest.py`） | 是 |
| `tools/` | 运维/数据整理脚本、测试 runner、示例配置（`examples/`）、证书、运行配置与当前日志 | 脚本与示例入库；证书/配置/日志不入库 |
| `data/` | 运行状态：收藏、通知、推送记录等 | 否 |
| `holdings/` | 持仓账本：`trades.json`、`tzzb.json`、`汇总持仓.xlsx` | 否 |
| `数据源/` | 大数据与原件：`stockdb/`、通达信离线历史、缠论 PDF/Word/CSV 等 | 否 |
| `dist/` | `build_single.py` 生成的离线单文件产物 | 否 |
| `docs/` | 本说明与文档归档 | 是（归档区见下） |
| `.tmp/` | 临时验证与归档（如 `.tmp/archive_<日期>/`） | 否 |

## 三种访问方式与端口分工

| 场景 | 地址 | 端口/说明 |
|---|---|---|
| 本机 | `https://127.0.0.1:8443/kline.html` | `8443` 为唯一 HTTPS 入口；`python server.py --lan-urls` 可打印当前可用地址 |
| 同 WiFi 手机/电脑 | `https://<本机局域网IP>:8443/kline.html`（当前示例 `https://192.168.5.2:8443/kline.html`） | 8443 监听 `0.0.0.0`；局域网首次访问需安装并信任 `tools/certs/ca.crt` 才能作为 PWA 安装 |
| 外出（Tailscale） | `https://chan-kline.tailfcd586.ts.net:8443/kline.html`（或 Tailscale IP `100.65.162.60:8443`） | 手机与电脑登录同一 tailnet；使用 Tailscale 真证书，无自签警告 |

端口/服务分工：

- `8443`：chan-kline HTTPS（`pythonw server.py`，由计划任务 `KlineLocalServer` → `tools/service-run.bat` 启动；日志 `tools/server.log`，按 5 MB 轮转到 `tools/server.1.log`）。
- `3444`：DeepSeek Harness（经 Tailscale Serve 暴露；未配对访问返回 401）。
- `8444`：WeKnora（Docker；本机回环、局域网与 Tailscale 均可访问）。
- `8000`：仅当 `KLINE_HTTP=1` 时作为本机回环回归/调试 HTTP 端口，默认不监听。
- `7899`：`stockdb.exe` 本机 RPC（`server.py` 通过 `stockdb` SDK 连接），非对外端口。
- `8126`：`tests/smoke.py` 隔离冒烟用的临时端口，不复用 8443。

## 启动、重启与自检

- 状态：`tools/service-status.bat`（查看 8443 监听进程、计划任务状态、`server.log` 尾部）。
- 重启：`tools/restart.bat`（只结束占用 8443 的进程，再触发计划任务 `KlineLocalServer`，不动其他 Python 进程）。
- 手动/注册服务：`tools/service-run.bat`、`tools/service-install.bat` / `tools/service-install.ps1`、`tools/service-uninstall.bat` / `tools/service-uninstall.ps1`。
- 日志：`tools/server.log`（当前运行日志）、`tools/dispatcher.log`（企业微信调度）。不要把日志提交进 Git。

## PWA 与证书

- PWA 入口为 `kline.html`；`app.js` 内 `window.__CHAN_VER` 为应用/UI 版本（当前 `v283`），注册 `sw.js?v=<版本>`，旧缓存按版本清理；`chan.js` 的 `CHAN_ALGO_VER` 为算法版本（当前 `3`），与 UI 版本解耦。
- 局域网自签证书：`tools/make_cert.py` 在 `tools/certs/` 生成 CA 与服务器证书。
  - 首次或换机器：`python tools/make_cert.py --force`（手机会要求重新安装 `tools/certs/ca.crt`）。
  - 仅换网段/加 IPv6：`python tools/make_cert.py --srv-only`（手机无需重装 CA）。
  - 已有证书检查/跳过：`python tools/make_cert.py`。
- Tailscale 真证书：`tools/renew-cert.bat`（服务启动时自动执行；通过 `tailscale cert` 更新 `tools/certs/tailscale.crt/.key`，失败时保留旧证书并回退到本地 CA 证书）。
- 证书私钥、`tools/wecom.json`、`tools/dispatcher.json`、`tools/datasources.json`、`tools/phone_url.txt` 等均不入库，不要外发。

## 构建与测试

- 语法检查：
  - `node --check app.js chan.js tests/chan.test.js strategy.js notify_scan.js boot.js sw.js`
  - `python -m py_compile server.py dispatcher.py source_adapters.py build_single.py`
- 回归测试：`node tools/run_jest_lite.js tests/chan.test.js`（当前基线 112/112 通过）。
- 通知回归：`python tests/notify_scan_test.py`（当前基线 12/12 通过，可直接在仓库根执行，无需设置 `PYTHONPATH`）。
- 证书续期回归：`python tests/cert_renew_test.py`（当前基线 4/4 通过，仅用临时目录，不触碰生产证书）。
- SW/启动专项：`node tests/sw_startup_test.js`（通过；核对 SW 条件缓存/更新/离线回退与 `chan→strategy→app` 的 `defer` 顺序）。
- 单文件构建：`python build_single.py --check`，再 `python build_single.py`，产物 `dist/kline.single.html`。构建会把 `holdings/trades.json` 最新快照内联进产物，**该产物含个人账本数据，勿公开分发**；当前运行中的 8443 服务不依赖 `dist/`。
- 隔离冒烟：`python tests/smoke.py`（以 `KLINE_PORT=8126`、`KLINE_HTTP=1` 启动临时实例，不占用 8443、不发企业微信）。
- 服务端安全回归：`python tests/sectest.py`（临时端口 8124/8125，不触碰 8443）。
- 线上只读冒烟：`curl -k https://127.0.0.1:8443/api/version`、`/kline.html`、`/app.js`、`/api/sdstate` 等只读 GET；当前版本应为 `v283`（`/api/trades` 在无同源鉴权上下文时返回 403 属预期）。

## 数据源自动路由（2026-12-26 实测）

- 本地历史（`fq=0`）：通达信离线（实测日线 5~14ms、5/60 分 0.1~0.2s，覆盖指数/ETF/个股）→ stockdb（日线 8~38ms，修复 3 参读取后可用）→ 在线补最新交易日尾部。
- 在线复权（`fq=1/2`）：个股/ETF 腾讯优先（~0.2s；日线 800/周 640/月 303 根），东财兜底（本机网络实测直连即断，冷却 300s）；指数先通达信在线（个股标准通道实测解码失败，自动仅用于指数）；取不到统一标「(复权不可用，降级不复权)」。
- 在线不复权（`fq=0`）：新浪日/周/月优先（0.2~0.4s，日线 6000 根）→ 东财 → 腾讯；5/15/30/60 分新浪→腾讯，1 分腾讯。腾讯后复权若等比一致性抽检不过会被拒绝并降级。
- stockdb 分钟表全量单次读取超过协议长度（实测 ConnectionError: Invalid data length），分钟线自动路由走通达信离线，不依赖 stockdb 分钟。

## 数据与配置（禁止误删/误提交）

- `数据源/`：`stockdb/`（含 `data`、`mydb`、`pybao`）、`通达信离线历史/`、通达信 1/5 分钟历史、缠论 PDF/DOCX/MD、券商原始成交表（`东吴.xls` 等）。
- `data/`：`fav.json`、`notify.json`、`notify.json.scan.lock`、`push_recent.json`、`xauusd-5m-100000.csv`。
- `holdings/`：`trades.json`、`tzzb.json`、`汇总持仓.xlsx`。
- `tools/`：`certs/`、`dispatcher.json`、`wecom.json`、`datasources.json`、`phone_url.txt`、`chan.txt`、`KlineLocalServer.task.xml`；示例配置在 `tools/examples/`。
- `tests/fixtures/sh000001-15f-golden.json`、`tests/chan.test.js` 为测试基线；`AGENTS.md`、`CODE_RULES.md` 留在根目录供工具识别。

## 文档归档

`docs/` 仅保留项目说明；历史审查包文件不纳入版本库。旧工具二进制已归档到 `.tmp/archive_2026-12-24/`，不入库；`数据源/` 继续忽略。
