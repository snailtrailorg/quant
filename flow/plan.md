# 计划 (plan) —— 契约

> 经确认后执行。要偏离，**先改这里**再动手。
> 架构定稿，代码从零开始。

## 里程碑状态

| 里程碑 | 状态 |
|---|---|
| **M1** — 核心基础设施（venv + PG/Valkey + 数据中台 + LLM 网关） | ✅ 已完成 |
| **M2** — 策略框架 + 回测（Strategy/Factor/DSL/BacktestEngine） | ✅ 已完成 |
| **M3** — 加密合约实盘 + 风控 + 告警 | ✅ 已完成（加密合约网关待API开通） |
| **M4** — Web 后台 + 飞书 + RBAC | ✅ 已完成 |
| **M5** — 调度 + 联调 + 部署 | ✅ 已完成 |

## 当前焦点

见 `flow/待办.md`（单一真相源，按优先级排列）。

> **个人中心工作区化（2026-12-08 用户裁定「先写方案」「八步法实施」）**：个人中心从 el-dialog 弹窗改为工作区页面（/profile 真路由 + TabsShell 裸放 + 四 tab 内容卡），按 D24 §8 两层结构、23 项 UI 核对逐项实施；不做外部老链接兼容（深链/redirect 整链退役）。方案 `flow/方案/个人中心工作区化-方案.md`。范围 3 文件：router.js / MainLayout.vue / Profile.vue。状态：**步1 方案定稿，进入步2 双盲审**。

> **2026-12-08 依赖审计刷新策略修订（用户裁定）**：取消 3d 缓存轮转，dep_audit 每轮全量直查 PyPI（`PYPI_CACHE_TTL_D=0`、`_REFILL_MAX=500` 覆盖 350 包）；批181 方案整篇重写为终态。已提交，**未上产**（待用户授权 release）。

> **D32 接入面收官四批（2026-11-30 用户裁定；整体方案 + 批A 方案双盲审已过）**：部署分片 deploy_markets → P4 EMT 接口完整 → P5 加密接口完整 → P7 数据侧销账，四批串行、各走八步法、全部上产 prod（`deploy_markets=["astock","crypto"]` 双市场行为不变；michael 配合 `/etc` 装位；P4/P5 真连受外部 gate、按用户裁定先做接口保架构、文档为真相源）。整体方案 `flow/方案/D32接入面收官四批-整体方案-20261130.md`（状态文档，I1–I9 不变式+六面 DoD）；批 A 任务 `flow/任务/批192{a,b,d,e}-D32-部署分片-*.md`（首轮 6P0+11P1 + 复审真 P0「web/celery 78 语义」全修；用户裁定全入口 78 + michael 重装位 unit；复审 `flow/审计/2026-11-30-批192方案双盲审{A,B}复审.md`）。**批 A 方案审过，进入编码**。

> **批 173 · 手动买卖接口（2026-11-13 用户裁定「实现吧，然后上产，建仓」「强制上产」）**：新增 `POST /api/manual-order`，走 `risk:cmd` 命令通道 + `check_order` 唯一咽喉，用于今日建仓、下一交易日复验一键平仓。方案 `flow/方案/手动买卖接口-立项设计-20261113.md`，任务 `flow/任务/批173-手动买卖接口.md`。部署窗内 `-e force=true` 盘中上产（用户自担风险）。

> **批 174 · 截断取整 + 拒因审计（2026-11-13 用户「要修」）**：修复批173 建仓暴露的两类交易所拒单——风控金额截断非整手（`Invalid security quantity`）→ 按品种手数取整；网关拒因不可审计 → 保留完整 `代码+信息` 并落 `order_log.error`。任务 `flow/任务/批174-风控截断取整与拒因审计.md`。

> **批 175 · 标的主标识归一（2026-11-13 用户「L0-L3 都要做」）**：外部异构后缀只活在 adapter 边界、入平台归一 canonical vt、持久层只存 canonical + `mic_code`。**已收官**（175a/b/c/d 四次上产，prod `alembic_version=0182`、持仓 0 行 `.SSE`）。方案 `flow/方案/标的主标识体系-讨论-20261113.md`（实施后终态）；任务归档 `docs/obsolete/任务归档/批175-标的主标识归一.md`。

