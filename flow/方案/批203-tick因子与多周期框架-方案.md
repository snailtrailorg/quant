# 批203 · tick 因子与通用多周期框架方案（实施终态）

## 1. 目标与范围

因子体系正名为 `bar_factor`（已收盘 bar 因子）、新增 `tick_factor`（事件流因子），并用通用多周期框架取代批202 窄模型（任意 freq、bar 收盘事件、DB 配置式 cron、编排层组装、时态拼接数据门面）。

2026-12-04 完成编码、四轮门审与上产；同日收口遗留的 3 个 P1（多周期桶锚点、schedule CRUD+tid、§4.4 断言矩阵）。设计真源为本文件；事实基线 `flow/任务/批203-事实附录.md`；审查记录 `flow/审查/批203-*`。

**freqs 声明边界**：多周期 `freqs` 接受分钟族 `bar_1min/bar_5min/bar_15min/bar_1h/bar_4h`（有实时流与聚合器）；日线族 `bar_daily/bar_1d` 仍是 `drive_freq` 单频驱动（日线 bar 来自 PG 历史、无实时流）。单策略 freq 数上限 `MAX_FREQS=5`，API 写侧与策略构造双校验。前端选项与 API 白名单同源。

## 2. 设计依据

- 事实基线：`flow/任务/批203-事实附录.md`。
- 双审结论：`flow/审查/批203-方案双盲审-同判综合.md`（P0 5+4 全处置）。
- 用户裁定（2026-12-03）：批202 是场景补丁非设计；加场景就改方案。
- 业界实证：tick→本地合成→已闭合 bar 决策→实时盘口执行；tick 因子独立族（OBI/OFI/成交方向）；5min≠5×1min 的错误拼法；高周期收盘才可见；时间折叠。
- 取代 `flow/方案/批202-MTF多时间框架策略-方案.md`（头注指针指向本方案）。

## 3. 三问

1. **真源层**：bar 因子真源=已收盘 bar 序列（时态拼接门面）；tick 因子真源=事件流（hub tick）；多周期触发真源=bar 收盘事件（数学性质）；定时触发真源=DB 配置 cron + 系统 croniter 扫描投递。
2. **全部消费者**：factor.py（注册表/needs/沙箱/series 全入口）、factor_data.py/factor_calc.py、contract.py/databus.py/md_hub、strategy.py/backtest.py/scheduler/app.py+tasks.py/hub_worker.py/main.py、models.py/routes/strategy.py/routes/trading.py、前端 2 处+i18n、手册 01/02/06、预装模板/迁移。
3. **既有机制**：复用 `ctx.series`/`KIND_TEMPORALITY`/DataBus/`MinuteAggregator`/croniter/`place_order` 咽喉/`_AstBlacklistChecker`；新增按 freq 序列视图、tick 事件数据面、编排层、DB cron 配置与扫描投递。

## 4. 契约

### 4.1 因子类型：正名 + 新增

`factor_def.type`（及注册表 entry）取值域：`bar_factor`（原 `python`）、`dsl`、`tick_factor`。存量 `python` 行由迁移改写为 `bar_factor`（只改 type 值，code 不变）。

| 类型 | 输入 | 窗口单位 | 沙箱 | needs |
|---|---|---|---|---|
| `bar_factor` | 已收盘 bar（任意 freq） | 根数 | 现有 | bar_* / static_list |
| `dsl` | 已收盘 bar | 推导 n | AST 白名单 | 自动推导 |
| `tick_factor` | 事件流 | 笔数/时间窗 | 同红线独立 | tick_* 独立词表 |

口径：因子源码零改动；框架、校验、词表、序列视图全部改。type 硬编码入口逐处改（factor.py 加载/注册/校验、routes/strategy.py、models.py、trading.py、迁移），注册表 type 与 DB 同源（写 `ftype`）。

### 4.2 通用多周期框架

**词表**：DataKind 含频率族 `bar_1min/5min/15min/30min/1h/4h/1d`（对应已有 bar 表），`bar_minute`/`bar_daily` 保留别名。`SUPPLIED_NEEDS`、`SERIES_FREQS`（由频率族派生）、`needs_history` 糖、databus `_FREQ_BY_KIND`/fetch-on-miss 同步覆盖。

