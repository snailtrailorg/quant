# 批201 · ctx.open_ → ctx.open 命名一致性修正方案

## 1. 目标与范围

把 `ctx.open_` 改为 `ctx.open`，删除 `open`/`open_` 双别名层，统一命名。理由：沙箱拦的是裸 Name `open`（用户漏写 `ctx.` 的错误，本就该由用户自己修正），`ctx.open` 是属性访问（Attribute），二者在 Python 里不冲突。`open_` 防不住那个错误，只制造双命名与出错面。

范围：BarContext 属性/构造、DSL 字段白名单与归一、默认代码文档、手册与镜像、存量因子代码迁移。不改 `ctx.data` / `ctx.calc` / series 语义，不改沙箱拦截规则。

## 2. 设计依据

- 事实基线：`flow/任务/批201-事实附录.md`。
- 用户裁定（2026-12-03）：命名一致性优先，类方法/属性与内建重名在编程领域常见，用户混淆有途径修正；`open_` 是无法理解的双命名，必须消除。

## 3. 三问

1. **真源层**：字段名的真源是数据字典键 `open`（`BAR_COLUMNS`），ctx 标量属性是它的投影；两层应同名。
2. **全部消费者**：`factor.py` 11 处、`backtest.py:585` 注释、`Factors.vue:196`、手册 01/06 + 镜像、存量 `factor_def.code`（若有 `ctx.open_`）。
3. **既有机制**：复用批200 的 tokenize 定位 Attribute 节点的迁移手法（排除字符串/注释），不新建机制。

## 4. 契约

### 4.1 代码层

- `BarContext.__init__` 形参 `open_: float` → `open: float`；`self.open_ = open_` → `self.open = open`。
- `build_bar_ctx`：`open_=float(d.get("open")...)` → `open=...`。
- `ctx.series(..., field="open")` 返回 dict 键仍是 `open`（数据字典键不变）。
- DSL `_series`：`key` 直接用字段名，`cur = getattr(ctx, "open" if key=="open" else key, 0)`；删 `open_` 判断。
- `_DSL_FIELDS` 删 `open_`，只留 `open`；预处理删 `open_→open` 归一（无别名可归一）；env 只留 `"open": ctx.open`。
- `FactorCalcFacade._series` 已是 `open`，不动。
- 沙箱 `_FORBIDDEN_BUILTINS` 仍禁裸 `open`（行为不变）。

### 4.2 存量迁移（0201）

- 新增 alembic 0201：tokenize 定位 `ctx.open_` 的 Attribute 节点（排除字符串/注释），改写为 `ctx.open`。
- 同步改写 DSL code 里的 `open_` 字段名为 `open`。
- GUC `quant.allow_template_write='on'` 覆盖只读模板；备份表 `factor_code_backup_0201` 逐字留原文；downgrade 逐字回填。
- 首行声明 `phase=offline-atomic`，双盲审后入 `migration_policy.py` 名单；与批200 的 0200 同窗上产（均离线原子）。

### 4.3 文档与前端

- `Factors.vue` 默认代码文档：`ctx.open_` → `ctx.open`。
- 手册 01/06 + `server/docs` 镜像：`ctx.open_` → `ctx.open`；术语一致。
- 不写历史沿革、不写「原为 open_」之类说明。

## 5. 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | 0201 迁移（tokenize 改写 + 备份表 + GUC + downgrade 逐字恢复）；scratch roundtrip |
| 写入路径 | 注册/加载 code 中 `ctx.open` 正常；旧 `ctx.open_` 由迁移改写，加载期无残留 |
| 读取展示 | 手册 01/06 + 镜像、`Factors.vue` 默认代码统一 `ctx.open`；无 i18n 文案改动 |
| 可观测 | 迁移失败响亮中止；无新告警 |
| 测试 | 行为断言：`ctx.open` 可读性、series field=open、DSL mean(open,n)、沙箱裸 open 仍被拒、迁移 roundtrip、无 open_ 残留 |
| 文档 | 设计真源本方案；事实附录；手册终态；不写历史 |

**实施文件清单（8 个）**：`factor.py`、`factor_calc.py`（核对无改动）、`backtest.py`（注释）、`migrations/versions/0201_*`、`migration_policy.py`、`docs/manual/01-因子.md`、`docs/manual/06-因子与策略编程手册.md`（+镜像）、`web/src/views/Factors.vue`、`tests/test_b201_*`。

## 6. 验收证据

```bash
# ① ctx.open 可读、series field=open 正常
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import build_bar_ctx
ctx = build_bar_ctx({"close": 10, "high": 11, "low": 9, "open": 9.8, "volume": 100, "ts": "t"},
                    [], drive_freq="bar_daily")
assert ctx.open == 9.8 and ctx.close == 10.0
PY

# ② 沙箱裸 open 仍被拒、ctx.open 放行
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import _check_ast_blacklist
assert _check_ast_blacklist("x = open('/etc/passwd')") is not None
assert _check_ast_blacklist("x = ctx.open") is None
PY

# ③ 迁移 roundtrip
cd server && bash scripts/test-migration-roundtrip.sh 0201
```

全量 pytest 绿只作回归基线，不作完成证据。

## 7. 边界与不做

- 不改 `ctx.data.get` / `ctx.calc` / `ctx.series` 语义。
- 不改沙箱 `_FORBIDDEN_BUILTINS`（裸 open 仍禁）。
- 不改 `open_time` / `open_id` / `open_only` 等无关标识符。
- 上产含迁移，离线原子窗 + staging 彩排 + 真回滚演练 + prod。
