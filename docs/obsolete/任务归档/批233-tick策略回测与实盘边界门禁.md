# 批 233 · tick 策略回测 / 实盘边界门禁

> 立项 2026-12-21（方案 §5.3/§8 P1）。
> 关联：批231（运行时拒绝）、批232（错误码/UI）

## 目标

含 tick 因子或 tick trigger 的策略：禁止回测（TICK_NOT_BACKTESTABLE）、允许 paper、禁止 live（TICK_LIVE_REQUIRES_HISTORICAL_REPLAY）；不可绕过 backtest_verified。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | backtest engine 只有 bar；含 tick_factor 的策略回测会走 compute_factors 无 tick 供给/失真（当前无门禁） | backtest.py:283-360；scheduler/tasks.py:1797-1848 |
| 2 | live_task 创建校验 backtest_verified；启动 runner 按 task_mode live/paper，无 tick live 拦截；paper 可跑 tick 订阅 | trading.py:146-148；strategy_runner/main.py:740-800 |
| 3 | 现有预置 preset_py_tick_obi（Python subscribes_tick=true, needs tick_orderbook）需 paper-only | 0224 迁移；hub_worker.py:1134-1160 |

## 依赖（就绪）

- 批231 事件供应与回测拒绝错误；批232 错误码 i18n；批229 策略数据迁移。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §5.3、§7、§8 P1

## 产出

- 新增 server/src/strategy_framework/tick_policy.py：统一判定策略是否含 tick 及错误码/异常。
- 改 server/src/web_api/routes/backtest.py 与 server/src/scheduler/tasks.py：回测提交/执行前拒绝。
- 改 server/src/strategy_runner/main.py 与 server/src/web_api/routes/trading.py：tick live 启动/建任务拦截（paper 放行）。
- 新增 server/tests/test_tick_strategy_policy.py。

## 限定范围

只做 tick 边界判定与调用点门禁。**不碰** tick 事件供给（226）、运行时理由/edge 核心（230/231）、因子 API/UI（232）。

## 接口契约

- tick_policy.py：
  - strategy_sources(config) -> set[str]：从 factors[].source / trigger_on / Python params.needs tick_* / subscribes_tick 推导；返回 EVENT_SOURCES 子集。
  - uses_tick(config) -> bool：任何 source in {tick_orderbook,tick_trade} 或 trigger_on in 该集合 或 Python subscribes_tick/needs tick_*。
  - assert_backtest_allowed(config) -> None：uses_tick 时 raise ValueError("TICK_NOT_BACKTESTABLE: tick 策略禁止回测（无历史 tick 回放）")；其他通过。
  - assert_live_allowed(config, task_mode: str) -> None：uses_tick 且 task_mode == "live" -> raise ValueError("TICK_LIVE_REQUIRES_HISTORICAL_REPLAY: tick 策略仅支持 paper，实盘需历史 tick 回放")；task_mode=="paper" 通过；不受 backtest_verified 影响（独立校验）。
- API 行为：
  - POST /api/backtest（routes/backtest.py）提交前校验 strategy_config；uses_tick -> 400 ApiError("TICK_NOT_BACKTESTABLE", ...)。scheduler tasks.py backtest_symbol_task 执行前再校验（防绕过/旧 job）-> backtest status/error 同 error 码。
  - POST /api/live-task（trading.py）mode=live 且策略 uses_tick -> 400 TICK_LIVE_REQUIRES_HISTORICAL_REPLAY（或允许建但启动拒绝；契约统一：建任务即拒绝，runner 启动二次拒绝）；mode=paper 允许。
  - strategy_runner/main.py 启动前 call assert_live_allowed；live 拒绝 exit EX_CONFIG，错误写日志。
  - 已有运行中 tick live 任务（若有）：迁移/部署脚本扫描并以非零结论列出，不自动强杀；操作手册要求停任务。

## 验收标准

- cd server && pytest tests/test_tick_strategy_policy.py -q → 全绿（combo tick factor/tick trigger/Python tick 三种 uses_tick；backtest 拒绝；paper 允许；live 拒绝；backtest_verified=true 不可绕过）
- cd server && pytest tests/test_route_auth_gate.py tests/test_b209_tick_factor_e2e.py -q → 全绿
- cd server && pytest tests/ -q → 全绿

## mock 方式

Fake StrategyConfig dict/dataclass；FastAPI TestClient patch get_conn；runner 门禁调用纯函数单测，不启真实进程。