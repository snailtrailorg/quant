# 批200 · ctx.series 统一序列接口方案

## 1. 目标与范围

建立单一数据源、单一访问接口、单一频率词表：删除 `ctx.history` / `ctx.daily_history`，统一为 `ctx.series(freq, n)`；needs 声明的频率 token 与 series 的 freq token 一一对应。

范围：访问层与供给层单源化、存量因子代码迁移、上产原子窗。不新增供给频率（5min/1h 留后续批），不改 DSL 白名单语法，不改 needs 词表。

## 2. 设计依据

- 事实基线：`flow/任务/批200-事实附录.md`。
- 两轮审查：`flow/审查/批200-方案双盲审-*` 与 `flow/审查/批200-方案复审-*`，P0 全量处置见 `flow/审查/批200-方案复审-同判综合.md`。
- 引用（不复制）：`flow/方案/批197-因子能力化与预装模板-方案.md`、`flow/方案/批199-因子受控计算能力-方案.md`、`flow/方案/批198-剩余预置因子迁移-方案.md`（破坏性迁移先例）、`docs/architecture/A06-部署管道架构.md` §5/§9（阶段顺序与炸半径）、`docs/manual/06-因子与策略编程手册.md`。

## 3. 三问

1. **真源层**：序列数据真源在 `FactorDataStore`；PIT 裁剪真源是严格日界沿；频率词表真源是 `DATA_KINDS` 中已供给的 `bar_minute` / `bar_daily`。
2. **全部消费者**：`build_bar_ctx` 5 调用点、`strategy.py` 2 传参、2 处 strategies 传参、试算端点、DSL `_series`、`ctx.sma`、2 个参考类、存量 Web 因子代码、backtest.py 注入、runner 暖机、hub_worker、手册与镜像、既有测试分母。全部收口到 `ctx.series`。
3. **既有机制**：复用 `FactorCalcFacade` 的 `_cached` / 审计 tag / `_set_current_bar`；复用 `_calc_needs` 的 AST 手法。新建不含当前行的裁剪函数与 `ctx.series` 专用 scanner。

## 4. 契约

### 4.1 API

```python
ctx.series(freq: str, n: int, *, field: str | None = None, scope: str = "self") -> list[dict]
```

| 参数 | 约束 |
|---|---|
| `freq` | 字面量 token `bar_minute` / `bar_daily`，或显式数据字段 `ctx.drive_freq`（来自策略配置的驱动频率，按标的/市场可不同）。框架不猜频率 |
| `n` | 字面量整数 `2..5000` |
| `field` | 仅关键字；`None` 返回完整 bar dict，`close/high/low/open/volume` 时返回 `{"<field>": float}` 列表 |
| `scope` | 仅关键字；`self` / `underlying` |

**返回 `list[dict]`**（与存量 `ctx.history` 同形态），保证 `[h.get("close",0) for h in ctx.series(...)[-n:]]` 这类存量消费形态迁移后不变。纯历史窗（不含当前 bar）；当前值走 `ctx.close` 等标量。`ctx.calc` 含当前合成行是滚动统计的数学语义，手册用对照表说清。

不足窗返回**可用行**（与 `ctx.sma` 降级、`RSI len<2→50`、`crypto HOLD` 一致，不抛错）；完全没有供给（store 无该槽数据、`bar_ts` 缺失）、参数非法 → `SeriesUnavailable`（`CalcUnavailable` 子类），不填 0。

### 4.2 needs ↔ series 一一对应

- **驱动数据（天然存在，无额外 needs）**：`ctx.series(ctx.drive_freq, n)` 读策略配置的驱动频率窗，替代 `ctx.history`，逐值保持原行为。

