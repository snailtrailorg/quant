# 批200 · ctx.series 统一序列接口方案

## 1. 目标与范围

建立**单一数据源 + 单一访问接口 + 单一频率词表**：

- 序列数据只有 `ctx.series(freq, n)` 一个读取入口；`ctx.history` / `ctx.daily_history` 两个字段删除。
- needs 声明的频率 token 与 series 的 freq token 是同一套：`bar_minute` ↔ `bar_minute`，`bar_daily` ↔ `bar_daily`。声明什么频率就供给什么频率，读取什么频率。
- 没有动态别名，没有第二套频率词表，没有同频率的两个字段名。

范围：访问层与供给层单源化、存量因子代码迁移。不新增供给频率（5min/1h 留后续批），不改 DSL 引擎。

## 2. 设计依据

- 事实基线：`flow/任务/批200-事实附录.md`。
- 双审结论：`flow/审查/批200-方案双盲审-同判综合.md`（P0 3 项、P1 8 项全处置）。
- 引用（不复制）：`flow/方案/批197-因子能力化与预装模板-方案.md`、`flow/方案/批199-因子受控计算能力-方案.md`（写侧 AST 绑定）、`docs/manual/06-因子与策略编程手册.md` §4.3/§4.7/§8、`docs/architecture/A03-数据供给总线设计.md`。

## 3. 三问

1. **真源层**：序列数据真源在 `FactorDataStore`；PIT 裁剪真源是严格日界沿规则；频率词表真源是 `DATA_KINDS` 中已供给的 `bar_minute`/`bar_daily`。访问层只做投影。
2. **全部消费者**：`build_bar_ctx` 5 调用点、`strategy.py` 2 传参、2 处 strategies 传参、试算端点、DSL `_series`、2 个参考类、存量 Web 因子代码、手册与镜像。全部收口到 `ctx.series`。
3. **既有机制**：复用 `FactorCalcFacade` 的 `_set_current_bar` / `_series` / `_cached` / 审计 tag；复用 `_calc_needs` 的 AST 字面量校验手法。新建 `ctx.series` 专用 scanner（因 `_calc_needs` 只认 4 个 calc 函数）。

## 4. 契约

### 4.1 API

```python
ctx.series(freq: str, n: int, *, field: str = "close", scope: str = "self") -> list[float]
```

| 参数 | 约束 |
|---|---|
| `freq` | 字面量白名单：`"bar_minute"`、`"bar_daily"`。无动态别名；`bar_minute` 钉死 `1min` 单源 |
| `n` | 字面量整数 `2..5000`（`_MAX_ROWS`） |
| `field` | 字面量白名单 `close/high/low/open/volume` |
| `scope` | 字面量白名单 `self/underlying` |

**语义（全局唯一）**：返回**纯历史窗**（不含当前 bar），时间升序。当前 bar 值一律走 `ctx.close/high/low/open_/volume` 标量。`ctx.calc` 内部合成的当前行是滚动统计的数学语义，与序列读取各司其职，手册分别说明。

数据不足、`bar_ts` 缺失、参数非法 → 抛 `SeriesUnavailable`（`CalcUnavailable` 子类），不返回 `0` / `None`。

### 4.2 needs ↔ series 一一对应

- `needs={"bar_minute": N}` → 暖机 N 根分钟 → `ctx.series("bar_minute", k<=N)` 可用。
- `needs={"bar_daily": N}` → 预取 N 根日线 → `ctx.series("bar_daily", k<=N)` 可用。
- `scope=underlying` → 额外需 `needs.static_list`，且 `needs.bar_daily >= n+1`（预取 n+1 覆盖当日行剔除）。
- 写侧 scanner 保证代码里的 freq / n 必须被 needs 覆盖；读取侧不再做第二套频率推断。

### 4.3 单一数据源与 PIT

- `FactorDataStore` 增加分钟序列槽；`build_bar_ctx` 把分钟窗与日线窗全部写入 store 并注入 `bar_ts` / 当前 bar。
- `ctx.series` 只从 store 取数；所有调用点（含 `calc=None` 回退）走同一裁剪逻辑。
- 日线 PIT：严格日界沿 `_date_of(ts) < bar_date`，当日行不可见；**不复用** `FactorDataStore.get('bar_daily')` 的时间戳裁剪。
- 分钟序列：取 store 内已暖机裁剪的分钟窗末 n 根，不含当前 bar。

### 4.4 存量因子迁移（破坏性变更的兼容路径）

- 新增 alembic 迁移：扫描 `factor_def.code`，把 `ctx.history` → `ctx.series("bar_minute", N)`、`ctx.daily_history` → `ctx.series("bar_daily", N)`。
- N 的来源：该行 `needs.bar_minute` / `needs.bar_daily`；为 0 时用 `WARMUP_BASELINE`（100）。
- 迁移只改引用名与参数，**不改语义**（series 返回纯历史窗，与原字段一致）；迁移前后同因子同 bar 输出值必须相等，用 scratch schema 真跑 upgrade→downgrade→upgrade 验证。
- 迁移发布后，代码层删除 `BarContext.history` / `BarContext.daily_history` 属性与 `_history` / `daily_history` 字段；源码参考类与 DSL `_series` 同步改调 `ctx.series`。
- 一个发布周期内完成：迁移随 release 执行，代码同批删除两属性；无双字段并存期。

