# 批200 · ctx.series 统一序列接口方案

## 1. 目标与范围

给沙箱因子提供**统一的多频率序列访问** `ctx.series(freq, n)`，让频率成为参数而不是字段名。现有 `ctx.history` / `ctx.daily_history` 保留原语义、原行为，现有因子零改。

范围：访问层统一 + 日线 PIT 语义收口 + 写侧 needs 绑定。不新增供给频率（5min/1h 等留后续批），不改暖机与预取引擎。

## 2. 设计依据

- 事实基线：`flow/任务/批200-事实附录.md`。
- 现状：驱动频次窗与日线窗是两个特例字段，新增频率只能加字段；手册需专门一节教用户区分两个窗。
- 关键事实：三条日线数据路径 PIT 语义不同，`ctx.data.get('bar_daily')` 盘中可能放行当日未完成日线（前视），`trim_daily` / `FactorCalcFacade._series` 按日期裁剪才安全。
- 引用（不复制）：`flow/方案/批197-因子能力化与预装模板-方案.md`（ctx.data 门面）、`flow/方案/批199-因子受控计算能力-方案.md`（ctx.calc 白名单与写侧 AST 绑定）、`docs/manual/06-因子与策略编程手册.md` §3/§4（用户视角）、`docs/architecture/A03-数据供给总线设计.md`（多频率供给理想态）。

## 3. 三问

1. **真源层**：序列数据的真源在供给层（`FactorDataStore` 预取 + runner 暖机）；PIT 裁剪真源在 `FactorCalcFacade._series` / `trim_daily`；访问层只做投影。
2. **全部消费者**：见事实附录 §2——`build_bar_ctx` 5 个调用点、两处 strategies 传参、试算端点、DSL `_series`、两个参考类。本批只**叠加** `ctx.series`，不改这些调用点。
3. **既有机制**：`FactorCalcFacade` 已有 `_set_current_bar` / `_series` / `_cached` / 审计 tag，是 `ctx.series` 的天然宿主；写侧绑定复用 `_calc_needs` 的 AST 模式；**不新建**平行机制。

## 4. 契约

### 4.1 API

```python
ctx.series(freq: str, n: int, *, field: str = "close", scope: str = "self") -> list[float]
```

| 参数 | 约束 |
|---|---|
| `freq` | 字面量白名单：`"drive"`（当前驱动频次）、`"1d"`（日线）；别名 `"bar_minute"` / `"bar_daily"` 接受并归一 |
| `n` | 字面量整数 `2..5000`（与 `_MAX_ROWS` 对齐） |
| `field` | 字面量白名单 `close/high/low/open/volume` |
| `scope` | 字面量白名单 `self/underlying` |

返回纯 `list[float]`，时间升序，**末项为当前 bar 值**（`scope=self` 合成行；`underlying` 无合成行）。数据不足、`bar_ts` 缺失、参数非法 → 抛 `SeriesUnavailable`（`CalcUnavailable` 子类），不返回 `0` / `None`。

语义差异（必须写进手册）：`ctx.history` 是**纯历史窗**（不含当前 bar）；`ctx.series(...)` 是**含当前值的计算窗**（与 `ctx.sma` / `ctx.calc` 一致）。两者互补，不互相替代。

### 4.2 PIT 语义（硬约束）

- `freq="1d"`：严格日界沿 `_date_of(ts) < bar_date`，当日行不可见；`scope=self` 附当前 bar 合成行。复用 `FactorCalcFacade._series`，**不得**复用 `FactorDataStore.get` 的时间戳裁剪。
- `freq="drive"`：取 `ctx.history` 已裁剪的驱动频次窗末 `n-1` 根，附当前 bar 合成行。
- `scope="underlying"`：严格日界沿，无当前合成行。
- 实现宿主：`FactorCalcFacade.series(...)`；`BarContext.series` 委托给 `calc`，`calc is None` 时用本地 `_history` / `daily_history` + `ctx` 标量回退合成（保证试算等不注入 calc 的调用点可用）。

