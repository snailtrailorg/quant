# 批 223 · FactorDef 严格单源契约与因子 API

> 立项 2026-12-21（方案重构后任务分解）。来源＝方案 §3.1/§3.2/§8 P0。
> 关联：方案 flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md

## 目标

factor_def 的 needs 字典退役，改为严格单源 input + window 列与校验；因子注册/加载/保存/API 全部按新契约收敛，跨源读取在保存期拒绝。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | factor_def 现有 needs JSONB 多键（如 static_list+bar_daily / bar_minute / tick_orderbook），无 input/window 列 | schema_expectations.txt:41；0208 迁移 TEMPLATES |
| 2 | 注册/加载/保存按 needs 字典：merge_needs/_enforce_calc_needs/_enforce_series_needs/validate_supplied_needs | factor.py:106-173,377-475,647-782 |
| 3 | 因子 CRUD/preview/validate 接 needs，试算按 freq=1D/1min/5min | web_api/routes/strategy.py:434-619 |
| 4 | 只读模板修订需 GUC quant.allow_template_write='on'；迁移 head=0228，head 断言在 test_batch102b_okx.py | 0228 迁移；0197 只读 trigger |

## 依赖（就绪）

- 无前置批；本批为 P0 第一项。后续 224/225/228/229 依赖本批 schema 与校验函数。
- 批223 与批225 是同一次契约迁移的连续实施：0229 schema 落库后预置因子行必须由 0230（批225）同批更新，中间态不单独上产，最终以批225验收全套测试全绿。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §3.2（FactorDef 字段与单源校验）、§3.1（事件源 token）

## 产出

- 迁移 server/migrations/versions/0229_factor_def_input_window.py：factor_def 增加 input TEXT NOT NULL + window INTEGER NOT NULL（CHECK input IN ('bar','tick_orderbook','tick_trade')、window>0），回填既有行后 DROP COLUMN needs；0229 入 migration_policy 相应声明（如无需破坏性声明则普通迁移）；同步 schema_expectations.txt。
- 改 server/src/strategy_framework/factor.py：新契约常量/校验/注册/加载/列表输出；删旧 factor-level needs 校验入口（validate_needs/validate_supplied_needs/normalize_strategy_needs 保留给 Python 策略级 params.needs）。
- 改 server/src/web_api/routes/strategy.py 的因子端点（/api/factors*）：请求/响应改 input/window，拒绝 needs；同步因 entry 无 needs 而受影响的 _validate_python_strategy（按因子 input/window 与策略级 needs 校验，source/trigger 规则留给批232）。
- 新增 server/tests/test_factor_single_source.py（保存校验/迁移映射/加载/API 正反例）。
- 改 test_batch102b_okx.py 的 head 断言。

## 限定范围

只做 FactorDef 契约 + factor_def 迁移 + 因子 CRUD/preview/validate + routes/strategy.py 内因注册表字段变化必须同步的最小校验适配。**不碰**：策略 trigger_on/source 保存校验（229/232）、预置因子内容改写（225）、BarContext 运行时上下文限制（224）、factor_data/tick 流拆分（226）。

## 接口契约

- factor_def 列：input TEXT NOT NULL；window INTEGER NOT NULL CHECK (window > 0)；input ∈ {bar, tick_orderbook, tick_trade}；needs 列删除。
- 迁移 0229 回填规则：dsl/bar_factor -> input='bar', window = 旧 needs 中 bar 键（bar_minute/bar_1min/.../bar_daily）最大值（无则取代码字面量窗口）；tick_factor -> input = needs 中唯一 tick 键，window = 该值；无法唯一映射则迁移中止并列出 factor_def.identifier（fail-closed）。
- factor.py 公开接口：
  - FACTOR_INPUTS = frozenset({bar, tick_orderbook, tick_trade})；STRATEGY_BAR_SOURCES = (bar_1min, bar_5min, bar_15min, bar_1h, bar_4h, bar_daily)；TICK_SOURCES = (tick_orderbook, tick_trade)。
  - normalize_source(token: str) -> str：bar_minute->bar_1min、bar_1d->bar_daily；未知/bar_30min 抛 ValueError。
  - resolve_factor_contract(ftype: str, code: str, input: str|None = None, window: int|None = None) -> tuple[str, int]：dsl 强制 input='bar', window=validate_dsl_expr(code)；bar_factor 强制 input='bar'；tick_factor 要求 input ∈ TICK_SOURCES；window 必须 ≥ AST 引用窗口且 >0；返回规范化 (input, window)；错误抛 ValueError 带码 FACTOR_SOURCE_REQUIRED / FACTOR_SOURCE_INVALID / FACTOR_SOURCE_VIOLATION / FACTOR_WINDOW_INVALID。
  - register_custom_factor(name, code, description="", params=None, ftype="bar_factor", *, input=None, window=None, template_key=None, derived_from=None, owner_user_id=None, name_val=_DN_UNSET, upsert=True) -> dict；返回 {"id","name","is_custom","input","window","read_only","derived_from"}（无 needs）。
  - load_factors_from_db() -> list[str]：SELECT input, window 替代 needs；注册表 entry 字段含 input/window，不再含 needs；list_factors()/get_factor() 同步输出 input/window。
  - aggregate_needs(strategy) -> dict[str,int]：保留策略级 params.needs（Python 策略）并与被引用因子派生需求合并：factor.input ∈ tick_* -> {input: window}；factor.input=bar 且 Python 策略 -> {normalize(drive_freq 对应 DataKind bar_minute/bar_daily): window}；combo 的槽位供给由批231 runtime 处理，不依赖本函数。
  - 策略级 needs 词表：validate_needs/validate_supplied_needs/normalize_strategy_needs 仍服务 Python params.needs；bar_30min 在策略事件源与 needs 中拒绝（与批232一致）。
  - 代码静态校验：bar_factor/dsl 只允许 ctx.series(ctx.drive_freq, n)（n≤window），字面量其他 freq（如 ctx.series("bar_daily", n)）、ctx.data、ctx.calc daily store 引用 → FACTOR_SOURCE_VIOLATION；tick_factor 只允许 ctx.tick_series/tick_stat(input, n)（n≤window），另一 tick 源 → FACTOR_SOURCE_VIOLATION。
- HTTP 契约：
  - POST /api/factors、POST /api/factors/{name} 请求体 {identifier?, code, description?, params?, type, input?, window?, name?}；不接受 needs（传 needs → 400 FACTOR_NEEDS_DEPRECATED）。
  - POST /api/factors/validate 请求 {code, type, input?, window?} -> {valid: bool, error?: str, window?: int}。
  - POST /api/factors/preview 请求 {code, type, input?, window?, symbol, source?, freq?, params?, bars?}；freq 兼容 1D/1min 归一化为 bar_daily/bar_1min；返回 values/stats 形状不变。

## 验收标准

- cd server && pytest tests/test_factor_single_source.py -q → 全绿（含跨源负例、window 越界、needs 拒绝、0229 回填映射）
- 与批225同批验收：alembic upgrade head（含 0230）后 cd server && pytest tests/ -q → 全绿（预置测试在批225同步更新）
- alembic upgrade head + downgrade 1 在测试库可执行；schema_expectations 匹配
- 本批单独中间态验收：cd server && pytest tests/test_factor_single_source.py -q → 全绿；不单独上产

## mock 方式

patch src.data_platform.db.get_conn 为上下文 MagicMock 返回 factor_def 行；纯函数校验用内存字符串；迁移测试用 migrate roundtrip harness。