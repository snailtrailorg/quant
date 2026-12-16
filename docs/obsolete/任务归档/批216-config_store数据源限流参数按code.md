# 批 216 · 数据源配置读写全链按 code（config_store + DataSource 运行时）

> 立项 2026-12-16（用户裁定 A）。来源：待办欠账行 + dev 复现（load_provider_params/get_data_source 撞 id 列；usage 停写）。

## 目标
数据源配置读写全链按 `code`/`interface_code` 工作：管理面限流参数读写修复 500 + DataSource 运行时读取/用量/熔断路由键统一；测试同步恢复运行。

## 现状（已实证）
| # | 事实 | 锚点 |
|---|---|---|
| 1 | data_source 主键=code 无 id；trading_account 已删；usage 列=interface_code | `flow/任务/批216-事实附录.md` §1 / dev psql |
| 2 | load/save_provider_params 写死 id → 500；dev 复现 | 附录 §2/§3 `config_store.py:213-240,384-399` |
| 3 | get_data_source/get_rate_limit/record_usage 仍用 id/interface_id；dev get_data_source 返 None、usage 停写 11-18 | 附录 §2/§4 `data_source.py:37-41,94-107,128-130,451-458` |
| 4 | 熔断/路由键取 interface_id/id | 附录 §4 `rate_limit.py:343`、`routing.py:89`、`web_api/routes/routing.py:79` |
| 5 | 测试模块 skip / 假行 id=5 / 运行时无覆盖 | 附录 §5 |

## 依赖
无（纯代码，无迁移/无外部依赖）。

## 引用（设计 / 方案）
- `flow/方案/批216-config_store数据源限流参数按code-20261216.md` §2 决策 D1-D8

## 产出
- `server/src/data_platform/config_store.py`：load/save_provider_params 按 code + 两处 ERROR 点名 code。
- `server/src/web_api/routes/mgmt.py`：限流端点 _load/_save 按 code。
- `server/src/data_platform/data_source.py`：interface_id→interface_code；get_rate_limit/get_data_source/record_usage 按 code + dict params 兼容。
- `server/src/data_platform/rate_limit.py`、`server/src/data_platform/routing.py`、`server/src/web_api/routes/routing.py`：熔断/路由键用 code。
- `server/tests/test_config_params_contract.py`、`test_rate_limit_ds.py`、`test_data_source.py`：同步 + 新覆盖。
- `docs/architecture/模块契约/data_platform.md`、`docs/architecture/接口契约.md`：code 身份与日志文案。

## 限定范围
只改上述文件；**不碰** config_store 通用 CRUD（list_rows/insert_row 等）、mgmt 旧配置面路由、health/alert、schema/迁移、前端。旧 config-plane 属批189-M6b 收口另批。**范围例外**：文件数超模板 ≤3；同一根因（0192 code 身份）跨管理面与运行时，拆批会半修复（UI 修好但运行时仍失效），见方案 §2 范围说明。

## 接口契约
- `config_store.load_provider_params(provider: str) -> tuple[str, dict] | None`
- `config_store.save_provider_params(code: str, params: dict) -> None`
- `mgmt._load_ds_params(provider: str) -> tuple[str, dict]`；`mgmt._save_ds_params(code: str, params: dict) -> None`
- `DataSource.__init__(..., interface_code: str | None = None)`；属性 `interface_code`
- `data_source_usage` INSERT 列 `interface_code`
- `breaker_key(provider, acct)` acct=interface_code（缺省 0）

## 验收标准
- `cd server && ./venv/bin/python -c "from src.data_platform import config_store as cs; from src.data_platform import data_source as D; print(cs.load_provider_params('tushare')[0], D.get_data_source('tushare').interface_code)"` → `ds-tushare ds-tushare`
- `cd server && ./venv/bin/python -m pytest tests/test_config_params_contract.py tests/test_rate_limit_ds.py tests/test_data_source.py -q` → 全 passed、0 skipped
- `cd server && ./venv/bin/python -m pytest tests/test_layering.py -q` → passed
- `cd server && ./venv/bin/python -m pytest tests/ -q` → 全绿
- `grep -n 'WHERE id=%s\|SELECT id,' server/src/data_platform/data_source.py server/src/data_platform/config_store.py` → config_store 仅旧通用 CRUD 行（不在本批）；data_source 无
- prod 上产后 `GET /api/datasource/tushare/rate-limits` → 200；`GET /api/data-source-usage` 7d 有新增

## mock 方式
- `patch.object(config_store, "get_conn", lambda: _StubConn(row))` / `_ConnPatch(row)`；真库类用 dev 临时 `data_source` 行（`ds-pc-<8hex>` + 唯一 provider + 显式 NOT NULL 列），finally 裸 DELETE。
- data_source 单测 fake conn：patch `src.data_platform.db.get_conn`（data_source 方法内懒 import，无模块级 get_conn 属性）；config_store 用 `patch.object(cs, "get_conn")`；ds mock 设 `interface_code="ds-tushare"`。真库临时行补齐 name/market/capabilities/position/impl（code=`ds-pc-<8hex>`）。