**配置落点（钉死，单一真源）**：`strategy_config` 新增列 `drive_freq varchar(16) NOT NULL DEFAULT 'bar_minute'`，token 仅 `bar_minute` / `bar_daily`；按标的差异化用 `symbol_params.drive_freq` 覆盖（无覆盖取策略列）。0200 迁移 `ADD COLUMN ... NOT NULL DEFAULT 'bar_minute'` 回填存量（存量回测行为变化须在验收中单列，显式配置 `bar_daily` 即等价）。**逐标的解析点**：每次构造 ctx 取 `symbol_params.get(symbol, {}).get("drive_freq") ?? config.drive_freq` 传 `build_bar_ctx(drive_freq=...)`；`Strategy._drive_freq` 仅作缺省，多标的循环必须逐标的覆盖，§6 加多标的覆盖断言。
**配置链（缺一不可，清单逐项覆盖）**：`web_api/models.py` 请求体增字段 → `web_api/routes/strategy.py` 三处 SQL（SELECT/INSERT/UPDATE）→ `strategy_framework/strategy.py` 的 `StrategyConfig` / `Strategy`（构造读 config 写 `self._drive_freq`）→ `StrategyContext._update`（`strategy.py:774`）与基类 `on_bar`（`:258`）**两处** `build_bar_ctx` 均注入 → `PythonStrategy.on_bar`（`:875`）透传 → `strategy_runner/main.py:472` 实盘快照读写 → `trading.py` 快照字段 → `scheduler/tasks.py` 回测 SELECT 与 DataRequest kind/freq 选择（不再硬钉 bar_daily）→ `web/src/views/Strategy.vue` 频率选择器。
**回测/实盘/试算同配置**：三路径都读同一 `drive_freq`，从根上消除语义漂移；试算按请求频率映射（1D→bar_daily、1min→bar_minute、5min→拒），并显式标注「按请求频率预览」，UI 提示与配置频率可能不同。n 受驱动窗上限 `WARMUP_CAP=5000` 约束。
- **跨频率数据（须声明 needs）**：`needs={"bar_daily":N}` → 预取 N 根日线 → `series("bar_daily", k<=N)` 可用；`needs={"bar_minute":N}` → 暖机 N 根分钟 → `series("bar_minute", k<=N)` 可用。这替代 `ctx.daily_history`。
- `scope=underlying` → 额外需 `needs.static_list`，且 `needs.bar_daily >= n+1`（预取 n+1 覆盖当日行剔除）。
- `ctx.sma(n)` 是平台内部函数，n 为运行时参数：读 `series(ctx.drive_freq, 声明窗)` 后按 n 截取，保持现有「不足窗时降级返回已有均值」语义（不抛错、不静默 0.0），写侧校验 `params.n <= needs` 对应窗。
- DSL 窗口函数是平台内部逻辑：`_series` 改为 `series(freq, N-1)` 投影为 `list[float]` 后 `+ [当前值]`，保证 `sum(w)/len(w)` 等消费形态不变；N 按各函数实际回溯上界取（EMA=2n，其余=n）+1，写侧按该上界绑 needs。DSL code 不含 `ctx.history`，不在存量迁移范围。

### 4.3 单一数据源与 PIT

- `strategy_config` 增 `drive_freq` 字段（token `bar_minute` / `bar_daily`，按标的可不同）；`Strategy._drive_freq` 由配置初始化。`build_bar_ctx` 新增显式参数 `drive_freq: str`，调用方按 §4.2 解析点逐标的传 `symbol_params.drive_freq ?? config.drive_freq`（试算传请求频率映射后的 token）；`strategy._drive_freq` 仅作缺省，禁止在循环里复用策略级单值。该值写入 `ctx.drive_freq`，是驱动数据频率的唯一真源。
- `FactorDataStore` 增分钟槽；`build_bar_ctx` 把分钟窗、日线窗全部写入 store，注入 `bar_ts` / 当前 bar；`data=None` 时新建 store；`data` 已带 own_daily 且又传 `daily_history` 时以显式 `daily_history` 为准。
- **双槽隔离（运行时可判别）**：`ctx.drive_freq` 是专用 token 类型（与字符串字面量可区分，如 `DriveFreqToken`），`series()` 据此选槽；字面量永远选跨频槽。`_history_series(store, freq, n, field, scope, *, slot)` 增 `slot` 形参（`drive` / `cross`），驱动槽读 on_bar 传入的 history，跨频槽读 needs 预取数据。即使 freq 字符串同为 `bar_daily`，同 bar 同 n 两路各读各槽，不串值，验收以精确断言钉住。
- **日界沿裁剪仅用于 `bar_daily`**（当日行不可见）；`bar_minute` 取已暖机裁剪的过去窗，盘中分钟行可见。不含当前合成行；calc 内部的 `_series`（含当前行）仅供 `ctx.calc` 使用，两者不混用。
- 分钟序列取 store 内已暖机裁剪的分钟窗末 n 根；所有调用点（含 `calc=None` 回退）走同一裁剪。