> **批 212 · 因子可读显示名与多语言（2026-12-05）**：`factor_def.display_name_json` JSONB（0204），name 仍稳定 ID；用户只填一个名字→按 locale 写键（不支持写 en），展示固定序 zh,en,zh-tw→第一个非空→回退 name；预装因子 FACTOR_LABEL_BASE 三语言底座；先例 perm_resource.label_json 管理页补齐 zh-tw。双审 P1 全闭复审过门，全量 3772 绿；上产 `fd8ced1` 后生产暴露 `jsonb(%s)` 非 PG 函数（500），热修 `%s::jsonb` 上产 `c8b2e38`，生产实测创建/更新合并 zh/en 通过。\n\n> **06 编程手册整篇重写（2026-12-04）**：回应用户批评「追加式改手册致 bar_factor/tick_factor 概念不对等」——先提取会话全部手册要求，再整篇重写：bar_factor(第四章)/tick_factor(第五章)对等独立章节（各含通用概念→实现→接口→needs→边界 + 5.6 对照表），「类型 vs 来源」两维度分清，清除历史式表述，DSL 全称/tick 三族/on_tick/排障全覆盖。正常上产 release `067edde`，生产 `/api/help/programming` 验证新结构。\n\n> **批 211 · 个股研判接真正的 AI 分析（2026-12-04）**：用户纠正 `/analysis` 是全市场选股、个股研判是 `/stock/{symbol}/analyze`；抽 `astock_analysis/stock_ai.py` 真源（修 data_platform→llm_gateway 分层违规），Web/IM/chat 复用；研判工具收口 `strategy_control` 键（群聊钳 read 防刷 LLM 计费）；双审 P1 分层违规根治+复审过门，全量 3766 passed，上产 release `05e0660`。\n\n> **批 210 · 补「说过但没实现」三项（2026-12-04）**：① 研判按标的（代码/中文名匹配、全市场分位、chat/handlers 透传 symbol + conclusion）；② 手册 06 §4.10 补 tick 因子通用概念（全称/三族/核心价值/降频重检验）；③ 3 条 feedback 记忆 + MEMORY.md 索引 + 会话交接摘要落盘。代码审 P0 2 / 复审 P1 3 全闭，全量 3762 passed，force 上产 release `dffa17f`。单列：研判数据源无当日截面致按标的返回空（功能已生效，属数据供给）。\n\n> **批 209 · tick_factor 类型分离真闭合（2026-12-04）**：修注册 type 硬编码（与 DB/重载同源）+ 前端编辑与 API update 保型 + SeriesUnavailable 跳过聚合 + 加载坏行隔离 + 端到端测试（创建→DB→注册表→重载→compute→OBI）；手册 06 §4.10 同步。双审 P1 6 全闭、复审过门（P0 0/P1 0），全量 3758 passed，force 上产 release `a230b1a`；生产实测可创建 tick_factor（id=6，type/needs 正确，探针已删）。\n\n> **批 208 · 急停独立线程 + 分市场频次闸（2026-12-04）**：GETDEL 移出主循环到独立线程（bytes 解码契约修复）、tick 发单 SELL 绕过节流、频次闸按市场分层（etf_conv=20 / crypto=10，规则/计数均独立、非全局共用）。双盲审 P0 1/P1 5 + 复审 P0 1 全闭，全量绿；force 上产 release `b3788fe`。\n\n> **批 207 · 飞书只读工具接真实数据 + on_tick 接通（2026-12-04）**：持仓/盈亏/研判三工具接真实源并收口到 live_control 权限门；`on_tick` 钩子真实接通（ts 去重/首拍防重/`emit_signal` 统一补齐/异常节流），手册 06 补 6.5。两轮双盲审 P0 0 / P1 全闭，全量 3746 passed；两次 force 上产（`62dbad0` → `06e55e4`）。告警订阅 `enabled=false` 已启用并测试推送飞书成功。单列后续：tick 发单主循环 2s 回执阻塞、加密永续频次闸。\n\n> **批 206 · 11000305 登录回报降噪（2026-12-04）**：按错误码分类（11000305 → 首条 INFO + 每 20 条聚合，其余 ERROR/on_log 不变），加锁计数 + 浮点兼容；双盲审 P0 0 / P1 全闭，全量 3735 passed，12:02 force 上产（release `fa7c1b8`），生产验证仅 INFO 留痕、无 ERROR 刷屏。\n\n> **批 205 · 启动盲撤历史委托根治（2026-12-04）**：在途查询三态化（None=失败/{}=成功无在途/集合=在途），失败不盲撤 + 无查询能力 adapter 保留原行为 + 告警登记；代码审 P0 1/P1 4 全闭，全量 3732 passed，11:36 force 上产（release `9853174`）。生产验证：td-exec 重启不再出现「撤单退化：无缓存」盲撤；cancel-all 实测 requested=1 / skipped_not_inflight=15（历史单不再盲撤）；#806 已主动撤单至 cancelled、券商回报正常回写。\n\n> **批 204 · TD 会话号段冲突根治（2026-12-04 全链测试暴露）**：live_task 会话号 3..99 与常驻 td-exec 账号号 2 分流、client_id 同式；连带修复批203 遗留 StrategyConfig 旧字段、td_exec operator 注入缺失。代码块 3726 passed；三次 force 上产（release `d9e5e24`）；XTP 全链真实下单成功（order #794 手动单 all_traded、#806 策略自动单已发 XTP 柜台）。熔断经用户裁定解除。\n\n> **批 203 · tick 因子与通用多周期框架（2026-12-03 立项）**：现有因子正名 bar_factor，新增 tick_factor 独立类；替换批202 窄模型（任意freq组合/bar收盘事件/去市场化cron声明/编排层组装/时态拼接数据门面）。事实 `flow/任务/批203-事实附录.md`，方案 `flow/方案/批203-tick因子与多周期框架-方案.md`。**当前状态：编码完成 + 代码四轮过门（P0 全闭合，详 `flow/审查/批203-最终过门.md`）；2026-12-04 08:34 已上产 prod（release `202612040828-2258d41`，0203 迁移落地，三证全绿）；同日遗留 3 个 P1 已收口（4h 锚点/CRUD+tid/七项断言+快照，全量 3717 绿），并已于 08:59 经用户裁定 force 紧急上产 prod（release `202612040859-9bcc53f`，三证全绿）**。

