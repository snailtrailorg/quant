# 批 234 · MarketProfile 扩展、多市场能力矩阵与可观测基线（P2）

> 立项 2026-12-21（方案 §4.3/§5.2/§4.4/§8 P2）。
> 关联：批228（事件源能力）、批230/231（运行时 TTL/日志）

## 目标

补齐 MarketProfile 默认新鲜度 TTL / bar 日线宽度精度 / 日历停牌日界等跨市场参数，落地多市场能力矩阵回归与运行时核心可观测指标/性能基线。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | MarketSpec 已有 market/tz/calendar/anchor/sessions/channels，缺默认新鲜度 TTL、bar 宽度/精度 | data_platform/specs.py:66-113 |
| 2 | InstrumentSpec 已有 tick_size/multiplier/lot_size/price_band/order_types 等 | specs.py:72-89 |
| 3 | 运行时日志/指标骨架未接 event_runtime（内核在230新建）；刷新窗口/断流已有基础告警 | strategy_framework/strategy.py；hub_worker/monitor |
| 4 | live_trading_config 分项键 etf/convertible/astock/binance_perp/okx_perp 与 market/category 维度需对齐 | A02/D26；routes/trading.py |

## 依赖（就绪）

- 批228（manifest 事件源声明）、批230（运行时内核）、批231（运行时接入）。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §4.3、§4.4、§5.2、§8 P2

## 产出

- 改 server/src/data_platform/specs.py：MarketSpec 增 default_max_age_ms（按 source/市场）、bar_period_ms、日界/日历辅助；InstrumentSpec 补需要的价格精度字段（如未有则由 tick_size 派生）。
- 改 server/src/strategy_framework/event_runtime.py（或策略集成处注入）：FreshnessGuard 默认 TTL 从 MarketProfile 读取；按市场时区/日历处理休市 STALE。
- 新增 server/tests/test_market_profile_freshness.py、多市场能力矩阵回归用例（A股/可转债/场内基金/加密永续/OKX）。
- 可观测：事件计数/因子耗时失败率/槽状态/HOLD 原因/warmup 指标日志字段接入；性能基线测试（内存/吞吐上界断言）。

## 限定范围

只做 MarketProfile/InstrumentSpec 扩展、TTL 消费、多市场回归与可观测/性能基线。**不碰** 历史 tick 回放、新市场接入实现、部署管道。

## 接口契约

- MarketSpec 扩展字段（frozen dataclass，兼容旧构造默认值）：
  - default_max_age_ms: dict[str, int] = field(default_factory=dict)：按事件源 token 或前缀给默认新鲜度（bar 周期+宽限、tick 秒级）；缺失时使用保守缺省（由常量/测试钉死，不散落）。
  - bar_period_ms: dict[str, int] 或由 source 常量派生（bar_1min=60000 等），供 TTL/新鲜度计算；
  - day_key(ts, market) -> str / is_trading_day(day, market) -> bool（calendar=trade_cal 查 trade_cal；crypto none 自然日 UTC）。
  - 不破坏现有 MarketSpec.of(market) 调用点；加载来源仍 market_hours + MARKETS 骨架。
- FreshnessGuard 默认 TTL 接口：get_default_max_age_ms(market: str, source: str) -> int（由 MarketSpec 提供；槽 max_age_ms 优先覆盖）。
- 多市场矩阵验收：A股/可转债/场内基金（market=astock, category 区分）、加密永续（crypto）各自支持的 source 集合与 MarketProfile 参数可查询且与 manifest 能力声明一致；休市时段不误判 STALE；开市首事件恢复 READY。
- 可观测契约：日志字段/指标名（event_count by source/symbol、factor_eval_ms/error_count、slot_status_count、hold_reason_count、warmup_duration_ms、tick_feed_last_ts）；告警触发条件（断流/长期 HOLD）；性能基线 pytest 断言事件吞吐/内存上界（可宽松阈值，防回归）。

## 验收标准

- cd server && pytest tests/test_market_profile_freshness.py tests/test_event_sources_capability.py -q → 全绿
- 多市场回归（A股/可转债/场内基金/加密永续/OKX 的 MarketProfile/能力矩阵/休市 STALE 用例）全绿
- cd server && pytest tests/ -q → 全绿；性能基线测试通过
- 运行预置策略在 staging 休市期间不误报 STALE，开盘恢复（联调验收）

## mock 方式

MarketSpec 用 fake market_hours 行与 trade_cal 查询注入；时钟 now 显式传参；TTL 边界用纯函数单测，不依赖外部行情。