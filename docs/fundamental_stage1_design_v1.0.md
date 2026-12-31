# 股票基本面与股东深度分析系统——第一阶段：项目审查与技术设计

- **所属项目**：`chan-kline-app`
- **依据**：《股票基本面与股东深度分析系统 项目策划书及开发任务书 V1.0》第十三章第一阶段、附录「第一条执行指令」
- **审查基准**：`main @ c7c6cc5`（`test: assert fixed sell net and pnl in buy-fee case`）
- **审查日期**：2026-12-30
- **文档性质**：只读审查 + 独立设计文档；**未修改任何业务代码与测试代码、未执行可能改变数据或工作区状态的脚本、未直接修改/推送/合并 `main`**；作为工作区隔离的一部分，**已新建独立 Git Worktree 与开发分支**（详见下条，非在 `main` 上创建）
- **版本基线**：UI `v286`（`app.js:43`）、缠论算法 `CHAN_ALGO_VER='3'`（`chan.js:21`）
- **最终确认（2026-12-30）**：用户已批准**集成方案 A**（`server.py` 追加 `/api/fund/` 只读路由分派，单端口同源）及技术设计方向 1–6，并就 Q1/Q3/Q6/Q7/Q8 给出最终决议；**已授权更新本设计文档与准备独立开发工作区，尚未批准实际业务代码开发**。
- **上一轮技术复审修订（2026-12-30）**：核对 `__import__()` 执行顺序，将方案 A 恢复为 **`server.py +1/-0` 稳定分派入口 + 延迟加载**（§2.2.1/2.2.4）；§4 全部事实表加入 `source_id`/`source_record_id` 与「原始→标准化→核验采用」三层关系；完善 §3.6 六模块覆盖率分母、§5.3 现金流预测驱动公式、§6.4 核验后追加版本、§2.2.7 性能/503 规则、§8.3 真实导入失败测试与 §9 风险编号一致性。
- **最终技术复审修订（2026-12-30，本轮）**：① 拆分数据源表为 `source_registry`（唯一注册）与 `source_fetch_runs`（每次抓取追加），并关联 `raw_records.fetch_run_id`（§4、§2.2.7、§5/§8 同步）；② §6 增加 `public_information`（默认）与 `system_known` 双历史查询模式，`analysis_snapshots`/`input_hash` 纳入 `query_mode`（同步 §5.1/§5.2/§8）；③ §5.3 统一 DCF 税务公式（FCFF 以 EBIT 计经营税，利息税盾仅走 FCFE/交叉校验）并补齐亏损与可结转亏损规则；④ 新增 §5.2.1「19 个 API 与数据库映射表」；⑤ §2.2.1/2.2.4/§9 明确记录 R5 残余边界为**待用户确认**（不接受/不启用 `+4/-0`，不改 `server.py`）。本次在隔离 Worktree `E:/chan-kline-app-fundamental` 内**仅修改本文档**。
- **Git 基准与隔离**：远端 `main`（GitHub API 核实）与本地 `main` / `origin/main` 均为 `c7c6cc5e70734362633bdd45810f1a45b5c3364c`；**已新建**独立 Worktree `E:/chan-kline-app-fundamental`、分支 `feature/fundamental-analysis-20261230`，起始 commit `c7c6cc5`；本轮设计文档仅在该 Worktree 内修订并本地记录，是否推送 feature 分支待确认；原工作区 **2 处原有未提交修改 + 4 项原有未跟踪文件**完整保留，另有原工作区此前新增的 1 份设计文档副本（两处文档为同一设计产物，不混入原有 4 项受保护现场）。

---

## 0. 执行摘要

1. **现状**：项目是一套「单进程 Python HTTPS 服务（`server.py`）+ 原生 JS/Canvas 前端」的缠论 K 线系统，**没有数据库**（状态全为 `data/*.json`、`holdings/*` 文件与浏览器 localStorage）。财务能力仅有 `server.py:1179 em_finance()` 的**最新一期 12 个字段**（缓存 3600s）和 `server.py:3811 em_industry()` 的行业归属；**股东人数、十大股东、机构持股、质押、解禁、股东画像等全部为空白**。
2. **可行性**：本机已安装 `akshare 1.20.97`、`baostock 0.9.40`、`pandas`、`numpy`、`requests`、`sqlite3`，且 `tools/datasources.json` 已存在 `policy: free-only` 与限流/冷却/缓存框架。只读抽样实测 AkShare 对 601808 可取 **85 期利润表（2002-12-31～2026-09-30，203 列，含 `REPORT_DATE`/`NOTICE_DATE`/`UPDATE_DATE`）**、股东户数明细（含统计截止日与公告日期）、限售解禁批次、交易所高管持股变动——**具备落地第二阶段的现成免费数据基础**。
3. **集成结论（方案 A，最终技术复审修订）**：采用「**独立 `fundamentals/` 包 + 独立 SQLite 文件 `data/fundamentals.db` + 在 `server.py:6556` 前追加一行调用稳定分派入口 `/api/fund/` 的只读路由**」的分层方案，单端口 8443、同源访问，复用现有 `_guard`/`_cors`/`_send` 安全机制，与缠论核心（`chan.js`、`app.js`、`strategy.js`）及现有行情/通知/持仓完全隔离；**`server.py` 保持原定 `+1/-0` 预算**，导入与运行异常由 `fundamentals/` 内的稳定分派入口 + 延迟加载承担；唯一残余理论边界（守卫模块自身损坏）见 §2.2.1/2.2.4 与 R5，**是否接受该残余风险或启用 `+4/-0` 最小补齐方案列为待用户确认，当前不采纳 `+4/-0`、不改 `server.py`**。第一阶段只出设计，等待批准后进入第二阶段。
4. **核心风险**：数据源授权与频率限制、601808 股东户数历史深度不足（实测仅 8 期）、A+H 股口径差异、同步采集阻塞 8443 主服务、DCF 参数适用性与工作区现场保护、导入期异常边界残余、多源并存与公告日缺失。详见第 9.1 / 9.3 节（统一编号 R1–R15）。
5. **最终确认要点**：① 数据源不限免费，架构支持未来接入/替换 Tushare、Wind、Choice，**采集层／标准化层／分析计算层三层分离**，算法不绑定单一供应商；② **601808 为首个完整验收样本**，不代表其他股票已完成兼容性验证；③ 缺失数据必须按六类状态显式标注并显示评分数据覆盖率（分母按披露义务分域定义，见 §3.6），严禁插值、编造、填零或推断主力吸筹；④ 采用**三情景可配置 DCF**（乐观／基准／谨慎），计算定义见 §5.3，给出参数来源、WACC 与永续增长率敏感性和历史时点防未来污染，不得把 601808 参数固化为全市场通用；⑤ 已在 `main @ c7c6cc5` 之上建独立 Worktree `E:/chan-kline-app-fundamental` 与分支 `feature/fundamental-analysis-20261230`，不携带原工作区未提交改动。

---

## 1. 当前项目架构审查报告

### 1.1 仓库与工作区状态（只读核对）

| 项 | 实测结果 |
|---|---|
| 分支 | `main`（**不得直接修改**） |
| 最新提交 | `c7c6cc5 test: assert fixed sell net and pnl in buy-fee case` |
| 远端 | `origin https://github.com/807195182/chan-kline-app.git` |
| 未提交改动（2 改） | `M .gitignore`（新增 2 行 watchdog 忽略）、`M docs/README.md`（新增 5 行 watchdog 说明） |
| 未跟踪文件 | **原有 4 项**：`tools/KlineLocalServer.task.xml`、`tools/chan_api.py`、`tools/chan_eval.js`、`tools/service-watchdog.ps1`；**本阶段新增 1 项**：`docs/fundamental_stage1_design_v1.0.md`（本文档）。合计 5 项，其中仅「原有 4 项」为受严格保护的用户现场 |
| 保护要求 | 上述用户原有 2 处未提交修改与 4 项未跟踪文件全部保持原样；本阶段仅新增/修订 `docs/fundamental_stage1_design_v1.0.md` |

### 1.2 目录与职责（`docs/README.md:5-19` 与实测目录核对）

| 路径 | 职责 | 入库 | 与本项目的关系 |
|---|---|---|---|
| `server.py`（6865 行）、`source_adapters.py`、`dispatcher.py` | HTTPS 服务、行情源适配、企微调度 | 是 | 后端集成点 |
| `kline.html`、`app.js`（31465 行）、`chan.js`、`strategy.js`、`boot.js`、`sw.js` | 页面、交互、缠论引擎、策略、PWA | 是 | 前端集成点；缠论核心严禁修改 |
| `style.css`、`index.html`、`go.html`、`invest-tutorial.html` | 样式与入口 | 是 | 第七阶段新增独立页面/样式 |
| `data/` | `fav.json`、`notify.json`、`push_recent.json`、`xauusd-5m-100000.csv` | 否 | 建议新增独立 `fundamentals.db`，不碰现有文件 |
| `holdings/` | `trades.json`、`tzzb.json`、`汇总持仓.xlsx` | 否 | **敏感个人账本，基本面模块禁止读取** |
| `数据源/` | 通达信离线历史（含 `.day`/`.lc1`/`.lc5`）、缠论文档、券商原始成交表 | 否 | 行情与文档原件，非财务数据 |
| `tools/` | 证书、配置、日志、脚本、示例 | 脚本入库；私密文件忽略 | `datasources.json` 可复用于限流策略 |
| `docs/` | `README.md`、`reviews/v285-review-20261227.md` | 是 | 第一阶段设计文档归档处 |
| `tests/` | `chan.test.js`（112 test）、`fixtures/`、`smoke.py`、`sectest.py` 等 | 是 | 回归基线 |

### 1.3 后端架构（`server.py`）

- **服务模型**：`ThreadingHTTPServer` + `Handler(BaseHTTPRequestHandler)`（`server.py:5767`）；8443 为唯一 HTTPS 入口（`0.0.0.0`，Tailscale 真证书 + 本机 CA 回退，见 `docs/README.md:21-36`）；`KLINE_HTTP=1` 时才有 8000 回环调试口；测试用 8124/8125/8126。
- **请求分派**：`do_GET`（`server.py:6038`）按 `u.path` 逐分支匹配 `/api/*`，末尾 `server.py:6556` 对未知 `/api/` 返回 404，之后 `server.py:6561 _static()` 服务静态资源。`do_POST`（`5945`）处理鉴权写入（通知、自选、持仓、数据源设置）；`do_OPTIONS`（`5926`）处理预检。
- **安全边界（不得削弱）**：
  - `_host_ok`（`4649`）+ `Handler._guard`（`5881`）：防 DNS rebinding，仅允许本机/Tailscale 证书域名/局域网 IP；
  - `_origin_ok` + `_cors`（`5874`）/ `do_OPTIONS`：仅内网来源放行 CORS；
  - `_same_site`（`5888`）：写操作同站校验；
  - `_safe_rel`（`4682`）+ `_DENY_DIRS`（`91`）+ `_DENY_EXT`（`92`）：静态目录按层级比对，屏蔽 `holdings`、`tools`、`.git` 与 `.db/.xlsx/.csv/.log` 等；
  - 参数白名单、超时、缓存 `_KCACHE`（`2854`，TTL 15s / max 240）、`_FQ_CACHE`（`2098`，45s）、`_FIN_CACHE`（`165`，3600s）、失败冷却 `_EM_FAIL`（`1237`，300s）。
- **现有行情数据源路由**（`docs/README.md:73-78`、`server.py:2883 _get_kline_raw` / `3010 get_kline`）：
  - `fq=0`：通达信离线历史（5–14ms）→ 在线补最新 2 日尾部；在线不复权新浪 → 东财 → 腾讯；
  - `fq=1/2`：腾讯复权优先（日 800 / 周 640 / 月 303 根，带 `_tx_hfq_ok` 等比抽检，`2102`）→ 东财兜底；指数先通达信在线；
  - 分钟线：通达信离线 `.lc1/.lc5` 聚合，15/30/60/120 分钟由 5 分钟聚合；
  - 扩展源：`source_adapters.py:894 fetch()` 封装 baostock/akshare，受 `tools/datasources.json` 的 `policy: free-only` 与分钟/日调用上限、排队、冷却控制（baostock 1.5s / 15 次每分 / 600 每日；akshare 1s / 30 每分 / 1500 每日）。
- **已有财务/行业能力（仅展示层）**：
  - `server.py:1179 em_finance()` → `/api/finance`（`6493`）：东财 F10 `ZYZBAjaxNew?type=0`，仅最新一期，输出 `eps/bps/rev/revYoy/np/npYoy/roe/gpm/npm/debt/ocf` 12 个数值 + `report`，缓存 3600s；**无历史序列、无公告日期、无三表原始项**；
  - `server.py:3811 em_industry()` → `/api/industry`（`6505`）：东财 `f127` 行业名与 BK 代码；
  - `server.py:3873 em_stock_list()` → `/api/stocks`（`6543`）：全市场代码/名称/市场名录。
- **通知与状态**：`notify_scan.js:scanStock()` → `server.py:749 _notify_scan_once_unlocked()`，状态持久化于 `data/notify.json`，含算法版本水位线、120s 占位、过期过滤、去重与保存失败停推。本阶段及后续阶段均不得改动。

### 1.4 前端与缠论模块边界

- **脚本顺序**：`kline.html:440-442` 有序 `defer` 加载 `chan.js → strategy.js → app.js`；`sw.js` 网络优先、清旧缓存、**不缓存 `/api/`**（`sw.js:10,55`）。
- **缠论核心**：`chan.js:21 CHAN_ALGO_VER='3'`，`computeSummary()`（`chan.js:1914`）、`buildBS()`（`chan.js:3143` 起）、`buildTrends()`（`chan.js:1416`）等导出至 `ChanCore`（`chan.js:3101`）。**策划书 1.1 / 10.2 明确禁止修改笔、线段、中枢、背驰、买卖点定义**。
- **历史冻结机制（必须保护）**：`app.js:2748 chanAlgoVer()`、`2767 segmentHistoryScope()`、`2791 freezeSegmentHistory()`、`2832 bsHistoryScope()`、`2860 freezeBSHistoryArray()`、`3093 freezeBSHistory()`、`3117 applyComputed()`。维度为 `code|market|cat|period|fq|source|tier|level|algo=3`，存于 localStorage；已保存记录**只增不改**，且线段历史无法可靠衔接时拒绝覆盖图表。基本面模块不得写入这些命名空间，也不得调用冻结函数。
- **历史 K 线回看**：`/api/kline` 已支持 `end=` 参数（`server.py:6259-6266`）截断到某个日期及之前，可作为联动回测的行情入口，但需配合「当时已公告」的基本面时点约束。
- **UI 面板**：`kline.html:164` `#dockTabs`（图例/日志/持仓/选股）与自选、周期、数据源浮层；新增基本面入口宜作为独立页或独立 dock 面板（第七阶段），不得改变现有 Canvas 绘制与日志计数。

### 1.5 测试与回归基线（`docs/README.md:59-71` 与文件静态核对）

| 命令 | 基线 |
|---|---|
| `node --check app.js chan.js tests/chan.test.js strategy.js notify_scan.js boot.js sw.js` | 语法检查 |
| `python -m py_compile server.py dispatcher.py source_adapters.py build_single.py` | 语法检查 |
| `node tools/run_jest_lite.js tests/chan.test.js` | 112/112（静态计数 112 个 `test(`） |
| `python tests/notify_scan_test.py` | 12/12 |
| `python tests/cert_renew_test.py` | 4/4 |
| `node tests/sw_startup_test.js` | 通过 |
| `python tests/smoke.py` / `tests/sectest.py` | 8126 / 8124-8125 隔离端口 |
| 黄金样本 | `tests/fixtures/sh000001-15f-golden.json`、`601808-15f-golden.json`、`159995-daily-20261225.json` |

> 第一阶段**未执行**上述测试（遵守「不得运行可能改变状态的脚本」）；第二阶段起每次提交后按上表在独立分支上执行真实回归。

### 1.6 架构评估

- **优势**：单进程零部署、局域网/Tailscale 访问便捷；数据源路由、缓存、限流、Host/同站校验完备；缠论历史冻结机制成熟；全部现成依赖免费可用。
- **约束**：无数据库与 ORM；`Handler.do_GET` 已达 500+ 行且同步处理请求；前端 `app.js` 体量大、与 DOM/Canvas 强耦合；`holdings/` 与 `tools/certs/` 含敏感数据。
- **设计推论**：新系统必须「**独立数据层 + 独立计算层 + 追加式 API 前缀**」，任何同步耗时采集不得放在 `Handler` 请求线程内直接执行，避免拖慢 K 线与通知扫描。

---

## 2. 新模块与现有系统的集成方案

### 2.1 分层与边界

**三层分离约束（Q1 最终确认）**：`数据采集层 → 数据标准化层 → 分析计算层` 必须严格解耦。采集层只负责从供应商拉取原始响应并记录 `source`/`endpoint`/`fetched_at`/原始 JSON；标准化层把不同供应商字段映射为统一规范字段（含单位、币种、口径、公告日、质量状态）后写入 SQLite；分析计算层**只依赖标准化后的本地表与统一字段**，不 import 任何供应商 SDK、不直接调用外部接口，也不因更换/新增供应商而修改指标、股东、预测、估值或评分算法。

```
[新增] fundamentals/                         [现有] 保持不变
  ├─ __init__.py      空文件（0 语句、0 import，保证导入零副作用）
  ├─ guard.py         稳定分派入口：仅 stdlib importlib + dispatch() 的 try/except
  │                   └─ 延迟加载 fundamentals.api；捕获其导入/初始化/逃逸异常
  ├─ sources/         ① 数据采集层（仅 CLI 路径加载第三方 SDK）  server.py 行情/通知/持仓/安全
  │   ├─ base.py      DataSource 接口协议      chan.js   缠论核心（禁改）
  │   ├─ akshare_em.py (AkShare/东财，免费优先) strategy.js 策略
  │   ├─ cninfo.py    (巨潮/交易所/公告核验)   app.js    交互与冻结
  │   ├─ baostock.py  (交叉校验)
  │   └─ [可扩展] tushare.py / wind.py / choice.py  ← 插件式注册，不改分析层
  ├─ normalize.py     ② 数据标准化层          data/fav.json, notify.json
  │   └─ 字段映射 / 单位币种口径 / 公告日抽取 / 质量标注 / 冲突保留
  ├─ store.py         SQLite WAL + 原始/标准/采用三层版本化  holdings/*（禁止访问）
  ├─ metrics.py       ③ 分析计算层（仅读标准表/采用记录，只用 stdlib）
  ├─ shareholders.py
  ├─ forecast.py / valuation.py / score.py
  └─ api.py           /api/fund/* 只读路由处理（顶层仅 stdlib，无第三方 SDK 导入）
                    │
                    ├─ 只读复用 /api/kline 的 get_kline() 做技术面联动
                    └─ 绝不回写 K线、笔、段、中枢、买卖点、冻结快照
```