> **批 202 · MTF 多时间框架策略（2026-12-03 立项）**：单策略双驱动（signal_freq 日线决策 + exec_freq 分钟/tick 执行），意图走策略实例态（set_intent/get_intent，TTL 作废），动态订阅复用现有 SubscriptionManager。事实 `flow/任务/批202-事实附录.md`，方案 `flow/方案/批202-MTF多时间框架策略-方案.md`。**当前状态：已上产 prod（release `202612031348-ab0a3f1`，ok=101 failed=0 rescued=0）**——staging 彩排+真回滚演练绿、prod 强制上产（盘中 force=true）三证全绿、alembic=0202；步8 观察一交易日后收官。

> **批 201 · ctx.open_ → ctx.open 命名一致性（2026-12-03 用户裁定）**：删 open/open_ 双别名层，统一 ctx.open；沙箱拦的是裸 Name open（用户漏写 ctx. 的错误自行修正），ctx.open 属性访问不冲突。事实 `flow/任务/批201-事实附录.md`，方案 `flow/方案/批201-open命名一致性-方案.md`。**当前状态：已上产 prod（release `202612031133-a2e1a73`，ok=101 failed=0 rescued=0）**——两机装位绿、staging 彩排+真回滚演练绿（downgrade 0200）、prod 强制上产（盘中 force=true）三证全绿、alembic=0201；步8 观察一交易日后收官。

> **批 200 · ctx.series 统一序列接口（2026-12-02 立项）**：把「驱动频次窗」与「日线窗」两个特例字段统一为 `ctx.series(freq, n)`，频率作参数；PIT 收口到严格日界沿，写侧 AST 绑 needs，`ctx.history`/`ctx.daily_history` 保留为兼容窗。事实 `flow/任务/批200-事实附录.md`，方案 `flow/方案/批200-ctx-series统一序列接口-方案.md`。**当前状态：已上产 prod（release `202612030936-d424cdb`，ok=101 failed=0 rescued=0）**——两机装位绿、staging 彩排+真回滚演练绿、prod 强制上产（盘中 force=true）三证全绿、alembic=0200、因子模板 5 个 API 探针通过；步8 观察一交易日无事故后收官。

> **批 197 · 因子能力化与预装模板（2026-12-01 用户裁定）**：终态取消源码级业务内置因子，平台只提供数据查询能力 + 只读预装模板；模板不可改删，用户可 clone 改名后编辑。事实附录 `docs/obsolete/任务归档/批197-因子能力化-事实附录.md`，方案 `flow/方案/批197-因子能力化与预装模板-方案.md`。**当前状态：已上产 prod（release `202612011636-3332943`，ok=100 failed=0），三证/readyz/API 实证通过；步8 观察一交易日无事故，2026-12-02 15:09 收官（三轮全绿）**。