### 4.5 写侧 needs 绑定

- 新建 `_series_needs(code)`：AST 扫描 `ctx.series(...)`，经 `ast.walk` 取 `Subscript.value` 内层 Call 覆盖 `[-1]`；`freq/n/field/scope` 支持位置与关键字两种字面量提取；别名赋值与间接引用用 `unparse` 计数校验拒写。
- n 取表达式内最大值并入对应 needs（取 max）；注册与加载两侧都校验；错误码 `SERIES_NEEDS_MISMATCH`。
- 校验端点（因子保存、试算）接同一 scanner；错误路径：注册期 `ValueError` → 路由 400；加载期跳过坏行并 warning；试算期显式报错，不静默返回 `None`。

### 4.6 缓存与审计

- 复用 `FactorCalcFacade._cached`，`func=f"series:{freq}"` 承载频率，`fields=(field,)`，`window=n`，`lag=0`；consumer 不入键（纯数据不跨因子串值），只在审计 tag。
- 审计 `consumer_tag=f"factor:{name}"`，与 `ctx.calc` 共用通道。

## 5. 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | alembic 迁移改写存量 `factor_def.code`；scratch roundtrip 验证语义不变；needs 词表不变 |
| 写入路径 | 注册/加载/试算三入口同调 `_series_needs`；失败留痕（400 / warning+跳过 / 显式报错） |
| 读取展示 | 手册 06 共 8 处终态更新 + `server/docs` 镜像；删除两窗相关表述，无前端改动 |
| 可观测 | `SeriesUnavailable` warning（tag + 参数摘要）；无新告警规则、无新 runbook |
| 测试 | 行为断言：日线 PIT、calc=None 回退 PIT、分钟不含当前、underlying n 根可用、窗口绑定拒写（位置+关键字）、别名拒写、缓存不串频、迁移前后等价、试算显式报错 |
| 文档 | 设计真源本方案；事实附录；同判综合；手册终态；不写历史沿革 |

**实施文件清单（11 个）**：`factor.py`（series API + scanner + 删两属性）、`data_platform/factor_data.py`（store 分钟槽）、`data_platform/factor_calc.py`（series + 缓存）、`strategy_framework/strategy.py`（供给收口）、2×`strategies/*.py`、`web_api/routes/strategy.py`（试算接 needs）、`migrations/versions/0200_*`（存量代码迁移）、`docs/manual/06-*`（+镜像）、`tests/test_b200_*`（专项）。

## 6. 验收证据（上产前必须可执行）

```bash
# ① 日线 PIT：盘中当日 00:00 日线行不可见，只返回昨日完整日
cd server && ./venv/bin/python - <<'PY'
from datetime import datetime
from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import build_bar_ctx
rows = [{"ts": datetime(2024,1,1), "close": 100.0},
        {"ts": datetime(2024,1,2,0,0), "close": 999.0}]
store = FactorDataStore(own_daily=rows, bar_ts=datetime(2024,1,2,10,30))
ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [], data=store)
assert ctx.series("bar_daily", 2) == [100.0]
PY

# ② 写侧窗口绑定：关键字形式 + 下标形式必须拒写
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import register_custom_factor
try:
    register_custom_factor("__b200_bad", "trend",
        "def compute(ctx):\n    return ctx.series(freq='bar_daily', n=100)[-1]\n",
        needs={"bar_daily": 20})
except ValueError as e:
    assert "SERIES_NEEDS_MISMATCH" in str(e)
else:
    raise AssertionError("写侧未拒绝超窗调用")
PY

# ③ calc=None 回退路径 PIT：daily_n=0 透传时仍须裁当日行
cd server && ./venv/bin/python - <<'PY'
from datetime import datetime
from src.strategy_framework.factor import build_bar_ctx
rows = [{"ts": datetime(2024,1,1), "close": 100.0},
        {"ts": datetime(2024,1,2,0,0), "close": 999.0}]
ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                    daily_history=rows)
assert ctx.series("bar_daily", 2) == [100.0]
PY

# ④ 迁移语义等价：scratch upgrade 前后同因子同 bar 输出一致（roundtrip）
```

全量 pytest 绿只作为回归基线，**不作为完成证据**。

## 7. 边界与不做

- 删除 `ctx.history` / `ctx.daily_history` 两个名字；存量代码由迁移改写，无双字段并存期。
- 不新增 `5m` / `15m` / `1h` 供给与 DataKind token；加频率留后续批，届时只动供给层与词表。
- 不修 `ctx.data.get('bar_daily')` 的时间戳 PIT（另案）；`ctx.series` 不依赖它。
- 不改暖机、needs 词表、DSL 引擎。
- 上产含迁移：按破坏性迁移两步走规则，scratch 真跑 upgrade→downgrade→upgrade，staging 彩排 + 真回滚演练 + prod。
