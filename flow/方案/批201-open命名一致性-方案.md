# 批201 · ctx.open_ → ctx.open 命名一致性修正方案

## 1. 目标与范围

把 `ctx.open_` 改为 `ctx.open`，删除 `open`/`open_` 双别名层，统一命名。沙箱拦的是裸 Name `open`（用户漏写 `ctx.` 的错误自行修正），`ctx.open` 是属性访问（Attribute），二者在 Python 里不冲突。`open_` 防不住那个错误，只制造双命名与出错面。

范围：BarContext 属性/构造、DSL 白名单与归一、calc 回退、前端选项与三语提示、手册与镜像、存量因子与 DSL code 迁移。不改 `ctx.data` / `ctx.calc` / `ctx.series` 语义，不改沙箱拦截规则。

## 2. 设计依据

- 事实基线：`flow/任务/批201-事实附录.md`。
- 双审结论：`flow/审查/批201-方案双盲审-同判综合.md`（P0 3 项、P1 6 项全处置）。
- 用户裁定（2026-12-03）：命名一致性优先，类方法/属性与内建重名在编程领域常见，用户混淆有途径修正；`open_` 必须消除。

## 3. 三问

1. **真源层**：字段名真源是数据字典键 `open`（`BAR_COLUMNS`），ctx 标量属性是它的投影；两层应同名。
2. **全部消费者**：`factor.py` 11 处、`factor_calc.py:86`、`backtest.py:585` 注释、`DslEditor.vue:24`、`locales/index.js` 9 处、手册 01/06 + 镜像、6 处测试构造点、存量 `factor_def.code`（含 DSL 裸字段）。
3. **既有机制**：复用批200 的 tokenize 定位 Attribute 节点手法（排除字符串/注释）；DSL 裸字段新增词法层改写；均不新建平行机制。

## 4. 契约

### 4.1 代码层

- `BarContext.__init__` 形参 `open_: float` → `open: float`；`self.open_ = open_` → `self.open = open`（`factor.py:757,765`）。
- `build_bar_ctx`：`open_=float(d.get("open")...)` → `open=...`（`:935`）。
- `ctx.series(..., field="open")` 返回 dict 键仍是 `open`（数据字典键不变）。
- DSL `_series`：`key` 直接用字段名，`cur = getattr(ctx, "open" if key=="open" else key, 0)`；删 `open_` 判断（`:974,976`）。
- `_DSL_FIELDS` 删 `open_`，只留 `open`（`:1088`）；预处理删 `open_→open` 归一（`:1093,1112,1169`）；env 只留 `"open": ctx.open`（`:1173`）。
- `factor.py:1183` 校验元组删 `open_`；`factor_calc.py:86` 删 `get("open_",0)` 回退，统一 `get("open", 0)`。
- `backtest.py:585` 注释、`factor.py:1087` 注释改为终态描述。
- 沙箱 `_FORBIDDEN_BUILTINS` 仍禁裸 `open`（行为不变）。

### 4.2 存量迁移（0201，独立离线原子窗）

- 新增 alembic 0201（`down_revision="0200"`）：
  - **属性层**：tokenize 定位 `ctx.open_` 的 Attribute 节点（排除字符串/注释），改写为 `ctx.open`。
  - **词法层**：用 tokenize 改写 DSL code 中**所有**裸 `open_` Name token（含算术位 `close/open_`、`open_-low`，以及窗口首参 `mean(open_,20)`），以及字符串字面量 `"open_"` → `"open"`；只改 NAME/STRING 节点，不动注释外的无关词。
  - 备份表 `factor_code_backup_0201` 逐字留原文；GUC `quant.allow_template_write='on'` 覆盖只读模板；downgrade 按 name 逐字回填。
- 首行声明 `phase=offline-atomic`，双盲审后入 `migration_policy.py` 名单。
- **回滚通道**：wrapper `DOWNGRADE_ALLOWLIST` 加 `0200`（现 `0197 0198`）；michael 两机重装位 + staging 真演练。0201 在 head 时 `downgrade 0201` 为空操作，救火需 `downgrade 0200`。
- **上产顺序**：停服 → 全库备份校验 → `alembic upgrade head`（0201）→ 翻链 → 起服；`auto_rollback_disabled` 由 release 自动置位。
- **回滚顺序**：停服 → `downgrade 0200` → 翻链旧 release → 起服。禁止先翻链后 downgrade（旧代码读新 code 全失效）。

### 4.3 前端与文档