### 4.3 写侧 needs 绑定

- AST 扫描 `ctx.series(...)`：`freq` / `n` / `field` / `scope` 必须是字面量；别名赋值与间接引用拒写（复用 `_calc_needs` 的 `unparse` 计数校验）。
- 映射：`drive` → `needs.bar_minute`，`1d` → `needs.bar_daily`，`scope=underlying` → `needs.static_list`。
- n 取表达式内最大值并入对应 needs（取 max），注册与加载两侧都校验；错误码 `SERIES_NEEDS_MISMATCH`。
- 错误路径：注册期 `ValueError` → 路由 400；加载期跳过坏行并 warning（与 `CALC_NEEDS_MISMATCH` 同路径）。

### 4.4 缓存与审计

- 缓存键 `(consumer, bar_ts, freq, n, field, scope)`，复用 `FactorCalcFacade._cached`；同 bar 同调用只算一次。
- 审计 `consumer_tag=f"factor:{name}"`，与 `ctx.calc` 共用通道，不新建告警规则。

## 5. 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | 纯门面叠加，无 DB 迁移、无双写；needs 词表不变（freq 映射到现有 kind） |
| 写入路径 | 注册/加载两侧 AST 绑定；失败留痕（400 / 启动期 warning + 跳过） |
| 读取展示 | 手册 06 §3/§4 增 `ctx.series` 用法与「含当前值 vs 纯历史」差异；`server/docs` 镜像同步；无前端改动 |
| 可观测 | `SeriesUnavailable` warning（带 tag + 参数摘要）；无新告警规则、无新 runbook |
| 测试 | 行为断言：日线 PIT（盘中当日行不可见）、drive 当前合成、underlying 无合成、窗口绑定拒写、别名拒写、缓存隔离、calc=None 回退、非 degraded 抛错不填 0 |
| 文档 | 设计真源本方案；事实附录；手册终态更新；不写历史沿革 |

## 6. 验收证据（上产前必须可执行）

```bash
# ① 日线 PIT 收口：当日 00:00 日线行在盘中 bar_ts=10:30 时不可见
cd server && ./venv/bin/python - <<'PY'
from datetime import datetime
from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import build_bar_ctx
rows = [{"ts": datetime(2024,1,1), "close": 100.0}]
rows.append({"ts": datetime(2024,1,2,0,0), "close": 999.0})  # 当日未完成日线
store = FactorDataStore(own_daily=rows, bar_ts=datetime(2024,1,2,10,30))
ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [], data=store)
assert 999.0 not in ctx.series("1d", 2, field="close")   # 当日行被剔除，末项=101.0 当前合成
PY

# ② 写侧窗口绑定：needs.bar_daily=20 配 ctx.series('1d', 100) 必须拒写
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import register_custom_factor
try:
    register_custom_factor("__b200_bad", "trend",
        "def compute(ctx):\n    return ctx.series('1d', 100)[-1]\n",
        needs={"bar_daily": 20})
except ValueError as e:
    assert "SERIES_NEEDS_MISMATCH" in str(e)
else:
    raise AssertionError("写侧未拒绝超窗调用")
PY
```

全量 pytest 绿只作为回归基线，**不作为完成证据**。

## 7. 边界与不做

- 不新增 `5m` / `15m` / `1h` 供给与 DataKind token；统一接口先支持现有两种频率，后续加频率只动供给层。
- 不删除 `ctx.history` / `ctx.daily_history`，不改其行为。
- 不修 `ctx.data.get('bar_daily')` 的时间戳 PIT（已知风险，另案）；本批只是让 `ctx.series` 不依赖它。
- 不改暖机、预取、needs 词表、DSL 引擎。
- 上产为纯代码批（无迁移）；按部署窗走 staging 彩排 + 回滚演练 + prod。