### 4.4 存量因子迁移（0200）

- **按字段语义映射**（AST 定位 Attribute 节点，排除字符串与注释）：
  - `ctx.history` → `ctx.series(ctx.drive_freq, N)`（驱动数据，语义逐值等价，不绑额外 needs）
  - `ctx.daily_history` → `ctx.series("bar_daily", N)`（跨频率日线，须已有 `needs.bar_daily`；无声明则显式报错人工改写，不静默补 needs）。
- **N 来源**：`N = max(WARMUP_BASELINE, coalesce((needs->>'bar_minute' or 'bar_daily')::int, needs_history, 0))`；迁移同步把 N 写回该行 needs 对应键，保持 needs_history 一致。
- **只读模板**：0197 有 BEFORE UPDATE 守卫；迁移两端显式 `SET LOCAL quant.allow_template_write='on'` + `RESET`，覆盖 rsi 等只读模板行。
- **备份表**：建 `factor_code_backup_0200(name, code, needs, needs_history, revision)`，upgrade 前逐字存原文；downgrade 按 name 逐字回填，scratch 断言 downgrade 后 code 与原文完全相等。
- **等价验收**：迁移前后同因子同 bar 输出逐值相等（含日线驱动回测因子），不相等即迁移失败。
- 代码层同批删除 `BarContext.history` / `daily_history` 属性与 `_history` / `daily_history` 字段；`ctx.sma`、DSL `_series`、参考类、试算、runner、hub_worker、backtest 同步改调。

### 4.5 写侧 needs 绑定

- 新建 `_series_needs(code)`：AST 扫描 `ctx.series(...)`，经 `ast.walk` 取 `Subscript.value` 内层 Call 覆盖 `[-1]`；`freq/n` 支持位置或关键字字面量，`field/scope` 仅关键字（位置写法拒写）；`freq=ctx.drive_freq` 识别为驱动数据路径，不绑额外 needs、只校验 n 上限；别名赋值与间接引用用 `unparse` 计数校验拒写。
- n 取 max 并入对应 needs；`scope=underlying` 按 `max(n)+1` 绑 `needs.bar_daily`；错误码 `SERIES_NEEDS_MISMATCH`。
- 注册、加载、试算三入口同调。试算用 `_series_needs(code)` 直接取 needs，python/DSL 两分支均取 `n=max(请求n, N)`（N 由 scanner 得出），请求 freq 映射 1D→bar_daily / 1min→bar_minute / 5min→拒，并注入 `drive_freq`；不静默返回 `None`。

### 4.6 缓存与审计

- 复用 `_cached`，`func=f"series:{freq}:{slot}"` 承载频率与槽位（驱动槽/跨频槽不串值），`fields=(field or "*",)`，`window=n`，`lag=0`；consumer 不入键，只在审计 tag。
- series 返回 `list[dict]` 为可变对象：缓存命中返回副本，或每次构造新列表，杜绝调用方原地修改污染后续读。bar 序号 / store 数据版本纳入键，避免同 bar_ts 增量刷新后复用旧列表。
- 审计 `consumer_tag=f"factor:{name}"`，与 `ctx.calc` 共用通道。

### 4.7 上产与回滚（原子窗）