> **批 198a · 回滚通道改造（2026-12-01 立项，198b 硬前置）**：quant-alembic-wrapper 增受控 `downgrade <revision>`（目标白名单仅 0197）+ rollback.yml 可选 `-e rollback_downgrade_to` 在 flip 前回退 DB；A06 §9/§11 复核、michael 两机重装位。事实 `docs/obsolete/任务归档/批198a-事实附录.md`，方案 `flow/方案/批198a-回滚通道改造-方案.md`，michael 装位交接 `flow/方案/批198a-michael装位交接单.md`。**当前状态：已上产 prod（release `202612011842-972bd82`，ok=100 failed=0）；staging 彩排+回滚演练完成、三证/readyz/装位 md5 全验；198b 解封**。

> **批 199 · 因子受控计算能力 ctx.calc（2026-12-01 立项）**：平台预定义白名单计算函数（zscore/rolling_corr/rank_pct/pct_change），只读预取数据、点时间裁剪、预算上限、缓存审计、返回纯 float；沙箱因子经 ctx.calc 调用，不开 import/查库后门。事实 `docs/obsolete/任务归档/批199-事实附录.md`，方案 `flow/方案/批199-因子受控计算能力-方案.md`。**当前状态：已上产 prod（release `202612020045-c07fdbf`，ok=100 failed=0），staging 彩排+回滚演练完成、三证/readyz/五模板实证；步8 观察一交易日无事故，2026-12-02 15:09 收官（三轮全绿）**。

> **批 198 · 剩余预置因子迁移（2026-12-01 立项）**：把 ma_dev/rsi/volume_ratio/funding_rate 从源码 `@register_factor` 迁为 factor_def 只读模板（迁移 0198），保留名字与参数/needs；`funding_rate` 忠实保留 0.0 占位。事实附录 `docs/obsolete/任务归档/批198-事实附录.md`，方案 `flow/方案/批198-剩余预置因子迁移-方案.md`。**当前状态：198a/198b 均已上产 prod（198b `202612012038-e32a275` ok=100），staging 真回滚演练与三证/API 实证通过；步8 观察一交易日无事故，2026-12-02 15:09 收官（三轮全绿）**。

## 完美系统·挂账全清战役（2026-09-01 用户裁定；2026-09-01 当日全弧完成）

> **用户裁定**：系统不仅要实用，也要完美——8 条"接纳但缓做"挂账**全清**，逐批走八步法（方案双盲+代码双盲）。
> **部署窗三段**（用户裁定终版）：盘前启动截止 **8:55** / 午休 **11:35 起-12:40 启动截止** / 盘后 **15:05 起**（闸拦启动时刻，含完成时长让位；详记忆 deploy-mechanism）。

| 批 | 内容 | 状态 |
|---|---|---|
| W1 | DSL 因子试算+runbookOf 微修 | ✅ 09-01 |
| W2 | 管道冒烟门（/api/_probe 六检查+nginx 外封+负例实证） | ✅ 09-01 |
| W3 | 通知收官（runbook 后端单源 34 码+35 处打码+外推处置行+企微假成功修） | ✅ 09-01 |
| W4 | 权限三维化 C（白屏根修+两处 P3-7 沉疴+override+锁键+矩阵 UI+玻璃盒） | ✅ 09-01 |
| W5 | 权限收官（100 处双轨统一+P0 扩权修+数据脱敏七端点+nav 守卫+矩阵测） | ✅ 09-01 |
| W6 | Monaco DSL 补全+Noto 字体 227 分包+OFL+readonly 接线+Reconcile v2 | ✅ 09-01 |
| 收官 | 全站回归+8 项验收+文档回写+复盘 | 🔄 09-02（清单 flow/待办.md 当前焦点） |

