# V2-2 · Breaking 契约 + 前端 + 文档（同一 release 原子 flip）

> 立项 2026-12-14（用户"继续"进入 V2-2 实施）。来源＝`flow/方案/数据同步统一作业契约V2-设计层重构-20261213.md`（已定稿，V2-1 `b2f8e6f` 已上产真源层）。
> 关联前置：V2-1 六真源已上产（`repair_policy.can_auto` / `job_lifecycle` 代次态 / `sync_constraints.effective_window`+`retain_ceiling` / `rate_limit.effective_interval`+`provider_gate_interval` / `write_fence` / 配置边界常量）——本批把它们接上调用点。
> **本批是行为切换点**：server+web+docs 必须在**同一个 release** 原子 flip（A06 block B，flip-server+flip-web 双链），禁止拆成"后端先发/前端后发"（中间态前端发 temporal、后端收 action 会全站瘫痪）。
> 本稿已经两名独立审稿（A 不通过 3P0 / B 有条件通过 1P0）逐条仲裁修订，P0/P1 全部闭合（见 §修订记录）。

## 目标
把 V1 的 `temporal×scope×decision` 契约换成 V2 的 `action×scope` 单一枚举；接通 V2-1 全部真源（含此前漏掉的 `retain_ceiling`）；三页 UI 收敛到共用轮询件；文档同批重写为终态。做完标准：8 格矩阵逐格 curl 符合方案 §2.1、V2-1 六真源全部有生产消费者、设计层验收 §10 每条可执行、全量测试绿、staging→prod 一次原子 flip 三证绿。

## 现状（已实证，锚点经两名审稿复核）
| # | 事实 | 锚点 |
|---|---|---|
| 1 | M0 `_validate` 用 `temporal(3)×decision(2)×scope(2)`，`submit_job` 入参 6 位，回显未解析 sid | `submit.py:22-24/42-86/139-149` |
| 2 | M2 签名 `(sid,temporal,scope,target,decision,origin)`；decision=auto 直执行 plan 不查 can_auto；checkpoint 键 `sync:checkpoint:{sid}` 成功不删；cancel 落 skipped | `tasks.py:3005-3006/3080/3139/3174` |
| 3 | lazy 自判点仅 `:169/:171` 两处（`:62` 是 `_budget_ok` 定义，非自判——勿误补）；`_build_market_meta` 全标的 N+1 | `lazy_repair.py:169/171`、`tasks.py:3191-3206` |
| 4 | `save_bars`(DO NOTHING) 与 `save_bars_overwrite`(DO UPDATE) 混写；全仓 DO NOTHING 写点：engine 直调 `1148/2799/3570`、`store.py:62`、`tasks.py:819`（engine 3250/3268/4555 已 overwrite，不改）；包装 `_save_bars`：`3429/3487/3508/4721` | `db.py:6/33` |
| 5 | `rate_limit_context` 在 `rate_limit.py:311-345`，真正改点 `:335 _get_pace_interval`（provider 闸默认 0=关）、`:336-337` interval（可被 min_interval 抹除）；engine 只调用点 `:691` | `rate_limit.py:335-337/237-245` |
| 6 | floor 链 `floor_reconcile_step` 直调 `sync()` 不过 enforce_window/M0 | `tasks.py:2928` |
| 7 | 清道夫 `bar_retention_sweep` 按**各 sid 自身 days** 独立 DELETE——无共享表最长保留期逻辑（retain_ceiling 接线点） | `tasks.py:2487/2532/2537` |
| 8 | scheduler 定时派发 body 仍传旧契约（breaking 必改调用点） | `tasks.py:1637-1640` |
| 9 | 前端三页各自轮询；`SymbolManage.syncId` 是字符串却 6 处 `.value`（P0）；行级修复只 `setTimeout`；`getJobProgress` 5 处旧签名；submitJob 11 处 temporal payload | `SymbolManage.vue:86/139/153/181/206/218/255`、`DataIntegrity.vue:171-177`、`DataManage.vue:405/467/487/504/549/564`、`api.js:220-223` |
| 10 | GETDEL token 成熟模式可复用（trading 域 `freeze_event`），层1 自实现同语义不 import trading | `freeze_event.py:131-161` |

