# 批 237 · Paper/Live Intent 运行时

> 立项 2026-12-25（按 `flow/plan.md`「后续执行计划」② 推进）。来源＝`flow/任务/批237-事实附录.md` 实测与批235 上产方案 §3.3/§4/§6/§9；方案双盲审 A/B 全部 P0/P1 已闭合（见 `flow/审查/批237-方案双盲审{A,B}.md`）。
> 关联：批235（0232 `exec_intent` 已建）· 批236（回测同口径）· 批238（文档/界面收尾）。

## 目标

paper/live 延迟策略在信号时只落 `exec_intent`，到达 T+1 执行窗口末才按当时市场与账户事实解析量/价并执行；跨夜与进程重启可恢复，重复事件幂等，过期不补单；immediate 策略零回归。

## 现状（已实证）

见 `flow/任务/批237-事实附录.md` §1-§7：`exec_intent` 已建零消费；`Strategy.place_order` 是发单咽喉（paper 走 RiskControl+WAL+rules+adapter，live 走 `td:cmd:{aid}`）；`hub_worker` 已有 `EngineLoop.every` 钩子与 `daily-feed`/`tick-feed`；`paper_trade_log`/`signal_log`/`order_log`/`trade_log` 列集合已冻结（0232 无 basis/slice/exec_ts 列）；`GET /api/live-task/{tid}/intents` 与 intent 指标尚缺。

## 依赖（就绪）

- 批235 ✅ 已上产（release `202612250840-0b55583`，alembic `0232`）；批236 ✅ 已上产（release `202612251148-f0258a3`）：`resolve_execution_plan`、`build_exec_basis_by_day`、`BacktestIntent` 语义基线。
- `MarketSpec`/`InstrumentSpec`、`DataBus`、`paper_trade_log`、`td_exec` 命令通道均已在库；**本批不改 schema、不改 `td_exec` 命令协议**。

## 引用（设计 / 方案）

- `flow/方案/策略执行时点与多市场统一执行策略-方案-20261224.md` §2、§3.3、§4、§6、§9（批237 验收）
- `flow/任务/批237-事实附录.md` §1-§7（事实输入；不复述）

## 产出

新增 3 个生产模块 + 修改 5 个生产文件 + 新增 1 个专项测试：
1. `server/src/data_platform/exec_intent.py`（新，层1）：`exec_intent` SQL CRUD/幂等/状态机/指标查询。
2. `server/src/strategy_framework/execution_gateway.py`（新，层2）：延迟判定与写意图 / 即时直通、aware 时间归一。
3. `server/src/strategy_runner/exec_planner.py`（新，层2/3）：到期意图执行循环、paper VWAP 基准成交、live 切片限价与 `trade_log` 对账、状态推进/过期/日志/指标。
4. `server/src/strategy_framework/strategy.py`：`place_order(..., *, _exec_gateway_bypass=False)` 入口委托 gateway；SELL 截断优先读 `_bt_portfolio_provider`；`_place_order_via_cmd` 返回 `signal_id`；事件 origin 集中绑定。
5. `server/src/strategy_framework/adapters.py`：`Order.exec_audit: str = ""`，`_log_paper_fill` 将审计串拼入 `paper_trade_log.reason`（空串=零回归）。
6. `server/src/strategy_runner/main.py`：注入 gateway、paper portfolio provider、planner 上下文；`_gated_send` 在 planner 执行窗内以窗口 bar 判新鲜度。
7. `server/src/strategy_runner/hub_worker.py`：`loop.every("exec-planner", 1.0, ...)` 钩子与告警。
8. `server/src/web_api/routes/trading.py`：`GET /api/live-task/{tid}/intents`（权限与任务模式分档）。
9. `server/tests/test_exec_intent_runtime.py`：专项验收测试。

## 限定范围

只改上述文件；**明确不碰**：`execution_policy.py`、`specs.py`、`execution_rules.py`、迁移/DB schema（0232 已满足）、`td_exec/main.py` 命令协议、前端与手册（批238）。

## 接口契约

### `data_platform/exec_intent.py`（层1，仅 SQL；`get_conn` 函数内 import）

