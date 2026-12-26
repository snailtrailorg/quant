# 批239 真进程 SIGKILL 崩溃恢复实证（不依赖交易日的非空等验证）

> 执行时间：2026-12-26 09:47 CST（周六非交易日）。目的：回应「不能干等到周一才验证恢复逻辑」——用真子进程 + SIGKILL 硬杀 + 真 `EngineLoop` 重启调度 + 真 dev PG/Valkey 实测批239 的两个核心崩溃窗口，证明无需等自然交易日即可验证防重正确性。
> 复现脚本：同目录 `批239-sigkill-recovery-repro.py`（`cd server && ./venv/bin/python -u ../flow/审查/批239-sigkill-recovery-repro.py`；隔离 `task_id=999601/999602`，`try/finally` 强清理并新连接断言残留全 0）。

## 实测输出（退出码 0，全程 3.1s）

```text
A1 硬杀确认 rc=-9：paper_trade_log 已 commit 1 行，意图仍为 executing（未及 CAS done）
A2 PASS：真 EngineLoop 重启进程恢复执行后 paper_trade_log 仍恰好 1 行，零重买，意图收敛 done(200)，重启进程未再次调用下单
B1 硬杀确认 rc=-9：切片0 WAL 已落 submitting 且 slice=submitted，runner 死在游标回写前
B2 PASS：重启真 EngineLoop 未重投 slice 0；后续投递 slice_index=[1, 2]，PG slice 状态=[(0, 'submitted'), (1, 'submitted'), (2, 'submitted')]
B3 PASS：清理全部在途后按 order_log/trade_log 真实平账收敛 ('done', 300.0, 10.1)
CLEANUP_RESIDUAL_ALL_ZERO: (0, 0, 0)
```

## 说明与边界

- 与单测 FakeRepo 不同，这里用的是**操作系统子进程 + `SIGKILL`（不给任何 Python finally/atexit 执行机会）** + 真 `EngineLoop` 常驻周期调度（`loop.every("exec-planner", ...)`）+ dev 真 PG 事务与约束。
- 场景 A 硬杀点选在 `_log_paper_fill` 提交后（最恶劣的「钱已扣货已买但意图未标 done」窗口）；重启后 `claim_paper_attempt` + `get_paper_fill` 精确拦截重买。
- 场景 B 硬杀点选在 td_exec 原子 WAL 事务提交后（`try_start_slice_wal` 同事务把 slice 翻 `submitted` 并插 `submitting` `order_log`），runner 死在旧架构写游标的位置；重启后 PG slice 状态天然已含该片，`by_k` 跳过不重投。
- B 段平账演示中脚本对无 `_exec_intent_metrics` 属性的桩 strategy 打了一行隔离告警日志（外层异常隔离正常捕获，不影响后续 `finish_live_intent` 调用与断言）。
- 边界：本实证验证的是批239 的「崩溃恢复不重单、成交幂等、真实平账」；不替代周一自然交易日 7 键策略在真实行情下的实盘/paper 跨夜观察（那部分已由持久化定时任务或手动复查覆盖）。
