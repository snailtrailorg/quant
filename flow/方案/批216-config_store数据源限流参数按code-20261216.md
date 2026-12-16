# 批216 数据源配置读写全链按 code（config_store + DataSource 运行时）

> 状态：**已实施并上产**（2026-12-16，commit `1f3aafa`，随 release `202612161607-fe6e24b`）。方案双盲审+复审、代码双盲审 P0/P1 全闭。立项 2026-12-16（用户裁定 A）。事实见 `flow/任务/批216-事实附录.md`（已归档）。

## 1. 问题与目标
### 1.1 实证事实
- `data_source` 主键=`code` 无 `id`；`trading_account` 已删；`data_source_usage` 列=`interface_code`（0192）。
- 管理面：`load_provider_params`（SELECT id）/ `save_provider_params`（WHERE id）撞列不存在，DataSources.vue → mgmt 限流端点 500（prod 12-13 实证）。
- 运行时：`get_data_source` SELECT id/ORDER BY id → dev 返 None（回落裸 TushareDataSource，DB 凭证/params/限流覆写不生效）；`record_usage` INSERT 已删列 `interface_id` → 静默失败（dev usage 停在 2026-11-18 12:22:55 UTC）；`get_rate_limit` WHERE id + `json.loads(dict)` 双错；熔断/路由键取 `interface_id`/`id`。
- 测试：`test_config_params_contract` 模块级 skip；`test_rate_limit_ds` 假行 id=5；`test_data_source` 无运行时链覆盖。
- 旧 config-plane 通用 CRUD/旧路由：已遮蔽/表已删，FROZEN 属批189-M6b 收口。

### 1.2 目标
数据源配置读写全链按 `code`/`interface_code` 工作：管理面限流参数读写（修 500）+ DataSource 运行时读取/用量/熔断路由键统一 + 测试同步恢复运行。

## 2. 决策
- **D1 config_store**：`load_provider_params(provider) -> tuple[str, dict] | None`：`SELECT code, params ... ORDER BY enabled DESC, position, code LIMIT 1`；`r[1] is None → (code, {})`；两处损坏 ERROR 点名 `code=%s` + `ck_data_source_params_object`。`save_provider_params(code: str, params: dict)`：`WHERE code=%s`；`_param_jsonb` 单出口不变。
- **D2 mgmt 端点**：`_load_ds_params(provider) -> tuple[str, dict]`、`_save_ds_params(code, params)`；`set_rate_limit_override` 3 支改传 `code`；HTTP 形状不变。
- **D3 DataSource 运行时（data_source.py）**：`interface_id` → `interface_code: str | None`（基类 + JoinQuant）；`get_rate_limit` 刷新 `SELECT params FROM data_source WHERE code=%s`，params 兼容 dict/str/None（None→{} 回落类默认）；`record_usage` INSERT `interface_code`；`get_data_source` `SELECT code, credentials_encrypted, params ... enabled=true ORDER BY position, code LIMIT 1`，透传 `interface_code`。
- **D4 熔断/路由键**：`rate_limit.py` `acct = getattr(ds, "interface_code", None) or 0`；`routing.py:89` 与 `web_api/routes/routing.py:79` 取 account code（回退 id 兼容旧夹具）；docstring 同步。
- **D5 测试**：`test_config_params_contract` 解除 skip、迁 data_source 单表 code（裸 INSERT `ds-pc-*`+裸 DELETE；NULL/多行排序 enabled DESC, position, code/双 ERROR/23514）；`test_rate_limit_ds` 假行 code+dict、GET 200 回归、UPDATE 参数含 code、熔断键 `("tushare","ds-tushare")`；`test_data_source` 新增 get_data_source/record_usage/get_rate_limit（dict+NULL 刷新）/真库 usage 写入；`test_config_plane` 无库 skip 健壮性修。
- **D6 文档**：模块契约 data_platform.md、接口契约.md、llm_gateway 注释同步 code 身份/三表现状。
- **D7 不碰**：旧 config-plane 通用 CRUD/旧路由（批189-M6b 另批）、health/alert、schema/迁移、前端。
- **D8 回滚**：纯代码无迁移；`git revert` + rollback 覆盖。熔断键整数→code 旧键失配重建（安全侧）。

## 3. 契约
- `config_store.load_provider_params(provider: str) -> tuple[str, dict] | None`；`save_provider_params(code: str, params: dict) -> None`
- `mgmt._load_ds_params(provider: str) -> tuple[str, dict]`；`mgmt._save_ds_params(code: str, params: dict) -> None`
- `DataSource.__init__(..., interface_code: str | None = None)`；属性 `interface_code`
- `data_source_usage` 写列 `interface_code`（FK→`data_source(code)`）
- `breaker_key(provider, acct)` 的 acct=interface_code（缺省 0）

## 4. DoD（已达成）
- dev：`load_provider_params('tushare')[0]=='ds-tushare'`；`get_data_source('tushare')` 返回 TushareDataSource(`interface_code='ds-tushare'`)；`record_usage` 真库写入 `interface_code='ds-tushare'`（验证后清理）。
- dev TestClient：GET `/api/datasource/tushare/rate-limits` 200；POST override 200。
- 测试：`test_config_params_contract.py` 0 skipped；test_rate_limit_ds/test_data_source passed；layering passed；全套 **4000 passed / 58 skipped**。
- prod：`GET /api/datasource/tushare/rate-limits` 200（原 500）；`/api/data-source-usage` 200；web 日志无 ERROR。

## 5. 双盲审 + 代码审（闭合）
- 方案审首轮（`flow/审查/批216-方案审A/B.md`）：P1×2 同根——漏 DataSource 运行时链（data_source.py id/interface_id）与 test_config_plane 旧断言处置 → **已并入 D3/D4/D5**（范围扩为运行时全链）；P2 全部修（临时行 NOT NULL、双 ERROR 断言、文件数例外记录、锚点校准、文档同步）。
- 方案复审（`批216-方案复审A/B.md`）：有条件通过，无遗留 P0/P1。
- 代码审（`批216-代码审A/B.md`）：P1×2——混批提交（→按批拆 commit）、`get_rate_limit` `if row and row[0]` 吞 NULL/{} 刷新（→`row is not None` 且 None→{} 重建 policy + 测试覆盖）；P2 修（内层 ERROR 约束名、GET 200 回归、排序 code tie-break、`_pre_0192` 无库 skip、真库 usage 测试、Broker 文档同步）；routing 测试夹具 id 遗留（读侧保留 code 优先+id 回退，记低优先遗留）。
- 范围：文件数超模板 ≤3——单一根因跨管理面/运行时的原子闭合（拆批会半修），已在方案/任务留例外说明。

## 6. 实施与发布
- 提交 `1f3aafa`（13 文件）：config_store/mgmt/data_source/rate_limit/routing/http routing/llm_gateway 注释 + 4 测试文件 + 2 文档。
- 门禁：全套 **4000 passed / 58 skipped**（较基线 3953/108：+44 passed、50 skip 解除）；ruff/pyflakes 无新增；`git diff --check` 干净。
- 发布：staging release ok=99 failed=0 → prod release `202612161607-fe6e24b` ok=100 failed=0；三证绿（server→新 release、hbcheck 4 hub 新鲜、pinned 收敛）。
- 集成实证：prod `GET /api/datasource/tushare/rate-limits` **200**（返回 apis/effective/circuit_breaker）；`/api/risk/exposure` 200；`/api/data-source-usage` 200；`web-api journal` 无 ERROR/Traceback。
