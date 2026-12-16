# 批 219 · runner task 心跳过期自动告警

> 立项 2026-12-16（用户：都要做，要做就做彻底）。来源：批217 遗留 D12 §3 规划项（待办欠账行）。

## 目标
health_monitor 新增 `task_hb_lost`（期望=running live_task；启动宽限 180s、过后心跳键缺失连续 3 轮≈90s → critical；Valkey 不可达/证据缺失不判不恢复），D12/D15/模块契约/待办/测试同步。

## 现状（已实证）
见 `flow/任务/批219-事实附录.md`。

## 依赖
批217 已上产（HEARTBEAT_TTL_S 单源）。

## 引用（设计 / 方案）
- `flow/方案/批219-runner任务心跳过期告警-20261216.md` §2 D1-D8
- `docs/design/D12-实盘稳定性设计.md` §2.4/§3（同步更新）

## 产出
- `server/src/health_monitor/monitor.py`：`_task_expected_ids`、R13 `task_hb_lost`、state 键 `task_hb_lost_streak`、run_check 注入/持久化/恢复守卫。
- `server/tests/test_health_monitor.py`：evaluate + helper + run_check（FakeR）测试（state 载入/回写、3 轮 critical、证据缺失/Valkey 不可达跳过恢复、恢复后产生 recovery）。
- `docs/design/D12-实盘稳定性设计.md` §2.4/§3（含 updated_at 编辑刷新宽限边界）。
- `docs/design/D15-服务监控设计.md` §3 规则表/§6 Runbook。
- `docs/architecture/模块契约/health_monitor.md` monitor 段+键表+读写表。
- `flow/待办.md` 删该行。

## 限定范围
只改上述文件；**不碰** collector 扫描/task_blind/下发/其它规则阈值、schema、wrapper。

## 接口契约
- `monitor._task_expected_ids() -> tuple[dict[str, int], bool]`（id→running 时长秒）
- `monitor.TASK_HB_STARTUP_GRACE_S = 180`
- `evaluate` 读 `deps.valkey`/`snap["task_expected"]`/`["task_expected_evidence"]`，新规则 `task_hb_lost`（critical，component task-{tid}），state 键 `task_hb_lost_streak`（持久化 `quant:hm:task_hb_lost_streak`）。

## 验收标准
- `cd server && ./venv/bin/python -m pytest tests/test_health_monitor.py -q` → passed（含 3 轮触发、启动宽限、Valkey 不可达、证据缺失/恢复、helper 与 run_check FakeR 持久化测试）
- 文档：D12/D15/模块契约 health_monitor 与代码一致
- `cd server && ./venv/bin/python -m pytest tests/test_layering.py -q` → passed
- 全套 `cd server && ./venv/bin/python -m pytest tests/ -q` → 全绿
- prod 上产后 `/api/_probe` 200；health_monitor 日志无异常

## mock 方式
- evaluate 纯函数直接给 `snap["tasks"]/["task_expected"]/["task_expected_evidence"]/deps`；helper 测试 patch `src.data_platform.db.get_conn`；run_check 用 FakeR patch collector.collect/_valkey。