## 依赖（就绪）
- V2-1 五真源已上产，签名见其任务文件 §接口契约。
- `job_lifecycle.can_transition`：awaiting_input 只允许 →cancelled（`can_transition('awaiting_input','success')=False`，已实测）——两段提交的终态设计必须遵守此约束。

## 引用（设计，只给指针不复述）
- `flow/方案/数据同步统一作业契约V2-设计层重构-20261213.md` §1-§11。
- `flow/任务/V2-1-设计真源层.md` §接口契约（真源函数签名）。

## 产出（按工作单元可独立验收；≤3 文件原则见下方）
**后端**
- 改 `server/src/scheduler/submit.py`（M0）：action 契约 + 8 格校验（含 target.freq/symbols）+ 两段提交 token + gen 递增 + resolved_sid 回显。
- 改 `server/src/scheduler/tasks.py`（M2 + 定时派发 + 清道夫 + save_bars 写点）：新签名 + plan→can_auto/awaiting_input + confirm_token 跳过闸 + 代次围栏 + reconcile_stale + 全路径 enforce_window + write_fence + N+1 批量化；`tasks.py:1637` body 改 action；`tasks.py:2487 bar_retention_sweep` 接 retain_ceiling；`tasks.py:819` save_bars 收编。
- 改 `server/src/web_api/routes/sync.py`（M1）：进度/取消改 job_id 唯一路由、error code 映射（含 SYNC_CONFIRM_INVALID）、**无独立 confirm 端点**。
- 改 `server/src/data_sync/lazy_repair.py`：`:169/:171` 两处自判改调 can_auto。
- 改 `server/src/data_sync/engine.py`：save_bars 写点收编 overwrite；sync_symbol/backfill_symbol/delete_symbol 的 `SyncLock(symbol:...)` 改用 write_fence（收敛真源）；调用 rate_limit_context + floor 链过闸。
- 改 `server/src/data_platform/rate_limit.py`：`rate_limit_context` 接 effective_interval/provider_gate_interval（:335/:336-337）。
- 改 `server/src/data_platform/store.py:62`：save_bars 收编 overwrite。
- 新增 `server/src/data_platform/sync_confirm.py`（层1）：confirm_token 生成/消费（GETDEL）+ plan 指纹。

**前端**
- 新增 `web/src/composables/useSyncProgress.js`、`web/src/components/SyncProgressPanel.vue`。
- 改 `web/src/api.js`（getJobProgress/cancelJob 改 job_id 路由、confirmJob）、`web/src/views/DataManage.vue`、`DataIntegrity.vue`、`SymbolManage.vue`、`web/src/locales/index.js`（三语落点 718/2238/4001）。

**文档（同批重写为终态，逐份先 grep 旧措辞、无旧契约的段落不重写防两真源）**
- `docs/architecture/接口契约.md`（三档同步 HTTP 段 :458 含旧契约，确需重写）。
- D28 / manual：现状 grep 同步契约措辞基本零命中（manual 的 `needs_history`/`history` 命中属策略 API 语义、非同步契约）——**不要照抄方案 §10 整篇重写**，改由实现时逐段 grep 甄别，只重写真正含旧同步契约（temporal/decision）的段落，防引入两真源。

**测试**：新增 `server/tests/test_v2_2_contract.py`；必改旧测试（据全仓 grep 实证）：`test_batch_r1_sync_gates.py:48-83`（直调 `_validate({...temporal...})`，必挂）、`test_review_fixes_sync.py`（直调 `_validate`）、`test_pool_data_collected.py:117`（断言 repair_sync_task.run，补 gen）；删 `test_batch171d_b.py`（契约符号零命中，不属必改）。

## 限定范围与 ≤3 文件原则
本批 20+ 文件。**裁定：保持一份任务文件，但实现按 4 个工作单元分别代码双盲审，共用一次 release flip**（原子 flip ≠ 单文件任务；本文件是批次契约规格 spec，不是单人一次性编辑单元）：
1. 后端契约（M0/M1/M2 + sync_confirm + 定时/清道夫调用点）
2. 写路径真源接线（engine/store/rate_limit/lazy/floor）
3. 前端 UI（三页 + 共用件 + 词条）
4. 文档 + 验收脚本
每个工作单元独立走"代码双盲审→单测"；四者合并提交后同一 release 一次 flip。明确不碰：上述外业务代码、DB schema（本批无迁移）。

## 接口契约（写全，免翻代码）

