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
- 改 `server/src/data_sync/engine.py`（裸调用点补 try/except：捕获 RateLimiterUnavailable → 返回 failed_dates+log_status='error' 形态，见 §接口契约；不返回 "skipped"）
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

### 调用点分类（31 处，两审实证）
- **critical=True（默认，不改）**：engine 24 处、adapters/base 2 处、tasks 1、pool_data 1 = 28 处。其中：
  - **已有 try/except 兜底**（691 主循环、4259 `_trade_dates_in_range`（有 except:pass→本批补告警）、4723/4728 for 内）：异常被捕获；691 已记 failed_dates，其余确认异常记入返回（不静默吞）。
  - **裸调用点**（以 AST 守门判定 With 是否为 Try 后代为准，参考行号 847/878/930/978/1025/1065/1089/1234/2795/3427/3485/3507/3536/3569/3830/3952/4321/4388/4551/4568）：补 try/except `RateLimiterUnavailable`。
- **返回契约逐点写死（P0-2，禁"按原契约"含糊）**：裸点捕获后返回 `{"pulled":0,"saved":0,"start":end_date,"failed_dates":["限流闸不可用:Valkey故障"],"expected_days":0,"actual_days":0,"log_status":"error","last_success_date":None}`。**禁用 "skipped"**。`last_success_date:None` **必须带**（闭合复审硬伤）——engine.py:497 `"last_success_date" in r` 为 False 会走 :508 `_raw=end_date` → :607 把游标写成 today = 永久丢数；带 None 才命中 :498「全失败 fallback 不收口」分支，游标不推进+下轮重试。failed_dates 非空→status=error→告警触发。若返回 `{"status":"skipped"}` 则因缺 failed_dates 被判 success、游标照推（已实证因果链）。failed_dates 文案不含日期数字，被 :786/:1296 `f[:8].isdigit()` 过滤，不污染缺口计算（复审已核）。
- **critical=False（显式 fail-open）**：stock_detail.py:397/415/418（展示读，拉取失败可降级显示）。

### 策略说明（方案"顶层集中" vs 任务"逐点兜底"）
方案 §1b-2 说"顶层集中处理，少数裸点局部"；本任务据两审实证：691 已顶层兜底，但 878/930/3952 等裸点若不局部补 try/except 会崩函数——故采用"已有顶层兜底的不动 + 裸点局部补兜底"，与方案精神一致（集中优先、局部补充），不逐点改造所有 31 处。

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
- **AST 守门稳定规则（P1-3，不硬编码行号）**：①遍历生产所有 `with rate_limit_context(`（排除 tests + rate_limit.py 的 docstring 行），stock_detail.py 3 处必须带 `critical=False`，其余必须无 critical 参数（默认 True）；②engine/base/tasks/pool_data 每个 critical 调用点的 `With` 必须是某 `Try` 后代，且其 handler 捕获 `RateLimiterUnavailable` 或 `Exception`（裸点不得遗漏）。
- 测试兼容（P2-6）：全仓 grep `patch(...rate_limit_context` / `patch(..._pace` 清单，确认无精确 kwargs 断言被新参数破坏；test_rate_limit.py:378 严格 lambda mock `_pace` 加 fail_closed 参数；:364 用例描述核对（原措辞"fail-open 默认断言"实测无 assert，据实修正）；test_v2_1_truth_source.py 删 2 个 enforce_window 用例已随 a 批处理。
- **灰度闭环（P1-2）**：上线默认 false（fail-open，零风险）→ 观察期（N 天无异常）→ **验收条件：运维置 true 后 SELECT 断言 value='true' + staging 一次开态 Valkey 故障注入证据链**——否则本批"全覆盖"不算完成（默认 false 永久关闭=安全目标零生效）。责任人/操作入口（system_config key）写入 runbook。
- 全量 pytest 绿 + 守门 9/9（列明 9 项）。

## mock 方式
- 单测 mock `_r`（Valkey）、`get_conn`（system_config）、`_pace`（透传断言）；不连真实 Valkey/DB。
- 集成验证：prod 灰度默认 false（fail-open），不实测 fail-closed 开态（避免盘中 Valkey 故障模拟）——开态行为由单测证明。

## 八步法
方案→双盲审→编码→代码双盲审→单测守门→提交→部署→集成测试→收官五步。
