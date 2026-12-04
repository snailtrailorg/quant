# 批203 · tick 因子与通用多周期框架方案

## 1. 目标与范围

因子体系正名为 `bar_factor`（已收盘 bar 因子），新增 `tick_factor`（事件流因子）；用通用多周期框架替换批202 窄模型（任意 freq、bar 收盘事件、DB 配置式 cron、编排层组装、时态拼接数据门面）。

范围：架构契约与实施规划。本批只到方案双盲审，编码另批。

**freqs 声明边界**：多周期 `freqs` 仅接受分钟族（bar_1min/5min/15min/1h）——它们有实时流与聚合器；日线族（bar_daily/bar_1d）仍是 `drive_freq` 单频驱动（日线 bar 来自 PG 历史、无实时流），不进 freqs 多周期事件。这是实现边界，写入前端白名单与 API 校验。

## 2. 设计依据

- 事实基线：`flow/任务/批203-事实附录.md`。
- 双审结论：`flow/审查/批203-方案双盲审-同判综合.md`（P0 5+4 全处置）。
- 用户裁定（2026-12-03）：批202 是场景补丁非设计；加场景就改方案叫造屎。
- 业界实证：tick→本地合成→已闭合 bar 决策→实时盘口执行；tick 因子独立族（OBI/OFI/成交方向）；5min≠5×1min；高周期收盘才可见；时间折叠。
- 待替换：`flow/方案/批202-MTF多时间框架策略-方案.md`（头注指针指向本方案）。

## 3. 三问

1. **真源层**：bar 因子真源=已收盘 bar 序列（时态拼接门面）；tick 因子真源=事件流（hub tick）；多周期触发真源=bar 收盘事件（数学性质）；定时触发真源=DB 配置 cron + 系统 croniter 扫描投递。
2. **全部消费者**：factor.py（注册表/needs/沙箱/series 全入口）、factor_data.py/factor_calc.py、contract.py/databus.py/md_hub、strategy.py/backtest.py/scheduler/app.py+tasks.py/hub_worker.py/main.py、models.py/routes/strategy.py/routes/trading.py、前端 2 处+i18n、手册 01/02/06、预装模板/迁移。
3. **既有机制**：复用 `ctx.series`/`KIND_TEMPORALITY`/DataBus/`MinuteAggregator`/croniter（tasks.py:1503 已有）/`place_order` 咽喉/`_AstBlacklistChecker`；新建：按 freq 序列视图、tick 事件数据面、编排层、DB cron 配置与扫描投递。

## 4. 契约

### 4.1 因子类型：正名 + 新增

`factor_def.type`（及注册表 entry）取值域：`bar_factor`（原 `python`）、`dsl`、`tick_factor`。存量 `python` 行由迁移改写为 `bar_factor`（**只改 type 值，code 不变**）。

| 类型 | 输入 | 窗口单位 | 沙箱 | needs |
|---|---|---|---|---|
| `bar_factor` | 已收盘 bar（任意 freq） | 根数 | 现有 | bar_* / static_list |
| `dsl` | 已收盘 bar | 推导 n | AST 白名单 | 自动推导 |
| `tick_factor` | 事件流 | 笔数/时间窗 | 同红线独立 | tick_* 独立词表 |

**口径**：因子**源码零改动**；框架、校验、词表、序列视图全部改。type 硬编码入口逐处列（factor.py 的加载/注册/校验 ≥7 处 + routes/strategy.py ≥4 处），注册表 type 与 DB 同源。

### 4.2 通用多周期框架

**词表**：DataKind 扩为频率族 `bar_1min/5min/15min/30min/1h/4h/1d`（对应已有 bar 表），`bar_minute`/`bar_daily` 保留别名。同步扩 `SUPPLIED_NEEDS`、`SERIES_FREQS`（由频率族派生）、`needs_history` 糖、databus `_FREQ_BY_KIND`/fetch-on-miss——一处不漏。

**序列视图（替换批200 双槽）**：`ctx.series(freq, n)` 改为按 freq 索引的序列视图：`bar_daily` 与 `bar_1d` 共用**严格日界沿**裁剪；其他 freq 按各自 bar 收盘可见。每回调重绑 drive token（多 freq 下 `ctx.drive_freq` 随回调变化），杜绝「字面量落错槽」。每个 freq 一条 PIT 断言。