### M0 `submit.py`
```
_ACTIONS = ("sync","backfill","rebuild","auto-repair")
SubmitResult{ok, job_id, sid, confirm_token, error_code, detail}
submit_job(body, *, queue=None, expires=None) -> SubmitResult
```
`_validate` 8 格矩阵（其余 fail-closed 400）：
| action\scope | dataset | symbol |
|---|---|---|
| sync | ✅ | ✅ |
| backfill | ✅（必填 window.from） | ✅（必填 window.from + target.symbol） |
| rebuild | ✅（分钟 sid 400） | ❌ 400 |
| auto-repair | ✅ | ✅（sid=auto 按 category 解析，必填 target.freq） |

- `sid=auto` 仅 scope=symbol 合法 → dataset 400；解析后回显真实 sid。
- `target.symbols`（页内子集过滤，方案 §2.1:40）：auto-repair 可选，传入则 plan 只覆盖子集。
- error code：`SYNC_ACTION_INVALID`/`SYNC_ACTION_SCOPE_INVALID`/`SYNC_TARGET_INVALID`/`SYNC_BACKFILL_RETENTION_CONFLICT`/`SYNC_CONFIRM_INVALID`/`SYNC_ALREADY_RUNNING`。
- **顺序写死**：`过 409 守卫 → r.incr(sync:gen:{sid}) → apply_async`；409 拒绝不增 gen（跳号对 fencing 单调计数无害，但禁止把 gen 当幂等键或在 apply_async 后取）。
- `apply_async` 参数 6 位 `(sid, action, scope, target, origin, gen)`；hash 加 `checkpoint_generation=gen`、`action`、`sid`。
- **两段提交**：`body.confirm_token` 存在 → `sync_confirm.consume_confirm_token(token)`（GETDEL 原子）→ 校验 `plan 指纹 + sid/action/scope/target/gen` 一致 → 生成子 job（新 id、继承 gen、带 `parent_job_id`/`parent_plan_hash`），M2 跳过 can_auto。**统一走 `POST /api/sync/jobs` + body.confirm_token，无独立 confirm 端点**（方案 §2.1/§3/§4）。

### 层1 `sync_confirm.py`（新建）
```
def make_confirm_token(job_id, sid, action, scope, target, plan, gen) -> str
    # uuid4；SET sync:confirm:{token} = json{job_id,parent_job_id,sid,action,scope,target,plan,plan_hash,gen}, EX=300
def consume_confirm_token(token) -> dict | None
    # GETDEL 原子（参考 freeze_event:155）；不存在/过期→None
def plan_fingerprint(plan) -> str
    # sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False))[:16]
```
- token 绑原 job_id（payload 与 consume 均含并校验，修 A-P1-8）+ plan 指纹；GETDEL 已原子防重放。
- **原 job 终态**：确认消费后原 job 写 `CANCELLED`（note「已确认，转子 job」）——`can_transition('awaiting_input','cancelled')=True`（修 A-P0-1：不能写 success）。

### M1 `sync.py`（四端点，无 confirm 端点）
- `POST /api/sync/jobs`：body `{sid,action,scope,target,origin,confirm_token?}` → `{status,job_id,sid:<resolved>,action,confirm_token?}`。
- `GET /api/sync/jobs/{job_id}/progress`（**job_id 唯一路由**，去掉 sid path 与 query job_id）。
- `POST /api/sync/jobs/{job_id}/cancel`（job_id 唯一路由）。
- `PATCH /api/data-source/{code}/rate-policy`（不变）。
- `_CODE_STATUS` 补 action 相关码 + `SYNC_CONFIRM_INVALID`；进度字段全集按方案 §2.2（含 `action`/`phase`/`plan`/`confirm_token`/`checkpoint_generation`）。

