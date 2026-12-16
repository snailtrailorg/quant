# 批 218 · 旧 config-plane 全收口 + 接口中心补齐

> 立项 2026-12-16（用户：都要做，要做就作彻底）。来源：批189-M6b 遗留 + 批216 评审发现。

## 目标
删除失效旧 config-plane（config_store 旧 CRUD / mgmt 旧路由 / 旧域词表 / InterfacesCard + api 旧封装），补齐 interfaces_api ds providers/ds enable/编辑 PATCH/deploy_markets 过滤。

## 现状（已实证）
见 `flow/任务/批218-事实附录.md`。

## 依赖
无（批216/217 已上产）。

## 引用（设计 / 方案）
- `flow/方案/批218-旧config-plane收口-20261216.md` §2 D1-D9
- `docs/architecture/A06-部署管道架构.md` §11（输入→消费者地图）

## 产出
- server/src/data_platform/config_store.py、capabilities.py、quant_common/markets.py
- server/src/web_api/routes/{mgmt.py,interfaces_api.py}、server/src/web_api/models.py
- server/src/data_platform/config_store.py（docstring 重写）、interfaces/joinquant.py、web_api/main.py（旧名注释清理）
- web/src/components/{InterfacesManager.vue 改, InterfacesCard.vue 删}、web/src/api.js（保留 getTdInterfaces）、DataSources.vue/DataManage.vue/LLMModels.vue 注释清理
- server/tests/：test_config_plane.py 删；config_params_contract、put_to_post、deploy_market_filter、markets_registry、batch101/102b/103/107、batch189_m2 改/补
- docs/architecture/{A06 §11 行, 模块契约/data_platform.md, 模块契约/web_api.md, 接口契约.md}
- docs/design/{D25-三层能力模型.md, D32-接入插件架构.md}

## 限定范围
只改上述文件；**不碰** schema/迁移、rate-limits/tasks/account_permission/specs 行为、wrapper、其他模块。

## 接口契约
- 凭证防覆盖：前端空 credentials 不发键；`_cred_value` 空 dict/list→None；PATCH 改名不覆盖密文
- deploy_markets 过滤：virtual 行恒保留；`mkt=PROVIDER_MARKET.get(provider) or row.market`
- 删旧域词表仅 `quant_common.markets` 的 DOMAIN_*（registry 同名常量保留）；mgmt 模块级 KIND_* 同步删
- data providers 枚举源=`data_source._REGISTRY`（排除空能力）；capabilities 按接口类型过滤
- 删：config_store legacy CRUD 符号与 mgmt `/api/data-sources`（旧 int）、`/api/trading-accounts` 路由；models 三旧类。
- 增/改：见方案 §3（ds providers、ds enable、providers 含 market+域过滤 caps、三 list deploy_markets 过滤）。
- 前端：InterfacesManager 编辑用 PATCH；无 CAP_KIND 字面量。

## 验收标准
- `grep -rnE "provider_domain|domain_capabilities|check_capability_domain|InterfacesCard|trading-accounts" server/src web/src` → 无；`grep -nE "DOMAIN_DATA|DOMAIN_TRADING|DOMAIN_CAPS" server/src/quant_common/markets.py` → 无；`grep -nE "KIND_DATA|KIND_TRADING|_KIND_LABEL" server/src/web_api/routes/mgmt.py` → 无（registry 同名常量保留）
- `cd server && ./venv/bin/python -m pytest tests/test_config_params_contract.py tests/test_deploy_market_filter.py tests/test_markets_registry.py tests/test_batch101_binance_perp_daily.py tests/test_batch102b_okx.py tests/test_batch103_joinquant_registration.py tests/test_batch107_supply_literals.py tests/test_batch189_m2.py tests/test_put_to_post.py tests/test_deploy_input_consumer_map.py tests/test_route_auth_gate.py tests/test_layering.py -q` → passed
- 全套 + `cd web && npm run build` → 绿
- prod 上产后：`GET /api/data-sources/providers` 200 含 tushare/okx/joinquant/market；`GET /api/md-interfaces/providers` 含 market

## mock 方式
- 接口测试 patch `src.web_api.routes.interfaces_api.S.list_interfaces` / patch `src.quant_common.deploy_config.load_deploy_markets`；路径/目录响应注入。