**时态拼接门面**：`get_series(freq, symbol, upto_ts, n)` = 历史段（bar_{freq} 表已收盘）∪ 实时段（流 `hub:bars:{account}:{symbol}:{freq}` 已收盘），按 ts 排序去重（盘中先出、盘后权威回补覆盖）。`Subscription` 增 freq 字段，md_hub msg_of 带 freq。回测 upto_ts 走历史 bar ts，实盘走当前时刻。

**实时多周期供给**：hub 从 1min bar **正确二次聚合**各周期（high=max(highs)、low=min(lows)、volume=sum，等价于从 tick 直接聚合，保住高低价）。「5min 不能由 5 根 1min 拼」指的是取最后一根的 high/第一根的 low 这种错误拼法；max/min/sum 聚合等价且成本更低。A 股按 09:30 交易分钟序号对齐：1h=09:30/10:30/13:00/14:00 四根、4h=全天一根（早午盘同桶）；加密按 UTC 自然分钟整除。分桶用 bar 开始分钟（ts-1min），ts 取末根 1min bar 的分钟末标注 = 周期结束时刻。与 vnpy BarGenerator 二次合成同构。

**统一回调**：`on_bar(self, bar, freq, ctx)` —— 单回调 + 显式 freq；`ctx` 是编排层不可变快照（任意 freq 已收盘序列）。编排层读策略声明 `freqs=[...]` 建序列视图，bar 收盘打包投递；所有事件在 **worker 主循环单线程串行**执行（无竞态，无专用线程——删「复用 risk:cmd」表述）。

**定时触发（去市场化）**：载体=**DB 配置字段**（cron 表达式 + tz + 固定回调名），策略代码只声明意图、不持有可执行对象（沙箱 exec 无 schedule 名，函数调用式示例为伪代码）。系统侧 croniter 扫描配置写 `sched:event:{tid}`（GETDEL 幂等），worker `loop.every("schedule-poll", 1.0, ...)` 在 `_dispatch` 内调固定回调。**Celery beat 动态注册机制不存在，本方案不依赖它**——用系统现有 croniter 扫描（tasks.py:1503）实现。`scheduler/app.py`+`tasks.py` 列出实施清单。回测里 cron 翻译成「bar ts 命中表达式」事件，bar ts 钉死=周期**结束**时刻。A 股盘前 = DB 配 `0 9 * * 1-5`+`Asia/Shanghai`；加密换 UTC。

**tick 钩子**：策略覆写 `on_tick` 或声明 `subscribes=("tick",)` 时 hub 才路由（未声明零开销）；`on_tick` ctx 只含快照态（最新价/盘口/已收盘高周期 bar），未收盘 bar 禁入指标；Signal 走同一 `place_order`+风控；回测默认不喂 tick。

### 4.3 tick_factor 契约

- 数据面：事件流 `tick_*`（`stream_tick` 从占位升格、补供给与写侧白名单）；`ctx.tick_series(name, n, ...)` / `ctx.tick_stat(name, window, func)`（OBI/OFI 白名单）。
- 两段式与闭环：tick 层计算 → 日内聚合 → **降频落点写死**：独立输出缓存键 `tick_factor_out:{name}:{symbol}:{freq}`，needs 双声明（`tick_trade` 输入 + `bar_{freq}` 输出），IC/分层检验**从缓存取**（不回灌 bar 表、不假装有表）。给 OBI→5min→aggregate→place_order 端到端断言。
- 沙箱：同 `_AstBlacklistChecker` 红线，5s 超时；事件流只读。
- 方向一致：归一到 −1~1（OBI 天然 ∈[−1,1]）；降频后当新因子完整重跑检验（SOIR 高频正、月频负的实证）。

### 4.4 P0 风险逐条契约与验收