```python
def insert_intent(row: dict) -> int | None:
    # 由调用方传入 seq = SELECT count(*) FROM exec_intent
    #   WHERE task_id=%s AND source=%s AND event_ts=%s AND action=%s  + 1（持久计数，重启不归零）
    # intent_key = sha256(f"{task_id}|{source}|{event_ts}|{action}|{seq}")
    # INSERT ... ON CONFLICT (intent_key) DO NOTHING RETURNING id；重复返回 None（幂等）

def get_pending_intents(task_id: int, *, limit: int = 200) -> list[dict]:
    # status IN ('pending','executing') ORDER BY execute_after, id（不按字符串比时间；Python 侧 aware datetime 比较）

def get_intent(intent_id: int) -> dict | None: ...

def transition(intent_id: int, *, status: str,
               planned_volume: float | None = None, filled_volume: float | None = None,
               avg_fill_price: float | None = None, expire_reason: str | None = None,
               expected_states: tuple[str, ...] | None = None) -> bool:
    # 合法迁移 pending→executing→done/expired/cancelled/failed，pending→expired/done 亦可；
    # 终态不可变；写 updated_at=now()；expire_reason 应用层枚举守门（0232 无 CHECK）

def list_intents(task_id: int, *, limit: int = 100) -> list[dict]:
    # 按 created_at DESC, id DESC

def intent_metrics(task_id: int, *, now: datetime) -> dict:
    # 仅 0232 可推导字段：pending_count, oldest_pending_age_s, expired_count,
    # done_count, partial_count(done 且 filled_volume<planned_volume), failed_count
```

### `strategy_framework/execution_gateway.py`

```python
@dataclass
class ExecutionGateway:
    task_id: int
    strategy_id: str
    symbol: str
    market: str
    execution_rules: dict            # 7 键任务快照
    spec: MarketSpec | None = None
    source_default: str = "bar_1min"

    def submit(self, strategy, sig: Signal, *, price: float,
               source: str, event_ts: str, knowledge_ts: str,
               trigger_on: str | None = None, seq: int | None = None) -> int | None:
        # 1) resolve_execution_plan(market, source, knowledge_ts,
        #       exec_timing=rules["exec_timing"], exec_vwap_min=rules["exec_vwap_min"], spec=spec)
        #    ValueError → error 日志 + 拒单（fail-closed，不落意图、不以收盘价成交）
        # 2) policy=immediate → strategy.place_order(sig, _exec_gateway_bypass=True) 直通（零回归）
        # 3) deferred → insert_intent：
        #      source/event_ts/knowledge_ts/signal_ts/trigger_on/action/reason(=sig.reason)
        #      volume_explicit = sig.volume 仅当 rules["volume_type"]=="SHARES"
        #        或 getattr(sig,"_ctx_explicit",False)；其余留 None（非 SHARES 在执行窗重算）
        #      volume_type/volume/volume_pct/price_type/order_validity 规则快照
        #      exec_policy/execute_after/execute_by/vwap_minutes, status='pending'
        #    返回 intent_id；重复 key 返回 None（幂等）
```

`aware_iso(ts, tzinfo) -> str`：aware ts 转 UTC aware ISO；naive ts **按 `tzinfo` 解释**（不按 UTC，消除 `specs._to_dt` naive→UTC 8h 歧义），无法解析返回 `""`。

`Strategy.place_order(self, sig: Signal, *, _exec_gateway_bypass: bool = False) -> int | None`：入口 `gateway = getattr(self, "execution_gateway", None)`；`gateway` 存在且 `not _exec_gateway_bypass` → 调 `gateway.submit(...)`（origin 取 `self._exec_event_source/_exec_event_ts/_exec_knowledge_ts`，缺省 `source_default` + UTC now）后 return；否则既有路径。**SELL 截断**：若 `getattr(self,"_bt_portfolio_provider",None)` 存在，可卖仓取 `provider()[1]`，否则保留 `_held_volume()`（live 路径零回归）。`_place_order_via_cmd` 返回 `sig_id`（供 live 切片对账）。