### M2 `tasks.py::repair_sync_task`
```
签名 (self, sid, action, scope, target, origin, gen, *, confirm_token=None)
```
- **分派**：`auto-repair` → plan_repair → 有 confirm_token 跳过 can_auto 直接执行；无 token → `can_auto(plan,th)`：true 执行，false 落 awaiting_input + plan 摘要 + confirm_token。`sync`：dataset→sync() / symbol→sync_symbol(mode=auto)。`backfill`：dataset→sync(from) / symbol→backfill_symbol。`rebuild`：dataset 非分钟→sync_all。
- **终态单调**：终态写入前 `can_transition`；cancel 协作退出写 CANCELLED（不写 skipped）。
- **代次**：ck 键 `checkpoint_key_v2(job_id, gen)`；续跑前 `fence_ok(gen, ck.gen)`，旧代次丢弃；success/stale 删 ck。
- **reconcile_stale**：进度读判 stale 时调 `reconcile_stale()` 落 CANCELLED + 清 ck + 围栏。
- **全路径约束**：write bar 前 `enforce_window(sid, first_date, *, inception, source_earliest)`；floor 链经 M0 或同款。
- **写围栏（收敛真源，用户裁定）**：`write_fence(sync_id, symbol)` key=`symbol:{sid}:{code}`（与 submit 重入守卫同键），**替换**（非叠加）`sync_symbol`/`backfill_symbol`/`delete_symbol`/lazy 散落的 `SyncLock(symbol:...)`；抢不到抛 WriteFenceBusy → 跳过。**禁止叠加 V2-1 的异键 `write:{table}:{symbol}`**（异键双锁不互斥 + 死锁）。save_bars 口径已全仓统一 overwrite（D5 根因），无需在 save_bars 点逐行加锁。
- **N+1 根治**：`available_range(kind)` 按 kind 查一次复用；`_get_list_date` 改 `WHERE vt_symbol=ANY(%s)` 批量。
- **清道夫**（`tasks.py:2487`）：`bar_retention_sweep` 改调 `retain_ceiling(sids)` 取组内 min cutoff（任一 None→整组不裁）替换逐 sid 自身 cutoff——修 A-P0-3。
- **定时派发**（`tasks.py:1637`）：body 改 `{sid, action:"sync", scope:"dataset", target:{}, origin:"scheduler"}`——修 B-P0。

### engine.py / rate_limit.py / store.py / lazy_repair.py
- **engine.py**：直调 write 点 `1148/2799/3570` 与包装 `_save_bars`（3429/3487/3508/4721）统一 `save_bars_overwrite`；`sync_symbol`/`backfill_symbol`/`delete_symbol` 三处 `SyncLock(symbol:...)` 改用 `write_fence(sync_id, sym, enabled=True)`（key=`symbol:{sid}:{code}`，与 submit 重入守卫同键），lazy 经 backfill_symbol 间接持围栏；调 rate_limit_context；floor 链过闸。engine 只调 rate_limit_context（:691），不改其实现。
- **rate_limit.py**（修 A-P1-4）：`rate_limit_context` 的 `:335` 改 `provider_gate_interval(ds)`；`:336-337` 改 `interval = effective_interval(ds, api_name, min_interval)`；critical 写路径 Valkey 故障 fail-closed。
- **store.py:62** + **tasks.py:819**：DO NOTHING 写点收编 overwrite；AST 守门 grep 全仓至无 DO NOTHING 口径（实测边界见 §现状 4）。
- **lazy_repair.py**：`:169` 的 `plan.auto_allowed and _cooled(key) and not budget_exceeded(plan, th)` 改为 `can_auto(plan, th, budget_ok=_budget_ok(plan.api_calls, th.api_budget)) and _cooled(key)`；`:171` 的 `_budget_ok` 调用并入（避免重复扣减——二选一在此定死：can_auto 的 budget_ok 即 _budget_ok，调用一次）。

### 前端
- `api.js:220-223`：`getJobProgress(jobId)`→`/sync/jobs/{jobId}/progress`；`cancelJob(jobId)`；`confirmJob(jobId, token)`；`updateRatePolicy` 不变。
- `useSyncProgress.js`：`useSyncProgress(jobId, onTerminal)` 轮询全状态×phase；`onUnmounted` 清 timer；awaiting_input 暴露 plan 摘要 + confirm_token。
- `SyncProgressPanel.vue`：plan 摘要 + [采纳执行]/[改为显式动作]/[取消]；cancelled/stale 文案；设计令牌无硬编码。
- 三页只接线；`SymbolManage` 删 6 处 `.value`（P0）、改 3 处 getJobProgress 签名（:153/218/255）、submitJob payload temporal→action（:139/181/206）；`DataManage` 改 2 处进度签名（:487/504）+ submit payload（:405/467/549/564）；`DataIntegrity` 行级修复改轮询至终态（:171-177）；限流 PATCH + cancel 接 UI；三语词条落 718/2238/4001。

