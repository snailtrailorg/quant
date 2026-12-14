# V2-4b · 限流 fail-closed 全覆盖（Y 方案 + 降级开关 + 灰度）

> 立项 2026-12-14。方案 `flow/方案/V2-4-约束与限流收口方案-20261214.md`（三轮审稿定稿 `092010b`）§1 V2-4b + §3.3 + §4。前置 V2-4a 已上产（`8ff7e0e`）。
> 本批非 breaking 契约、无前端同 release 约束；独立八步法。

## 目标
让 per-api 限流闸在 Valkey 故障时**critical 写路径 fail-closed（跳过本次 API 拉取 + 告警，绝不裸放行打爆上游配额）**，展示类读路径保持 fail-open；带 runtime 降级开关 + 灰度，运维可热关回 fail-open 不停服。做完标准：单测 3 分支绿、AST 守门、seed 迁移、全量 pytest 绿、staging→prod 三证绿。

## 现状（实证锚点）
| # | 事实 | 锚点 |
|---|---|---|
| 1 | `CRITICAL_FAIL_CLOSED=True` 常量已定义但生产零引用；`_pace` 故障恒 `except: return`（fail-open） | `rate_limit.py:33/284` |
| 2 | `rate_limit_context` 无 critical 参数；`_pace` 无 fail_closed 参数 | `rate_limit.py:263/296` |
| 3 | **31 个**生产 `with rate_limit_context` 调用点：engine **24**、adapters/base 2、stock_detail 3（展示读）、tasks 1、pool_data 1 | 全仓 grep 实测（两审一致；原稿写 27/engine 20 漏 4 点，已纠正） |
| 4 | 已有 try/except 兜底（异常会被捕获，无需改调用点）：engine.py:691（主循环 except→记 failed_dates）、4259（`_trade_dates_in_range` 有 except:pass 但**静默无告警**→本批补告警）、4723/4728（for 内 try） | 逐点核实 |
| 5 | 裸调用点（无 try，fail-closed 会崩函数）：engine.py:**847/878/930/978**/1025/1065/1089/1234/2795/3427/3485/3507/3536/3569/3830/3952/4321/4388/4551/4568/4723/4728 中属裸的部分——以 AST 守门（With 是否在 Try 后代）为准，行号仅参考。方案 §1b-2 点名的 847/878/930 必须覆盖 | 两审实证；原稿漏 878/930/3952 |
| 6 | 展示读（保持 fail-open）：stock_detail.py:397/415/418 | — |
| 7 | 无 system_config 降级键；最新迁移 0216 | grep/迁移目录 |

## 产出
- 改 `server/src/data_platform/rate_limit.py`（RateLimiterUnavailable + _pace fail_closed + rate_limit_context critical + 降级开关读取）
- 新增 `server/migrations/versions/0217_rate_limit_fail_closed_switch.py`（seed `('rate_limit_fail_closed_enabled','false')`）
- 改 `server/src/data_sync/engine.py`：**仅 2 处** broad except 前加 `except RateLimiterUnavailable: raise`（`_fetch_and_save`、`_backfill_symbol_locked`），放行 fail-closed 异常到 M2 顶层（否则被吞成 None/error dict→uptodate 成功假象+无告警）。顶层集中仍成立（不逐点补 31 处）；原稿"engine 零改动"经代码审 P1 纠正。
- `server/src/data_platform/adapters/base.py`：写路径 fetch 默认 critical=True，**不改代码**（从产出移除，但 AST 守门覆盖）
- 测试：改 `server/tests/test_rate_limit.py`、`test_v2_1_truth_source.py`；新增 AST 守门测试
- 文档：V2 主方案 §8 + V2-4 方案本批重写为终态

## 限定范围
上列文件。≤3 文件原则豁免：本批 Y 触达 ≥6 文件，但改动同源（同一 fail-closed 机制）+ 与 V2-4a 风险隔离（已上产）；按方案 §5 拆批后独立验收，不进一步拆。不改 DB schema 结构（仅 seed 一行）。

