# 批203 · tick 因子与通用多周期框架方案

## 1. 目标与范围

把因子体系正名为 `bar_factor`（基于已收盘 bar 的因子），新增 `tick_factor`（基于事件流的独立因子类），并把批202 写死的「日线决策+分钟执行+盘前」替换为**通用多周期框架**：任意 freq 组合、bar 收盘事件驱动、去市场化触发、编排层组装、时态统一的数据门面。

范围：架构契约与实施规划。本批只到方案双盲审，编码另批。

## 2. 设计依据

- 事实基线：`flow/任务/批203-事实附录.md`。
- 用户裁定（2026-12-03）：批202 是场景补丁非设计；加场景就改方案叫「造屎」；命名一致性、权限隔离、手册先讲概念三条 feedback 记忆已入。
- 业界实证（WebSearch 2026-12-03）：tick→本地合成→已闭合 bar 触发→实时盘口执行是主流；tick 因子是独立成熟族（OBI/OFI/成交方向/高频价量）；5min≠5×1min；高周期收盘才可见；时间折叠。
- 待替换：`flow/方案/批202-MTF多时间框架策略-方案.md`（其窄模型由本方案取代，头注指针指向本方案）。

## 3. 三问

1. **真源层**：bar 因子数据真源=已收盘 bar 序列（DataBus 时态拼接）；tick 因子数据真源=事件流（hub tick）；多周期触发真源=bar 收盘事件（数学性质，非市场日历）；定时触发真源=系统 cron 投递（Celery beat）。
2. **全部消费者**：因子注册表/needs/沙箱/factor_def；DataBus/contract/bar 表/hub 聚合；Strategy/backtest/scheduler/hub_worker；Web CRUD/配置/前端；手册 01/02/06；测试。
3. **既有机制**：复用 `ctx.series(freq,n)`（批200）、`KIND_TEMPORALITY` + DataBus「仓即候选、miss 兜 fetch」、`MinuteAggregator`、Celery beat、`place_order` 咽喉、`_AstBlacklistChecker`；新建的只有 tick 数据面与编排层。

## 4. 契约

### 4.1 因子类型正名与新增

`factor_def.type`（及注册表 entry）取值域：`bar_factor`（原 python）、`dsl`、`tick_factor`（新增）。存量 `python` 行由迁移改写为 `bar_factor`（值重命名，code 不变）。

| 类型 | 输入数据 | 窗口单位 | 沙箱 | needs 词表 |
|---|---|---|---|---|
| `bar_factor` | 已收盘 bar（任意 freq） | 根数 | 现有 | bar_* / static_list |
| `dsl` | 已收盘 bar | 表达式推导 n | AST 白名单 | 自动推导 |
| `tick_factor` | 事件流（逐笔/盘口快照） | 笔数或时间窗 | 独立（同红线） | tick_* 独立词表 |

bar 因子 API 不变（`ctx.series` / `ctx.calc`），现有因子代码零改动。

### 4.2 通用多周期框架（替换批202）

**词表**：DataKind 扩展为频率族 `bar_1min/5min/15min/30min/1h/4h/1d`（对应已有 bar 表），`bar_minute`/`bar_daily` 保留别名；`KIND_TEMPORALITY` 按 kind 声明 historical/streaming/hybrid。

**数据门面（时态拼接）**：`get_series(freq, symbol, upto_ts, n)` = 历史段（bar_{freq} 表，已收盘）∪ 实时段（stream:{freq}:{symbol}，已收盘），按 ts 排序去重（实时段盘中先出、盘后权威回补覆盖）。回测 upto_ts 走历史 bar ts，实盘走当前时刻——同一函数、同一 PIT。

**实时多周期供给**：hub 从单一 1min 流用聚合器合成 5min/1h 等（从 tick 聚合，**不从 1min 拼**——高低价会丢），每个周期在「bar 收盘」时发布事件；集合竞价/午休/夜盘/加密 24×7 的边界由聚合器按交易时段判，不用根数凑。

**统一事件与回调**：
```
def on_bar(self, bar, freq, ctx):   # 单回调 + 显式 freq
    # bar=刚收盘的该周期 bar；ctx=编排层不可变快照
    # ctx.series(freq, n) 取任意频率（全部已收盘，PIT 由框架保证）
```
编排层读策略声明 `freqs=[...]`，为每个 freq 建独立序列视图，bar 收盘时打包快照投递；所有事件在同一 worker 主循环串行执行，无竞态。**一个回调**而非 N 个，跨周期判断集中写。

**去市场化触发**：批202 的 `signal_freq`/`exec_freq`/`signal_trigger`/`pre_open` 全部删除（0202 迁移 downgrade + 新迁移）。触发由两类通用事件承载：① 高周期 bar 收盘事件（默认）；② 策略声明式 cron `schedule(cron, tz, callback)`——声明在策略代码/配置里，系统 Celery beat 解析后写 `sched:event:{tid}`，worker `loop.every("schedule-poll", 1.0, ...)` GETDEL 取事件，在 worker 线程上下文调回调（复用 `risk:cmd` 范式：Celery 只投递、worker 内执行）。回测里 cron 翻译成「bar ts 命中表达式」的事件，同 `on_bar` 回调。A 股盘前 = 策略自己写 `schedule("0 9 * * 1-5", tz="Asia/Shanghai")`，加密 24×7 换 UTC cron 或直接用日线收盘事件。