- release 阶段顺序为「阶段 5 alembic upgrade → 阶段 6 flip」；本批迁移与代码删除同批，依赖该顺序。
- rollback.yml 不含 alembic downgrade；上产时启用 `auto_rollback_disabled`，回滚走 198a 提供的受控 downgrade 通道显式执行 downgrade 到 **0198**（wrapper 白名单加 `0198`，因 0200 的 down_revision=0198；`downgrade 0200` 在 head 是空操作，撤不掉），避免「新 code + 旧代码」混合态。白名单改动须 michael 两机重装位 + staging 真演练。
- 离线原子窗顺序钉死：**停服 → downgrade 0198（如需回滚）→ 翻链旧 release → 起服**；禁止先翻链后 downgrade（旧代码读到含 series 的新 code → 因子全失效）。窗内用 `verify_factor_templates(strict=True)` + 全量 `factor_def` 加载探针验证注册表全部加载成功（迁移行无跳过）；`auto_rollback_disabled` 由 release.yml 自动置位，离线窗脚本落 `deploy/scripts/` 并纳入 staging 演练。0200 首行须完整声明 `phase=offline-atomic` 等字段，双盲审后入 `migration_policy.py` 名单；release 带 `allow_contract` / `contract_reason` / `auto_rollback_disabled`。

## 5. 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | alembic 0200（factor_code 改写 + strategy_config.drive_freq 列 + 备份表）；GUC 覆盖只读模板；needs 写回；scratch roundtrip 逐字相等 + 输出等价 |
| 写入路径 | 注册/加载/试算三入口同调 `_series_needs`；失败留痕（400 / warning+跳过 / 显式报错） |
| 读取展示 | 手册 01/02/06 按 grep 全量终态更新 + 镜像；补 series/calc 对照表；前端 `Factors.vue` DEFAULT_CODE 改 `series(ctx.drive_freq,n-1)` 并保留推导式，`Strategy.vue` 增频率选择器与幽灵 API 终态；dist 随 release 构建并在验收 pin |
| 可观测 | `SeriesUnavailable` warning（tag + 参数摘要）；迁移失败响亮中止；无新告警规则 |
| 测试 | 行为断言：日线 PIT、分钟盘中可见、calc=None 回退 PIT、drive_freq 来自策略配置且回测/实盘同配置逐值等价、驱动槽与跨频槽隔离（同 freq 不串）、underlying n+1 可用、list[dict] 消费形态等价、sma 降级路径等价、DSL mean/std/ema/rsi 逐值等价（EMA 按 2n）、空窗降级路径（RSI len<2 返回 50、crypto HOLD）等价、窗口绑定拒写（位置+关键字）、别名拒写、缓存不串频、迁移 roundtrip、试算 freq 映射（1D→bar_daily/1min→bar_minute/5min→拒）与 n 上限、离线窗与回滚演练 |
| 文档 | 设计真源本方案；事实附录；复审同判综合；手册终态；不写历史沿革 |

**策略配置迁移并入 0200**：同一迁移内完成 `ADD COLUMN strategy_config.drive_freq ... DEFAULT bar_minute` 与 `factor_def.code` 改写，scratch 往返同时验证配置回填与代码逐字恢复。

**实施文件清单（30+ 个，按三问 grep 名单核对）**：`factor.py`、`data_platform/factor_data.py`、`data_platform/factor_calc.py`、`data_platform/factor_store.py`、`strategy_framework/strategy.py`、`strategies/convertible_doublelow.py`、`strategies/crypto_cta_trend.py`、`web_api/models.py`、`web_api/routes/strategy.py`（三处 SQL + 试算）、`scheduler/tasks.py`、`server/src/strategy_framework/trading.py`、`backtest.py`、`strategy_runner/main.py`、`strategy_runner/hub_worker.py`、`migrations/versions/0200_*`、`data_platform/migration_policy.py`、`deploy/wrappers/quant-alembic-wrapper`（白名单加 0198，现仅 0197）、`deploy/playbooks/rollback-tasks.yml`、`docs/architecture/A06-部署管道架构.md`、`docs/manual/01-因子.md`、`docs/manual/02-策略.md`、`docs/manual/06-*`（均 +镜像，含幽灵 API `get_history` 终态处置）、`web/src/views/Factors.vue`（DEFAULT_CODE）、`web/src/views/Strategy.vue`（幽灵 API）、`deploy/scripts/`（离线停服窗脚本）、`tests/test_b200_*`、`tests/test_batch119_ctx_supply.py`、`tests/test_custom_factor.py`。

## 6. 验收证据（上产前必须可执行）