- **供应商可插拔机制**：统一 `DataSource` 协议（`fetch(code, dataset, period)` → 原始响应 + 血缘元数据），在 `fundamentals/sources/registry.py` 按优先级注册；配置驱动启用/停用与降级（免费源优先，未来启停 Tushare/Wind/Choice 仅改配置与新增适配器）。数据表拆分为 `source_registry`（每个 `source_id` 唯一登记一次）与 `source_fetch_runs`（每次抓取追加一条运行日志，含端点、字段覆盖率与质量状态），二者通过 `source_id` 关联；重要数据尽可能以巨潮/交易所/上市公司公告原文核验。

### 2.2 已确认集成方案 A：`server.py +1/-0` 稳定分派入口 + 延迟加载

> 用户已明确选择方案 A（单端口、同源访问）并要求保持 `server.py +1/-0` 原定目标；方案 B（独立端口）**不采纳**。本节给出实施时必须严格遵循的精确位置、CPython 执行顺序分析、调用关系、安全校验、异常隔离与测试方案；**本阶段不落代码**。

#### 2.2.1 `__import__('fundamentals.api')` 实际执行顺序与 `+1/-0` 分派入口

**① 原「一行直连 `handle`」的执行顺序（证明 `handle()` 无法捕获导入异常）**

```python
if u.path.startswith('/api/fund/'): return __import__('fundamentals.api', fromlist=['handle']).handle(u, one, self._send)
```

CPython 按以下顺序求值，**第 2–3 步全部发生在 `handle()` 被调用之前**：

1. 求值 `u.path.startswith('/api/fund/')`；
2. 求值 `__import__('fundamentals.api', fromlist=['handle'])`：
   - 2a. 加载包 `fundamentals`，执行 `fundamentals/__init__.py`；
   - 2b. 加载 `fundamentals.api`，执行 `api.py` **顶层代码及其整条传递依赖链**（`store.py`、`metrics.py`、第三方 SDK 等）与模块级初始化；
   - 2c. 返回模块对象；
3. 属性查找 `.handle`（若未定义则 `AttributeError`）；
4. **至此才**以 `(u, one, self._send)` 调用 `handle()`，`handle` 内部的 `try/except` 才开始生效。

因此 `ImportError` / `ModuleNotFoundError` / `SyntaxError` / `AttributeError` / `OSError` / 模块初始化期 `RuntimeError`（步骤 2a–3）**不可能**被 `handle()` 捕获，会直接穿透 `Handler.do_GET` 造成连接无响应体断开。此前「由 `handle` 兜底全部异常」的表述**不成立，现明确撤回**；异常边界必须位于调用链上 `handle` 之前的可控入口。

**② `+1/-0` 稳定分派入口 + 延迟加载（本方案主设计）**

- **文件与锚点**：`server.py` 的 `Handler.do_GET`（`server.py:6038`）在现有全部 `/api/*` 分支之后、通用 404 兜底 `server.py:6556 if u.path.startswith('/api/'):` **之前**，追加**且仅追加一行**：

```python
        if u.path.startswith('/api/fund/'): return __import__('fundamentals.guard', fromlist=['dispatch']).dispatch(u, one, self._send)
```

- **插入后上下文**（`server.py:6550-6560`，仅示意，本阶段未改动源文件）：

```python
        if u.path == '/api/global/quote':
            try:
                return self._send(em_global_quote(one('code')))
            except Exception as e:
                return self._send({'error': '外盘报价失败：%s' % e})

        if u.path.startswith('/api/fund/'): return __import__('fundamentals.guard', fromlist=['dispatch']).dispatch(u, one, self._send)

        if u.path.startswith('/api/'):
            return self._send({'error': 'not implemented: ' + u.path}, 404)

        return self._static(u.path)
```

- **`fundamentals/__init__.py`**：**空文件**（0 条语句、0 个 import），确保包加载阶段无可失败逻辑。
- **`fundamentals/guard.py`**（稳定分派入口，纯标准库、导入零副作用）：

```python
"""稳定分派入口：只依赖标准库 importlib；延迟加载 fundamentals.api 并闭合其导入/运行异常。"""
import importlib

def dispatch(u, one, send):
    try:
        return importlib.import_module('fundamentals.api').handle(u, one, send)
    except Exception:
        return send({'ok': False, 'error': '基本面模块暂不可用',
                     'meta': {'quality': 'error', 'stage': 'import_or_dispatch'}}, 503)
```

- **新分派行的实际执行顺序（为何 `+1/-0` 也能捕获 `fundamentals.api` 的导入异常）**：
  1. 求值条件；
  2. `__import__('fundamentals.guard', fromlist=['dispatch'])`：只执行空的 `__init__.py` 与仅 `import importlib` 的 `guard.py`（**无第三方依赖、无 DB/网络/线程/配置读取、无模块级初始化**），返回 `dispatch`；
  3. 调用 `dispatch(u, one, self._send)` → **进入第一层 `try/except Exception`**：
     - 3a. `importlib.import_module('fundamentals.api')` 在此 `try` **内部**延迟加载：`fundamentals.api` 及其整条传递依赖链的导入失败、语法错误、模块初始化异常、缺失 `handle` 属性全部被捕获 → `send(503 JSON)`；
     - 3b. `api.handle(u, one, send)` → 进入第二层 `handle` 顶层 `try/except/finally`：参数/端点/业务/DB 异常在内部转 `400/404/500/503` JSON；任何逃逸异常回到第一层 → `send(503 JSON)`。
  4. **单次 `send` 保证**：`handle` 必须先构造完整响应对象、最后只调用一次 `send`（严禁在 `send` 之后抛异常）；`dispatch` 的 `except` 分支也只调用一次 `send`；两路径互斥。
  5. **延迟加载与依赖收窄**：`fundamentals.api` 及分析计算层顶层**只 import 标准库与 `fundamentals/` 内部模块**；`akshare`/`baostock`/`pandas` 等第三方 SDK 仅在 CLI 采集路径（`sources/`）函数内部按需导入，大幅缩短请求侧导入链；`sys.modules` 缓存使首次请求后导入开销趋近于零。

- **残余理论边界（必须如实说明，不得声称「完整异常隔离」）**：在严格 `+1/-0` 下，`__import__('fundamentals.guard', fromlist=['dispatch'])` 自身**不在任何 `try` 内**。若 `fundamentals/__init__.py` 或 `fundamentals/guard.py` 被人为删除、语法破坏或权限损坏，该 `__import__` 仍会抛异常穿透 `do_GET`。这是 CPython 语义下单行分派无法消除的唯一残余边界；通过「空 `__init__.py` + 约 15 行纯 stdlib `guard.py` + 与 `server.py` 同行原子提交 + §8.3 哈希与零副作用回归门禁」把发生概率压至极低。该残余风险记录为 **R5「待用户确认」：既未标记为已接受，也未批准 `+4/-0` 备选，当前不采纳 `+4/-0`、不改 `server.py`。**
- **最小改动备选（若未来要求连残余边界也 100% 闭合，需先批准，当前不实施）**：将 `server.py:6556` 前那一行替换为 `+4/-0` 局部 `try/except`，直接包裹 `__import__('fundamentals.api', fromlist=['handle']).handle(u, one, self._send)` 并返回 503 JSON；不改任何既有函数、不重构服务器，且不再需要 `guard.py`。**是否接受残余风险或启用 `+4/-0` 待用户确认；确认前一律按 `+1/-0` 主设计执行。**
- **匹配边界**：仅命中 `/api/fund/`（含尾部斜杠）前缀；`/api/fund`（无斜杠）、`/api/finance`、`/api/industry`、`/api/kline` 及所有既有路由行为完全不变；未知 `/api/fund/xxx` 由 `fundamentals.api.handle` 内部白名单返回 404 JSON。
- **`server.py` 改动预算**：**`+1 / -0`**（主设计）；禁止重构、禁止调整既有分支顺序、禁止修改 `_guard` / `_same_site` / `_host_ok` / `_origin_ok` / `_cors` / `_send` / `_safe_rel` / `do_POST` / `do_OPTIONS` / `_static`。

#### 2.2.2 调用关系（单端口同源，只读单向依赖）

```text
浏览器（同源 /fundamentals.html 或 kline.html 联动面板）
  │  GET https://<host>:8443/api/fund/<endpoint>?...
  ▼
Handler.do_GET  server.py:6038
  ├─ 6039 _note_tls(self)                    [现有，不变]
  ├─ 6040 self._guard() → _host_ok(4649)     [现有：Host 防 DNS rebinding，失败 403]
  ├─ 6042-6044 urlparse / parse_qs / one()   [现有，不变]
  ├─ 6046-6555 既有 /api/* 与静态入口分支     [现有，一行不动]
  └─ 【新增 1 行 @ 6556 前 → fundamentals.guard.dispatch(u, one, self._send)】
       ├─ 第一层 guard.dispatch 的 try/except Exception（纯 stdlib，延迟加载）
       │    ├─ importlib.import_module('fundamentals.api') ← fundamentals.api 及其依赖链的
       │    │     ImportError / SyntaxError / 模块初始化异常 / 属性缺失在此被捕获 → 503 JSON
       │    └─ api.handle(u, one, self._send)
       │         ├─ 路径白名单（第 5.2 节 19 个只读端点）+ 参数白名单校验
       │         ├─ 只读打开 data/fundamentals.db（mode=ro + query_only=ON + 读 busy_timeout=300ms + 预算）
       │         ├─ mode 校验 + 统一时点闸门 timegate.select（§6.2.1：public_information / system_known）
       │         └─ 第二层顶层 try/except/finally → 构造响应并只调用一次 self._send → 5907 _send
       └─ 任何逃逸异常由第一层转 503 JSON（{'ok':false,'meta':{'quality':'error','stage':'import_or_dispatch'}}）
            ※ 残余边界：guard.py 或 __init__.py 自身被破坏时 __import__ 仍抛错（见 §2.2.1、R5）
                 │
                 └─ 单向只读引用：get_kline() / 现有 K 线与结构结果（仅用于 /api/fund/link 展示）
                     ✗ 不写 data/*.json、holdings/*、localStorage
                     ✗ 不调用 chan.js / strategy.js / freezeBSHistory / freezeSegmentHistory
                     ✗ 不在请求线程内发起外部采集或 SQLite 写入
```

- **参数传递**：`u`（`urlparse` 结果）、`one`（`server.py:6044` 的单值参数读取函数）、`self._send`（`server.py:5907` 绑定方法）。`fundamentals` 不接触 `Handler` 其它属性、不读 HTTP 原始报文、不写响应头。
- **采集链路与请求链路彻底分离**：`python -m fundamentals.collect --code 601808`（独立 CLI，可单独定时）→ 独占写 `data/fundamentals.db`（WAL）；`Handler.do_GET` 只以只读模式查询同一库。写事务在 WAL 下不阻塞读，读查询不阻塞写。

#### 2.2.3 复用与新增的安全校验

| 层次 | 位置 | 机制 | 对 `/api/fund/` 的效果 |
|---|---|---|---|
| 传输/来源前置 | `server.py:6039` | `_note_tls` | 不变 |
| Host 防 DNS rebinding | `server.py:6040` → `_guard(5881)` → `_host_ok(4649)` | 仅本机/Tailscale 证书域名/局域网 IP；其余 403 | **自动继承**，无需新代码 |
| 同站校验范围 | `server.py:6046-6049` | `_same_site(5888)` 仅约束私人账本/通知/自选 | `/api/fund/*` 与 `/api/kline`、`/api/finance` 同属公开研究数据只读接口，**不加入**该元组（否则需改第二行）；若后续要求更严，单独议题决策 |
| CORS | `server.py:5874 _cors` → `_origin_ok(4626)`；`do_OPTIONS(5926)` | 仅回显本机/内网 Origin，公网站点与 `Origin: null` 不给头；OPTIONS 白名单不变 | **自动继承**，不新增跨域口子 |
| 响应封装 | `server.py:5907 _send` | gzip、`Cache-Control: no-store`、`_cors` | **自动继承** |
| 禁止 HTTP 写 | `server.py:5945 do_POST` + `5949-5955` 白名单 | 未列入 POST 白名单一律 404 | `/api/fund/*` 的 POST 一律 404，采集/重算无 HTTP 入口 |
| 静态目录与敏感文件 | `server.py:4682 _safe_rel`、`91 _DENY_DIRS`、`92 _DENY_EXT` | `.py`/`.db`/`.sqlite`/`.xlsx`/`.csv`/`.log` 与 `holdings`、`tools` 等目录不外发 | `data/fundamentals.db` 与 `fundamentals/*.py` 无法经静态路径读取，**无需改动** |
| 新模块内部校验（新增） | `fundamentals/api.py` | 19 个端点精确白名单；`code=^\d{6}$`、`as_of=^\d{4}-\d{2}-\d{2}$`（并校验合法日历）与枚举严格校验；SQL 全参数化、禁止拼接用户输入；只读连接 `mode=ro` + `query_only=ON` + **读 `busy_timeout=300ms`**（写库 CLI 才用 3000ms，见 §2.2.7）+ 单次请求预算与返回体上限；不接收任何文件路径 | 阻断路径穿越、SQL 注入、越界日期、超大响应与误写库 |

#### 2.2.4 异常隔离契约（稳定分派入口 + `handle` 双层边界；残余边界如实披露）

| 异常类别 | 捕获位置 | 处理与响应 | 是否影响主服务 |
|---|---|---|---|
| **`fundamentals.api` 导入期异常**（`api.py` 缺失、`ImportError`、`SyntaxError`、依赖链缺失、模块初始化抛错、`.handle` 属性缺失） | **第一层：`fundamentals.guard.dispatch` 的 `try/except Exception`**（`importlib.import_module('fundamentals.api')` 在 `try` 内执行，见 §2.2.1 第 3a 步） | 统一 `send({'ok': False, 'error': '基本面模块暂不可用', 'meta': {'quality': 'error', 'stage': 'import_or_dispatch'}}, 503)`；只调用 `send` 一次，绝不冒泡到 `do_GET` | 否，连接正常返回 JSON |
| **模块运行异常**（未预料的业务逻辑错误、空引用、计算异常） | **第二层：`fundamentals.api.handle` 顶层 `try/except Exception/finally`** | 统一转换为 `send({'ok': False, 'error': '...', 'meta': {'quality': 'error'}}, 500)`；`finally` 关闭 SQLite 连接 | 否；若逃逸则由第一层兜底为 503 |
| **参数/端点异常** | 第二层：`handle` 内部白名单校验 | 非法参数 → `400`；未知端点 → `404`；均返回统一包络 | 否 |
| **数据库异常**（库文件缺失、只读连接失败、`database is locked`、读超时、表结构不匹配） | 第二层：`handle` 捕获 `sqlite3.Error`/`OSError` 并执行 §2.2.7 降级 | 优先返回未过期缓存并标 `meta.stale=true`；无缓存时 `503` + `quality:'missing'`/`'error'` + `warnings`（如 `db_busy_timeout`）；绝不重试阻塞或回退外部抓取 | 否 |
| **采集源异常** | 采集 CLI 内 | 不进入请求链路；仅落库标 `quality:'partial'|'conflict'` 与 `disclosure_status` | 否 |
| **残余边界：`guard.py` / `__init__.py` 自身损坏** | **无捕获层**（`+1/-0` 单行 `__import__` 不在 `try` 内） | 异常可能穿透 `do_GET`；由空 `__init__.py`、约 15 行纯 stdlib `guard.py`、原子提交与 §8.3 哈希门禁缓释；若要求 100% 闭合，采用 §2.2.1 的 `+4/-0` 备选（**是否接受残余风险或启用 `+4/-0` 待用户确认，当前均未决定且不实施**） | 理论存在，属 R5 未关闭项 |

**硬约束**：
1. **双层边界缺一不可**：`fundamentals.guard.dispatch` 通过 `importlib.import_module` 延迟加载 `fundamentals.api` 并把导入/初始化异常闭合为 503；`fundamentals.api.handle` 以单一顶层 `try/except Exception/finally` 包裹全部逻辑且严格只调用 `send` 一次。**不得再声称 `handle` 能捕获其调用前发生的导入异常。**
2. 不捕获 `BaseException`（`KeyboardInterrupt`/`SystemExit`），保持与现有服务器一致的进程控制语义；`guard.py` 只 `import importlib`，不引入第三方依赖。
3. 导入隔离：`fundamentals/__init__.py` 必须为空；`guard.py`、`api.py` 导入时**不得**连接数据库、启动线程、发网络请求或读取 `holdings/`；`python -c "import fundamentals.guard, fundamentals.api"` 必须无副作用通过。
4. 原子交付：`fundamentals/` 包（含空 `__init__.py`、`guard.py`）与 `server.py` 那一行同一次提交落地；即使误拆交付导致 `fundamentals.api` 缺失，第一层仍返回 503 而非断连。
5. 主服务隔离：该单行分派位于所有既有分支之后，除 `/api/fund/` 外不进入新模块；即使新模块全程不可用，`/api/kline`、策略、选股、`notify_scan.js`、8443 HTTPS 与 `tools/service-watchdog.ps1` 监控均不受影响。

#### 2.2.5 明确不动的文件与现场保护

- **禁改**：`chan.js`、`strategy.js`、`app.js`、`kline.html`（第七阶段前）、`sw.js`、`boot.js`、`notify_scan.js`、`dispatcher.py`、`source_adapters.py`、`tests/chan.test.js`、`tests/sectest.py`、`tools/datasources.json`、`AGENTS.md`、`CODE_RULES.md`、`.gitignore`、证书与配置。
- **禁碰**：`freezeBSHistory` / `freezeSegmentHistory` 的 localStorage 命名空间与历史买卖点；`data/fav.json`、`data/notify.json`、`data/push_recent.json`、`holdings/*`；应用版本号与 `CHAN_ALGO_VER`。
- **现场保护**：当前 `main @ c7c6cc5` 上的 2 处未提交修改（`.gitignore`、`docs/README.md`）与 **4 项原有未跟踪文件**（`tools/KlineLocalServer.task.xml`、`tools/chan_api.py`、`tools/chan_eval.js`、`tools/service-watchdog.ps1`）必须完整保留；本阶段新增的 1 份设计文档单独列为第 5 项未跟踪文件，与原有 4 项不混算。不覆盖、不清退、不擅自 `git add`/提交/切换分支。
- **其它设计项（已随技术方向获批）**：存储为 `data/fundamentals.db`（SQLite WAL，`.gitignore:*.db` 已忽略）；采集为独立 CLI（不在 `do_GET` 中抓数）；前端第七阶段新增独立页面，仅在顶栏加跳转入口；联动契约见下条。