## 接口契约（写全）

### rate_limit.py
```
class RateLimiterUnavailable(RuntimeError): ...

def _pace(provider, acct, interval, api_name="", *, per_api=False, fail_closed=False):
    # 异常分支：if fail_closed and _fail_closed_enabled(): logger.error(...); raise RateLimiterUnavailable(...) from e
    #           else: return（fail-open）
    # 注意：provider 总闸不 fail-closed（只 per-api），避免总闸故障阻断所有流

def rate_limit_context(ds, api_name, min_interval=None, *, critical=True):
    # 默认 critical=True（写路径安全优先）；展示读显式 critical=False
    # per-api 闸调用：_pace(..., per_api=True, fail_closed=critical)
    # 熔断检查 CircuitOpenError 不变

def _fail_closed_enabled() -> bool:
    # 读 system_config.rate_limit_fail_closed_enabled
    # 'false'/'0'/'off'/'no'/'缺失' → False（fail-open 灰度默认）
    # 仅 'true' → True（fail-closed）
    # **内部 try/except 自吞所有异常 → False**（P1-4）：绝不让 DB 异常穿透替换掉
    #   RateLimiterUnavailable——否则裸点 except 抓不到会崩函数。raise from e 前开关读取已完成。
```
- **降级开关默认关**：迁移 seed false；灰度期 fail-open，运维置 true 才 fail-closed。
- **CRITICAL_FAIL_CLOSED 常量**：保留，语义变为"开关开启后是否 fail-closed"（编译期缺省）。

### 调用点分类（31 处，两审实证）——顶层集中，仅 2 处放行
- **critical=True（默认，不改）**：engine 24 处、adapters/base 2 处、tasks 1、pool_data 1 = 28 处——**全部不改动代码**。
- **critical=False（显式 fail-open）**：stock_detail.py:397/415/418（展示读，拉取失败可降级显示）——本批唯一需改的调用点。
- **RateLimiterUnavailable 冒泡即优雅降级**（代码审 P2 纠正路径表述，结果不变）：`RateLimiterUnavailable` 是 `Exception` 子类，从任何 `with rate_limit_context` 抛出后：
  - **keyed/daily_batch/tier1 路径**（engine.py:691/3427/3830）：rate_limit_context 在**逐日 try 内**，异常被收进 `failed_dates` + `broken=True`，**不冒泡到 sync() 的 622 except**；游标不推进实际由 sync() 返回路径 `failed_dates && last_success_date=None → (fallback,0,"failed")`（engine.py:576-581）完成。补单测钉死 fail-closed 全失败时 last_success_date=None 的 fallback。
  - **直接 handler 抛的路径**（如 route 外错误）：冒泡到 sync() 的 `except Exception`（engine.py:622）：游标写回旧值、status=failed、告警。
  - **per-symbol M2 路径**（sync_symbol/backfill_symbol）：两处 broad except（`_fetch_and_save`、`_backfill_symbol_locked`）原会吞成 `None`/`{"status":"error"}` → 造成"uptodate 成功假象+无告警"（代码审 P1）。**本批加 `except RateLimiterUnavailable: raise`**（engine.py 仅此两处改动），放行到 M2 顶层 except（tasks.py:3233）记 error+可重试。补 2 个单测钉死不吞。
  - 中间 try 路径（_pull_day→循环 try、_repull_symbol→3100 try）：异常记入 failed_dates/broken，自然降级。
- **"engine 零改动"修正为"仅 2 处放行"**：顶层集中仍成立（不逐点补 31 处），但这两处 broad except 必须放行 fail-closed 异常，否则成功假象。

