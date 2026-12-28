# 批249 方案：账户快照能力单源契约与快照失败可观测（批248 回归根治）

> 事实依据：`flow/审查/批249-事实附录.md`。状态：终态方案 v2（闸1/闸2 双盲审闭合、生产验收见 `flow/审查/批249-真库验收证据.md`）。

## 一、真源层与范围

- **模式唯一真源**：`paper_mode`（`ExecutionAdapter.paper_mode` 默认 False 按实例覆盖；`_LegacyCompat.paper_mode = False` 恒真）。
- **能力唯一派生源（新增单源）**：`src/ports/execution.py:AccountSnapshotCapability`——唯一一处 `@property supports_account_snapshot -> bool: return not self.paper_mode`。`ExecutionAdapter(AccountSnapshotCapability, ABC)` 与 `_LegacyCompat(AccountSnapshotCapability)` 共同混入，消除批248 的「两处模式声明 + 无共享能力契约」结构性根因。
- **写入口契约**：`server/src/strategy_runner/trading.py:449` 保持批248 行为（按能力早退；真实适配器空 `query_account` 仍走 SB1 WARN + 双跳过）。
- **装配边界不变量**：`td_exec.TdExec._build` 在取得 `self._adapter` 后做 `isinstance(..., AccountSnapshotCapability)` 断言，不满足即 `RuntimeError` 拒绝启动（fail-fast，杜绝静默停更）。

## 二、硬约束

| 编号 | 约束 |
|---|---|
| C1 | `ports/execution.py` 定义 `AccountSnapshotCapability`（唯一派生式）；`strategy_framework/adapters.py` 与 `providers/xtp/td.py:_LegacyCompat` 继承该混入并删去本地重复派生式；严禁调用点 `getattr(..., True)` 兜底。 |
| C2 | `td_exec/main.py`：`__init__` 增 `_snapshot_fail_streak=0`；`_build` 增 `AccountSnapshotCapability` 启动断言；`_maybe_flush_positions` 连续异常 ≥3 次升级 `logger.error`（显式留痕「持仓页与风控快照将陈旧」），成功清零；保留 `snapshot_cycle` SB1 语义不变。 |
| C3 | 新增 `server/tests/test_batch249_snapshot_capability.py`：`AccountSnapshotCapability` 唯一派生式（源码计数=1）；`_LegacyCompat` 与 `ExecutionAdapter` 全子类能力一致；`_LegacyCompat` 真达 `snapshot_cycle` SB1 守卫；`td_exec` 启动断言与连续失败升级；含**反向注入自证**（改坏任一判据必红）。同步重指向 `test_batch248_noise_fix.py` 的源断言至新真源。 |
| C4 | 状态文档整篇重写自洽（禁补丁）：`docs/architecture/接口契约.md`、`docs/architecture/模块契约/adapters.md`、`docs/architecture/模块契约/strategy_runner.md` 明确 `AccountSnapshotCapability` 为唯一派生源及 `snapshot_cycle` 入参契约；前置批 `flow/方案/批248-...`、`flow/审查/批248-真库验收证据.md` 头注加指针指向本批真源；事实附录 §3 消费者名单补齐文件与行号。 |
| C5 | 生产验收：td-exec 新进程重启后 `账户/持仓快照刷新失败` = 0、`AccountSnapshotCapability` 断言不触发；盘内连续 ≥2 个 60s 周期 `account_snapshot` 与 `position_snapshot` 行数增长且最新 ts ≤120s；R6 `health_event` 与 paper `query_account 无结果` 均维持 0。 |

## 三、三问与六面 DoD

- **真源层**：模式=`paper_mode`；能力派生=`AccountSnapshotCapability`（唯一）；全链消费者名单见事实附录 §3（含 `test_batch248_noise_fix.py:40,144-151,200`、`strategy_runner/main.py:439`、`providers/xtp/td.py:403`、`td_exec/main.py:251-271`、`risk_control/risk.py`、`web_api/routes/trading.py`）。
- **既有机制是否已表达**：`ports` 为层1 端口契约，`strategy_framework` 与 `providers` 均为层2，向下依赖合法（`tests/test_layering.py` 守门）；不新增 provider/market 字面量分支。
- **六面**：数据契约=接口契约/模块契约单源重写；写入=快照恢复写实值；读展示=Web 持仓恢复新鲜；可观测=启动 fail-fast + 连续失败 ERROR；测试=C3；文档=C4。同批齐备。
- **回滚**：纯代码小批（无迁移/DB 副作用/配置改动），`git revert` + Ansible `rollback.yml` 天然覆盖。