**序列视图（替换批200 双槽）**：`ctx.series(freq, n)` 按 freq 索引读序列视图：`bar_daily` 与 `bar_1d` 共用严格日界沿裁剪；其他 freq 按各自 bar 收盘可见。每回调重绑 drive token（多 freq 下 `ctx.drive_freq` 随回调变化）。每个 freq 有 PIT 断言。

**时态拼接门面**：`get_series(freq, symbol, upto_ts, n)` = 历史段（bar_{freq} 表已收盘）∪ 实时段（流 `hub:bars:{account}:{symbol}:{freq}` 已收盘），按 ts 排序去重（盘中先出、盘后权威回补覆盖）。`Subscription` 增 freq 字段，md_hub msg_of 带 freq。回测 upto_ts 走历史 bar ts，实盘走当前时刻。

**实时多周期供给**：hub 从 1min bar 正确二次聚合各周期（high=max(highs)、low=min(lows)、volume=sum，等价于从 tick 直接聚合，保住高低价）。「5min 不能由 5 根 1min 拼」指取末根 high/首根 low 的错误拼法；max/min/sum 聚合等价且成本更低。A 股按 09:30 交易分钟序号对齐：1h=09:30/10:30/13:00/14:00 四根、4h=全天一根（早午盘同桶）；加密按 UTC 自然分钟整除。分桶用 bar 开始分钟（ts−1min），ts 取末根 1min bar 的分钟末标注 = 周期结束时刻。与 vnpy BarGenerator 二次合成同构。跨日尾桶先 finalize 入队再清桶，由 worker/backtest `pop_day_end()` 派发，不丢根、新日首根不冒充收盘桶。

**统一回调**：`on_bar(self, bar, history=None, *, freq=None)` —— 单回调 + 显式 freq（history 保留位置参数兼容存量调用）；`ctx` 是编排层不可变快照。编排层按策略声明 `freqs=[...]` 建独立序列视图，高周期由 1min bar 正确聚合后只在收盘派发；所有事件在 worker 主循环单线程串行执行。

**定时触发（去市场化）**：载体=`strategy_schedule` 表（cron 表达式 + tz + 固定回调名 + tid），CRUD 走 `config_store` 下沉的 API；tid 默认=strategy_id（与 `quant-strategy@{sid}` 对齐）。策略代码只声明意图、不持有可执行对象。系统侧 croniter 每分钟扫描写 `sched:event:{tid}`，worker `loop.every("schedule-poll", 1.0, ...)` GETDEL 消费并在主循环调固定回调。Celery beat 只提供扫描节奏，精确匹配在任务内做。回测里 cron 翻译成「bar ts 命中表达式」事件，bar ts=周期结束时刻。A 股盘前配 `0 9 * * 1-5` + `Asia/Shanghai`；加密换 UTC。

**tick 钩子**：策略声明 `subscribes_tick` 或覆写 `on_tick` 时 hub 才路由（未声明零开销）；`on_tick` ctx 只含快照态（最新价/盘口/已收盘高周期 bar），未收盘 bar 禁入指标；Signal 走同一 `place_order`+风控；回测默认不喂 tick。

### 4.3 tick_factor 契约

- 数据面：`tick_*`（`tick_trade`/`tick_orderbook`）进 DATA_KINDS/KIND_TEMPORALITY，`stream_tick` 从占位升格；hub 把 tick 事件写 Valkey 有界列表 `tick:events:{account}:{symbol}`，`FactorDataStore.load_tick_events` 装载；`ctx.tick_series(name, n)` / `ctx.tick_stat(name, window, func)`（当前白名单 `obi`，∈[−1,1]）。
- 沙箱：同 `_AstBlacklistChecker` 红线，事件流只读。
- 端到端断言覆盖：hub 写入形态 → store 装载 → `tick_stat` OBI。
- 后续批次范围：tick 层计算 → 日内聚合 → 降频输出缓存 `tick_factor_out:{name}:{symbol}:{freq}` 与降频后完整 IC/分层检验（SOIR 高频正、月频负的实证）。本批交付 OBI 最小示例与事件流数据面。

### 4.4 P0 风险逐条契约与验收