## 验收标准（可执行，按工作单元分组）
- **契约**：8 格逐格 curl——7 格合法（含 sid=auto 必填 freq、target.symbols 子集；auto-repair+dataset 落 awaiting_input、auto-repair+symbol 通常 success）、rebuild+symbol 400、minute+rebuild 400、sid=auto+dataset 400、回显真实 sid；伪造/过期 confirm_token→400 `SYNC_CONFIRM_INVALID`。
- **自动闸**：mock plan_repair→S_FULL，提交 auto-repair→awaiting_input + sync_all 零调用；lazy 同 plan→也不自动。
- **两段提交**：token 消费一次后二次→None（GETDEL）；confirm 子 job 跳过 can_auto 直接执行；原 job 落 cancelled（非 success）；token 绑原 job_id 校验一致。
- **状态机**：写 gen→置 stale→旧 gen 重投递→fence_ok=false 零写；success 后 ck 不存在；cancel 后任何写不翻转 cancelled。
- **约束/互斥**：越界段经 floor/显式/auto/lazy 全被 enforce_window 拒；共享 pg_table 的 sid A(365)/B(30)，A 写 X 日行后跑 B 清道夫→X 仍存（retain_ceiling min cutoff）；AST grep 全仓 save_bars 至无 DO NOTHING；并发同标的→围栏串行。
- **限流**：min_interval=0 不降 per-api 闸；Valkey 断→关键路径 skip+告警；provider 总闸默认生效（改 rate_limit.py:335）。
- **UI**：三页 queued/awaiting_input/cancelled/stale 全分支**用 mock 进度响应构造**（非"测试绿"）——mock awaiting_input 带 plan+token 验采纳按钮、mock cancelled/stale 验文案、mock running 验按钮 loading；SymbolManage 同步/回补可用（P0）；按钮 loading 正确；令牌无硬编码。
- **测试**：`test_v2_2_contract.py` + 必改旧测试全绿；全量 pytest 绿；守门 9/9；`npm run build` 绿。
- **文档**：逐份 grep 确认旧契约段落已重写为终态、无两真源残留。
- **部署**：staging 彩排绿 → prod 原子 flip 三证绿（server/web 同 release）；curl 逐格复验 + 三页 UI 冒烟。

## mock 方式
- 契约/状态机/两段提交：mock `submit_job`/`sync_confirm`/`r`；不连真实 Celery。
- can_auto/约束：mock `plan_repair`/`get_conn`（contextlib.nullcontext）。
- UI：本地 dev 栈 + puppeteer（web/tests 既有模式），mock 进度端点构造全状态。
- E2E：prod curl + token（按 `reference_api_access` 通道，禁明文凭据）。

## 修订记录（双盲审闭合）
- A-P0-1：删"原 job 落 success"（违反 can_transition），改落 CANCELLED（note 已确认转子 job）。
- A-P0-2：删独立 confirm 端点，统一 `POST /api/sync/jobs` + confirm_token。
- A-P0-3：补 `retain_ceiling` 接清道夫（tasks.py:2487/2532/2537）。
- B-P0 / 我独立核实：补 `tasks.py:1637` 定时派发 body 改 action。
- A-P1-4：rate_limit 接线点从 engine 移到 rate_limit.py:335-337。
- A-P1-5：save_bars 收编补 store.py:62 / tasks.py:819。
- A-P1-6：补 `SYNC_CONFIRM_INVALID` 进 error code。
- A-P1-7：8 格补 target.freq（sid=auto 必填）/ target.symbols 子集。
- A-P1-8：sync_confirm payload 补 job_id/parent_job_id 并校验。
- A-P2-9：UI 验收补 mock 构造步骤。
- B-1：定 ≤3 原则处置（一份 spec + 4 工作单元分别代码审 + 一次 flip）。
- B-3：文档范围改为逐份 grep 实证，不再照抄方案。
- B-5：测试名单按全仓 grep 重列（补 test_batch_r1/test_review_fixes/test_pool_data_collected，删 test_batch171d_b）。
- B-6 / gen 顺序：写死"过 409→incr→apply_async；409 拒绝不增 gen"。
- A 注记：lazy 自判只 169/171（62 是 _budget_ok 定义），已改正。