### 策略说明（回归方案 §1b-2 原意）
审稿 A §6 裁定原文："Y 才是正解，工作量被高估——engine.py 遍布 `except Exception` 已能兜住新异常，不必每点补 try/except；在少数顶层处理器集中分类。" 本稿据此采用**顶层集中**：只定义异常+在 rate_limit_context 抛，engine 31 处调用点中 29 处零改动。原稿"裸点补 try/except 返回标准 dict"是我误读裁定——那会引入 last_success_date/failed_dates 文案复杂度，且内部辅助函数（返回 tuple/df）根本不适用，是过度设计，已删除。审稿 P0-2 的"返回 skipped 致游标照推"针对"就地返回"前提；冒泡方案走顶层 except（游标写回旧值），不存在该问题。**end 变量/返回契约等逐点细节全部不需要**——本批 engine.py 仅 2 处 broad except 放行 fail-closed 异常（见 §调用点分类 per-symbol 条），其余零改动。

### 迁移 0217
```python
op.execute("INSERT INTO system_config (key, value, value_type, description, updated_by) VALUES "
           "('rate_limit_fail_closed_enabled', 'false', 'bool', '限流闸Valkey故障fail-closed开关；默认false=fail-open灰度', 'migration') "
           "ON CONFLICT (key) DO NOTHING")
```
- 列对齐 0026/0054：`(key, value, value_type, description, updated_by)`；value_type='bool' 避免 Web 配置卡渲染回落 string（P2-4）。downgrade 删该行。

## 验收（可执行，非测试绿）
- `_pace(fail_closed=True)` + 开关开 + Valkey 故障 → 抛 RateLimiterUnavailable（mock `_r.set` 抛异常）。
- `_pace(fail_closed=False)` 或开关关 → 静默 return（fail-open）。
- `rate_limit_context(critical=True)` 把 fail_closed 透传给 per-api `_pace`（mock `_pace` 断言 kwargs）。
- 降级开关单测：缺失/false/0/off/no → fail-open；仅 true → fail-closed；**DB 读异常 → 自吞返回 False**（P1-4，不替换为其他异常）。
- seed 迁移：up 后 SELECT 该键 value='false'/value_type='bool'；down 后不存在。
- **AST 守门稳定规则（P1-3，不硬编码行号）**：遍历生产所有 `with rate_limit_context(`（排除 tests + rate_limit.py 的 docstring 行），stock_detail.py 3 处必须带 `critical=False`，其余（engine/base/tasks/pool_data 28 处）必须无 critical 参数（默认 True）。**engine 调用点不改 critical 参数**（仅 2 处 broad except 放行 fail-closed 异常；顶层集中：异常冒泡到 sync()/M2 的 except）。
- **冒泡语义单测**（替代原"裸点返回标准 dict"）：mock sync() 的 handler 抛 `RateLimiterUnavailable`，断言 sync() 走 except 分支——`_update_sync_state` 写回**旧** last_sync_date（游标不推进）、status='failed'、`_alert_sync_failure` 被调用。证明冒泡即优雅降级，无需逐点改。
- 测试兼容（P2-6）：全仓 grep `patch(...rate_limit_context` / `patch(..._pace` 清单，确认无精确 kwargs 断言被新参数破坏；test_rate_limit.py:378 严格 lambda mock `_pace` 加 fail_closed 参数；:364 用例描述核对（原措辞"fail-open 默认断言"实测无 assert，据实修正）；test_v2_1_truth_source.py 删 2 个 enforce_window 用例已随 a 批处理。
- **灰度闭环（P1-2）**：上线默认 false（fail-open，零风险）→ 观察期（N 天无异常）→ **验收条件：运维置 true 后 SELECT 断言 value='true' + staging 一次开态 Valkey 故障注入证据链**——否则本批"全覆盖"不算完成（默认 false 永久关闭=安全目标零生效）。责任人/操作入口（system_config key）写入 runbook。
- 全量 pytest 绿 + 守门 9/9（列明 9 项）。

## mock 方式
- 单测 mock `_r`（Valkey）、`get_conn`（system_config）、`_pace`（透传断言）；不连真实 Valkey/DB。
- 集成验证：prod 灰度默认 false（fail-open），不实测 fail-closed 开态（避免盘中 Valkey 故障模拟）——开态行为由单测证明。

## 八步法
方案→双盲审→编码→代码双盲审→单测守门→提交→部署→集成测试→收官五步。