```bash
# ① 日线 PIT + list[dict] 形态
cd server && ./venv/bin/python - <<'PY'
from datetime import datetime
from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import build_bar_ctx
rows = [{"ts": datetime(2024,1,1), "close": 100.0},
        {"ts": datetime(2024,1,2,0,0), "close": 999.0}]
store = FactorDataStore(own_daily=rows, bar_ts=datetime(2024,1,2,10,30))
ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                    drive_freq="bar_daily", data=store)
out = ctx.series("bar_daily", 2)
assert out == [{"ts": datetime(2024,1,1), "close": 100.0}]   # 精确断言
PY

# ② 写侧绑定（关键字 + 下标）
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import register_custom_factor
try:
    register_custom_factor("__b200_bad", "trend",
        "def compute(ctx):\n    return ctx.series(freq='bar_daily', n=100)[-1].get('close',0)\n",
        needs={"bar_daily": 20})
except ValueError as e:
    assert "SERIES_NEEDS_MISMATCH" in str(e)
else:
    raise AssertionError("写侧未拒绝超窗调用")
PY

# ③ calc=None 回退 PIT（显式注入 store）
cd server && ./venv/bin/python - <<'PY'
from datetime import datetime
from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import build_bar_ctx
rows = [{"ts": datetime(2024,1,1), "close": 100.0},
        {"ts": datetime(2024,1,2,0,0), "close": 999.0}]
store = FactorDataStore(own_daily=rows, bar_ts=datetime(2024,1,2,10,30))
ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                    drive_freq="bar_daily", data=store)
assert ctx.series("bar_daily", 2)[0]["close"] == 100.0
PY

# ④ drive_freq 显式注入：回测/实盘同因子读各自驱动数据，逐值等价
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import build_bar_ctx
rows_day = [{"ts": "2024-01-02", "close": 100.0}]
rows_min = [{"ts": "2024-01-02 09:31", "close": 100.0}]
# 同一策略配置 drive_freq=bar_daily，回测与实盘读同一配置
bt = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"}, [],
                   drive_freq="bar_daily", history=rows_day)
live = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"}, [],
                     drive_freq="bar_daily", history=rows_day)
assert bt.drive_freq.value == live.drive_freq.value == "bar_daily"   # 专用 token 的 .value
assert bt.series(bt.drive_freq, 2) == live.series(live.drive_freq, 2)  # 零语义漂移
# 双槽隔离：同 freq 字符串、同 n，两路各读各槽
cross = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"}, [],
                      drive_freq="bar_daily", data=FactorDataStore(
                          own_daily=[{"ts": "2024-01-01", "close": 888.0}],
                          bar_ts="2024-01-02 15:00"))
assert bt.series(bt.drive_freq, 2)[0]["close"] == 100.0   # 驱动槽
assert cross.series("bar_daily", 2)[0]["close"] == 888.0  # 跨频槽，不串值
# 分钟驱动盘中分钟行可见（日界沿只用于日线）
min_ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 09:32"}, [],
                        drive_freq="bar_minute", history=rows_min)
assert min_ctx.series("bar_minute", 2)[0]["close"] == 100.0

# 真实调用链：StrategyConfig → Strategy.on_bar → ctx.drive_freq（非手搭 ctx）
from unittest.mock import MagicMock
from src.strategy_framework.strategy import Strategy, StrategyConfig
from src.strategy_framework.adapters import XTPAdapter
cfg = StrategyConfig(id="b200", name="drive chain", type="astock_analysis",
                     symbol="600000.XSHG", adapter="xtp", enabled=True,
                     factors=[], aggregator={}, params={"drive_freq": "bar_daily"})
st = Strategy.from_config(cfg, MagicMock(spec=XTPAdapter))
st.on_bar({"close": 101.0, "ts": "2024-01-02 15:00"}, [])
assert st._bar_ctx.drive_freq.value == "bar_daily"
# 多标的覆盖：symbol_params.drive_freq 优先于策略级
assert st._resolve_drive_freq("600000.XSHG", {"600000.XSHG": {"drive_freq": "bar_minute"}}) == "bar_minute"
# 多标的循环后实际 ctx.drive_freq 覆盖（非仅 helper 返回值）
st.on_bar_for_symbol("600000.XSHG", {"close": 101.0, "ts": "2024-01-02 15:00"},
                     {"600000.XSHG": {"drive_freq": "bar_minute"}})
assert st._bar_ctx.drive_freq.value == "bar_minute"
PY

# ④c 实盘快照 / 回测 SELECT 探针（真实路径，非手搭 ctx）
cd server && ./venv/bin/python - <<'PY'
from src.strategy_runner.main import _build_live_snapshot   # 快照写入点
snap = _build_live_snapshot(config, drive_freq="bar_minute")
assert snap["drive_freq"] == "bar_minute"                  # 写
restored = _restore_drive_freq(snap)                       # 读
assert restored == "bar_minute"
# scheduler 回测：按 drive_freq 选 DataRequest kind/freq，不硬钉 bar_daily
from src.scheduler.tasks import _resolve_backtest_request
req = _resolve_backtest_request(config, "600000.XSHG", {"drive_freq": "bar_minute"})
assert req.kind == "bar_minute" and req.freq == "1min"
PY

# ④b 试算映射与 n=max：N>n 不得因请求窗小而无数据
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import _series_needs
code = "def compute(ctx):\n    return ctx.series('bar_daily', 100)[-1].get('close',0)\n"
needs = _series_needs(code)
assert needs["bar_daily"] >= 100     # N=100 写入 needs，试算请求 n=20 时取 max→100
# 试算端点 freq 映射 + N>n 非 None
TOKEN=$(curl -s -X POST http://127.0.0.1:8001/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"admin123"}' | python3 -c 'import sys,json; print(json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))["token"])')
curl -s -X POST http://127.0.0.1:8001/api/strategy/preview -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"freq":"1D","n":20,"code":"def compute(ctx):\n return ctx.series(\"bar_daily\",100)[-1].get(\"close\",0)"}' \
  | python3 -c 'import sys,json; d=json.loads(sys.stdin.buffer.read().decode("utf-8-sig")); assert d["values"] and d["values"][-1]["value"] is not None'
curl -s -X POST http://127.0.0.1:8001/api/strategy/preview -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"freq":"1min","n":20,"code":"def compute(ctx):\n return ctx.series(\"bar_minute\",100)[-1].get(\"close\",0)"}' \
  | python3 -c 'import sys,json; d=json.loads(sys.stdin.buffer.read().decode("utf-8-sig")); assert d["values"] and d["values"][-1]["value"] is not None; assert d.get("selected_freq")=="bar_minute"'
curl -s -X POST http://127.0.0.1:8001/api/strategy/preview -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"freq":"5min","n":20,"code":"def compute(ctx): return 1"}' \
  | python3 -c 'import sys,json; d=json.loads(sys.stdin.buffer.read().decode("utf-8-sig")); assert "SERIES_NEEDS_MISMATCH" in json.dumps(d,ensure_ascii=False) or d.get("detail",{}).get("code")=="SERIES_FREQ_UNSUPPORTED"'
PY

# ⑤ 迁移 roundtrip：scratch schema 真跑 upgrade→downgrade→upgrade，code 逐字相等且输出等价
cd server && bash scripts/test-migration-roundtrip.sh 0200   # 既有破坏性迁移往返工具
# 断言：downgrade 后 factor_def.code 与 factor_code_backup_0200 逐字相等；
#       strategy_config.drive_freq 回填 'bar_minute'；重 upgrade 后输出逐值等价
```

全量 pytest 绿只作为回归基线，**不作为完成证据**。

## 7. 边界与不做

- 删除两个字段名；存量代码由迁移改写，无双字段并存期。
- 不新增 5m/15m/1h 供给与 DataKind token；加频率留后续批。
- 不修 `ctx.data.get('bar_daily')` 时间戳 PIT（另案）；series 不依赖它。
- 不改暖机、needs 词表、DSL 白名单语法。
- 上产含迁移：按破坏性迁移两步走 + 离线原子窗 + 受控 downgrade 通道；scratch roundtrip、staging 彩排与真回滚演练、prod。
