# 批248 · health_monitor R6 与 paper 快照告警噪声修复方案（v3 终态契约）

> 事实附录：`flow/审查/批248-事实附录.md`；生产观察实证：`flow/审查/批239-生产交易日观察-20261228.md`；依据：`docs/design/D15-服务监控设计.md` §3/§6/§8、`docs/architecture/模块契约/health_monitor.md`、`flow/规范/设计思维与兑现检查.md`。
> **后继真源指针（批249）**：本批 C3 的 `supports_account_snapshot` 派生属性已由 `ExecutionAdapter` 单处迁入共享混入 `src/ports/execution.py:AccountSnapshotCapability`（`ExecutionAdapter` 与 `providers/xtp/td.py:_LegacyCompat` 共同继承），能力契约与失败可观测以 `flow/方案/批249-LegacyCompat快照能力补齐-方案.md` 为准；R6 部分不变。

## 1. 目标与范围
按步2 两路独立方案双盲审收敛的 P0/P1/P2 修法，消除两类已实证告警噪声，不改真源语义、不放松 fail-closed：① R6 只判 `market_interface.enabled=true` 的在用 hub，判定与恢复沿共用同一声明证据门；② paper 模式由单一 `paper_mode` 声明派生账户快照能力并早退，留一次性 INFO 留痕。同步重写 D15 与模块契约的 R6 口径与 runbook，无迁移、无 schema/权限变更。

## 2. 三问与六面 DoD
- **真源层**：接口启用态=`market_interface.enabled`（DB 唯一真源；`collector` 不导出心跳自报 `enabled`，无冲突面）；交易模式=`ExecutionAdapter.paper_mode`（唯一模式真源；新增派生能力 `supports_account_snapshot = not paper_mode`，不引入第二独立声明）；paper 记账真源=`paper_trade_log`；账户快照写入口=`trading.snapshot_cycle`。
- **全部消费者**：完整名单见事实附录 §2（含 `monitor.py:433-461` 恢复沿扫描、`deploy/wrappers/quant-hbcheck:107`、`server/scripts/run_hub_postverify.py:31,88-92`、`health_event` 下游 `web_api/routes/system.py`/`data_platform/health_events.py`/`scheduler/tasks.py`、D15 §3/§6/§8、模块契约 evaluate/不变量/键行）。
- **既有机制是否已表达**：R4 已有低频 DB 期望集注入 `_hub_expected_ids()`（30s/轮，不入高频 `collect()`），D-F5 已有恢复沿证据门先例；`paper_mode` 已在 `ExecutionAdapter` 声明并在 `main.py:428-439` 注入无网关 `PaperAdapter`——本批复用，不造第二真源。
- **六面 DoD**：数据契约（沿用既有字段/snap 键、无 DB 写路径）✅ 写入（无新增写库）✅ 读展示（告警与 `health_event` 噪声消除，无 UI 投影变更）✅ 可观测（证据缺失显式 warning、一次性 paper 启动留痕、真实 TD 断线仍 WARN）✅ 测试 ✅ 文档（D15 + 模块契约 + 方案/附录/进展同批重写）✅。

