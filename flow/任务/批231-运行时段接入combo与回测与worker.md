# 批 231 · 运行时接入：combo 策略 / 回测 / 实盘 worker

> 立项 2026-12-21（方案 §4/§7/§8 P1）。
> 关联：批229（数据模型）、批230（内核）、批226/227（事件供给）、批228（能力校验）

## 目标

将 combo 策略与回测/实盘事件流接到 EventRouter/FactorCache/Freshness/Aggregator/edge/TriggerPolicy/Warmup；组合策略按 source 增量计算，非 trigger 事件只刷缓存；Python 策略保持不变但共用事件/准入契约。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | Strategy.on_bar 对 combo 每次调 compute_factors+aggregate+emit_signal；无 source 绑定/缓存 | strategy.py:299-317,481-511 |
| 2 | backtest.py 逐 bar 调 dispatch_bar/on_bar；无事件对象/日线事件/tick 禁止 | backtest.py:283-360 |
| 3 | hub_worker 消费 1min 流本地聚合，无 daily/tick 分源事件路由；_daily_roll 只刷窗 | hub_worker.py:705-770,1066-1160 |
| 4 | 策略启动只按 needs 暖机，未校验接口事件源能力 | main.py:740-810 |

## 依赖（就绪）

- 批229 迁移完成（strategy_config/snapshot 有 trigger_on/source）；批230 内核完成；批226 tick 事件、批227 bar_daily 供给；批228 能力校验函数。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §4、§7、§8 P1

## 产出

- 改 server/src/strategy_framework/strategy.py：StrategyConfig 加 trigger_on；combo 路径改为事件 runtime；保留 PythonStrategy 行为；统一 emit_signal/执行规则不变。
- 改 server/src/strategy_framework/backtest.py：构建标准事件流（多周期 bar + bar_daily 派生事件 + warmup emit=false），含 tick 时拒绝。
- 改 server/src/strategy_runner/hub_worker.py：消费 hub bar 流（1min+本地多周期）、daily 流/生产者事件、按需 tick 事件；接 runtime、trigger_on、冷却；Python 策略兼容路径。
- 改 server/src/strategy_runner/main.py：启动装配 runtime、能力校验、bar_daily/tick 供给接线、快照 trigger_on。
- 新增 server/tests/test_multi_event_runtime_integration.py（含回测/worker 单测）。

## 限定范围

只做运行时接入与事件适配。**不碰** tick 策略回测/live 门禁接口（233）、API/前端字段（232）、因子定义/预置内容（223-225）、MarketProfile 默认 TTL 扩展（234）。

## 接口契约

- Python 策略因子调用（strategy.py PythonStrategy.get_factor）：按 factor.input/window 解析绑定源（input=bar -> 当前 drive_freq 规范 token；input=tick_* -> 对应 tick 上下文），build_bar_ctx 传 bound_input/bound_window；策略级 params.needs 仍需覆盖该因子窗口（保存校验在232）；不再接受跨源因子调用。
- StrategyConfig 字段（strategy.py 与 Web 模型在232同步）：trigger_on: str | None = None；factors 条目支持 source/max_age_ms。
- Strategy 新增/变更：
  - __init__：combo 时由 config.factors 构建 SlotSpec 列表与 StrategyRuntime（内核多实例或组合类）；校验每个槽 factor input 匹配 source（FACTOR_SOURCE_INVALID）；聚合权重集合来自 config.factors；Python 策略不建 combo runtime。
  - on_event(event) -> Signal | None：combo 路径；EventRouter.accept/route -> FactorEvaluator.evaluate（按 source/index 只算命中槽）-> cache update -> ReadinessGuard -> Aggregator.score -> TriggerPolicy.on_score -> 若 Signal 非 HOLD 则 emit_signal/place（与现状同咽喉）；非 trigger 事件返回 None；HOLD 表示不评估/不发单。
  - dispatch_bar(bar: dict, freq: str, history: list[dict]|None=None) -> Signal|None：combo 转换为 Event(source=normalize_source(freq), event_ts=bar["ts"], ...) 走 on_event；Python 仍走 on_bar 保持原语义。
  - on_bar(...): combo 兼容旧单频入口等价 dispatch_bar(drive_freq)；Python 原样。
  - compute_factors 仅保留 Python/get_factor/预览等旧调用路径；combo 不再调它。
  - runtime.warmup(events)：FactorEvaluator+FactorCache 按 source 历史回放 INIT->READY，emit=False；新仓/重启在首个事件前不交易。
- backtest.py：BacktestEngine.run(config, bars, daily_bars=None, ...) 内部按 config.factors source 集构建事件序列：分钟/日内 bars -> bar_1min + MultiFreqAggregator 聚合对应 bar_*；bar_daily 槽 -> daily_events_from_history；tick source -> 返回 metrics.error="TICK_NOT_BACKTESTABLE"（与 233 共用错误码）；warmup emit=false 预跑事件后逐事件调用 strategy.on_event；edge 语义由 TriggerPolicy 产生；保持 existing result 形状与交易撮合/指标。
- hub_worker.py：handle_msg/事件循环：
  - 1min bar 事件 source=bar_1min；本地 MultiFreqAggregator 产出 bar_5min/15min/1h/4h 事件；bar_daily 事件来自 hub:daily:{md_code}:{symbol} 流或本地 DailyBarAccumulator（与 227 一致）；tick 事件由 FactorDataStore 分种类装载（按策略所需 tick source）生成 Event；
  - Event 经 strategy.on_event；Python 策略仍用 on_bar/on_tick（on_tick 走 tick_dispatch）；
  - trigger_on 非匹配只更新缓存不评估；缓存/zone 键含 task_id/symbol/market/account/md_code；
  - warmup：bar 用 PG/流历史事件 emit=false；日线事件历史回放；tick 等有效事件窗口；重启重建。
- main.py：快照读取 trigger_on/factors.source；装配 Strategy 前 assert_event_sources_supported(策略 source 集合, md_code=md_code, account_code=account_id)（批228）失败 EX_CONFIG；paper/live 使用一致事件供给；tick live 拦截由批233接入。

## 验收标准

- cd server && pytest tests/test_multi_event_runtime_integration.py -q → 全绿：纯 bar 多频缓存聚合、混合 bar+bar_daily trigger_on 门控、缺失/过期/异常 HOLD、edge 去重、warmup 重启、回测与模拟事件一致性（无 tick）
- cd server && pytest tests/test_preset_strategies.py tests/test_b209_tick_factor_e2e.py -q 及全量 tests/ -q → 全绿
- 预置 combo 策略回测可在 staging 跑通（edge 语义结果不同于旧逐 bar 信号，按新验收记录）

## mock 方式

回测用内存 bars（MultiFreqAggregator 真实纯逻辑）+ fake adapter；hub_worker 用 fake Valkey/stream + 注入 Event 列表；main 装配用 env/DB mock 仅测断言。