#### 2.2.6 其余已批准设计项与联动契约

1. **前端**：第七阶段新增独立 `fundamentals.html` + `fundamentals.js` + `fundamentals.css`，经现有 `_static` 白名单（`.html/.js/.css`，`server.py:6572`）提供；仅在 `kline.html` 顶栏加一个跳转按钮，不动 `#dockTabs` 逻辑与 `chan→strategy→app` 加载顺序。联动面板通过 `fetch('/api/fund/link?...')` 与现有 `/api/kline` 并排展示。
2. **缠论联动契约**：`{code, market, period, fq, bar_end, as_of, mode}` → 基本面按 §6.2.1 的统一时点闸门（`mode` 默认 `public_information`）提供当期可知数据，技术面按 `bar_end` 取 K 线与由现有页面/只读接口算出的结构；**联动结果仅为研究信息，不自动覆盖或改变任何缠论信号**。
3. **依赖与版本**：不新增第三方包（仅用已安装的 `akshare`/`baostock`/`pandas`/`sqlite3`/标准库），不改 `tools/datasources.json`（新模块自持限流配置），不改应用版本号与 `CHAN_ALGO_VER`。

#### 2.2.7 性能预算与 SQLite 繁忙超时/降级策略（复审补充）

**问题关系**：验收指标「单股 `/api/fund/*` 只读响应 < 500ms」是**端到端 HTTP 响应预算**；`busy_timeout=3000`（ms）是 **SQLite 内部等待写锁的上限**。二者若共用同一数值，在数据库繁忙（CLI 采集写事务、WAL checkpoint、偶发 DDL）时单次读可能等待 3 秒后才返回，直接击穿 500ms SLO。WAL 模式下只读查询通常不被写事务阻塞，但不能把「通常」当作门禁保证，因此必须分离读写超时。

| 连接类型 | `busy_timeout` | 请求/事务预算 | 说明 |
|---|---|---|---|
| API 只读连接（`mode=ro` + `query_only=ON`） | **300ms** | 单次 HTTP 总预算 **450ms**（预留 50ms 给 `_send`/序列化，留足 <500ms 余量） | 不在请求线程内重试、不发起外部抓取 |
| 采集 CLI 写连接 | **3000ms** | 单事务 < 1000ms，短事务分批提交 | WAL 写锁与 API 读不互阻；避免长事务与交易时段 checkpoint 尖峰 |

**三级降级链路（超时不穿透、不阻塞）**：
1. **L1 进程内只读缓存**：按 `(endpoint, code, as_of, query_mode, 参数摘要, db_version_stamp)` 建 LRU 缓存（TTL 60s 可配置）；`db_version_stamp` 由 CLI 写事务完成后原子写入 `data/fundamentals_meta.json`（仅版本戳，非业务数据），取 `MAX(source_fetch_runs.finished_at)` 与 `PRAGMA data_version` 组合判定失效——即抓取运行日志追加、原始/标准化/采用记录任一落库均触发缓存失效。缓存命中直接返回，不触库。
2. **L2 有界直读**：缓存未命中时以只读连接 + `busy_timeout=300ms` 查询；若触发 `sqlite3.OperationalError: database is locked` 或超过请求预算，立即中止（不 retry 等待），进入 L3。
3. **L3 降级返回**：若存在同一 `(code, as_of)` 的**上次成功快照缓存**且未超过可接受陈旧窗口（默认 10 分钟），返回该缓存并置 `meta.stale=true`、`meta.warnings += ['db_busy_timeout','stale_cache_used']`；否则返回 `503` + `{'ok': false, 'meta': {'quality': 'missing'|'error'}, 'warnings': ['db_busy_timeout']}`。

**状态—响应处理规则（正常／锁等待超时／数据库繁忙）**：

| 情形 | 判定条件 | HTTP 与响应 | 处理动作 |
|---|---|---|---|
| 正常响应 | L1 命中，或 L2 在 `busy_timeout=300ms` 且总预算 `450ms` 内完成查询 | `200` + 统一包络，`meta.stale=false` | 正常返回，不触发降级 |
| 锁等待超时 | L2 抛 `database is locked` 或到达 `300ms`/`450ms` 预算上限 | 有未过期快照 → `200` + `meta.stale=true` + `['db_busy_timeout','stale_cache_used']`；无快照 → **`503`** + `meta.quality='error'` + `['db_busy_timeout']` | **立即中止、不重试、不延长 busy_timeout、不在请求线程抓数**；总耗时目标 < 200ms |
| 数据库繁忙（CLI 并发写/WAL checkpoint/表结构异常/库文件缺失） | `sqlite3.Error` / `OSError`（含 `database is locked`、schema mismatch、file missing） | 同上：有可用陈旧快照则降级 `200 stale`，否则 `503` + `quality='missing'`（库缺失）或 `'error'`（其他） | 落入第二层 `handle` 捕获，绝不返回 500 或未处理异常；第一层仅兜底逃逸异常 |
| 采集 CLI 侧写锁等待 | 仅写连接 `busy_timeout=3000ms`、单事务 < 1000ms、分批提交 | 不影响 HTTP 响应 | 与 API 读超时彻底分离，不把 3000ms 带入 `do_GET` |

**性能验收口径**：单股只读缓存命中 p95 < 500ms；无缓存且 DB 空闲 p95 < 500ms；DB 繁忙触发降级时返回 L3 结果或 503 的耗时 < 200ms；并发 CLI 采集期间 `/api/kline` 与 `notify_scan.js` 延迟不回退（详见 §8.2/8.3 性能与回归门禁）。

---

## 3. 财务及股东数据来源评估

### 3.1 运行环境实测

| 依赖 | 状态 | 用途 |
|---|---|---|
| `akshare` | **1.20.97 已安装** | 三大报表、股东户数、十大股东、机构、质押、解禁、公告 |
| `baostock` | **0.9.40 已安装** | 财务季度历史交叉校验（`source_adapters.py:601 _bs_import` 已有登录封装） |
| `pandas` / `numpy` / `requests` / `bs4` / `lxml` / `openpyxl` / `sqlite3` | 已安装 | 数据处理、HTML 解析、存储 |
| `tushare` / `sqlalchemy` / `fastapi` / `flask` | 未安装 | 非必需；Tushare 连接器亦未授权（`bound=false`） |
| `tools/datasources.json` | `policy: free-only` | 现有免费源限流参数：akshare 1s/次、30 次/分、1500 次/日、缓存 300s、冷却 300s；baostock 1.5s/次、15 次/分、600 次/日、缓存 180s |

### 3.2 AkShare 接口与 601808 只读抽样实测

| 数据域 | 函数（已核实签名） | 601808 实测结果 | 覆盖评估 |
|---|---|---|---|
| 利润表（报告期） | `stock_profit_sheet_by_report_em('SH601808')` | **85 行 / 203 列，2002-12-31～2026-09-30**，含 `REPORT_DATE`、`NOTICE_DATE`、`UPDATE_DATE`、`TOTAL_OPERATE_INCOME`、`TOTAL_OPERATE_INCOME_YOY` 等 | 远超 5 年/12 季度要求；公告日与更新日期齐全，适合时点隔离 |
| 资产负债表 | `stock_balance_sheet_by_report_em(symbol)` / `stock_balance_sheet_by_yearly_em` / `stock_balance_sheet_ths` | 同族接口，未逐项抓取 | 预计可覆盖总资产/负债/权益/货币资金/应收/存货/商誉/有息负债等；**第二阶段逐字段映射核对** |
| 现金流量表 | `stock_cash_flow_sheet_by_report_em(symbol)` / `stock_cash_flow_sheet_by_quarterly_em` | 同族接口 | 预计覆盖经营/投资/筹资现金流、资本开支、分红支付；需核对口径 |
| 股东户数 | `stock_zh_a_gdhs_detail_em('601808')` | **8 条，2013-03-18 起**；字段含 `股东户数统计截止日`、`股东户数公告日期`、`股东户数-本次/上次/增减/增减比例`、`户均持股市值`、`户均持股数量`、`总市值`、`总股本`、`股本变动` | **历史深度不足**（仅 8 期，且未见近两年连续更新）；`stock_zh_a_gdhs('YYYYMMDD')` 与巨潮 `stock_hold_num_cninfo(date)` 为候选补充 |
| 十大股东 / 机构 | `stock_gdfx_holding_detail_em(date, indicator, symbol)`、`stock_gdfx_free_holding_detail_em`、`stock_gdfx_holding_change_em`、`stock_main_stock_holder`、`stock_institute_hold`、`stock_report_fund_hold(_detail)` | 函数存在，需按报告期逐季抓取 | 可按季形成跨期历史；全市场快照类接口需严格遵守频率限制并缓存 |
| 重要股东/高管变动 | `stock_share_hold_change_sse('601808')`；同类 `szse`/`bse`；全市场 `stock_hold_management_detail_em()`；`stock_share_change_cninfo` | 上交所实测 1 条（2014-11-06 董事 H 股变动），含 `变动日期`/`填报日期`/`变动数`/`变动平均价格`/`货币种类` | 披露稀疏但字段含事件日与填报日，符合事件追踪要求 |
| 股权质押 | `stock_gpzy_pledge_ratio_em(date)`、`stock_gpzy_pledge_ratio_detail_em`、`stock_gpzy_individual_pledge_ratio_detail_em` | 函数存在 | 按交易日快照，需说明质押比例分母口径与截止时间 |
| 限售股解禁 | `stock_restricted_release_queue_em('601808')` | **2 条**；字段含 `解禁时间`、`解禁数量`、`实际解禁数量`、`未解禁数量`、`占总市值比例`、`限售股类型` | 明确区分「解禁数量」与「实际解禁数量」，不得当实际卖出 |
| 公告与原文核验 | `stock_zh_a_disclosure_report_cninfo(symbol, market, keyword, category, start_date, end_date)`、`stock_notice_report`、`stock_report_disclosure` | 函数存在 | 作为权威核对与风险事件（审计意见、更正、质押、冻结）线索 |
| 盈利预测（公开参考） | `stock_profit_forecast_em(symbol)`、`stock_profit_forecast_ths` | 函数存在 | 仅可作为假设参考，**不得伪装成机构一致预期或公司实际业绩** |

### 3.3 数据源优先级、授权与限制矩阵

| 优先级 | 来源 | 字段覆盖 | 更新频率 | 历史深度 | 授权/限制 |
|---|---|---|---|---|---|
| P0（权威核对） | 巨潮资讯网、上交所/深交所/北交所公告 | 全量原文 | 公告驱动（实时） | 上市以来 | 公开披露；抓取须限速、留存公告 URL 与公告日，仅作核对与事件依据 |
| P1（结构化主源） | AkShare 封装的东财 F10 / 数据中心 | 三表、股东户数、十大股东、机构、质押、解禁、高管 | 财报按季、股东户数按披露日、质押按交易日 | 利润表实测至 2002 年；股东户数 601808 仅 8 期 | 免费开源包，底层接口**非官方授权 API**，存在字段变更/限流/中断风险；必须本地落库 cached，不能实时强依赖 |
| P2（交叉校验） | BaoStock | 标准化季度/年度财务指标 | 按季 | 约 2015 起（需实测） | 免费，需登录；已有 `source_adapters.py` 登录与限流经验 |
| P3（仅展示） | 现有 `server.py:1179 em_finance()`、`em_industry()` | 最新一期 12 字段 + 行业名 | 缓存 3600s | 仅最新 | **不得用于历史回测**（无公告日与历史版本） |
| P4（可扩展，未启用） | Tushare / Wind / Choice 等付费或专业源 | 视授权 | 视授权 | 视授权 | **架构预留且不绑定**：通过 `DataSource` 协议与配置注册新增或替换，分析层零改动；当前 Tushare 未安装/未授权，Wind、Choice 无凭据；WorkBuddy 会话侧连接器不能被本机 Python 服务直接依赖 |

**数据质量铁律（Q1/Q6 最终确认）**：接口返回成功 ≠ 数据准确；入库须记录来源、抓取时间、原始版本、字段完整率与质量状态；交叉校验不一致时保留双方记录并标 `conflict`，**绝不用 AI 推测值替代真实数据**。数据源不限定免费：第一阶段优先免费接口（AkShare/东财、BaoStock）并尽可能以巨潮资讯、交易所与上市公司公告核验重要数据；后续可按授权接入 Tushare/Wind/Choice，采集、标准化、分析三层分离保证业务算法不绑定单一供应商。

### 3.4 已识别的数据缺口

1. 601808 的 AkShare 股东户数明细仅 8 期，不满足「连续多个报告期变化趋势」的理想深度；需在第 2 阶段扩展巨潮/东财按报告期全量接口交叉补齐。
2. 601808 为 A+H 股，H 股披露口径、币种（港币/人民币）与会计准则可能不同，须显式标注口径，不得混算。
3. 质押比例分母（总股本 / 流通股本 / 控股股东持股）在接口间不一致，入库必须记录分母定义与截止日。
4. 机构持股按季度披露且覆盖范围不完整，不可视为全部机构持仓。

### 3.5 缺失与不足数据的强制标注（Q6 最终确认）

当股东户数或任何相关历史数据不足时，必须在数据、API 与报告中**明确标注以下六类状态之一**（不得笼统写「无数据」）：

| 状态标签 | 含义 | 使用场景 |
|---|---|---|
| `已披露数据` | 有明确公告日与来源的真实披露值 | 正常入库并按 `announce_date <= as_of` 可见 |
| `历史覆盖不足` | 已取到部分期数，但不足以支撑连续趋势/多期比较 | 如 601808 股东户数实测仅 8 期 |
| `该期未披露` | 公司在该报告期未披露该项 | 报告期存在但披露项为空 |
| `数据暂不可获取` | 接口失败、限流、权限或源暂未提供 | `source_fetch_runs` 记录 `source_id`/`run_id`/`http_status`/`error` |
| `数据存在差异` | 多源或多版本口径/数值不一致 | 保留双方记录并标 `conflict` |
| `待核验` | 尚未与巨潮/交易所/上市公司公告原文核对 | 核验完成前不得当权威结论 |

**硬性禁止与评分口径**：
- 不得插值、编造或用推测数据冒充真实披露数据；缺失字段一律存 `NULL` 并在 `meta.warnings` 给出上述状态标签。
- 缺失数据**不得被当成零值参与评分**；评分模块按可用指标动态重算权重或标记该项 `excluded`，并**必须展示数据覆盖率**（`coverage = 已披露且已核验字段数 / 应披露字段数`，按模块与总体分别给出，附六类状态分布）。
- 不得依据不足或缺失的股东户数推断「筹码集中」或「主力吸筹/出货」；相关结论只在覆盖率满足阈值且跨期真实披露连续时才允许生成，否则输出「数据不足，不做趋势判断」。

### 3.6 数据覆盖率分母口径（最终复审修订：六模块分域）

**基本定义**：`模块覆盖率 = 已披露且已核验的可用字段数 / 应披露字段数`，其中分母**只统计在 `as_of` 时点存在明确披露义务且可判定义务归属的期次/事件/字段**；按下列六个模块分别计算后再汇总展示。**没有明确披露义务、尚未到披露期限、本就不适用、或无法判定是否应披露的记录，一律不进入分母，也不得直接算作缺失**——统一记入 `excluded_counts.披露义务不可判定`，须单独标注而非扣减覆盖率。

| 模块 | 分母（按 `as_of` 动态确定） | 应披露期数/义务判定规则 | 不计入分母的情形（显式排除并标注） |
|---|---|---|---|
| **财务** | 截至 `as_of` **已过法定披露期限**且应披露的定期报告期数（Q1/H1/Q3/FY）× `coverage_rule_version` 固化的三表核心字段清单 | 按交易所定期报告披露时限（一季报/半年报/三季报/年报法定截止日）< `as_of` 判定「应披露」；`announce_date <= as_of` 的更正版本计入可见性 | `未到期`；A/H 口径差异或该行业无对应科目（`不适用`）；`披露义务不可判定` |
| **股东人数** | 截至 `as_of` **实际存在披露公告**的统计期数 × 每期应披露字段（户数、统计截止日、公告日） | **不按「每季度必有」推定分母**；以巨潮/交易所公告清单或权威披露目录为准，有公告且有 `announce_date <= as_of` 才构成一期应披露 | `无披露义务`（未公告期间）；`该期未披露` 单列；`披露义务不可判定` |
| **十大股东** | 截至 `as_of` 已公告定期报告期数 × 实际应列示席位（通常 10 席；实际不足时按公告口径说明） | 以定期报告披露义务为准，需有 `announce_date <= as_of` 的公告来源 | `未到期`；公告仅列示部分席位（`按公告口径`）；`披露义务不可判定` |
| **机构持股** | **按机构类型分别设分母**（公募基金季报前十大、社保/保险/QFII/券商/信托等各自法定披露口径），不合并成「全部机构持仓」 | 按各机构类型的法定披露周期与范围判定；每个 `(inst_type, report_period)` 独立计分母 | 无强制披露义务或本源未覆盖的机构类型（`不适用/非强制披露`）；`披露义务不可判定` |
| **股东事件**（增减持/转让/激励/冻结/质押/解禁） | 截至 `as_of` 按交易所规则**应披露或已公告**的事件数 × 事件必填字段 | 事件驱动：以公告触发与法定披露门槛判定应披露事件数；`planned` 与 `completed` 分列，计划不当已完成减持 | 无发生/无披露事项（`无披露事项`）；`披露义务不可判定` |
| **风险事件**（审计意见/财报更正/处罚/诉讼/退市风险等） | 截至 `as_of` **已公告或按规则应公告**的风险事项数 × 事项必填字段（规则版本、触发原因、证据、等级、公告日） | 公告驱动，以巨潮/交易所公告与法定临时报告规则判定；无公告则无应披露事件 | 无触发事项（`无披露事项`）；非强制披露事项（`不适用`）；`披露义务不可判定` |

