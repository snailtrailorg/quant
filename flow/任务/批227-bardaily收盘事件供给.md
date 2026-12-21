# 批 227 · bar_daily 收盘事件供给与回测日线事件源

> 立项 2026-12-21（方案 §3.1/§5.1/§7 P0）。
> 关联：批234（MarketProfile）、批231（回测接入）

## 目标

提供 bar_daily 标准事件：paper/live 按市场交易日历日界在收盘后生成并发布；回测从历史序列派生日线收盘事件；不产生盘中前视事件。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | md_hub 仅 tick→1min bar→MultiFreqAggregator(5min/15min/30min/1H/4h)，无 daily | md_hub/main.py:228-270；quant_common/multifreq.py:17-18 |
| 2 | DataBus 日线仅历史读 PG；_watermark 明注 daily 网格未实装 | data_platform/databus.py:166-175,344-357 |
| 3 | hub_worker handle_msg 无 bar_daily dispatch 出口；_daily_roll 只刷新 daily_history | hub_worker.py:726-755,1066-1114 |
| 4 | 回测 task 已支持 drive_freq=bar_daily 从 DataBus 读 1D（仅历史） | scheduler/tasks.py:1797-1848 |

## 依赖（就绪）

- 批234 的 MarketSpec 可先提供 anchor/calendar 只读值；本批不依赖其新增 TTL 字段（可用现有 MarketSpec）。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §3.1（bar_daily 供给）、§3.3（事件 envelope）

## 产出

- 新增 server/src/data_platform/daily_events.py：日线聚合/事件构造/历史派生/发布接口。
- 改 server/src/md_hub/main.py：接入日线日界收口（维护日内 bar 汇总并在 market close/anchor 发布 daily 事件流）；或提供同模块被周期调用的收口钩子（契约见下）。
- 新增 server/tests/test_daily_events.py。

## 限定范围

只做事件聚合/构造/发布与 md_hub 日线钩子。**不碰** 策略运行时事件路由（230/231）、tick 流（226）、能力矩阵（234）、历史同步任务。

## 接口契约

- server/src/data_platform/daily_events.py：
  - DailyBarAccumulator(market: str, account_id: str, md_code: str)：
    - on_bar(bar: dict) -> list[dict]：喂 1 根 1min bar；跨交易日/收盘沿时返回已完成交易日的 bar_daily 事件列表（通常 0/1 条），内部仅保留当日 OHLCV 累计（open 首、high max、low min、close 末、volume/amount 求和）。
    - flush() -> list[dict]：强制收口当前日（用于停机/收盘）。
  - build_daily_close_event(symbol: str, market: str, account_id: str, md_code: str, day_bar: dict, day: str, *, ts: str, seq:int|str|None=None, gen:str|None=None) -> dict：
    返回 {"symbol","market","account_id","md_code","source":"bar_daily","ts","open","high","low","close","volume","amount","seq","gen","event_ts": ts, "recv_ts": float}；ts 必须为交易日收盘/日界时刻（A股 15:00/加密 UTC 00:00），不得为盘中时间。
  - daily_events_from_history(bars: list[dict], *, symbol: str, market: str, account_id: str="backtest", md_code: str="backtest", freq: str="1min") -> list[dict]：freq=1D/bar_daily 时逐行转标准事件；分钟/日内序列按交易日分组，在每个交易日最后一根 bar 之后产出该日日线事件（事件 ts=日收盘或末 bar 收盘，按市场日历）；返回升序事件列表。
  - publish_daily_event(r, md_code: str, event: dict) -> str：写入流 key hub:daily:{md_code}:{symbol}（标准事件 JSON；xadd/maxlen 由实现定，需与批231 消费契约一致：单条消息字段为 event JSON 或扁平事件字段，统一为 xadd fields=event dict）。
- md_hub 集成：on_tick 产出的 1min bar 同时喂 DailyBarAccumulator（按 md_code/symbol），收盘沿调用 flush/on_bar 拿事件并 publish_daily_event；不阻塞 tick 主链（异常捕获+节流日志）。
- 事件语义：paper/live 仅收盘后产出一次；无当日 bar 则不发（跳过休市）；回测由 daily_events_from_history 生成同形事件，供批231 runtime 消费。

## 验收标准

- cd server && pytest tests/test_daily_events.py -q → 全绿（A股午休/跨日/加密 UTC 日界、ohlc 聚合、事件字段、不盘中提前、无 bar 跳过、历史派生与 1D 输入）
- cd server && pytest tests/ -q → 全绿
- staging smoke（批231 联调后）：含 bar_daily 槽策略在 paper 收盘后收到一次日线事件，日线未就绪时 HOLD

## mock 方式

每日 bar 列表内存构造（ts 字符串/日期）；Valkey fake 实现 xadd/xread；md_hub 单测 patch publish_daily_event 捕获事件，时钟/market spec 用固定 anchor 注入。