**tick 钩子**：基类 `on_tick(self, tick)` 已有空壳但无调用者；新增声明式订阅——策略覆写 `on_tick` 或声明 `subscribes=("tick",)`，hub 据此路由；未声明的策略零开销。`on_tick` 的 ctx 只含快照态（最新价/盘口/已收盘高周期 bar），明确「未收盘 bar 不可进指标」；产生的 Signal 走同一 `place_order` + 风控；回测默认不喂 tick（除非显式提供 tick 数据）。

### 4.3 tick_factor 独立契约

- **数据面**：事件流输入（`tick_*` needs，如 `tick_trade` / `tick_orderbook`），窗口按笔数或时间；不复用 `ctx.series`（bar 语义）。
- **API**：`ctx.tick_series(name, n, *, field=None, scope="self")` → 事件 dict 列表；`ctx.tick_stat(name, window, func)` 平台预定义统计量（OBI/OFI 等白名单函数），类似 `ctx.calc` 的受限计算。
- **沙箱**：复用 `_AstBlacklistChecker` 红线（禁 import/下划线属性/反射），执行超时 5s；事件流只读、不查库。
- **两段式**：tick 层计算 → 日内聚合 → `downsample(freq)` 输出 bar 级值，供 bar_factor/策略使用（业界「降频进截面模型」）。降频后当**新因子**完整重跑 IC/分层/单调性检验，不沿用高频层结论（中信建投实证：SOIR 高频正、月频负）。
- **L2 演进**：`stream_tick` 从占位键升为真实 needs；`depth` 仍占位（L2 深度需插件支持，外部 gate）。
- **因子方向一致性**：bar/tick 因子仍遵守「分数越大越看多」，tick 因子输出需归一（OBI∈[-1,1]）。

### 4.4 P0 风险处置（用户追问时识别）

| 风险 | 契约 |
|---|---|
| 复权基准不一致（历史复权 vs 实时原始价拼接跳变） | 统一约定：`get_series` 返回**不复权**原始序列，复权因子作为旁挂列 `adj_factor` 随行返回，由因子按需应用；历史段与实时段同口径 |
| 合成 bar「收盘」定义（午休/停牌/24×7） | 聚合器按交易时段边界判收盘，不按根数；加密用 UTC 边界；同一合成逻辑兼容两类市场 |
| 多频率信号冲突/重复下单 | 编排层提供 `intent` 合并原语：同 symbol 同方向的多频率意图合并为一笔；风控预算跨频率累计（每日次数/持仓上限） |
| 事件风暴（N标的×M频率） | 同一 ts 的多频率事件批量投递 + 背压；策略声明 freq 数上限（可配） |
| 数据缺口降级 | 统一规则：声明的 freq 历史不足 → 够老降级告警、太新/新标的拒启（推广 `bar_daily` 现有口径） |
| 重启恢复 | 编排层序列视图快照持久化（Valkey/DB），恢复时增量补 bar，不全量 warmup |
| 回测 cron 与 bar ts 偏移 | 定死 bar ts = 周期**结束**时刻（AKQuant 合成 bar 打区间终点的语义），cron 匹配以此为锚 |

### 4.5 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | DataKind 频率族扩展 + 时态拼接门面 + tick needs 升格；factor_def.type 重命名 + tick_factor 类型 |
| 写入路径 | 注册/加载/校验三入口按 type 分流；cron 声明由系统解析投递（策略不自建定时器） |
| 读取展示 | Web 因子页类型选项（bar_factor/dsl/tick_factor）、策略页 freqs/cron 配置；手册 01/02/06 先讲通用概念再讲系统实现 |
| 可观测 | 缺口降级 warning、事件延迟/背压、tick 因子审计 tag；signal_log 阶段编码进 reason |
| 测试 | 行为断言：时态拼接 PIT、任意 freq 组合、cron 回测实盘同构、tick 因子 OBI/OFI 白名单、降频检验、重复下单合并、6 项 P0 风险各有断言 |
| 文档 | 设计真源本方案；事实附录；手册终态；不写历史 |

**实施文件清单（>20，按三问 grep 名单核对后定）**：`contract.py`/`databus.py`/`md_hub/parts.py`/`factor.py`/`factor_data.py`/`factor_calc.py`/`strategy.py`/`backtest.py`/`scheduler/tasks.py`/`hub_worker.py`/`main.py`/`models.py`/`routes/strategy.py`/`routes/trading.py`/`migrations/0203_*`（替换 0202）/前端 2 处+i18n/手册 3 册+镜像/测试。

## 5. 验收证据

本批为设计批，验收=双盲审过门 + 方案内每条契约有可执行验收断言（编码批落实）。方案 §4.4 七项 P0 风险每条须有对应测试设计，不接受「全量 pytest 绿」当完成证据。

## 6. 边界与不做

- 本批不编码；删除批202 窄模型（0202 迁移在新批 downgrade/替换）。
- `depth`（L2 深度）仍占位（外部 gate）；真 HFT 微秒级不在平台范围（Python 栈不适用）。
- tick 因子的完整因子库（OBI/OFI/成交方向族）分批建设，本批只定契约与最小 OBI 示例。
- 上产按破坏性迁移两步走（0202→0203 替换 + 类型重命名），双盲审后定。