事件 origin 集中绑定（不散落 hub_worker）：`Strategy.process_event` 在 `rt.apply` 前写 `_exec_event_source=event.source`、`_exec_event_ts=aware_iso(event.event_ts)`、`_exec_knowledge_ts=aware_iso(event.event_ts)`；`Strategy.emit_signal` 对 Python 回调在 `place_order` 前写 `_exec_event_source=getattr(self,"_exec_event_freq",None) or self.config.drive_freq`、`_exec_knowledge_ts=aware_iso(_last_bar["ts"])`、`_exec_event_ts=同 knowledge_ts`。回测 `_bt_place_order` 仍用其独立 `_bt_event_*` 属性，零冲突。

### `strategy_runner/exec_planner.py`

```python
def run_once(ctx: dict, *, now: datetime | None = None) -> dict:
    # now 缺省 datetime.now(timezone.utc)；单次异常不炸 EngineLoop（记 warning+告警）
```

- **paper 组合回放** `paper_portfolio(live_task_id, initial_capital, symbol, market, *, t_plus, spec=None) -> (cash, sellable)`：读 `paper_trade_log` 按 `(ts,id)` 回放，`cash = initial_capital + Σ(SELL price*volume) - Σ(BUY price*volume)`；`frozen = Σ(最近 _t_plus 个 MarketSpec.day_key 业务日内的 BUY volume)`，`sellable = max(0, ΣBUY - ΣSELL - frozen)`；`_t_plus` 取 `InstrumentSpec.t_plus` > `MARKET_EXECUTION_DEFAULTS[market]["t_plus"]`。runner 启动时注入 `strategy._bt_portfolio_provider`，使 immediate 与 deferred 数量口径同源。
- **过期与窗口就绪**：`get_pending_intents` 中按 aware `execute_by` 判定——`now > execute_by + 30s` → `expired(window_missed)` + 告警，不隔日补单；`next_vwap` 与 `next_open` 均须 `now >= max(execute_by, sessions[0][0])` 才取窗口基准（**杜绝窗口未走完时按部分窗 VWAP 前视成交**，与批236 `bar_dt < execute_by` 对齐）。
- **窗口基准**：`DataBus().get_bars` 取目标业务日 `bar_1min`（`(execute_after-1d, execute_by+1d)`，按首末业务日裁剪）与前后两日 `bar_1d`；复用 `build_exec_basis_by_day(minute_bars, plan, tzinfo=spec.tzinfo())`；`prev_close` = 前一业务日 `bar_1d.close`（一字板方向判定）。`basis="vwap"` → 窗内 VWAP；`basis="open"`/`fallback_reason="no_volume"` → 分钟 open；分钟全缺 → 目标日 `bar_1d.open` 并记 `exec_fallback=open` + 告警；`suspended`/无正价 → `expired(suspended)`；方向敏感一字板（BUY 涨停 `high==low` 且 `price>=high` / SELL 跌停且 `price<=low`，`exec_ref_close=prev_close`）→ `expired(limit_lock)`。
- **数量解析**：窗口处用 `strategy._resolve_volume(Signal(action=..., volume=0), exec_price)` 重算（`volume_explicit` 仅 SHARES 显式），回填 `planned_volume`；SHARES SELL 另截断到 `sellable`；非 SHARES/加密保 float。
- **paper 执行**：构造 `Signal`，`sig._exec_audit = f"intent_id={id} exec_ts={aware_iso(now)} basis={basis} exec_fallback={fb} signal_ts={knowledge_ts}"`；`Order.exec_audit` 透传至 `_log_paper_fill` 拼入 `paper_trade_log.reason`，无需改 schema 即可审计执行时刻与基准；`strategy.place_order(sig, _exec_gateway_bypass=True)` 走完整 RiskControl+WAL+rules+`PaperAdapter.send_order`（单次调用，无双重风控/双写）；成交后 `transition(done, filled_volume=vol, avg_fill_price=exec_price)`，拒单/失败 → `expired(risk_rejected)` 并告警。
- **live 切片**：`next_vwap` 按 `plan.slices` 在窗口各分钟点等量切片（按手数取整、余量末片），`next_open` 1 片；每片前查 `closing/frozen/stop_check` 与 `is_executable_at(now)`；每片经 `strategy.place_order(sig, _exec_gateway_bypass=True)` 投 `td:cmd`，`sig.reason` 附 `intent_id={id} slice={k}/{N}`（落到 `order["reason"]` 与 `td_exec` 共同路径）；已投 `signal_id` 列表存 Valkey `exec:intent:signals:{id}`（TTL 1 天）作**重启切片游标与对账键**；窗口结束后按 `trade_log JOIN order_log ON order_id=order_log.id WHERE signal_id=ANY(...)` 求和 `filled_volume` 与量加权 `avg_fill_price`：`>0 → done`（`<planned_volume` 记部分成交指标/日志），`=0 → expired(window_missed)`。td_exec 无单片撤单原语 ⇒ 窗口结束**停止投后续切片**，已投切片以 broker 回报为准（不假称撤单）。
- **重启恢复**：启动时 `executing` 未过期者按 `exec:intent:signals:{id}` 与 `now` 续跑（跳过已投切片）；已过期者先对账再终态化；`intent_key` 由 DB 持久计数生成，重启不吞新信号也不重复建意图。
- **门控与可观测**：planner 执行期置 `ctx["exec_planner_active"]=True`，`main.py:_gated_send` 在该标志下以窗口 bar 新鲜度代 stream bar 新鲜度（日线 paper 无持续分钟流时 BUY 不被误拒），sticky 冻结与 `closing/stop_check` 仍生效；逐意图结构化日志（不落 0232 新列）；`intent_metrics` 挂 `strategy._exec_intent_metrics` 并入 `Strategy.runtime_metrics()["execution_intents"]`、`list_task_intents` API 与 `_alert`（过期数上升/长期 pending/窗口全失败）。

