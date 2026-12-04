# 批207 on_tick 分发 · 独立双盲审 A

结论：**不可过门**。P0 0 / P1 3。核心问题：承诺「逐笔」实为 1Hz 抽样、Signal 绕过基类补齐、tick 发单阻塞主执行域。

## P1-1 1Hz 抽样 ≠ 逐笔择时（与手册承诺矛盾）
证据：hub_worker.py:1150 `loop.every("tick-feed", 1.0, _tick_feed)`；tick_dispatch.py:21 `tick_series("tick_orderbook", 1)`、:24 `events[-1]`、:26-28 按 ts 去重。
失败场景：1s 内价格/盘口穿越阈值后反转，on_tick 只见最后一笔，穿越点永久丢弃 → 漏开仓/漏止损；手册 6.5「逐笔/盘口层面的择时」不成立。
修法结论：改事件驱动逐条消费 Redis tick 流增量（按 ts 顺序全投）；若维持 1Hz，须把手册「逐笔」改为「秒级快照采样」并显式声明漏 tick 风险，禁止宣称逐笔择时。

## P1-2 on_tick Signal 绕过基类补齐（volume/price_type/validity/HOLD）
证据：tick_dispatch.py:29-31 直接 `place_order(sig)`；对比 strategy.py:310-315（on_bar 先 `_resolve_volume`、填 `price_type`/`order_validity`、过滤 HOLD）；Signal 仅靠 dataclass 默认 SHARES/LIMIT/DAY（strategy.py:40-42）。
失败场景：配置 `volume_type=PERCENT`/`price_type=MARKET`/`order_validity=GTC` 在 tick 路径静默失效，仓位与单别同 bar 路径不一致；返回 `Action.HOLD` 也被送进 place_order（仅 SC3 零值兜底丢弃）。
修法结论：抽取统一 `emit_signal(sig, price)`（补 price/volume/price_type/order_validity + HOLD 过滤）供 on_bar/on_tick 共用，dispatch_tick 改调该入口，禁直连 place_order。

## P1-3 tick 发单在主循环阻塞 2s，饿死急停/心跳
证据：hub_worker.py:1146 主线程钩子内调 dispatch_tick → tick_dispatch.py:31 → strategy.py:481 place_order → 实盘 strategy.py:592 `_place_order_via_cmd`，:631 轮询回执最长 2.0s；loop.py:94-106 `_dispatch` 单线程串行跑全部钩子。
失败场景：1Hz tick 连续信号使主循环长期卡在回执等待，bar 处理 / heartbeat(5s) / risk-cmd-poll(1s，急停 GETDEL) / schedule-poll 被推迟，急停命令最长延迟 2s+ 才消费。
修法结论：tick 路径发单改非阻塞（只写 signal_log + LPUSH 命令、回执异步消费）或移出主执行域；至少把 risk-cmd-poll 迁出被阻塞链路。

其余核查：③ hub 写 ISO 串（md_hub/main.py:220-224）与 str 字典序比较在同格式下稳定，非缺陷；⑤ 仅 duck-type 带 `.action` 对象才进 place_order，否则被 hub_worker.py:1149 try/except 吞为 warning，不会误发真实单但会静默丢信号，建议补 `isinstance(sig, Signal)`；⑥ 回测不喂 tick 属实（dispatch_tick 仅 hub_worker 引用），手册该条一致。