**当日附产**：cb 慢查询根修（两轮，教训入踩坑）+运维菜单根修（meOnce chunk 吞导出）+staging 波次补 beat+quant-journal 通道+部署窗制度。
| **T07** 策略框架：Strategy 基类 + Factor 注册制 + SignalAggregator + DSL 表达式引擎 | Claude Code | 02-策略框架 | `src/strategy_framework/` 模块 | 预置因子注册 → Web 可选 → 配置实例化策略 → on_bar 计算 → 信号输出 |
| **T08** ExecutionAdapter 三实现：AStockReadonlyAdapter(raise) / XTPAdapter / BinancePerpAdapter | Claude Code | 02-策略框架 §5.5 | `src/strategy_framework/adapters/` | A股 adapter 调 send_order 抛 PermissionError；XTP adapter 含 `parse_vt_symbol()` |
| **T09** 可转债双低策略 + Tushare 历史回测 | Claude Code | 04-可转债ETF §5.2，02 §8 | `src/strategies/convertible_doublelow.py` + 回测 notebook | VeighNa 回测引擎加载策略 + 历史数据 → 盈亏曲线 + 交易记录 |
| **T10** 分钟级研判 + 日线选股模型（A股只读，不下单） | Claude Code | 03-A股分析 | `src/strategies/astock_*` | 输出 AnalysisResult 存 PG，adapter 永远 raise |

### M3 加密合约 + 风控 + 告警

| 任务 | 负责角色 | 输入 | 产出 | 验收标准 |
|---|---|---|---|---|
| **T11** 加密永续合约 CTA 策略 + vnpy 网关接入（币安测试网） | Claude Code | 05-加密合约 | `src/strategies/crypto_cta_trend.py` + 适配器配置 | 策略在币安测试网下单/撤单/持仓查询成功 |
| **T12** 风控中心：check_order + emergency_halt + Valkey 无状态熔断 | Claude Code | 07-风控中心 | `src/risk_control/` 模块 | check_order 拒绝超限单；emergency halt 后全策略停开仓；Valkey 直读 |
| **T13** 告警/通知：企业微信/Discord/Server酱 notify() | Claude Code | 10-告警 | `src/alert_notify/` 模块 | 发送消息到各渠道成功，分级路由+配额聚合 |

### M4 Web + 飞书 + RBAC

| 任务 | 负责角色 | 输入 | 产出 | 验收标准 |
|---|---|---|---|---|
| **T14** Web 后端：FastAPI 项目骨架 + 认证(JWT) + RBAC 装饰器 + 审计日志 | Claude Code | 08-Web 后台 §5-§7 | `src/web_api/` | 登录/登出/角色校验/audit_log 写入正常 |
| **T15** Web 前端：Vue3 + Element Plus 项目骨架 + vue-i18n 中/英文 + 登录页 | Claude Code | 08-Web 后台 | `src/web_ui/` | 浏览器语言检测自动切换，手动切换也可 |
| **T16** Web 页面：策略管理（启停/参数改/因子选择+权重+DSL）、A股分析看板、持仓看板、风控面板、日志 | Claude Code | 08-Web 后台 §6，策略配置 schema | `src/web_ui/` 页面组件 | 各页面调后端 API 展示正常，策略配置存 DB → 运行进程热加载 |
| **T17** Web 自然语言查询 + WS 流式 | Claude Code | 08-Web 后台 §5.7 | `/api/chat` + `/ws/chat` | 聊天框输入 → LLM 网关 → 只读工具调用 → 流式返回 |
| **T18** 飞书机器人：Webhook + 鉴权 + 工具调用 + 确认卡片 + 异步回复 | Claude Code | 11-飞书 | `src/feishu_bot/` | 发消息 → LLM 网关 → 读类直执/操作类确认 → 结果回推，3s 超时处理 |

### M5 调度 + 联调 + 部署

| 任务 | 负责角色 | 输入 | 产出 | 验收标准 |
|---|---|---|---|---|
| **T19** 调度层：Celery + beat 定时任务（选股/数据增量/盘后报告）+ 分时休眠 + is_trading_day | Claude Code | 09-调度层 | `src/scheduler/` | 定时任务按 Asia/Shanghai 正确触发，非交易日跳过 |
| **T20** systemd 服务单元（各模块）+ 启动脚本 + 进程保活 | Claude Code | 00-总体设计 §7 | `scripts/systemd/` + `scripts/deploy.sh` | systemctl start/stop/status 各模块正常 |
| **T21** 全链路集成测试：A股分析→数据中台→LLM网关→Web→飞书完整通路 | Claude Code | 全部 | 测试报告 + 验收 | 每个模块的验收标准通过 |

## 实时进展 / 交接棒

→ 见 `flow/进展.md` 最近 3 条（每棒收工在 `flow/进展/<月>.md` 追加一条：做了什么 / 为什么 / 产出路径 / 下一步）。
（plan.md 只管"计划=契约"；"现在到哪了"在进展日志，不在这儿覆盖。）