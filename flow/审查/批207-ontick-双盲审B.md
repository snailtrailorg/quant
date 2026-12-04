# 批207 on_tick 双盲审 B（救火者视角）

**结论：不可过门。P0 0 / P1 4。**

## P1-1 加密永续无日频次闸（核查①）
证据：`risk_control/risk.py:450-472` max_trades_per_day 仅实现于 `_check_etf_conv`；`:512-532` `_check_crypto` 无频次闸、无单标的持仓闸。咽喉链本身完整（trading.py:906 每次必过 check_order），A 股按 order_log 当日 DB 计数跨 tick 累计 ✓。失败：tick-feed 每秒 1 拍，加密永续策略可全天每秒 1 单（上限 86400/日），order_log/risk_log 暴涨、手续费与滑点失控。修法：把 max_trades_per_day 上提到 `_check_order_inner` 公共段两市场同闸，或至少补入 `_check_crypto`；上产前完成。

## P1-2 重启瞬间陈旧 tick 重复开仓（核查③）
证据：`hub_worker.py:1131` `_tick_state` 是 run 闭包局部；`tick_dispatch.py:26-28` 水位只存内存且先写后调；`md_hub/main.py:224-225` tick:events 保留 5000 条跨重启存活；手册 6.5 示例用 `self.in_position` 内存标志防重，实例重建即丢。失败：盘中重启首拍把重启前最后一条旧 tick 当新 tick，按陈旧价 + 已丢的持仓标志重复 BUY（手册"同一 tick 不重复触发"承诺在重启边界不成立）。修法：水位持久化（Redis 按 tid+symbol 存），或启动跳过首拍并校验 ts 新鲜度；持仓防重读 DB 而非内存标志。

## P1-3 异常 warning 每秒刷屏（核查②）
证据：`hub_worker.py:1147-1148` except 由 debug 升 warning 且无节流。正常路径不刷（仅异常触发），但异常持续时每秒 1 条。失败：on_tick 用户策略 bug 或 place_order 下游 DB 故障不自愈，1 分钟 60 条 warning 淹没熔断/断流真告警。修法：按异常类别分流 + 1 次/分钟节流（仿 `td_exec/main.py:356` 本地限频）。

## P1-4 测试缺 Signal=None 分支（核查⑥）
证据：`tests/test_b207_on_tick_dispatch.py:7-40` 仅覆盖去重、未订阅、有 Signal 下单；`tick_dispatch.py:30` 的 `sig is None` 与 `sig.action is None` 两分支零覆盖。失败：异常/伪造 Signal 被误下单的回归无守门。修法：补测 on_tick 返回 None、返回无 action 对象、tick_series 空三类。

## 核查通过项
④ 空序列：`factor_data.py:65` 返回 []，`tick_dispatch.py:22` 直接 return，无问题。
⑤ 上产：纯后端代码 + 文档镜像（docs/ 与 server/docs/ 已同步），无 migration/前端 dist；随 Ansible release 波次重启 strategy_runner 才加载新 `tick_dispatch.py`，回滚走整版本 rollback。注意波次必须覆盖 strategy_runner，否则新文件不生效。