**展示与计分规则**：
- 每个 API 的 `meta.data_coverage` 必须同时给出 `overall`、`by_module`（财务／股东人数／十大股东／机构持股／股东事件／风险事件六项）、每项的 `numerator`/`denominator`、`status_counts`（Q6 六类状态分布）、`excluded_counts`（`未到期`/`无披露义务`/`不适用`/`无披露事项`/`披露义务不可判定`/`未核验`）及 `coverage_rule_version`，杜绝只给一个孤立百分比；`denominator=0` 时覆盖率标 `N/A（无应披露项）`，不得记 0%。
- `announce_date IS NULL` 的记录按 §6.4 处理：列入 `excluded_counts.未核验` 与 `disclosure_status='待核验'`，**既不计入分子也不计入分母**，不得当作已披露数据，也不得当作「该期未披露」扣减覆盖率。
- **覆盖率口径 v1.1（coverage_rule_version=1.1）**：公告日已知但未人工核对的字段仍**计入分母、不计分子**（分母不随核验进度变化）；只有公告日为 NULL 等情形才移出分母；十大股东席位默认按 10 席计入分母，仅在公告口径有明确证据时才减少；旧版机构持股借用公司报告公告日的行与旧版质押以 `stat_date` 顶替公告日的行按不可见处理并进入 `/api/fund/status` 待核验清单。
- **席位与逐笔键**：十大股东跨期比较按 `holder_id` 汇总股数、不使用名次；分组键与采用键不含名次，同一持有人多席用批内稳定序号（按 `-shares, rank, raw_ref` 排序）区分；逐笔交易键含日期、变动人、方向、股数、价格与批内稳定序号；采用键改名时对旧键（5b94cf0/8fa412b）做回退并以 `raw_ref` 校验。
- 综合评分只在**适用且有明确披露义务**的指标上动态重算权重；当某模块覆盖率低于配置阈值（默认 0.6，可按模块配置）时，标记该模块 `数据不足` 并禁用依赖它的结论（如筹码集中/主力吸筹推断），但不得把未披露项或义务不可判定项按 0 分计入。
- 分母与义务判定规则属于规则，须纳入 `analysis_snapshots` 的 `coverage_rule_version` 与 `input_hash`，以保证历史覆盖率可复现。

---

## 4. 数据库结构设计（最终复审：多源唯一键 + 原始/标准化/采用三层不可覆盖）

- **形态**：SQLite 3（WAL 模式），单文件 `data/fundamentals.db`，由新模块独占；**不创建、不修改任何现有数据文件**。
- **多源主键铁律（复审必须项）**：第 4 章**所有事实表**的主键或唯一键必须包含 `source_id`、`source_record_id`、`raw_version` 与 `raw_ref`（模型产出表另含 `model_version`/`param_set_version`/`created_at`），使 AkShare、Tushare、Wind、Choice、BaoStock、巨潮等对**同一股票、同一报告期**的数据可以同时保存、互不覆盖、逐条追溯；实体身份表（`companies`、`shareholders`）只存与供应商无关的稳定身份，其随来源/时点变化的属性另有事实表承载。**禁止用 UPDATE/DELETE 覆盖原始记录、旧标准化记录或旧采用记录。**
- **来源标识三层定义**：
  - `provider_key`：抽象供应商键（`akshare_em|cninfo|baostock|tushare|wind|choice|...`），三层解耦的关键，分析层只认规范字段；
  - `source_id`：**来源实例/接口标识**，形如 `provider_key + ':' + dataset/endpoint`（如 `akshare_em:stock_profit_sheet_by_report_em`、`cninfo:announcement`、`tushare:income`），为 `source_registry.source_id` 主键，用于区分同一供应商的不同接口/数据集；每次抓取在 `source_fetch_runs` 追加 `run_id` 并通过 `source_id` 关联注册表，同一 `source_id` 可对应多次抓取；
  - `source_record_id`：**供应商侧记录/公告编号**（巨潮公告 ID、东财 `REPORT_DATE+UPDATE_DATE` 组合、Tushare 公告主键、Wind/Choice 返回 ID）；供应商未提供时用 `''`（空串，非 NULL，便于唯一索引生效）并置 `source_record_id_basis='derived'`，由 `(raw_version, content_hash前16位)` 确定性派生，同时记 `source_record_id_basis='vendor'|'derived'`，**不臆造供应商编号**；
  - `raw_version`：供应商原始修订标识（如 `UPDATE_DATE`、更正公告序号、Tushare `update_date`）；未提供置 `''`，**不得臆造版本号**。
- **通用血缘与审计列**（除字典/身份表外每张事实表均含）：`source_id`（→ `source_registry.source_id`）、`source_record_id`、`provider_key`、`source_endpoint`、`source_version`、`fetch_run_id`（→ `source_fetch_runs.run_id`，产生该原始/标准行的抓取批次）、`raw_ref`（→ `raw_records.raw_id`）、`raw_version`、`data_version`（本库更正/追溯序号，默认 1）、`normalize_version`、`fetched_at`、`is_restated`、`quality_status`（`ok|partial|missing|conflict`）、`disclosure_status`（Q6 六类标签）、`rule_version`/`formula_version`、`announce_date`（实际公告日，**未知为 NULL 且 `announce_date_status='missing'`**）、`verified_by`/`verified_at`、`adopted_id`（→ `adopted_records.adopted_id`，当行被核验采用时填写）。日期统一 `YYYY-MM-DD` 字符串。
- **通用字段**：`code TEXT NOT NULL`（6 位代码）、`report_period TEXT`（报告期末）、`announce_date TEXT`（披露日）。

| # | 表 | 主键 / 唯一键（全部含多源与版本维度） | 关键字段与时点设计 |
|---|---|---|---|
| 1 | `raw_records`（**原始落地，只追加**） | `raw_id TEXT PRIMARY KEY`；幂等唯一键 `(source_id, provider_key, dataset, code, period_key, source_record_id, raw_version, content_hash)`（**不含 `fetch_run_id`**，保证跨抓取批次同内容幂等） | `raw_json`（供应商原始响应原文）、`fetch_run_id`（→ `source_fetch_runs.run_id`，首次产生该原文的抓取批次）、`raw_ids_json` 反向关联由 `source_fetch_runs` 记录、`source_record_id_basis, endpoint, params_json, http_status, content_hash, fetched_at, announce_date, announce_date_status, parse_status, normalize_version, quality_status`；**禁止 UPDATE/DELETE**（库级 trigger + CLI 只写 + API `mode=ro`）；同内容重复抓取幂等命中（不新增 `raw_records`，但 `source_fetch_runs` 仍追加一条 run 并在 `raw_ids_json` 引用既有 `raw_id`），内容变更必生成新 `raw_id` |
| 2 | `companies`（**实体身份表**） | `code` | 仅存与来源无关的身份：`name, market, exchange, list_date, delist_date, is_ah`；**不再存放**随来源/时点变化的 `share_total`/`industry`，迁至表 3 |
| 3 | `company_profiles`（**来源事实表**） | `(code, source_id, source_record_id, raw_version, raw_ref, stat_date, data_version, normalize_version)` | `name_as_reported, industry, industry_bk, share_total, share_float, accounting_standard, currency, announce_date`；多源并存，不覆盖旧行 |
| 4 | `financial_reports`（标准化记录） | `(code, report_period, report_type, statement_type, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version)` | `statement_type ∈ {balance,income,cashflow}`, `report_type ∈ {Q1,H1,Q3,FY}`, `raw_ref, currency, announce_date, update_date, is_restated`；**多源同存；更正追加新 `data_version` + 新 `raw_ref`，永不覆盖旧行** |
| 5 | `financial_metrics`（标准化记录） | `(code, period, metric_key, as_of, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version, formula_version)` | `value REAL NULL, unit, input_refs（raw_id 列表）, formula, quality_status`；缺失存 NULL 不填 0；同指标多源并存 |
| 6 | `financial_risks`（标准化记录） | `id AUTOINCREMENT`；唯一键 `(code, rule_id, rule_version, period, source_id, source_record_id, raw_ref, detected_at)` | `level ∈ {normal,watch,medium,high}, trigger_reason, evidence_json, event_date, announce_date` |
| 7 | `shareholder_counts`（标准化记录） | `(code, stat_date, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version)` | `holder_count, avg_shares, avg_mkt_value, mkt_value_date, mkt_value_basis, total_shares, share_change_reason, announce_date`（统计截止日与公告日分离） |
| 8 | `shareholders`（**身份主数据**） | `holder_id` | 与供应商无关的稳定身份：`current_name, holder_type, id_basis, confidence, manual_review INTEGER, source_refs_json, first_seen, last_seen`；各源原始名称保留在表 9/10 的 `name_as_reported` |
| 9 | `shareholder_holdings`（标准化记录） | `(code, holder_id, report_period, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version)` | `shares, ratio, rank, holding_change, classify ∈ {new,exit,hold,increase,decrease,unchanged}, name_as_reported`；**以实际持股数比较，不按排名推断增减持** |
| 10 | `institutional_holdings`（标准化记录） | `(code, holder_id, inst_type, report_period, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version)` | `inst_type ∈ {public_fund,social_security,insurance,qfii,broker,trust,other}, shares, ratio, fund_count, disclosure_scope`；不同类型不合并 |
| 11 | `shareholder_transactions`（标准化记录） | `id AUTOINCREMENT`；唯一键 `(code, source_id, source_record_id, raw_ref, event_date, person_name, event_type, shares)` | `holder_id, role, plan_status ∈ {planned,in_progress,completed,failed}, price, currency, announce_date`；**计划公告≠已完成减持** |
| 12 | `equity_pledges`（标准化记录） | `(code, holder_id, stat_date, source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version)` | `pledge_shares, pledge_ratio, denominator_basis, new_pledge, released_pledge, announce_date` |
| 13 | `equity_freezes`（标准化记录） | `id AUTOINCREMENT`；唯一键 `(code, source_id, source_record_id, raw_ref, holder_id, start_date, freeze_shares)` | `ratio, reason, end_date, announce_date` |
| 14 | `share_unlocks`（标准化记录） | `id AUTOINCREMENT`；唯一键 `(code, source_id, source_record_id, raw_ref, unlock_date, unlock_type, shares)` | `actual_list_date, actual_unlock_shares, ratio_total, ratio_float, holder_type, announce_date`；区分预计与实际 |
| 15 | `industry_metrics`（标准化记录） | `(industry_code, period, metric_key, as_of, source_id, source_record_id, raw_version, raw_ref, normalize_version, data_version)` | `industry_name, sample_size, median, mean, percentile_rank, currency`；补齐多源与版本维度 |
| 16 | `earnings_forecasts`（模型产出，只追加） | `(code, forecast_year, scenario, model_version, param_set_version, source_id, created_at)` | `scenario ∈ {optimistic,base,conservative}`（乐观／基准／谨慎），`revenue, gross_margin, net_profit, eps, ocf, fcf, assumptions_json`（含 `param_source`/`updated_at`/`calc_basis`）、`input_refs_json`（指向 `raw_id`/`adopted_id`）、`is_model INTEGER=1`；此处 `source_id` 表示**参数集来源标识**；参数按 `code` 独立配置，**不得把 601808 参数固化为全市场通用** |
| 17 | `valuation_results`（模型产出，只追加） | `(code, model, scenario, as_of, model_version, param_set_version, source_id, created_at)` | `model ∈ {pe,pb,dcf,ev_ebitda}`, `value_low, value_mid, value_high, current_market_cap, sensitivity_json`（WACC×永续增长率二维敏感性）, `assumptions_json`, `input_refs_json`, `model_applicability`；**禁止单一点目标价**，同 `as_of` 新模型结果追加不覆盖 |
| 18 | `fundamental_scores`（模型产出，只追加） | `(code, as_of, rule_version, coverage_rule_version, input_hash, created_at)` | `module_scores_json, weights_json, raw_indicators_json, data_quality_json, data_coverage_json`（六模块分母/覆盖率/状态分布，见 §3.6）, `source_ids_json`, `total_score`；缺失按 `NULL/excluded` 不当 0，防重复计分 |
| 19 | `source_registry`（**数据源注册表，每源仅登记一次**） | `source_id TEXT PRIMARY KEY` | `provider_key, source_name, dataset, endpoint, source_version, enabled INTEGER, priority INTEGER, rate_limit_json, params_default_json, notes, registered_at, updated_at`；**唯一登记、不随抓取重复插行**；同一 `source_id` 的第二、第 N 次抓取全部写入表 20，消除「唯一约束与多次抓取」冲突；支撑 Tushare/Wind/Choice 注册与启停 |
| 20 | `source_fetch_runs`（**抓取运行日志，每次抓取追加一条**） | `run_id TEXT PRIMARY KEY`；外键 `source_id → source_registry.source_id` | `provider_key, dataset, endpoint, params_json, started_at, fetched_at, finished_at, http_status, row_count, field_coverage, raw_ids_json`（本次产生/幂等命中的 `raw_id` 列表）, `error, quality_status, disclosure_status`；**同一 `source_id` 可有多个 `run_id`，不覆盖旧运行**；为 §2.2.7 缓存版本戳与时点过滤提供 `fetched_at` |
| 21 | `adopted_records`（**核验采用记录，只追加**） | `adopted_id TEXT PRIMARY KEY`；业务唯一键 `(code, dataset, period_key, as_of, adoption_rule_version, chosen_raw_ref)`（含 `chosen_raw_ref`，同一业务键下换值/换来源追加新行），历史采用按 `adopted_at` 追加保留 | `chosen_raw_ref, chosen_fact_pk, candidate_raw_refs_json`（冲突时双方均列）, `authority_ref`（巨潮/交易所公告链接与公告日）, `adoption_basis ∈ {authority,priority_rule,manual_review}`, `confidence, status ∈ {adopted,pending,conflict}`, `adopted_by, adopted_at, announce_date, valid_from, valid_to`；**采用是指针而非覆盖，原记录永不修改**；仅人工数值核对 authority（`adopted_by` 以 `manual` 开头或 `adoption_rule_version` 以 `adopt-manual` 开头）具有最高优先级，旧版自动 authority 视同 `priority_rule`；同一 `chosen_raw_ref` 以最新一条指针状态为准（撤销生效）；人工采用后出现更新可见版本时判 `conflict` 并提示「已有更新版本，需重新核对」 |
| 22 | `analysis_snapshots` | `snapshot_id` | `code, as_of, query_mode ∈ {public_information,system_known}, input_hash, source_ids_json, adopted_ids_json, rule_version, coverage_rule_version, result_json, result_hash, created_at`；**`query_mode` 必须参与 `input_hash`**，不可变、可复现 |
| 23（附） | `shareholder_identity_links`（**身份合并证据，只追加**） | `link_id`；唯一键 `(from_holder_id, to_holder_id, basis, evidence_hash, version)` | `confidence REAL, match_features_json, evidence_json, authority_ref, decided_by, decided_at, status ∈ {auto,manual_pending,manual_confirmed,rejected}`；**同一对身份的新证据/新合并决策追加新 `version` 行，保留全部历史匹配证据与置信度，不覆盖旧判断**；低置信度进人工确认队列 |
| 24（附） | `source_conflicts`（**多源冲突台账，只追加**） | `conflict_id`；关联 `(code, dataset, period_key, raw_id_a, raw_id_b)` | `provider_a, provider_b, source_id_a, source_id_b, source_record_id_a, source_record_id_b, field_diffs_json, conflict_type ∈ {value_differ,period_mismatch,announce_mismatch,restatement}`, `resolution_status ∈ {open,manual_confirmed,resolved_by_authority}`, `authority_ref, adopted_id, verified_by, verified_at`；**冲突未决保留双方，不静默选边、不取平均** |

**索引**：`(code, announce_date)`（全表时点过滤主索引）、`(code, report_period, source_id)`、`(code, stat_date, source_id)`、`(holder_id, report_period, source_id)`、`(code, event_date)`、`(raw_ref)`、`(fetch_run_id)`、`(adopted_id)`、`(source_id, dataset, period_key)`、`(source_id, fetched_at)`（抓取运行日志检索）、`(snapshot_id)`、`(code, as_of, query_mode)`（快照/模式检索）、`(code, dataset, period_key, resolution_status)`（冲突检索）。

### 4.1 三层记录关系、多源并存与版本血缘（最终复审）

1. **来源注册与抓取运行分离 + 三层关系（原始 → 标准化 → 核验采用，逐层只追加）**：
   - **来源注册 `source_registry`**：每个 `source_id` 唯一登记一次（供应商、数据集、端点、启用状态、优先级、限流配置）；**抓取运行 `source_fetch_runs`**：每次抓取追加一条 `run_id`，通过 `source_id` 指向注册表，记录该次 `params_json`/`fetched_at`/`http_status`/`row_count`/`field_coverage`/`error`/`quality_status`/`disclosure_status`/`raw_ids_json`；同一 `source_id` 的多次抓取互不冲突，也不覆盖历史运行记录。
   - **原始记录 `raw_records`**：供应商响应原文 + `content_hash` + `source_id`/`source_record_id`/`raw_version` + `fetch_run_id`（→ 首次产生该原文的 `run_id`）；不可 UPDATE/DELETE（trigger + CLI 只写 + API 只读库）；同一来源同一原始修订内容重复抓取为幂等命中（不新增 `raw_records` 行，但 `source_fetch_runs` 追加 `run_id` 并在 `raw_ids_json` 引用既有 `raw_id`），内容变化必写新 `raw_id`。
   - **标准化记录**（表 4、5、6、7、9–15 等）：每条通过 `raw_ref` 指向 `raw_records.raw_id`，唯一键含 `source_id + source_record_id + raw_version + raw_ref + data_version + normalize_version`；更换字段映射规则写新 `normalize_version` 行，**不覆盖旧标准化行**；更正数据追加新 `data_version`（并指向更正公告的新 `raw_id`），旧版本保留以支撑历史回测。
   - **核验采用记录 `adopted_records`**：**追加式指针**，记录「在哪个 `as_of`、按哪条规则、采用哪一条 `raw_ref`/标准化行」，并列出全部候选 `candidate_raw_refs_json`、权威公告依据 `authority_ref`、置信度与状态；分析计算层只消费已采用记录（或按 §4.1 第 3 条决议的候选集合），**采用动作绝不修改原始与标准化行**；冲突未决时双方候选均保留并写 `source_conflicts`。