| 风险 | 契约 | 验收断言 |
|---|---|---|
| 复权基准不一致 | 全链不做复权，历史与实时同为原始价；D16 复权因子链仅用于离线研究 | 跨除权日同一因子历史段与实时段同口径断言 |
| 合成 bar 收盘定义 | 聚合器按交易时段边界判收盘，不按根数；加密 UTC 边界 | 午休/停牌/24×7 三种边界各一条断言 |
| 多频率信号冲突 | 各频率回调共用 `place_order` 与同一套风控（`max_trades_per_day` 按 strategy_id 累计当日委托，天然跨频率，比按 symbol 更严）；策略自行决定只在特定频率下单 | 风控预算按 strategy_id 跨频率生效；基类/Python 模式共用同一 place_order 咽喉 |
| 事件风暴 | freq 数上限 `MAX_FREQS=5`（API 写侧拒 + 策略构造 fail-fast）；主循环串行消费 | 超 5 freq 写侧 TOO_MANY_FREQS、构造 ValueError 断言 |
| 数据缺口降级 | 暖机够老→degraded（因子照算、None/异常跳过聚合不填 0）；太新/新标的→拒启 | degraded 时 None 跳过、非 degraded 保留原语义断言 |
| 重启恢复 | 序列视图快照持久化到 Valkey `freqview:{tid}`（每根多周期收盘刷新、TTL 24h）；重启读回作基线，后续新收盘 bar 增量累积 | 快照 set/get 往返 + worker 键字面量断言 |
| cron 与 ts 偏移 | bar ts = 周期结束时刻（上游 1min bar 分钟末标注，分桶按 bar 开始分钟）；cron 以此为锚 | 回测/实盘 dispatch 不改写 ts + 周期结束断言 |

七条断言全部落 `server/tests/test_b203_taxonomy.py` 的 `TestRiskMatrix44` 与 `TestSessionAnchor`。

### 4.5 迁移与回滚

- 0203 为 forward 迁移（不动已部署 0202）：expand 步双写 freqs/cron 保留旧列；contract 步（另发布）DROP 旧列。
- type 重命名迁移内 `SET LOCAL quant.allow_template_write='on'` 覆盖 0197 只读守卫，downgrade 逆向覆盖。
- 回滚：停服 → schema 回退 → 翻链旧 release → 起服；wrapper 白名单如需新回退点按装位流程（michael 两机）。

### 4.6 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | 频率族词表/时态拼接/stream freq 键/Subscription.freq；type 重命名+tick_factor；0203 两步走 |
| 写入路径 | 注册/加载/校验全入口按 type 分流；DB cron 配置+croniter 扫描投递；freqs/tick 订阅落库 |
| 读取展示 | 因子页类型选项、策略页 freqs 配置；cron 声明走 `strategy_schedule` CRUD API；手册先讲通用概念 |
| 可观测 | 缺口降级 warning、事件延迟/背压、tick 因子审计 tag；signal_log 阶段进 reason |
| 测试 | §4.4 七条 P0 风险逐条行为断言 + tick 端到端 + 全入口 type 分流；专项 31 例、全量 3717 passed |
| 文档 | 设计真源本方案；事实附录；同判综合；手册终态；不写历史 |

实施文件：`contract.py`、`databus.py`、`md_hub/main.py`、`quant_common/multifreq.py`、`factor.py`、`factor_data.py`、`factor_calc.py`、`strategy.py`、`backtest.py`、`scheduler/app.py`+`tasks.py`、`hub_worker.py`、`main.py`、`models.py`、`routes/strategy.py`、`routes/trading.py`、`data_platform/config_store.py`、`migrations/0203_*`、前端 `Factors.vue`/`Strategy.vue`+i18n、手册 01/02/06+镜像、`tests/test_b203_taxonomy.py`。

## 5. 验收证据

- 方案双盲审 + 复审：P0 9 项全闭合。
- 代码双盲审 + 三轮终审：P0 全闭合，3 个不阻断 P1 已于同日收口。
- 测试：专项 31 例、全量 3717 passed、dev DB 0203 upgrade→downgrade→upgrade 真跑、前端 dist 绿。
- 上产：2026-12-04 08:34 prod release `202612040828-2258d41`；alembic 0203 落地、翻链/pinned 收敛、hub 心跳 4 行全过。

## 6. 边界与后续

- 0203 forward 已上产；contract 步 DROP 旧列留后续发布。
- cron 声明的配置入口为 API；前端策略页提供 freqs/订阅开关，cron 管理通过 `strategy_schedule` CRUD。
- `depth`（L2 深度）仍占位（外部 gate）；真 HFT 微秒级不在范围。
- tick 因子的降频输出缓存与降频后完整检验列为后续批次；本批交付 OBI 最小示例与事件流数据面。