### `web_api/routes/trading.py`

```python
@router.get("/api/live-task/{tid}/intents")
def list_task_intents(tid: int, limit: int = 100,
                      payload: dict = Depends(require_perm_any("paper_trade", "live_control"))):
    assert_task_perm(payload, tid, action="查看执行意图")
    return {"intents": exec_intent.list_intents(tid, limit=min(max(limit, 1), 200)),
            "metrics": exec_intent.intent_metrics(tid, now=datetime.now(timezone.utc))}
```

## 验收标准

- `cd server && pytest tests/test_exec_intent_runtime.py -q` → 全绿，覆盖：①日线信号 15:00 只落 pending 不成交；②窗口末按 VWAP/open 成交且 `paper_trade_log.reason` 含 `intent_id/exec_ts/basis/signal_ts`；③窗口未到不提前成交、无分钟数据降级 open + 告警；④停牌/一字板不成交；⑤T+1 冻结与执行窗 PERCENT/ALL_IN 数量重算；⑥重启恢复（executing 续跑/已投切片跳过）+ 同 `intent_key` 幂等、持久 seq；⑦过期 `window_missed` 无补单；⑧live 切片与 `td:cmd` 通道 + `trade_log` 对账（fake）；⑨`GET /api/live-task/{tid}/intents` 权限分档与指标；⑩immediate 零回归（不写 exec_intent）。
- `cd server && pytest tests/ -q` → 全量不回归（基线 `4155 passed / 4 skipped` + 新增）。
- `cd server && venv/bin/python -m ruff check <新增/改动文件>` → 无新增问题。
- 可执行验收证据：dev paper 日线任务用 fake clock 回放 `hub:daily` + `bar_1min` 跨 T 收盘→T+1 窗口，输出 `exec_intent` 状态迁移、`paper_trade_log` 成交明细与崩溃/重复事件幂等断言；prod API 冒烟 intents 端点。

## mock 方式

- `data_platform.exec_intent` 用内存 fake repo 或 patch `get_conn`；`exec_planner.run_once` 注入 fake `now` 与 fake `DataBus`，不依赖 dev DB。
- gateway 单测用 `MagicMock()` Strategy 记录 `place_order` 调用；权限端点测试沿用 `test_route_auth_gate.py` 模式。