2. **标识分工**：`provider_key`（抽象供应商）→ `source_id`（具体接口实例，`source_registry` 主键）→ `run_id`（单次抓取，`source_fetch_runs` 主键，经 `fetch_run_id` 与 `raw_records` 关联）→ `source_record_id`（供应商记录号；缺失时 `''` + `derived` 派生标记，不臆造）→ `raw_version`（供应商修订号；缺失为 `''`）→ `raw_id`/`raw_ref`（本库不可变原文引用）→ `data_version`/`normalize_version`/`formula_version`（本库标准化与计算版本）→ `adopted_id`（核验采用指针）。更换或新增 Tushare/Wind/Choice 只需在 `source_registry` 注册 `provider_key`/`source_id` 与适配器，分析层零改动。
3. **规范视图决议规则（查询时，不落盘覆盖；统一由 §6.2.1 双模式时点闸门执行）**：给定 `(code, as_of, query_mode, dataset, period_key)`，先按 §6.2.1/6.4 过滤（两模式均要求 `announce_date IS NOT NULL AND announce_date <= as_of`；`system_known` 另要求 `fetched_at <= as_of` 与 `adopted_at <= as_of` 且仅消费已采用指针）。`public_information` 下若 `as_of` 当时尚无采用指针，可按权威优先级 P0 公告核对 > P1 东财/AkShare > P2 BaoStock > P4 付费源（记录当次规则版本）以「仅当时已公开披露」的记录确定性决议选主行；`system_known` 下无 `as_of` 之前形成的采用指针则返回 `quality:'missing'`/`disclosure_status:'数据暂不可获取'`，不回退到事后采用结果。同优先级按最新 `announce_date` → `raw_version` → `data_version` 决议。若两源核心字段不一致且未经权威核验，**不静默取平均或任选其一**：返回全部候选并在 `meta.warnings` 标 `数据存在差异` / `quality:'conflict'`，写入 `source_conflicts`，评分中该字段 `excluded`。
4. **股东身份合并证据与置信度**：`shareholders` 只保存稳定 `holder_id`；任何跨来源名称/证件号/关联方匹配均在 `shareholder_identity_links` **追加**一条证据链（`match_features_json`、`evidence_json`、`confidence`、`authority_ref`、`decided_by`、`status`），每次重新匹配或人工确认写新 `version` 行，保留历史置信度与证据；低置信度进入 `manual_pending`，**不得自动合并或删除原记录**。
5. **可追溯示例**：601808 `2026-09-30` 利润表同时保存 `akshare_em:stock_profit_sheet_by_report_em` 与未来 `tushare:income` 两行；若营业收入不同，`raw_records` 双份不可变原文、`financial_reports` 双份标准化行、`source_conflicts` 一条 open 记录；经巨潮更正公告核实后追加一条 `adopted_records`（`authority_ref` 指向公告、`chosen_raw_ref` 指向权威原文），双方原始与标准化行均保留；`as_of=2026-11-01` 的视图按当时可见的公告与采用指针输出，历史 `analysis_snapshots` 不变。

---

## 5. API 接口设计

### 5.1 统一约定

- 前缀 `/api/fund/`，**全部 GET 只读**；写操作（采集/重算）仅通过本机命令行触发，不开放 HTTP 写接口。
- 经 `server.py:6556` 前那一行稳定分派入口 `fundamentals.guard.dispatch` 进入 `fundamentals.api.handle`；自动复用 `Handler._guard`（Host 防 DNS rebinding）、`_cors`（内网 Origin 白名单）、`_send`（gzip + `no-store`），并受 `do_POST` 白名单拒绝写入、`_safe_rel`/`_DENY_EXT` 阻断 `.db`/`.py` 静态外发保护（详见 2.2.3、2.2.4）；
- 模块内部参数白名单：`code` 为 `^\d{6}$`，`as_of` 为 `^\d{4}-\d{2}-\d{2}$`（合法日历），`mode` 为 `public_information|system_known`（**默认 `public_information`**，兼容原有不传 `mode` 的调用），端点与枚举参数严格校验，SQL 参数化且只读连接；代码不存在或数据未采集返回明确 `ok:false` 或 `quality:'missing'`。
- 响应包络：
  ```json
  {
    "ok": true, "code": "601808", "as_of": "2026-12-29", "query_mode": "public_information",
    "data": {},
    "meta": {"provider_key": "...", "source_id": "...", "fetch_run_id": "...", "source_record_id": "...",
             "raw_ref": "...", "raw_version": "...", "adopted_id": "...",
             "data_version": 1, "normalize_version": "...", "formula_version": "1.0",
             "announce_date": "...", "announce_date_status": "known|missing", "visibility": "visible|blocked", "fetched_at": "...",
             "quality": "ok|partial|missing|conflict", "stale": false,
             "disclosure_status": "已披露数据|历史覆盖不足|该期未披露|数据暂不可获取|数据存在差异|待核验",
             "data_coverage": {"overall": 0.0, "by_module": {}, "numerator": 0, "denominator": 0,
                               "status_counts": {}, "excluded_counts": {}, "coverage_rule_version": "1.1"},
             "warnings": []}
  }
  ```
- 缺失字段返回 `null` 并在 `meta.warnings` 给出 Q6 六类状态标签，**绝不填 0、插值或推测值**；所有历史查询统一调用 §6.2.1 的双模式时点闸门（默认 `public_information`：`announce_date IS NOT NULL AND announce_date <= as_of`；`system_known` 另加 `fetched_at <= as_of` 与采用/核验记录当时已形成），未核验 `announce_date IS NULL` 在两模式下均不可见（§6.2、§6.4）。
- 多源冲突时 `data` 保留全部候选记录与其 `source_id`/`provider_key`/`source_record_id`/`fetch_run_id`/`raw_ref`，`meta.quality='conflict'`、`disclosure_status='数据存在差异'`，并附 `source_conflicts` 与 `adopted_id` 引用；不静默选边。

### 5.2 接口清单

| 路径 | 参数 | 返回内容 | 对应策划书 |
|---|---|---|---|
| `/api/fund/overview` | `code, as_of` | 公司概况、最新营收/净利/ROE/毛利/负债率/经营现金流/股东人数/机构比例/综合评分/风险提示 | 12.1 |
| `/api/fund/reports` | `code, statement, start, end, as_of` | 三大报表原始项（逐项可追溯到 `source`/`announce_date`/`data_version`） | 3.1-3.3 |
| `/api/fund/metrics` | `code, group, as_of` | `profitability/growth/solvency/operation/cashflow` 五组指标，含当期/上期/同比/5 年趋势/行业分位 | 4.1-4.5 |
| `/api/fund/risks` | `code, level, as_of` | 风险列表：规则版本、触发原因、证据数据、发生时间、计算方式、等级 | 5.1-5.4 |
| `/api/fund/shareholders/count` | `code, as_of` | 股东人数历史、户均持股/市值（含股价日期与口径）、同环比与异常标记；不足时按六类状态标注 `历史覆盖不足/该期未披露` 等并给出覆盖率；附「不等于主力吸筹/出货」口径声明 | 6.1 |
| `/api/fund/shareholders/top` | `code, as_of` | 十大股东跨期新进/退出/连续增减/不变、持股数与比例变化、身份匹配依据 | 6.2 |
| `/api/fund/shareholders/institutions` | `code, as_of` | 按机构类型分组的持股总量/比例/新进退出/连续持有/集中度 | 6.3 |
| `/api/fund/shareholders/events` | `code, as_of` | 重要股东/高管增减持、转让、激励、冻结事件时间轴（含计划/完成状态与公告日） | 6.4 |
| `/api/fund/shareholders/concentration` | `code, as_of` | CR1/CR5/CR10、披露范围内 HHI、控制权结构；注明「非全体股东 HHI」 | 6.5 |
| `/api/fund/shareholders/pledge` | `code, as_of` | 质押数量/比例/新增/解押、分母口径与截止日 | 6.6 |
| `/api/fund/shareholders/unlocks` | `code, as_of` | 预计解禁与实际上市流通、解禁后实际减持（有披露时）分离 | 6.7 |
| `/api/fund/shareholders/profile` | `holder_id, as_of` | 股东身份档案、历史持股/增减持/持有期限/涉及公司/披露事件与置信度 | 6.8 |
| `/api/fund/industry` | `code, industry, as_of` | 行业增长/毛利/ROE/ROIC/负债/估值与同业横向比较（按行业适配指标） | 七 |
| `/api/fund/forecast` | `code, scenario=optimistic\|base\|conservative, as_of` | 1–3 年**乐观／基准／谨慎**三情景模型预测，附按 `code` 独立的参数、来源、更新时间与计算依据，显式标「模型预测」 | 八 |
| `/api/fund/valuation` | `code, model, scenario, as_of` | PE/PB/**三情景 DCF**/EV-EBITDA；DCF 返回乐观／基准／谨慎区间、参数来源与更新时间、WACC×永续增长率二维敏感性、历史时点估值（防未来数据污染）及模型适用性/局限性（不适用 DCF 的企业显式标注） | 九 |
| `/api/fund/score` | `code, as_of` | 100 分制分项权重、原始指标、规则、数据质量与**数据覆盖率**（总覆盖率 + 分模块 + 六类状态分布）；缺失不计 0、不独输出总分 | 10.1 |
| `/api/fund/link` | `code, period, fq, bar_end, as_of` | 基本面与技术面一致性/背离研究面板；只读引用现有 K 线/缠论结果 | 10.2 |
| `/api/fund/report` | `code, format=html\|pdf, as_of` | 自动研究报告（含数据来源、分析时间与数据截止时间、六类缺失标注与覆盖率） | 12.3 |
| `/api/fund/status` | `code`（可选） | 各表覆盖度、最近抓取时间、质量状态、`source_registry` 已注册数据源（含未来 Tushare/Wind/Choice）与 `source_fetch_runs` 最近运行健康状态；含「待核验清单」（`announce_date=NULL`） | 11.2 |

> 上表 19 个端点**全部统一支持** `mode=public_information|system_known`（省略时默认 `public_information`，沿用旧调用行为），其中 `/api/fund/status` 的「待核验清单」仅作审计展示，不参与历史时点计算。
>
> **命名隔离**：全部以 `/api/fund/` 开头，不与 `/api/finance`、`/api/industry`、`/api/kline` 冲突；`sw.js` 已跳过所有 `/api/`，无需改动 SW。

### 5.2.1 19 个 API 与数据库映射表（本轮新增）

> **统一规则（禁止各接口自行实现一套过滤）**：所有 19 个端点通过同一个 `fundamentals.timegate.select(code, as_of, mode, dataset, period_key)` 取数；`public_information` 与 `system_known` 的定义、采用记录差异与 `input_hash` 绑定一律以 §6.2.1 为准。下表中的「缺失返回」均指统一响应包络（§5.1）的 `ok`/`meta.quality`/`meta.disclosure_status`/HTTP 状态；**原则上任何接口都不得把 `announce_date IS NULL` 的未核验记录用于已披露数据、覆盖率分子、评分、预测或估值**（仅 `/api/fund/status` 的待核验清单可按 `visibility:'blocked'` 审计展示）。多源冲突一律按 §4.1 第 3 条与 `adopted_records`/`source_conflicts` 处理，未决冲突不静默选边。

| # | API（`mode` 统一透传） | 读取数据库表 | 历史时点过滤（`public_information` / `system_known`） | 多源冲突处理（采用/adopted/conflict） | 数据缺失返回状态 | 允许未核验记录 |
|---|---|---|---|---|---|---|
| 1 | `/api/fund/overview` | `companies`, `company_profiles`, `financial_reports`, `financial_metrics`, `shareholder_counts`, `institutional_holdings`, `adopted_records`, `source_registry`, `source_fetch_runs`, `fundamental_scores`, `financial_risks` | PI：`announce_date <= as_of` 可见即取；SK：另需 `fetched_at <= as_of` 且 `adopted_at <= as_of` 的采用指针 | 仅消费 `adopted_records` 指向行；冲突未决字段标 `conflict` 并排除出摘要 | `ok:false` 或 `quality:'missing'`/`'partial'`；`disclosure_status` 用六类标签；HTTP 200（结构性缺失）/503（DB 繁忙） | **否**（跨模块统一闸门） |
| 2 | `/api/fund/reports` | `financial_reports`, `raw_records`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：按 `announce_date <= as_of` 选当时最新可见 `data_version`；SK：仅已采用且 `adopted_at <= as_of` 的版本 | 多源同期双行保留，按 `adopted_id` 选主；未决冲突返回双方候选 + `source_conflicts` | 报表期缺失 `quality:'missing'`、`disclosure_status:'该期未披露'`/`'数据暂不可获取'`；HTTP 200；参数非法 400 | **否** |
| 3 | `/api/fund/metrics` | `financial_metrics`, `financial_reports`, `industry_metrics`, `adopted_records`, `source_registry`, `source_fetch_runs` | 同上；比值计算两期输入均须各自通过同一模式闸门 | 同指标多源按采用指针决议；冲突字段 `excluded` + `quality:'conflict'` | 分母零/输入缺失返回 `null`、`quality:'partial'`、六类标签；HTTP 200 | **否** |
| 4 | `/api/fund/risks` | `financial_risks`, `adopted_records`, `source_registry`, `source_fetch_runs`, `source_conflicts` | PI：`announce_date <= as_of`；SK：另需 `fetched_at <= as_of` 与 `adopted_at <= as_of` | 规则命中依据取采用行；多源冲突保留双方证据 | 无风险事项 `quality:'missing'` 或 `disclosure_status:'无披露事项'`；HTTP 200 | **否** |
| 5 | `/api/fund/shareholders/count` | `shareholder_counts`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：`announce_date <= as_of`（统计截止日与公告日分离）；SK：另需当时已采集且已采用 | 多源同期按 `adopted_id` 选主；未决双存 `conflict` | 不足标 `历史覆盖不足`，未公告期标 `该期未披露`，附 §3.6 覆盖率；HTTP 200 | **否** |
| 6 | `/api/fund/shareholders/top` | `shareholder_holdings`, `shareholders`, `shareholder_identity_links`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：按定期报告 `announce_date <= as_of`；SK：另需 `fetched_at <= as_of` 且 `adopted_at <= as_of` | 身份合并仅用 `manual_confirmed`/高置信 `auto` 且保留 `evidence_json`；冲突持仓双存 | 席位缺失 `quality:'partial'`、`disclosure_status:'该期未披露'`；HTTP 200 | **否** |
| 7 | `/api/fund/shareholders/institutions` | `institutional_holdings`, `shareholders`, `adopted_records`, `source_registry`, `source_fetch_runs` | 同上，按 `(inst_type, report_period)` 独立过滤；机构类型不合并 | 按机构类型分别采用，冲突保留双方 | 无强制披露标 `不适用/非强制披露`，不计分母（§3.6）；HTTP 200 | **否** |
| 8 | `/api/fund/shareholders/events` | `shareholder_transactions`, `shareholders`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：`announce_date <= as_of`（事件日与公告日分离）；SK：另需当时采集并采用 | 同一事件多源按 `adopted_id` 合并；未决标 `conflict` | 无事件 `disclosure_status:'无披露事项'`；`planned` 不当已完成；HTTP 200 | **否** |
| 9 | `/api/fund/shareholders/concentration` | `shareholder_holdings`, `company_profiles`, `adopted_records`, `source_registry`, `source_fetch_runs` | 与表 6 相同，输入席位须全通过同一模式闸门 | 仅用采用席位计算 CR/HHI；冲突时标 `conflict` 并排除冲突字段 | 席位覆盖不足 `quality:'partial'`、`历史覆盖不足`；HTTP 200 | **否** |
| 10 | `/api/fund/shareholders/pledge` | `equity_pledges`, `company_profiles`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：`announce_date <= as_of` + 统计截止日；SK：另需当时采集并采用 | 分母口径差异保留双方并标 `数据存在差异` | 无数据 `quality:'missing'`/`'数据暂不可获取'`；HTTP 200 | **否** |
| 11 | `/api/fund/shareholders/unlocks` | `share_unlocks`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：`announce_date <= as_of`，预计与实际分别过滤；SK：另需当时采集并采用 | 同一解禁批次多源按采用指针，冲突双存 | 无批次 `disclosure_status:'无披露事项'`；预计≠实际减持；HTTP 200 | **否** |
| 12 | `/api/fund/shareholders/profile` | `shareholders`, `shareholder_identity_links`, `shareholder_holdings`, `shareholder_transactions`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：按各事实表 `announce_date <= as_of`；SK：另需 `fetched_at <= as_of` 且采用/身份决策 `adopted_at`/`decided_at <= as_of` | 身份合并证据与置信度历史只追加；未确认合并不自动归一 | `holder_id` 不存在 `ok:false`、`quality:'missing'`、HTTP 404；披露不足 `partial`/六类标签、HTTP 200 | **否** |
| 13 | `/api/fund/industry` | `industry_metrics`, `company_profiles`, `adopted_records`, `source_registry`, `source_fetch_runs` | PI：`announce_date <= as_of`（行业分位对应期）；SK：另需当时采集并采用 | 同业样本按采用指针决议，冲突样本标 `conflict` 剔除 | 样本不足 `quality:'partial'`、`历史覆盖不足`；HTTP 200 | **否** |
| 14 | `/api/fund/forecast` | `earnings_forecasts`, `financial_reports`, `financial_metrics`, `adopted_records`, `analysis_snapshots`, `source_registry`, `source_fetch_runs` | **统一闸门**：基期输入与参数集均须 `announce_date <= as_of`；SK 另需 `fetched_at <= as_of`、`adopted_at <= as_of`，且 `param_set_version` 当时已形成 | 仅用采用基期；冲突基期标 `conflict` 并拒绝输出该情景预测 | 基期缺失 `ok:false`、`quality:'missing'`、`disclosure_status:'数据暂不可获取'`，HTTP 200（或 400 参数非法）；输出必标「模型预测」 | **否** |
| 15 | `/api/fund/valuation` | `valuation_results`, `earnings_forecasts`, `financial_reports`, `company_profiles`, `adopted_records`, `analysis_snapshots`, `source_registry`, `source_fetch_runs` | **统一闸门**：财报、参数集、总股本(`as_of`) 均按模式过滤；SK 另需当时采集/采用/快照已形成 | 仅用采用财务输入；股本口径冲突标 `conflict`，拒绝给区间 | 不适用 DCF 标 `model_applicability.applicable=false`；输入不足 `quality:'missing'`；HTTP 200；禁止单一点目标价 | **否** |
| 16 | `/api/fund/score` | `fundamental_scores`, `financial_metrics`, 六模块事实表（§3.6）, `adopted_records`, `source_registry`, `source_fetch_runs` | **统一闸门**：六模块输入逐项按同一 `as_of`/`mode` 过滤，覆盖率分母同模式动态确定 | 冲突字段 `excluded`、不当 0；仅消费采用记录 | 缺失按六类标签 + `meta.data_coverage`（分子/分母/排除项）；覆盖率低于阈值标 `数据不足`；HTTP 200 | **否** |
| 17 | `/api/fund/link` | `adopted_records`, 基本面事实表（同 §5.2.1 各模块）, `analysis_snapshots`, `source_registry`, `source_fetch_runs` + 只读 `/api/kline`（外部 K 线，不入库） | **统一闸门**：基本面按 `as_of`/`mode`；技术面按 `bar_end`（`bar_end > as_of` 的输入拒绝）；两模式不得混用 | 基本面仅用采用记录；冲突不生成一致性结论，标 `数据存在差异` | 输入不足 `quality:'missing'`/`'partial'`、六类标签；HTTP 200；`bar_end` 非法 400 | **否** |
| 18 | `/api/fund/report` | §5.2.1 各模块对应表 + `analysis_snapshots`, `adopted_records`, `source_registry`, `source_fetch_runs` | **统一闸门**：所有章节共用单一 `(as_of, mode)` 上下文，逐章复用相同过滤结果，不得逐章另设规则 | 逐章沿用采用指针与 `source_conflicts` 标注，冲突不静默选边 | 缺失章节显式输出六类状态与覆盖率，不补零；HTTP 200；`format` 非法 400 | **否**（报告正文禁止；仅可在附录「待核验清单」以 `visibility:'blocked'` 审计列示） |
| 19 | `/api/fund/status` | `source_registry`, `source_fetch_runs`, `raw_records`, `adopted_records`, `source_conflicts`, 各事实表覆盖统计 | 健康/覆盖统计按 `as_of`/`mode` 计算；**例外**：「待核验清单」专列 `announce_date IS NULL` 且 `visibility='blocked'` 的记录，仅供审计 | 展示冲突台账与采用状态，不改写任何记录 | 无采集记录 `quality:'missing'`；HTTP 200 | **仅待核验清单可见，禁止进入任何计算** |