## 3. 硬约束（逐条可核对）
- **C1 R6 按唯一声明过滤 + 证据门**：抽 `_md_provider_whitelist()` 供 `_hub_expected_ids()` 与新增 `_hub_enabled_ids()` 共用（同一 provider 白名单口径；`SELECT code FROM market_interface WHERE enabled=true AND provider = ANY(...)`，异常记 warning 返回 `(set(), False)`）；`run_check` 注入 `snap["hub_enabled"]` 与 `snap["hub_enabled_evidence"]`。`evaluate()` 仅在 `snap.get("hub_enabled_evidence") is True` 且 `_in_session()` 时执行 R6；未注入或证据缺失按 fail-closed 不判 R6（既有单测夹具 `_snap()` 显式注入声明，不把兼容写成契约）；`acct not in hub_enabled` 时重置 `state["sess_stall"][acct]=0`、`state["prev_sess_ticks"][acct]=None`，避免停用期间累计 streak 在重新启用后立刻误报。
- **C2 判定与恢复沿同门（P0）**：`run_check` 恢复沿扫描对 `rule_id == "hub_tick_stalled"` 加 `hub_enabled_evidence` 门（与 `task_hb_lost` 同款），证据缺失时不删 `quant:hm:state:hub_tick_stalled:*`、不广播假「恢复」、不写 `health_event recovery`；并在 `_hub_enabled_ids()` 异常时显式 warning 留痕。
- **C3 paper 能力派生与留痕（P2）**：`ExecutionAdapter` 增 `@property supports_account_snapshot -> bool: return not self.paper_mode`（能力由模式声明派生，非第二真源）；`trading.snapshot_cycle` 入口按该能力早退（`logger.debug` 周期留痕），不读模式字面量；`strategy_runner/main.py:439` 的 paper 启动 INFO 日志补「无券商账户快照」一次性留痕。真实适配器空 `query_account` 的 SB1 WARN 与双跳过语义完全不变。
- **C4 不越界**：不改 `PaperAdapter` 的 `query_account`/`query_position` 空返回设计、不改 `_hub_expected_ids()` 的 R4 期望集口径（不看 enabled）、不改 `collector.collect()`（高频 /metrics 不新增打库）、不改 `market_interface`、不新增 DB 迁移。
- **C5 守门测试**：`server/tests/test_batch248_noise_fix.py` 覆盖 R6 启用/停用/重新启用重置 streak/证据缺失不判且不恢复/paper 能力早退/真实 TD 断线仍 WARN，含纯函数反向注入自证（改坏判据必红）；`test_health_monitor.py::_snap()` 显式注入 `hub_enabled={"1"}` 与 `hub_enabled_evidence=True`；既有全套测试绿。
- **C6 状态文档重写 + 可执行验收 + 回滚**：整篇同步 `docs/design/D15-服务监控设计.md` §3 R6 行、§6「零 tick」runbook（首步查 `market_interface.enabled`，停用属预期不处置）、§8 C-S1 行，`docs/architecture/模块契约/health_monitor.md` evaluate 契约、§五不变量2、§四键行，以及 `docs/architecture/接口契约.md` / `docs/architecture/模块契约/adapters.md` 的 `supports_account_snapshot` 签名行。可执行验收三条硬断言：① 停用 hub 的 `health_event` R6 CRITICAL 计数=0；② paper 任务 `query_account 无结果` WARN 计数=0；③ `td-xtp` 当日 `account_snapshot` 行数>0 且最新 age≤300s（风控新鲜度阈值）。纯代码小批按八步法小批豁免：`git revert` + 管道 `rollback.yml` 天然覆盖。

## 4. 契约（实现文件）
| 文件 | 改动 |
|---|---|
| `server/src/health_monitor/monitor.py` | `_md_provider_whitelist()`、`_hub_enabled_ids()`、`run_check` 注入与恢复沿门、`evaluate` R6 按声明过滤 + 停用重置 |
| `server/src/strategy_framework/adapters.py` | `ExecutionAdapter.supports_account_snapshot` 派生属性 |
| `server/src/strategy_runner/trading.py` + `main.py` | `snapshot_cycle` 按能力早退 + paper 启动 INFO 措辞 |
| `server/tests/test_batch248_noise_fix.py` + `test_health_monitor.py` | 专项与反向注入自证、夹具显式注入声明 |
| `docs/design/D15-服务监控设计.md` + `docs/architecture/模块契约/health_monitor.md` | R6 口径、runbook、不变量与键行同步重写 |

## 5. 设计边界（既有事实，非本批欠账）
paper 模式按 `adapters.py:264` 既有设计不写 `account_snapshot`/`position_snapshot`（不伪造账户与仓位）；故 paper 订单在 `risk_control._get_global_state` 的快照 fail-closed 下仍不可用，此现象批248 之前即存在（prod `paper_trade_log`/`risk_log` 均 0）。本批只消除无意义告警，若需 paper 真实跑单须另案设计虚拟账户权益真源，不在本批伪装为已实现。