- `Factors.vue:196` 默认代码：`ctx.open_` → `ctx.open`。
- `DslEditor.vue:24` 删 `{id:'open_'}` 字段选项。
- `locales/index.js` 三语（zh/en/zh-TW）9 处 open_ 别名文案删除；重 build dist。
- 手册 01/06 + `server/docs` 镜像：`ctx.open_` → `ctx.open`；术语一致。不写历史沿革。

## 5. 六面 DoD

| 面 | 内容 |
|---|---|
| 数据契约 | 0201 迁移（tokenize 属性层 + 词法层 + 备份表 + GUC + downgrade 逐字恢复）；scratch roundtrip 含 DSL 样例 |
| 写入路径 | 注册/加载 code 中 `ctx.open` / DSL `open` 正常；旧 `open_` 由迁移改写，加载期零残留 |
| 读取展示 | 手册 01/06 + 镜像、`Factors.vue`、`DslEditor.vue`、三语 i18n 统一 `ctx.open`；dist 随 release 构建 |
| 可观测 | 迁移失败响亮中止；无新告警 |
| 测试 | 行为断言：`ctx.open` 可读、series field=open、DSL `mean(open,20)` 计算、沙箱裸 open 仍被拒、迁移 roundtrip（属性+DSL 裸名+字符串）、6 处构造点改 open=、无 open_ 残留扫描 |
| 文档 | 设计真源本方案；事实附录；同判综合；手册终态；不写历史 |

**实施文件清单（13 个）**：`factor.py`、`factor_calc.py`、`backtest.py`、`migrations/versions/0201_*`、`migration_policy.py`、`deploy/wrappers/quant-alembic-wrapper`（白名单加 0200）、`docs/manual/01-因子.md`、`docs/manual/06-因子与策略编程手册.md`（+镜像）、`web/src/views/Factors.vue`、`web/src/components/DslEditor.vue`、`web/src/locales/index.js`、`tests/test_b201_*`、`scripts/test-migration-roundtrip.sh`（用例区克隆）。
**测试分母（另列 6 个）**：`test_custom_factor.py`、`test_b200_series_interface.py`、`test_b198_template_parity.py`、`test_b197_factor_capability.py`、`test_chain_polish_b1.py`、`docs/manual/06` 示例。

## 6. 验收证据

```bash
# ① ctx.open 可读、series field=open 正常
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import build_bar_ctx
ctx = build_bar_ctx({"close": 10, "high": 11, "low": 9, "open": 9.8, "volume": 100, "ts": "t"},
                    [], drive_freq="bar_daily")
assert ctx.open == 9.8 and ctx.close == 10.0
PY

# ② 沙箱裸 open 仍被拒、ctx.open 放行；DSL mean(open,20) 可算
cd server && ./venv/bin/python - <<'PY'
from src.strategy_framework.factor import _check_ast_blacklist, validate_dsl_expr
assert _check_ast_blacklist("x = open('/etc/passwd')") is not None
assert _check_ast_blacklist("x = ctx.open") is None
assert validate_dsl_expr("mean(open,20)") == 20
from src.strategy_framework.factor import DSLFactor, build_bar_ctx
ctx = build_bar_ctx({"close": 11, "high": 12, "low": 9, "open": 10, "volume": 100, "ts": "t"},
                    [], drive_freq="bar_daily")
assert isinstance(DSLFactor("t", "mean(open,20)").compute(ctx), float)
PY

# ③ 迁移 roundtrip（属性层 + DSL 裸名 + 字符串字面量）
cd /home/bernard/Projects/quant && bash scripts/test-migration-roundtrip.sh
# 说明：0201 case（fixture + FROM=0200/TO=0201 + 属性/DSL 裸名/字符串/算术位断言）已挂进脚本主流程调用链
# 断言：downgrade 0201 后 code 与 factor_code_backup_0201 逐字相等；DSL 样例表达式值不变

# ④ open_ 零残留（排除 open_id/open_only/open_time 等无关词）
cd /home/bernard/Projects/quant && grep -R "ctx\.open_\|open_=\|\bopen_\b\|{id:'open_'}" server/src web/src docs/manual | grep -vE "open_id|open_only|open_time|open_price|open_days|open_only" && exit 1 || echo ZERO_RESIDUE
```

全量 pytest 绿只作回归基线，不作完成证据。

## 7. 边界与不做

- 不改 `ctx.data.get` / `ctx.calc` / `ctx.series` 语义（除 calc 删 open_ 回退）。
- 不改沙箱 `_FORBIDDEN_BUILTINS`（裸 open 仍禁）。
- 不改 `open_time` / `open_id` / `open_only` / `open_price` / `open_days` 等无关标识符。
- 上产含迁移：独立离线原子窗 + 两机装位（wrapper 白名单加 0200）+ staging 彩排 + 真回滚演练 + prod。