> **一致性约束**：`overview`、`score`、`forecast`、`valuation`、`link`、`report` 六个跨模块接口必须共用 §6.2.1 的 `timegate.select` 结果与同一个 `(as_of, query_mode)` 上下文；`analysis_snapshots.input_hash` 必须包含 `query_mode` 与所引用的 `raw_id`/`adopted_id` 集合，使不同模式的历史快照可区分且可复现。

### 5.3 三情景 DCF 详细计算定义（第五阶段编码前详细设计门禁，复审补充）

> 本节为第五阶段编码前的**强制门禁**：所有公式、口径、符号约定与来源留痕必须先经确认再落代码；全部参数按 `code` 独立配置，严禁把 601808 参数固化为全市场通用。预测与估值结果一律标「模型预测」，只输出区间与敏感性，**禁止单一点目标价**。

**1. 基础输入与时点**
- 基期财务数据统一经 §6.2.1 时点闸门取数（`public_information`：`announce_date IS NOT NULL AND announce_date <= as_of`；`system_known` 另需 `fetched_at <= as_of` 与 `adopted_at <= as_of`），所有基期行须可追溯到 `raw_ref`/`adopted_id`；预测期 `N`（默认 5 年，3/10 年可配置），基期 `t=0`；折现时点约定（期末折现 `t_i=i` 或期中折现 `t_i=i-0.5`）为可配置项并在 `assumptions_json` 显式记录。
- 币种统一规则：报表原币与估值输出币种（默认人民币）不一致时，利润表/现金流按期间平均汇率折算、资产负债表项目按 `as_of` 收盘汇率折算，汇率来源与日期写入 `assumptions_json`；A+H 标的明确区分 A 股与 H 股披露口径，不混算。

**2. 现金流预测驱动公式（逐项可配置，全部写入 `assumptions_json`）**
- 收入：`Revenue_t = Revenue_{t−1} × (1 + g_rev,t)`，`g_rev,t` 可按年独立配置（乐观／基准／谨慎三情景各一套，并记录行业与历史依据）。
- 利润与经营税（**全模型统一口径，FCFF 路径不扣利息**）：`EBIT_t = Revenue_t × EBIT_margin_t`；`EBIT_margin_t` 可按年配置；`OperatingTax_t = max(0, EBIT_t − NOL_used_t) × tax_rate_t`（以 EBIT 为基础的经营税负，**不减 `Interest_t`**）；`NOPAT_t = EBIT_t − OperatingTax_t`（盈利且无结转亏损时等价于 `EBIT_t × (1 − tax_rate_t)`）。利息税盾**只在 FCFE 路径/FCFE 交叉校验中体现**（见第 3、4 条），严禁在 FCFF 的经营税负中先扣利息再重复处理税盾。
- 折旧摊销与资本开支：`D&A_t = D&A_ratio_t × Revenue_t` 或按资产存量折旧表配置；`CapEx_t = CapEx_ratio_t × Revenue_t` 或按产能/项目计划配置，须说明与折旧的关系（维护性与扩张性拆分可选）。
- 营运资本：`NWC_t = NWC_ratio_t × Revenue_t`（或按经营性科目明细预测），`ΔNWC_t = NWC_t − NWC_{t−1}`；`ΔNWC_t > 0` 表示占用现金。
- 由上述驱动项代入第 3 条 FCFF / FCFE 公式得到逐年预测现金流；三情景共享结构、仅参数集不同，每套参数绑定 `code`、`param_set_version`、`param_source`、`updated_at`、`calc_basis`，**严禁把 601808 参数固化为全市场通用**。

**3. FCFF / FCFE 定义与口径（税务处理统一）**
- **FCFF（企业自由现金流，用于 WACC 折现）**：
  `FCFF_t = NOPAT_t + 折旧摊销_t − 资本开支_t − Δ营运资本_t = EBIT_t − OperatingTax_t + D&A_t − CapEx_t − ΔNWC_t`
  其中 `OperatingTax_t = max(0, EBIT_t − NOL_used_t) × tax_rate_t`，**以 EBIT 为基础，不扣 `Interest_t`**（EBIT = 利润总额 + 利息费用，或营业利润按统一口径调整并记录调整项）；`tax_rate_t` 为可配置有效税率（记法定税率依据）。由于 WACC 的 `Kd × (1 − tax_rate)` 已体现债务税盾，FCFF 路径**不得再重复计入利息税盾**。`资本开支_t` 取现金流量表「购建固定资产、无形资产和其他长期资产支付的现金」（含/不含并购支出显式配置）；`Δ营运资本_t = NWC_t − NWC_{t−1}`，`NWC = 经营性流动资产 − 经营性流动负债`（剔除现金及现金等价物、短期借款、一年内到期非流动负债、应付利息/股利等非经营项；科目清单写入 `assumptions_json`）。ΔNWC 为正表示占用现金、减少 FCFF。
- **FCFE（股权自由现金流，用于 Ke 折现交叉校验；利息税盾仅在此路径体现）**：
  `FCFE_t = FCFF_t − Interest_t + InterestTaxShield_t + 净新增有息负债_t − 优先股股利_t ± 其他权益性现金调整`
  其中 `InterestTaxShield_t = Interest_t × tax_rate_t`（以可抵税前提为限；亏损无当期抵税能力时置 0 并标注），故上式等价于 `FCFF_t − Interest_t × (1 − tax_rate_t) + 净新增有息负债_t − 优先股股利_t ± 其他权益性现金调整`；`净新增有息负债_t = 本期新借有息负债 − 本期偿还本金`。符号约定：`Interest_t`、`CapEx_t`、`ΔNWC_t` 均为非负现金流出额，在公式中以减号体现；若存在少数股东现金流或联营合营分红须单列，不得与 FCFF 口径混用。
- **亏损与可结转亏损（NOL）处理规则（写入 `assumptions_json`）**：
  ① `EBIT_t − NOL_used_t <= 0` 的年度 `OperatingTax_t = 0`、`NOPAT_t = EBIT_t`（可为负）；② 可结转亏损按法定年限 `nol_carryforward_years` 与年度抵扣上限 `nol_utilization_cap_ratio` 配置（须注明税法来源，禁止无限期/无上限全额抵扣）；③ `NOL_used_t ≤ min(期初未弥补亏损余额, max(0, EBIT_t) × nol_utilization_cap_ratio)`，抵扣后期初余额递减；④ 递延所得税资产（DTA）仅在未来应税利润可合理确定且满足会计准则确认条件时确认，否则不确认 DTA 并在 `assumptions_json.dta_recognition_policy` 标注；⑤ 亏损年度 `InterestTaxShield_t = 0`（无当期应税所得可抵），WACC 中 `Kd × (1 − tax_rate)` 的抵税假设须同步标注风险；⑥ `assumptions_json` 必填 `tax_rate_source`、`nol_carryforward_years`、`nol_utilization_cap_ratio`、`dta_recognition_policy`、`loss_year_tax_zero_condition`、`interest_tax_shield_path='fcfe_only'`。

**4. 折现率定义**
- **WACC（用于 FCFF）**：`WACC = E/(D+E) × Ke + D/(D+E) × Kd × (1 − tax_rate)`；`Ke = Rf + β × ERP + 特定风险溢价`（CAPM，β 可比公司与去杠杆/再加杠杆过程须留痕）；`Kd` 取 `as_of` 可得的有息负债边际成本（或债券到期收益率/贷款利率附注，记来源）；`E` 与 `D` 优先采用 `as_of` **市场价值**权重（`D` 仅含**有息负债**，不含经营性无息负债），采用账面权重须显式标注并说明偏差；`tax_rate` 与 `OperatingTax_t` 的 `tax_rate_t` 保持同口径（WACC 债务税盾已在此体现，FCFF 路径不得再扣利息税盾；亏损年度无当期税盾时按第 3 条标注假设风险）。
- **Ke（用于 FCFE 交叉校验）**：取上式 CAPM `Ke`，不得用 WACC 折现 FCFE。

**5. 终值（TV）定义**
- 永续增长法：`TV_N = FCFF_{N+1} / (WACC − g)`，`FCFF_{N+1} = FCFF_N × (1 + g)`；**硬约束 `g < WACC`**（否则拒绝计算并标 `模型不适用`），并要求 `g` 不超过长期名义 GDP 增速假设并给出依据；若用 FCFE 路径则 `TV_N^E = FCFE_{N+1} / (Ke − g)`。
- 可选退出倍数法：`TV_N = EBITDA_N × EV/EBITDA_exit`，作为交叉校验并单列假设来源；终值占企业价值比例必须在结果中披露（占比过高时标「终值敏感、不确定性高」）。
- **敏感性分析**：必须输出 WACC × 永续增长率 `g` 的二维敏感性矩阵（至少 5×5 网格，含三情景各自基准点），以及终值占比。

**6. 企业价值 → 股权价值转换（逐项定义，防漏算/重算）**
- `EV = Σ_{i=1..N} FCFF_i / (1+WACC)^{t_i} + TV_N / (1+WACC)^{t_N}`
- `股权价值 = EV − 净负债 − 少数股东权益 − 优先股 + 非经营性资产`
  - **净负债**（`as_of` 时点，来源与公告日留痕）：`有息负债 − 现金及现金等价物 − 可随时变现的交易性金融资产`；有息负债含短期借款、一年内到期非流动负债、长期借款、应付债券、租赁负债（若适用），不含应付账款等无息经营负债；
  - **少数股东权益**：取合并资产负债表 `as_of` 口径（账面值或经调整的公允价值，须标注取值依据），**不得遗漏也不得与归母口径重复扣减**；
  - **优先股**：按清算/赎回价值单列；
  - **非经营性资产**：未计入经营现金流的长期股权投资、投资性房地产等，按可核实估值单列；**现金已在净负债中扣减，不得再次加回**（防双重计算）；
  - **FCFE 路径交叉校验**：`股权价值^E = Σ FCFE_i/(1+Ke)^{t_i} + TV_N^E/(1+Ke)^{t_N}`，与 FCFF 路径差异超过阈值（默认 15%）时输出 `conflict` 标注与原因排查。

**7. 总股本时点与每股价值**
- `每股价值 = 股权价值 / 总股本(as_of)`；总股本取 `announce_date <= as_of` 的最新已公告口径（注明来源与公告日），A+H 公司为 **A 股 + H 股合计总股本**，结果折算为输出币种并标注汇率来源与日期；库存股/回购注销与未行权股权激励的处理规则写入 `assumptions_json`；**历史 `as_of` 严禁使用后来增发、回购或拆并股后的股本数**。
- 输出 `value_low / value_mid / value_high`（乐观／基准／谨慎三情景区间，非单一点目标价）+ 当前市值对照 + 参数与来源更新时间 + §6.2 历史时点快照引用。

**8. 模型适用性与局限性（强制门禁）**
- `valuation_results.model_applicability` 必填 `{applicable: bool, reasons: [], limitations: []}`；银行、保险、证券等金融企业**不适用 FCFF/WACC 口径 DCF**，须显式标 `不适用 DCF` 并改用 PB/DDM 等适配方法；强周期、持续负自由现金流、资本开支剧烈波动或 `WACC <= g` 的标的须标「高不确定性/暂不适用」并说明原因。
- **第五阶段编码前检查表（门禁）**：① 上列全部公式与符号约定确认，特别是 `OperatingTax_t` 以 EBIT 为基础、**FCFF 不扣利息、利息税盾仅在 FCFE/交叉校验体现**；② 每参数具 `param_source`/`updated_at`/`calc_basis`，含 `tax_rate_source`、`nol_carryforward_years`、`nol_utilization_cap_ratio`、`dta_recognition_policy`、`loss_year_tax_zero_condition`、`interest_tax_shield_path='fcfe_only'`；③ `g < WACC`、亏损年度 `OperatingTax_t=0`、NOL 抵扣上限与 DTA 确认条件、非经营性资产/现金不重算断言；④ FCFE 交叉校验（与 FCFF 路径差额阈值 15%）与 WACC×g 敏感性矩阵单测；⑤ 历史 `as_of` 在 `public_information`/`system_known` 两模式下均不引用未来财报/参数/股本的时点单测（§6.2、§6.3）；⑥ 不适用标的拒绝输出 DCF 区间的单测。

---

## 6. 历史数据时点隔离方案（防未来函数）

### 6.1 六类日期严格分离

| 日期 | 含义 | 用途 |
|---|---|---|
| `report_period` | 报告期末（如 `2026-09-30`） | 指标分母/分子归属期 |
| `stat_date` | 股东户数/质押等统计截止日 | 股东结构归属期 |
| `event_date` | 增减持、解禁等事件发生日 | 事件时间轴 |
| `announce_date` | 实际公开披露日 | **可见性闸门（核心）** |
| `fetched_at` | 本机抓取时间 | 数据血缘与缓存 |
| `bar_d` | K 线日期 | 技术面对齐 |

### 6.2 查询与版本铁律

#### 6.2.1 双历史查询模式（本轮新增；统一时点闸门）

同一 `as_of` 的历史分析需要区分「市场当时已公开的信息」与「系统当时实际已知的信息」，故全部 19 个 `/api/fund/*` 端点统一支持 `mode` 参数，由单一 `fundamentals.timegate.select(code, as_of, mode, dataset, period_key)` 执行过滤，**禁止各接口各写一套**。

| 模式 | 定义与可见性规则 | 多源与采用记录过滤 | 用途 |
|---|---|---|---|
| **`public_information`**（**默认值**，保持原有接口兼容） | 按市场当时已公开披露的信息回测：核心闸门 `announce_date IS NOT NULL AND announce_date <= as_of`；**允许使用后来采集但当时已公开披露的数据**（例如 2024 年公告、2026 年才抓取入库，在 `as_of=2025-06-30` 可见） | 仅以当时已公告的记录为候选；若 `as_of` 当时尚无 `adopted_records` 指针，按 §4.1 第 3 条权威优先级用「仅当时已公开」记录确定性决议（不引用 `as_of` 之后才公告的版本）；事后补录的采用指针不回溯改变已冻结快照 | 评估「当时公开信息能否支持该判断」的标准研究回测 |
| **`system_known`** | 只使用系统在 `as_of` 当时**已经采集、核验并正式采用**的数据：必须同时满足 `announce_date IS NOT NULL AND announce_date <= as_of`、`fetched_at <= as_of`（对应 `source_fetch_runs`/事实表抓取时间）、且 `adopted_records.adopted_at <= as_of` 且 `status='adopted'`（或身份证据 `decided_at <= as_of`）；**未核验 `announce_date IS NULL` 一律不可见** | **仅消费 `as_of` 之前已形成的采用指针**（`chosen_raw_ref`/`candidate_raw_refs_json`）；当时未采集或未采用的行即便公告已公开也不可见、不回退到事后优先级决议；无当时采用指针返回 `quality:'missing'`、`disclosure_status:'数据暂不可获取'` | 复盘「系统当时真实可用结论」，严防事后补录造成系统能力幻觉 |

- **API 契约**：`mode=public_information|system_known`，**默认 `public_information`**（省略 `mode` 与原有调用完全兼容）；非法值返回 `400`；响应顶层回显 `query_mode`（§5.1），所有跨模块接口（`overview`/`score`/`forecast`/`valuation`/`link`/`report`）共用同一个 `(as_of, query_mode)` 上下文（§5.2.1）。
- **快照与哈希**：`analysis_snapshots` 增加 `query_mode` 列；`input_hash` 必须包含 `query_mode`、`as_of`、`code`、参数摘要、规则/覆盖率版本及所引用的 `raw_id`/`adopted_id` 集合；`result_hash` 对应固化结果。**已冻结历史快照不因后来补录、核验或多源冲突解决而改变**；补录/核验后的数据不得追溯影响 `system_known` 历史快照；如需按新数据重新评估，生成新 `snapshot_id` 的新快照，旧快照原样保留。

#### 6.2.2 通用查询与版本铁律

1. 两种模式下均**禁止按 `report_period <= as_of` 近似替代公告可见性**，也**禁止用 `fetched_at`、`stat_date`、`event_date` 或 `update_date` 顶替缺失的 `announce_date`**（§6.4）；`fetched_at <= as_of` 仅是 `system_known` 的**附加**条件，绝不能替代 `announce_date`。
2. 同一 `(code, report_period)` 存在 `data_version > 1`（财报更正/追溯调整）时，历史视图按 `announce_date <= as_of` 选择当时最新可见版本；新版本**追加不覆盖**，保留版本链。
3. 股东数据同理：季度末持股只在公告后才进入该 `as_of` 的视图；不得假设季度末当天系统已知。
4. 联动接口要求同时给出 `as_of` 与 `bar_end`，并在响应中回显两者；`bar_end` 之后的 K 线不得参与当时的联动展示。
5. `analysis_snapshots` 固化 `as_of`、`query_mode`、`input_hash`（含 `query_mode`）、`rule_version`、`result_hash`，支持按模式复现历史分析快照。
6. **历史时点 DCF 防未来数据污染（Q7）**：历史 `as_of` 的 DCF 只能使用经 §6.2.1 对应模式闸门放行的财务输入与在 `as_of` 之前已形成/已更新的参数集（`assumptions_json` 记录 `param_source`/`updated_at`/`calc_basis` 并纳入快照）；`system_known` 下还需参数集与输入当时已采集并采用；不得用今日校准的 WACC、永续增长率或后来披露的财报倒推历史估值；历史时点估值与当期估值分版本留存，可复现。
7. **与缠论的硬隔离**：基本面模块只读 K 线/结构，**绝不修改历史 K 线、历史笔、历史线段及已冻结买卖点**；`freezeBSHistory` 与 `freezeSegmentHistory` 的 localStorage 键空间完全不触碰。

