# 批 226 · tick 事件双源拆分（tick_orderbook / tick_trade）与装载

> 立项 2026-12-21（方案 §3.1/§3.2 P0）。
> 关联：批224 / 批231

## 目标

hub 把行情 tick 拆成 tick_orderbook 与 tick_trade 两类独立事件流；FactorDataStore/因子上下文按绑定种类读取，互不串源；Python on_tick 兼容路径改读 latest_tick 快照。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | md_hub.on_tick 写单一列表 tick:events:{account_id}:{symbol}，字段 {ts,last_price,bid_vol,ask_vol}，LPUSH/LTRIM 5000 | md_hub/main.py:217-225 |
| 2 | FactorDataStore.load_tick_events 把同一列表同时赋给 tick_orderbook 与 tick_trade | data_platform/factor_data.py:41-70 |
| 3 | tick_dispatch 取 tick_orderbook 最新一条喂 Python on_tick，字段 last_price/bid_vol/ask_vol | strategy_runner/tick_dispatch.py:17-30 |
| 4 | hub_worker._tick_feed 仅 subscribes_tick/needs tick_* 时装载并分发 | hub_worker.py:1134-1160 |
| 5 | md_hub 已有 hub:latest_tick:{account_id}:{symbol} 与 pub 快照（字段 last/bid_v/ask_v 等） | md_hub/parts.py:273-343 |

## 依赖（就绪）

- 批224 单源 tick_series 拒绝异源；批223 契约里 tick 源 token 常量。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §3.1、§3.2、§4.1

## 产出

- 改 server/src/md_hub/main.py：on_tick 分别写 orderbook/trade 两键（事件字段按契约）。
- 改 server/src/data_platform/factor_data.py：load_tick_events 分键装载；tick_series 仅返回绑定 kind；set_tick_events 校验 kind。
- 改 server/src/strategy_runner/tick_dispatch.py：Python on_tick 改读 latest_tick 快照并映射为既有 tick 字段。
- 新增 server/tests/test_tick_event_sources.py。

## 限定范围

只改 tick 事件的写入/装载/分发。**不碰** bar/日线供给（227）、EventRouter 缓存（230）、策略 API/UI（232）。

## 接口契约

- Redis 事件键（md_code 为行情接口身份）：
  - tick:events:tick_orderbook:{md_code}:{symbol} —— list，最新在前（LPUSH），每项 JSON {"ts": ISO str, "bid_vol": float, "ask_vol": float, "bid_price": float|null, "ask_price": float|null}；LTRIM 0 4999。
  - tick:events:tick_trade:{md_code}:{symbol} —— 每项 JSON {"ts": ISO str, "last_price": float, "volume": float|null}；LTRIM 0 4999。
  - 旧键 tick:events:{md_code}:{symbol} 不再写入、不再读取。
- FactorDataStore.load_tick_events(symbol: str, account_id: str, n: int = 500, kinds: tuple[str,...] | None = None) -> None：缺省 kinds=("tick_orderbook","tick_trade")；仅读对应键；按 LPUSH 反序转时间升序存入 _tick_events[kind]；未知 kind 抛 ValueError（FACTOR_SOURCE_INVALID）。
- FactorDataStore.set_tick_events(name: str, events: list[dict] | None) -> None：仅允许 tick_orderbook/tick_trade。
- FactorDataStore.tick_series(name: str, n: int) -> list[dict]：仅返回该种事件；空列表表示未供给（由 FactorEvaluator 判 INVALID/STALE，不填 0）。
- 因子使用约束：tick_orderbook 因子可读 bid_vol/ask_vol/bid_price/ask_price，不得读 last_price（orderbook 事件无该字段）；tick_trade 因子只读 last_price/volume。
- tick_dispatch.dispatch_tick(strategy, store, state, md_code, symbol) -> None：从 hub:latest_tick:{md_code}:{symbol}（或 pub 兜底）取最新快照，映射 {"ts","last_price": snapshot["last"],"bid_vol": snapshot["bid_v"][0],"ask_vol": snapshot["ask_v"][0]} 调 strategy.on_tick；ts 去重/首拍水位/5s 冷却/同方向抑制规则保持不变；SELL 免冷却。
- hub_worker._tick_feed：按策略所需 tick 源 kinds 装载（组合槽 source 集合；Python subscribes_tick 用两种中可得者生成 unified snapshot 仍走 tick_dispatch）。

## 验收标准

- cd server && pytest tests/test_tick_event_sources.py -q → 全绿（两键独立写入、装载互不串源、异源因子负例、tick_dispatch 快照映射与冷却）
- cd server && pytest tests/test_b209_tick_factor_e2e.py tests/test_batch119_ctx_supply.py -q → 全绿（适配新键后）
- cd server && pytest tests/ -q → 全绿

## mock 方式

fake Valkey 类实现 lpush/ltrim/lrange/get/xrevrange；FactorDataStore 直接用注入 _tick_events 或 patch business_redis；md_hub on_tick 单测用 SimpleNamespace tick 对象。