| 风险 | 契约 | 验收断言 |
|---|---|---|
| 复权基准不一致 | **钉死**：全链不做复权，历史与实时同为原始价；D16 复权因子链仅用于离线研究，不作为在线因子输入。撤销「adj_factor 旁挂随行」表述（实时段无此列） | 跨除权日同一因子历史段与实时段同口径断言 |
| 合成 bar 收盘定义 | 聚合器按交易时段边界判收盘，不按根数；加密 UTC 边界 | 午休/停牌/24×7 三种边界各一条断言 |
| 多频率信号冲突 | 各频率回调共用 `place_order` 与同一套风控（`max_trades_per_day` 按 strategy_id 累计当日委托，天然跨频率，比按 symbol 更严）；策略自行决定只在特定频率下单，框架不提供额外合并原语 | 风控预算按 strategy_id 跨频率生效；基类/Python 模式共用同一 place_order 咽喉 |
| 事件风暴 | freq 数上限 `MAX_FREQS=5`（API 写侧拒 + 策略构造 fail-fast）；主循环串行消费，无并发风暴 | 超 5 freq 写侧 TOO_MANY_FREQS、构造 ValueError 断言 |
| 数据缺口降级 | 暖机够老→degraded（因子照算、None/异常跳过聚合不填 0）；太新/新标的→拒启 | degraded 时 None 跳过、非 degraded 保留原语义断言 |
| 重启恢复 | 序列视图快照持久化到 Valkey `freqview:{tid}`（每根多周期收盘刷新、TTL 24h）；重启读回作基线，后续新收盘 bar 增量累积（不主动补拉历史缺口） | 快照 set/get 往返 + worker 键字面量断言 |
| cron 与 ts 偏移 | bar ts = 周期结束时刻（上游 1min bar 分钟末标注，分桶按 bar 开始分钟）；cron 以此为锚 | 回测/实盘 dispatch 不改写 ts + 周期结束断言 |

### 4.5 迁移与回滚

- 新 0203 **forward**（不动已部署 0202）：expand 步双写 freqs/cron 保留旧列并回填；contract 步（另发布）DROP 旧列。pair/观察窗/回滚演练按破坏性迁移两步走规范。
- type 重命名迁移内 `SET LOCAL quant.allow_template_write='on'` 覆盖 0197 只读守卫，downgrade 逆向覆盖。
- 回滚：停服 → schema 回退 → 翻链旧 release → 起服；wrapper 白名单如需新回退点按装位流程（michael 两机）。

### 4.6 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | 频率族词表/时态拼接/stream freq 键/Subscription.freq；type 重命名+tick_factor；0203 两步走 |
| 写入路径 | 注册/加载/校验全入口按 type 分流；DB cron 配置+croniter 扫描投递（策略不自建定时器） |
| 读取展示 | 因子页类型选项、策略页 freqs/cron 配置；手册先讲通用概念（DSL 已立先例） |
| 可观测 | 缺口降级 warning、事件延迟/背压、tick 因子审计 tag；signal_log 阶段进 reason |
| 测试 | §4.4 七条 P0 风险每条行为断言 + 端到端 OBI→5min→下单 + 全入口 type 分流 |
| 文档 | 设计真源本方案；事实附录；同判综合；手册终态；不写历史 |

**实施文件清单（双审核对后）**：`contract.py`、`databus.py`、`md_hub/main.py`+`parts.py`、`factor.py`、`factor_data.py`、`factor_calc.py`、`strategy.py`、`backtest.py`、`scheduler/app.py`+`tasks.py`、`hub_worker.py`、`main.py`、`models.py`、`routes/strategy.py`、`routes/trading.py`、`migrations/0203_*`、前端 `Factors.vue`/`Strategy.vue`+i18n、手册 01/02/06+镜像、`tests/test_b203_*`。

## 5. 验收证据

设计批验收 = 本方案经双盲审过门 + §4.4 七条风险每条有可执行断言设计（非「全量 pytest 绿」）。编码批落实每条断言。

## 6. 边界与不做

- 本批不编码；批202 窄模型由本方案取代（0202 保留、0203 forward 双写后另发布 DROP）。
- `depth`（L2 深度）仍占位（外部 gate）；真 HFT 微秒级不在范围。
- tick 因子库分批建设，本批只定契约 + OBI 最小示例。
- 上产按破坏性迁移两步走 + 双盲审后定。