### 6.3 强制验收用例

- 固定 `as_of=2026-10-31` 连查两次，结果哈希完全一致；
- 将 `as_of` 从 `2026-11-01` 前移到 `2026-10-30`，后公告的三季报/股东数据自动消失；
- 人为注入一条更正公告（`announce_date` 晚于 `as_of`），该版本不得出现在 `as_of` 视图；
- 人为注入一条 `announce_date IS NULL` 的记录：在**任何 `as_of`（含当日）**的历史视图、趋势、评分与估值中均不可见；在「待核验」清单中可见且标注 `announce_date: null`；经权威公告核实后**追加**新 `raw_id` + 新 `data_version` + 新 `adopted_records`（公告日 `D`），原 `NULL` 记录仍可审计查询，新版本仅在 `as_of >= D` 时可见（§6.4）；
- 多源同期（如 `akshare_em` 与 `tushare`）的冲突记录按 §4.1 决议规则保留双份 `raw_records`、`source_id`/`source_record_id`、标准行与冲突台账，不覆盖、不取平均；股东身份合并保留匹配证据与置信度历史；
- 联动结果不改变 `/api/kline` 与 `chan.js` 的任何输出；
- **双模式最小验收用例（本轮新增）**：
  1. 构造一条 2024 年公告的真实披露记录（`announce_date=2024-04-30`），系统在 2026-01-10 才采集（`fetched_at=2026-01-10`）并于 2026-01-12 核验采用（`adopted_at=2026-01-12`）；以 `as_of=2025-06-30` 查询：`mode=public_information` **可见**，`mode=system_known` **不可见**（`quality:'missing'`/`'数据暂不可获取'`）；以 `as_of=2026-06-30` 查询两模式均可见；
  2. 对同一 `(code, as_of=2025-06-30, mode=system_known)` 在补录/核验前后各生成一次快照，重放已冻结 `analysis_snapshots` 的 `input_hash`/`result_hash` **完全不变**，且补录数据不得追溯改写旧 `system_known` 快照；按新信息重算须产生新 `snapshot_id`；
  3. `announce_date=NULL` 记录在 `public_information` 与 `system_known` 两种模式下、**任何 `as_of`（含当日）**均不可见，仅 `/api/fund/status` 待核验清单可见；
  4. 省略 `mode` 的调用与 `mode=public_information` 响应一致（顶层 `query_mode='public_information'`），`mode=system_known` 响应 `query_mode='system_known'`，非法 `mode`（如 `mode=foo`）返回 `400`。

### 6.4 公告日期缺失记录的处理规则（复审补充）

**核心原则**：`announce_date` 是历史可见性的**唯一闸门**；没有公告日期的记录**不得进入任何历史时点计算**（含当期 `as_of` 视图、同比/趋势、评分、预测输入与 DCF 估值），也不得以任何近似日期替代。

| 环节 | 规则 |
|---|---|
| **保存** | 采集/标准化时若无法从来源取得可信公告日，`raw_records` 与对应事实表照常保存原文与标准化字段，但 `announce_date = NULL`、`announce_date_status = 'missing'`、`quality_status = 'partial'`、`disclosure_status = '待核验'`；同时记录 `announce_date_missing_reason` 与 `announce_date_source_attempted`（如 `NOTICE_DATE`/公告日期字段缺失）。**禁止**用 `report_period`（报告期末）、`stat_date`、`event_date`、`fetched_at` 或 `update_date` 冒充或回填 `announce_date`；该行标 `visibility = 'blocked'`，只供审计与核验队列使用 |
| **展示** | 仅可在 `/api/fund/status` 与专项「待核验清单」中出现，字段 `announce_date: null`、`disclosure_status: '待核验'`、`visibility: 'blocked'`，并附警示「公告日期未核实，未纳入历史时点计算，不作为已披露结论」；**不得**出现在 `/api/fund/overview`、`reports`、`metrics`、`shareholders/*`、`score`、`forecast`、`valuation`、`link`、`report` 的已披露数据、趋势图、排名或评分输入中 |
| **核验（追加可信版本，不覆盖原始记录）** | 第二阶段采集器按 `code + report_period/stat_date + 报告标题` 去巨潮资讯、上交所/深交所公告原文核实公告日；仅在取得权威公告链接与公告日时，**追加**一条可信版本：新 `raw_records.raw_id`（`source_id='cninfo:announcement'`、`source_record_id` 为公告 ID、`announce_date=D`）+ 对应事实表新 `data_version` 行 + 新 `adopted_records`（`authority_ref`、`verified_by`/`verified_at`、`adoption_basis='authority'`）；原 `announce_date=NULL` 的原始与标准化记录**保留不动**，仅标 `superseded_by` 供审计追溯，状态转为 `已披露数据`（或核对后标 `数据存在差异`）；人工确认须 `manual_review = 1` 并附证据，仍不得凭猜测倒填历史日期 |
| **历史回测** | `public_information` 与 `system_known` 两种模式均严格执行 `announce_date IS NOT NULL AND announce_date <= as_of`（§6.2.1），`system_known` 另加 `fetched_at <= as_of` 与 `adopted_at <= as_of`；未核实 `NULL` 记录在**任何 `as_of`（含当日）、任何模式**均不可见；覆盖率统计中列入 `excluded_counts.未核验`（见 §3.6），**既不算已披露也不算「该期未披露」**，不进入分子或分母；核实后新版本公告日为 `D` 时仅对 `as_of >= D` 生效，不对 `as_of < D` 历史快照追溯生效（且 `system_known` 还需 `adopted_at <= as_of`），历史 `analysis_snapshots` 保持不变可复现 |

---

## 7. 分阶段开发任务及依赖关系

> 严格执行策划书第十五章与 Q8 最终确认：基准 `main @ c7c6cc5` 已核验远端一致；**不得直接修改或推送 `main`，不擅自合并，不改版本号**；开发在独立 Worktree `E:/chan-kline-app-fundamental` 的分支 `feature/fundamental-analysis-20261230`（起始 `c7c6cc5`）上进行；每阶段单独提交并说明改动与原因；原工作区未提交内容不迁入新分支。

| 阶段 | 任务 | 依赖 | 交付与门禁 |
|---|---|---|---|
| **一（已完成）** | 项目审查、技术设计与工作区隔离 | 无 | 本文档（9 项输出）+ 独立 Worktree/分支准备完成 → **等待批准后才开始第二阶段编码** |
| **二** | 财务数据中心：三层分离（采集／标准化／分析）、空 `__init__.py` + `guard.py` 稳定分派入口、只追加 `raw_records`/标准化记录/`adopted_records`、三表入库、校验、多源唯一键与冲突台账、多源注册 | 一批准；数据源与存储方案确认 | 独立 `fundamentals/__init__.py`（空）+ `guard.py` + `db.py` + `sources/`（`DataSource` 协议、免费源优先、预留 Tushare/Wind/Choice）+ `normalize.py` + `api.py` + `collect` CLI；601808 5 年年度 + 12 季度数据逐项与巨潮核对通过；**`server.py` 严格 `+1/-0` 单行分派（方案 A 原定预算）**，其余全为新增文件 |
| **三** | 财务指标与风险引擎 | 二 | 指标公式表、单元测试（含分母零/缺失）、行业分位与风险规则（可配置阈值） |
| **四** | 股东深度分析 | 二 | 股东人数/十大股东/机构/增减持/集中度/质押/解禁/画像/联动；8 项股东准确性测试通过 |
| **五** | 盈利预测与估值 | 二、三 | **按 §5.3 详细设计门禁实现**：乐观／基准／谨慎三情景预测与 DCF（EBIT 经营税、利息税盾仅 FCFE、亏损/NOL/DTA 规则、FCFF/FCFE、WACC/Ke、终值、EV→股权价值、净负债/少数股东权益/优先股/非经营性资产、总股本时点、全参数可配置并记来源/更新时间/依据、WACC×永续增长率敏感性、双模式历史时点估值、模型适用性标注）；PE/PB/EV-EBITDA；全部标「模型预测」 |
| **六** | 综合评分与技术面联动 | 三、四、五 | 权重防重复计分、时点隔离回测、联动面板 API；缠论基线 112/112 不回退 |
| **七** | 前端集成与验收 | 二～六 | 独立基本面页/报告/批量分析/异常与安全测试；现有功能兼容性全绿 |

**阶段间依赖图**：`一 → 二 →（三、四并行）→ 五 → 六 → 七`；其中四依赖二的股东原始数据层，五依赖三的财务指标；六必须等三/四/五齐备。

---

## 8. 测试与验收方案

### 8.1 测试样本池（策划书 14.1）

| 类型 | 标的 | 状态 |
|---|---|---|
| 能源/油服（首个完整验收样本） | **中海油服 601808**（A+H） | **已定为首个贯穿财务分析、股东分析、行业分析、盈利预测、估值及基本面与缠论联动的完整验收样本（Q3）** |
| 银行／制造／科技／周期 | 候选 `601398`或`600036` / `600519`或`601766` / `002415`或`688981` / `600030`或`601899` | **暂未纳入第一阶段验收**；待 601808 完整链路验收后再按用户确认扩展 |

> **兼容性边界声明（Q3 强制）**：601808 是**首个验收样本**，仅证明系统在该标的上的完整链路与数据口径，**不代表系统对其他股票已完成兼容性验证**；行业差异化指标（银行不适用存货周转、能源关注资本开支与现金流）须在后续扩展样本池上逐项验证，未验证前不得宣称全市场通用。

### 8.2 验收矩阵

| 维度 | 方法与门槛 | 依据 |
|---|---|---|
| 数据准确性 | 与巨潮/交易所正式披露逐项核对：5 年年度、近 12 季度、股东人数、十大股东、机构持股、公告日；不一致标 `conflict`，不静默覆盖 | 14.2 |
| 计算准确性 | 每指标具备公式、输入字段、输出、边界（分母零/缺失/口径不一致）、单元测试；缺失不得静默填零 | 14.3 |
| 股东准确性 | ①跨期持股变化 ②新进/退出 ③名称变更 ④数量与比例 ⑤机构分类 ⑥股东人数 ⑦质押变化 ⑧解禁与实际减持区分 | 14.4 |
| 时点隔离 | 见 §6.2.1 双模式（`public_information` 默认 / `system_known`）+ §6.3 强制用例（含 2024 公告 2026 采集双模式差异、冻结快照重放哈希不变、`announce_date IS NULL` 双模式不可见、缺省模式与非法 `mode=400`）+ §6.4 缺失公告日规则 + `analysis_snapshots.query_mode`/`input_hash` 可复现 | 14.5 |
| 系统兼容性 | 执行 `docs/README.md:62-70` 全部基线命令，112/112、12/12、4/4 及 SW/smoke/sectest 不回退；8443 主服务不中断 | 14.6 |
| 安全与异常隔离 | 复用 `_host_ok`/`_same_site`/参数白名单；`tests/sectest.py` 通过；敏感目录 `holdings/`、`tools/certs/` 不可访问；**真正模拟模块导入失败（缺失/语法错/初始化异常/传递依赖缺失）与运行/DB 异常均返回结构化 JSON 且主服务后续路由 200**；残余边界如实断言 | 1.3 / 2.2.4 / 8.3 / 15 |
| 性能与降级 | 单股 `/api/fund/*` 只读响应 < 500ms（缓存命中与 DB 空闲）；读 `busy_timeout=300ms`、请求预算 450ms；DB 繁忙按 §2.2.7 状态—响应表返回陈旧缓存（标 `stale`）或 503（耗时 < 200ms）；采集在后台执行，不影响 `/api/kline` 与通知扫描 | 2.2.7 |
| 缺失与覆盖率（Q6） | 六类状态标签逐一可验证；缺失 `NULL` 不填 0、不插值；**覆盖率按 §3.6 六模块分域分母**（财务／股东人数／十大股东／机构持股／股东事件／风险事件）展示分子/分母/排除项，义务不可判定不算缺失；公告日缺失按 §6.4 阻断历史计算且核实后追加版本；覆盖率不足时禁止输出筹码集中/主力吸筹推断 | 3.5 / 3.6 / 6.4 |
| DCF 与适用性（Q7） | 满足 §5.3 编码门禁：现金流预测驱动公式、**税务统一（`OperatingTax_t` 以 EBIT 计、FCFF 不扣利息、利息税盾仅走 FCFE/交叉校验、亏损年度税负 0 与 NOL 结转/上限/DTA 规则入 `assumptions_json`）**、FCFF/FCFE、折现率、终值、EV→股权价值、净负债/少数股东权益/优先股/非经营性资产、总股本时点；三情景均输出估值区间、参数来源/更新时间/计算依据、WACC×永续增长率敏感性；变更供应商或参数集不影响分析层代码；历史 `as_of` 在两模式下均不引用未来财报/参数/股本；不适用 DCF 的企业给出显式标注 | 5.3 / 6.2.1 |
| 多源可插拔与冲突保留（Q1） | `source_registry` 每 `source_id` 唯一登记一次、`source_fetch_runs` 每次抓取追加 `run_id`、`raw_records.fetch_run_id` 关联运行；同一 `source_id` 多次抓取不冲突；用 mock `DataSource` 替换/新增供应商（模拟 Tushare/Wind/Choice），多源同期记录按含 `source_id`/`source_record_id` 的唯一键并存、`raw_records`/标准化/采用三层只追加不可覆盖、冲突进入 `source_conflicts` 且保留双方、股东身份合并保留证据与置信度；分析层不 import 供应商 SDK | 2.1 / 2.2.7 / 3.3 / 4 / 4.1 |

### 8.3 方案 A 专项测试与异常隔离方案（新增独立测试，不改既有测试）

> 全部新增测试放于 `tests/fundamentals_*`（第二阶段起实施），**不修改** `tests/chan.test.js`、`tests/sectest.py`、`tests/smoke.py` 等既有测试；测试使用独立临时端口与临时 SQLite 副本（经环境变量 `FUND_DB_PATH` 指向 fixture），不触碰 `data/fundamentals.db` 生产库与 `holdings/`。

| 测试文件 | 覆盖范围 | 关键断言 |
|---|---|---|
| `tests/fundamentals_unit_test.py` | 纯函数：指标公式、双模式时点闸门、更正版本链、多源唯一键与冲突决议、覆盖率分母、身份匹配证据/置信度、评分与估值 | 分母零/字段缺失返回 `null` 且 `quality='partial'`，不静默填 0；`announce_date > as_of` 与 `announce_date IS NULL` 在两模式均不可见；§6.3 双模式用例（2024 公告 2026 采集：PI 可见/SK 不可见；冻结快照 `input_hash` 含 `query_mode` 且补录前后不变）；更正版本 `data_version=2` 在更正公告前不可见；`source_registry` 同 `source_id` 唯一登记 + `source_fetch_runs` 同 `source_id` 多次抓取全部追加、`raw_records.fetch_run_id` 关联正确；双源多 `source_id`/`source_record_id` 同期记录均保留且冲突写入 `source_conflicts`、`adopted_records` 只追加；覆盖率按 §3.6 六模块排除无披露义务/未到期/义务不可判定项；身份合并保留 `evidence_json`/`confidence` 历史；§5.3 DCF 断言：`OperatingTax_t=max(0,EBIT_t−NOL_used_t)×tax_rate_t` 不扣利息、`FCFF=NOPAT+D&A−CapEx−ΔNWC`、利息税盾仅 `FCFE` 路径、亏损年 `OperatingTax_t=0` 且 NOL 上限/DTA 策略入 `assumptions_json`、`g < WACC`、现金不重算、FCFE 交叉校验、总股本时点；三情景估值均带假设与「模型预测」标记 |
| `tests/fundamentals_api_test.py` | 方案 A 路由、参数、安全与「真实导入失败 + 运行/DB 异常」隔离（仿 `tests/sectest.py` 起 `8127` 临时端口，`KLINE_TLS_PORT=0 KLINE_HTTP=1`） | ① 19 个端点正常返回统一包络；② `/api/fund/nope` → 404、`/api/fund` → 404（不误入新模块）；③ `Host: evil.com` → 403、跨站 `Origin` 无 `Access-Control-Allow-Origin`；④ `POST /api/fund/status` → 404；⑤ `code=..%2F`、`code=601808' OR 1=1`、非法 `as_of`、`group` 越界 → 400；⑥ 直接请求 `/data/fundamentals.db`、`/fundamentals/api.py`、`/fundamentals/guard.py` → 404；⑦ **运行异常**：在 `handle` 内部业务层注入 `RuntimeError` → 第二层捕获并返回 500 JSON 包络而非断连；⑧ **真实模块导入失败**（见下方专门设计）：`fundamentals.api` 缺失/语法错误/模块初始化抛错/传递依赖 `ImportError`/`.handle` 属性缺失 → `guard.dispatch` 第一层返回 503 JSON 包络而非断连；⑨ **DB 异常/繁忙**：注入 `sqlite3.OperationalError: database is locked` 或超读预算 → 按 §2.2.7 返回陈旧缓存（`stale=true`）或 503（<200ms）；以上 ⑦⑧⑨ 之后紧随 `/api/version`、`/api/kline` 均仍为 200；⑩ `python -c "import fundamentals.guard, fundamentals.api"` 无副作用、无建库/无网络；⑪ **双模式参数门禁**：省略 `mode` 与 `mode=public_information` 响应一致（`query_mode='public_information'`）、`mode=system_known` 回显对应模式、`mode=foo` → 400、2024 公告 2026 采集用例两模式可见性不同、覆盖 §5.2.1 全部 19 端点映射断言；⑫ **残余边界断言**：破坏 `guard.py` 本身时记录为已知 `+1/-0` 理论边界（对应 R5「待用户确认」），**当前不实施 `+4/-0`**，仅在未来用户明确批准后才转为 503 通过 |
| `tests/fundamentals_regression_test.py` | 与现有功能的兼容性门禁 | `git diff server.py` 恰为 **`+1/-0`** 且仅命中 `6556` 前那一行；`fundamentals/__init__.py` 为空文件、`fundamentals/guard.py` 仅 `import importlib` 且哈希受检；`chan.js`、`strategy.js`、`app.js`、`tests/chan.test.js`、`sw.js` 哈希不变；`freezeBSHistory`/`freezeSegmentHistory` 的 localStorage 键空间无写入；`docs/README.md:62-70` 全量基线命令通过（112/112、12/12、4/4、SW、smoke、sectest）；并发 CLI 采集下 `/api/kline` 与通知扫描不回退，8443 主服务不中断 |

**真正模拟模块导入失败的测试设计（不得只测业务函数抛异常）**：在 `8127` 临时测试进程中，先清除 `sys.modules` 中 `fundamentals.api` 缓存，再用以下**互不相同的导入期故障注入**逐一请求 `/api/fund/status`，断言 HTTP 503 + `{'ok': false, 'meta': {'quality': 'error', 'stage': 'import_or_dispatch'}}` 且**连接未断开**，随后 `/api/version`、`/api/kline` 仍为 200：
1. **模块缺失**：`sys.modules['fundamentals.api'] = None`（触发 `importlib.import_module` 的 `ImportError: import of fundamentals.api halted`），或把 `fundamentals.api` 从临时复制包目录中移走；
2. **语法错误**：向隔离的临时包副本（经 `sys.path` 前置，不触碰生产代码）写入含 `SyntaxError` 的 `api.py`；
3. **模块初始化异常**：临时包副本的 `api.py` 顶层执行 `raise RuntimeError('init failed')`，验证异常发生在 `handle` 之前仍被 `guard.dispatch` 捕获；
4. **传递依赖缺失**：monkeypatch `builtins.__import__` 或 `importlib.import_module`，使 `api.py` 导入链中的 `fundamentals.store` 抛 `ImportError`；
5. **属性缺失**：注入一个不含 `handle` 的桩 `fundamentals.api` 模块，验证 `.handle` 查找的 `AttributeError` 被捕获；
6. **对照用例**：同时保留「`handle` 内部函数抛 `RuntimeError` → 500」用例，明确区分**导入期（503）**与**运行期（500）**两条路径，避免只覆盖第二条路径。

若测试暴露异常可穿透 `do_GET`，须先核对故障是否落在 §2.2.1 所述残余边界（`guard.py`/`__init__.py` 自身损坏）；若属 `fundamentals.api` 导入链则必须修复，**不得借机重构 `server.py`**。

---

## 9. 潜在风险和需要用户确认的问题

### 9.1 统一风险清单（R1–R15；三层状态与 §9.3 逐项一致）

> **状态口径**：`已设计`＝仅在设计文档中给出方案；`待用户确认`＝方案或残余边界尚需用户明确拍板（不得视为已接受/已批准）；`已完成`＝本阶段已有实际动作且已核验；`未实现`＝业务/测试代码尚未编写（第二阶段起）；`未执行`＝相关测试尚未运行。**设计缓解不等于已实现，已实现不等于已验证**；§9.3 的状态列严格复用本节同一套词。

| ID | 风险 | 影响 | 设计缓解（方案层） | 实际实现（代码/环境层） | 测试验证（门禁层） |
|---|---|---|---|---|---|
| R1 | AkShare/东财底层接口非官方授权，字段/频率可能变更或被封 | 采集失败或字段错位 | 已设计：本地落库 + 字段校验 + 巨潮/交易所权威核对 + 多源降级（§3.3、§4.1） | 未实现 | 未执行 |
| R2 | 601808 股东户数实测仅 8 期，历史深度不足 | 股东人数趋势分析样本偏少 | 已设计：补抓并按 Q6 六类状态与 §3.6 分母标注，仍不足禁止趋势推断（§3.4、§3.5） | 未实现 | 未执行 |
| R3 | 601808 为 A+H 股，币种/会计准则/披露口径不同 | 指标混算失真 | 已设计：记录 `currency`/`accounting_standard` 与汇率规则，默认 A 股口径并标注差异（§5.3） | 未实现 | 未执行 |
| R4 | 采集同步阻塞 `Handler` 线程、DB 繁忙击穿 500ms | 拖慢 8443 K 线与通知 / API 超时 | 已设计：独立 CLI + API 只读库 + 读写 `busy_timeout` 分离与三级降级/503 规则（§2.2.7） | 未实现 | 未执行 |
| R5 | `server.py` 导入期异常边界与残余风险 | 主服务断连或改动面扩大 | 已设计（`+1/-0` 稳定分派入口 + 延迟加载）；**残余边界待用户确认**（是否接受 `guard.py`/`__init__.py` 自身损坏的异常穿透、或批准 `+4/-0` 最小补齐；当前未接受/未批准，不改 `server.py`，§2.2.1/2.2.4） | 未实现（`server.py` 零改动） | 未执行（§8.3 真实导入失败注入门禁） |
| R6 | 持仓/账本与证书敏感数据 | 隐私泄露 | 已设计：基本面模块只访问 `data/fundamentals.db`，`_DENY_DIRS` 保持原样（§2.2.3） | 未实现 | 未执行 |
| R7 | 盈利预测与 DCF 参数主观性、税务与亏损结转口径待确认 | 估值被误当事实 | 已设计：§5.3 现金流预测/FCFF/FCFE/WACC/终值/转换定义（EBIT 经营税、利息税盾仅 FCFE、亏损/NOL 与 DTA 规则）+ 三情景 + 参数来源/敏感性留痕 | 未实现 | 未执行（§5.3 编码门禁单测） |
| R8 | 综合评分权重未校准、覆盖率分母口径歧义 | 评分误导 | 已设计：§3.6 六模块分母 + 义务不可判定不算缺失 + 权重动态重算 + 展示覆盖率 | 未实现 | 未执行 |
| R9 | 工作区已有 2 处未提交修改 + 4 项原有未跟踪文件（另新增本文档 1 项） | 分支切换/合并时可能冲突 | 已完成（隔离设计）：独立 Worktree + 分支（起点 `c7c6cc5`），不 stash/reset/clean（§7、§9.2） | 已完成 | 已完成（隔离核验）；阶段二回归未执行 |
| R10 | 历史时点 DCF 的参数版本与公告版本/总股本对齐 | 易产生未来数据污染 | 已设计：双模式时点闸门 + 参数集与含 `query_mode` 的 `input_hash` 入快照并绑定 `as_of`（§6.2.1、§5.3） | 未实现 | 未执行（§6.3 用例） |
| R11 | 付费数据源（Tushare/Wind/Choice）凭据与授权缺失 | 当前仅有免费源可用 | 已设计：三层分离 + `DataSource` 协议预留注册（§2.1、§3.3） | 未实现（未接入） | 未执行（mock 可插拔测试） |
| R12 | 多股票兼容性与行业差异化指标未验证 | 601808 仅为首个验收样本 | 已设计：§8.1 明确兼容性边界声明，样本池扩展需用户确认 | 未实现 | 未执行 |
| R13 | 原工作区未提交改动长期并存 | 后续合并/提交时仍需处置 | 已设计并保持原状：严禁在原工作区 stash/reset/clean，后续提交由用户决定 | 已完成（保持原状） | 已完成（SHA-256 核验） |
| R14 | `announce_date` 缺失记录误入历史时点计算或被近似日期替代 | 未来函数 / 覆盖率失真 | 已设计：NULL 阻断可见性、六类标注、核验后追加可信版本不覆盖原始、覆盖率排除项（§6.4、§3.6） | 未实现 | 未执行（§6.3 NULL 注入用例） |
| R15 | 多源并存时原始记录被覆盖、冲突被静默选边、身份合并丢证据 | 数据不可追溯、结论失真 | 已设计：`source_registry`/`source_fetch_runs` 分离 + 全部事实表含 `source_id`/`source_record_id`/`fetch_run_id` + 三层只追加 + `source_conflicts` + `shareholder_identity_links` 证据/置信度（§4、§4.1） | 未实现 | 未执行（多源冲突与身份合并单测） |

### 9.2 最终确认状态（Q1–Q8）

| 问题 | 最终决议 |
|---|---|
| **Q1 数据源** | **不限定免费**。第一阶段优先 AkShare/东财等免费接口，并尽可能用巨潮资讯、交易所与上市公司公告核验重要数据；架构必须支持未来增加或替换 Tushare、Wind、Choice，**采集／标准化／分析三层分离**，算法不绑定单一供应商（详见 2.1、3.3、3.5） |
| **Q2 存储** | 独立 `data/fundamentals.db`（SQLite WAL，`.gitignore:*.db` 已忽略）——已批准 |
| **Q3 样本股票** | **601808 中海油服为首个完整验收样本**，贯穿财务分析、股东分析、行业分析、盈利预测、估值与基本面/缠论联动；明确声明**不代表其他股票已完成兼容性验证**（详见 8.1） |
| **Q4 采集方式** | 独立 CLI 采集，不阻塞 8443；是否另加定时自动更新待定 |
| **Q5 集成形态** | **方案 A**：`server.py:6556` 前追加 `/api/fund/` 只读分派，单端口同源；方案 B 不采纳。**最终技术复审**：保持原定 **`+1/-0`**，由 `fundamentals/guard.py` 稳定分派入口 + 延迟加载承担导入/运行异常边界；`guard.py`/`__init__.py` 自身损坏的残余边界**待用户确认**是否接受或是否启用 `+4/-0` 最小补齐（当前均未决定、不实施 `+4/-0`、不改 `server.py`，详见 2.2.1、2.2.4、R5） |
| **Q6 缺失数据** | 六类状态强制标注（已披露数据／历史覆盖不足／该期未披露／数据暂不可获取／数据存在差异／待核验）；禁插值/编造/推测冒充；缺失不当 0 参与评分；评分展示按 §3.6 六模块分域定义的数据覆盖率；公告日缺失按 §6.4 阻断历史计算且核实后追加可信版本不覆盖原始；禁据此推断筹码集中或主力吸筹（详见 3.5、3.6、4、5.1、6.4） |
| **Q7 DCF** | **乐观／基准／谨慎三情景 DCF**，关键假设全可配置（收入增长率、利润率、税率、折旧摊销、资本开支、营运资本变化、WACC、永续增长率等）；提供参数来源/更新时间/计算依据、WACC×永续增长率敏感性、三情景结果与历史时点防未来污染；不得把 601808 参数固化为全市场通用；不适用 DCF 的企业显式标注适用性与局限性；**现金流预测驱动公式、FCFF/FCFE、折现率、终值、EV→股权价值、净负债/少数股东权益/优先股/非经营性资产、总股本时点等计算定义见 §5.3（第五阶段编码门禁）** |
| **Q8 分支与工作区** | 已核验远端 `main` 仍为 `c7c6cc5`；**已新建**独立 Worktree `E:/chan-kline-app-fundamental` 与分支 `feature/fundamental-analysis-20261230`（起点 `c7c6cc5`），未直接修改/推送/合并 `main`；原工作区 2 处原有未提交修改 + 4 项原有未跟踪文件原样保留（另有本阶段新增 1 份设计文档，合计 5 项未跟踪），未 stash/reset/clean/覆盖/删除，未带入新分支 |

> **当前状态**：第一阶段最终设计与独立工作区准备**已完成**；**暂不批准实际业务代码开发**，等待进一步批准才开始第二阶段编码。

### 9.3 尚未解决的技术风险（与 §9.1 共用 R1–R15，编号与三层状态严格一致）

> 下表只汇总**尚未关闭**的风险项；`设计缓解`/`实际实现`/`测试验证` 三列与 §9.1 逐行同词同义。R9 的隔离动作与 R13 的现场保持虽已完成，但阶段二回归门禁与原工作区长期并存问题尚未消除，故仍列于未关闭清单。

| ID | 尚未解决点（影响） | 设计缓解 | 实际实现 | 测试验证 | 待决与关闭条件 |
|---|---|---|---|---|---|
| R1 | 免费底层接口非官方授权、字段/频率变更 | 已设计 | 未实现 | 未执行 | 决定是否启用付费源；多源降级与权威核对单测通过 |
| R2 | 601808 股东户数仅 8 期 | 已设计 | 未实现 | 未执行 | 第二阶段补抓并按 Q6/§3.6 标注；仍不足则禁趋势推断 |
| R3 | A+H 口径、币种与会计准则差异 | 已设计 | 未实现 | 未执行 | 汇率与口径留痕、601808 逐项核对通过 |
| R4 | 采集阻塞与 DB 繁忙击穿 500ms | 已设计 | 未实现 | 未执行 | 并发采集 + 锁库 300ms/503 降级门禁通过（§2.2.7） |
| R5 | `+1/-0` 残余边界（守卫模块自身损坏）是否接受 | 已设计（`+1/-0` 稳定分派入口 + 延迟加载）；**残余边界待用户确认**（是否接受 `guard.py`/`__init__.py` 自身损坏的异常穿透、或批准 `+4/-0` 最小补齐；当前未接受/未批准，不改 `server.py`，§2.2.1/2.2.4） | 未实现（`server.py` 零改动） | 未执行（§8.3 真实导入失败注入门禁） | **用户确认**接受残余边界或批准 `+4/-0`（当前均未决定，不实施 `+4/-0`）；§8.3 真实导入失败注入与主服务回归通过 |
| R6 | 敏感目录隔离 | 已设计 | 未实现 | 未执行 | `tests/sectest.py` 与新增静态路径门禁通过 |
| R7 | DCF 参数主观性与 §5.3 税务/亏损结转口径待确认 | 已设计 | 未实现 | 未执行 | 用户确认 §5.3 公式（含 EBIT 经营税、利息税盾仅 FCFE、NOL/DTA）口径；编码门禁单测通过 |
| R8 | 评分权重与六模块覆盖率分母校准 | 已设计 | 未实现 | 未执行 | 展示覆盖率与原始指标，按行业校准 |
| R9 | 工作区隔离的后续演进 | 已完成（隔离设计） | 已完成 | 已完成（隔离核验）；阶段二回归未执行 | 原工作区现场保留；阶段二不携带未提交改动 |
| R10 | 历史时点 DCF 参数/公告/股本版本对齐与双模式快照 | 已设计 | 未实现 | 未执行 | §6.2.1/6.3 双模式时点用例与含 `query_mode` 的快照复现通过 |
| R11 | 付费源凭据与授权缺失 | 已设计 | 未实现（未接入） | 未执行 | 用户提供凭据/协议与频率约束后接入 |
| R12 | 多股票兼容性与行业差异化指标 | 已设计 | 未实现 | 未执行 | 后续经用户确认样本池逐项验证 |
| R13 | 原工作区未提交改动长期并存 | 已设计并保持原状 | 已完成（保持原状） | 已完成（SHA-256 核验） | 后续提交由用户自行决定，严禁 stash/reset/clean |
| R14 | `announce_date` 缺失导致未来函数/覆盖率失真 | 已设计 | 未实现 | 未执行 | NULL 注入用例 + 核验后追加可信版本不覆盖原始单测通过 |
| R15 | 多源原始记录覆盖、抓取日志唯一键冲突、冲突静默选边、身份合并丢证据 | 已设计 | 未实现 | 未执行 | `source_registry` 唯一登记 + `source_fetch_runs` 多次抓取追加 + `source_id`/`source_record_id`/`fetch_run_id` 唯一键、三层只追加、`source_conflicts` 与身份证据单测通过 |

---

## 10. 第一阶段交付自检（对照策划书附录九项输出）

| # | 附录要求 | 本文档位置 |
|---|---|---|
| 1 | 当前项目架构审查报告 | 第 1 章 |
| 2 | 新模块与现有系统的集成方案 | 第 2 章 |
| 3 | 财务及股东数据来源评估（字段覆盖、更新频率、历史深度、授权和限制） | 第 3 章 |
| 4 | 数据库结构设计 | 第 4 章 |
| 5 | API 接口设计 | 第 5 章 |
| 6 | 历史数据时点隔离方案 | 第 6 章 |
| 7 | 分阶段开发任务及依赖关系 | 第 7 章 |
| 8 | 测试与验收方案 | 第 8 章 |
| 9 | 潜在风险和需要用户确认的问题 | 第 9 章 |

**第一阶段最终报告（最终技术复审修订版）状态**：方案 A 已落实至第 2.2 节（`server.py:6556` 前 **`+1/-0` 稳定分派入口 `fundamentals.guard.dispatch` + 延迟加载**、CPython 导入执行顺序、六层安全校验、性能/503 降级策略 §2.2.7、真实导入失败测试设计 §8.3、禁改/现场保护清单；R5 残余边界**待用户确认**，未接受、未批准 `+4/-0`、未改 `server.py`）；第 4 章 24 张表落实多源唯一键、三层不可覆盖关系，并将数据源表拆为 `source_registry`（唯一登记）与 `source_fetch_runs`（每次抓取追加，经 `fetch_run_id` 关联 `raw_records`）；§5.2.1 新增 19 个 API 与数据库映射表；§5.3 统一 DCF 税务公式（EBIT 经营税、利息税盾仅 FCFE、亏损/NOL 规则）；§6.2.1 新增 `public_information`（默认）/`system_known` 双历史查询模式并纳入 `analysis_snapshots.query_mode`/`input_hash`；Q1/Q3/Q6/Q7/Q8 最终确认已落入 2.1、3.3、3.5、3.6、4、4.1、5.2、5.2.1、5.3、6.2.1、6.4、8.1、8.2、9.2；统一风险清单与未解决风险列于 9.1 / 9.3（R1–R15，状态一致）；隔离 Worktree 与分支已准备就绪。

**Git 基准与隔离核验**：远端 `main`（GitHub API 实时核实）`c7c6cc5e70734362633bdd45810f1a45b5c3364c` = 本地 `main` = `origin/main`；新 Worktree `E:/chan-kline-app-fundamental`，分支 `feature/fundamental-analysis-20261230`，起始 commit `c7c6cc5`，仅另存本设计文档一份（未跟踪、未提交，供第二阶段参照），**未带入原工作区的 2 处未提交修改与 4 项未跟踪文件**；原工作区 `E:/chan-kline-app` 的 2 处未提交修改与 4 项未跟踪文件哈希不变。

**合规声明**：本阶段仅执行只读分析、更新本设计文档并准备隔离工作区；未修改任何业务代码（含 `server.py`）、未触碰缠论核心与买卖点历史冻结机制、未使用未来数据、未把推测数据当作真实数据、未直接修改/推送/合并 `main`、未 stash/reset/clean 或覆盖清理原工作区原有未提交修改与未跟踪文件。**暂未开始第二阶段编码，暂停等待进一步批准**。
