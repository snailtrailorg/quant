# V2-5 · 完整性检查页按 sid 拆页签（扫描+展示都拆，整链删 quality）

> 立项 2026-12-14（用户裁定）。来源＝数据检查页"混在一起不直观"反馈 + 两份架构勘查（注册真源/分层链路/全消费者）。
> 关联：V2-4 限流收官。设计真源＝`flow/方案/V2-5-完整性页按sid拆页签-20261214.md`（经 3 轮双盲审闭合，commit 78ad00d）。

## 目标
数据检查页从"freq radio + 一页全混"改为"单级 sid 页签"，每页签独立扫描/展示/stale；快照表加 sid 列落库；整链删 quality 页签。做完：5 个可校验日线 sid 各有独立页签，扫 A股只刷 A股，quality 全链无残留，全套测试绿、守门绿、上产三证绿。

## 现状（已实证）
| # | 事实 | 锚点 |
|---|---|---|
| 1 | 快照表 `UNIQUE(freq,symbol)` 无 sid 列；1D 混 7 sid（11047行：非加密10588含1个未登记158008.OF、XBIN937、XOKX522） | migrations/0216:20-36；integrity_freq_map.py:10-28；prod API 实测 |
| 2 | 扫描 `_compute_integrity(freq)` 全表 GROUP BY symbol，prod bar_1D 1800万行 18s+；bar 有 (symbol,ts) 索引 | risk.py:912/941；integrity_snapshot.py:331；migration0186 |
| 3 | sid 靠 sid_for_integrity_row(symbol,freq) 层1派生；symbol→sid 有，**sid→symbol 无** | integrity_snapshot.py:159-181 |
| 4 | 回补 `sid:'auto'` 硬编码 doRepair；RepairDialog 的 sid prop 是空壳（只 emit submit） | DataIntegrity.vue:172；RepairDialog.vue:23-36 |
| 5 | sync/config 把同 freq 同一份完整度挂每个 sid（prod 7 sid pct 全 95.49） | sync.py:204-214；aggregate_for_sync_ids:282-304 |
| 6 | quality 页签=SM 差集展示；sm_reconcile_check 无告警下游、仅喂该页面 | QualityCheck.vue；tasks.py:2436-2450 |
| 7 | 前端双层 TabsShell（DataCheck: integrity/quality）；外层默认 queryKey=tab | DataCheck.vue；TabsShell.vue |
| 8 | TabsShell label 禁中文字面量，只认 i18nKey；locales 已有 mk_astock/mk_convertible/mk_etf/mk_binance_perp/mk_okx_perp 三语 | TabsShell.vue:4/35；locales:1432/2932 |
| 9 | quality 路由注册 main.py:187(import)+:198(include_router) | main.py |

## 依赖（就绪）
V2-4 已上产（`b8cda27`）；方案定稿（`78ad00d`）；prod API 通道可用；迁移机制（quant-alembic-wrapper）就绪。无未就绪前置。

## 引用（设计/方案，只指针不复述）
- `flow/方案/V2-5-完整性页按sid拆页签-20261214.md` §2（7 决策）/§3（契约）/§5（DoD）/§6（审稿闭合）——本任务全部实施依据。

## 产出
**后端**：迁移 `0218_integrity_snapshot_sid.py`；`integrity_snapshot.py`（加 symbols_for_sid/改 replace_all/upsert_one/read_page/latest_scan_time/aggregate_for_sync_ids）；`risk.py`（_compute_integrity 加 sid、scan 端点加 sid 必填、新 checkable-sids 端点、data_integrity/gaps 适配）；`sync.py`（/sync/config 按 sid 聚合）；`tasks.py`（plan_repair/_build_market_meta 按 sid、删 sm_reconcile_check、清注释）；`app.py`（删 beat 条目）；`main.py`（删 quality_router 两行）；删 `routes/quality.py`、`data_platform/quality.py`。
**前端**：`DataCheck.vue`（单级 sid 页签、删 quality tab）；`DataIntegrity.vue`（freq radio 移除、页签/扫描/修复适配）；`api.js`（新端点参数、删 getSmReconcile）；`router.js`（删 /data-integrity redirect）；删 `QualityCheck.vue`；locales 三语（删 quality.*+dataManage.quality、加 dataIntegrity.unclassified）。
**测试**：新增/改 `tests/test_integrity_sid.py`（迁移回填对拍、双向映射、read_page(sid=)、幽灵行、checkable-sids auth、scan sid 必填、单sid覆盖隔离）；改相关既有测试。

## 限定范围
只做上述 sid 拆分 + quality 删除。**明确不碰**：①校验口径实现（integrity.py 的 is_crypto/bars_per_day/expected_bars/停牌逻辑，原样复用）；②`validate_bar_quality`/`adapters/quality.py`（bar 质量校验，与 SM 对账无关）；③`data_gap_reconcile` 任务（独立）；④SymbolManage 的 sid='auto' 独立入口；⑤接口注册（iface_store code 身份）；⑥grp_quality/routing profile 的 i18n 键。
**多文件豁免**：本任务触达 ~15 文件，超"≤3 文件"原则——但 7 个决策是**同一功能闭环**（页签/扫描/删quality 互相依赖，拆批会产生"删了quality但页签没建=空页面"等中间态），必须同批原子上产（V2-2 server+web 同 release 先例）。故单批走满八步，不拆。

## 接口契约（自包含）
### 迁移 0218
- upgrade：`ALTER TABLE integrity_snapshot ADD COLUMN sid text` + `CREATE INDEX ix_integrity_snapshot_freq_sid ON integrity_snapshot(freq,sid,scanned_at)` + 存量回填（仅 freq='1D'，CASE：.XBIN→binance_perp_daily/.XOKX→okx_perp_daily/SM category stock→astock_daily,convertible→cb_daily,listed_fund|fund|reits→listed_fund_daily,else NULL）。
- downgrade：DROP INDEX + DROP COLUMN sid。
- sid 列允许 NULL（派生不出存 NULL、不丢行）；保留 `UNIQUE(freq,symbol)`（sid 不进唯一键）。

### 层1 `data_platform/integrity_snapshot.py`
```
symbols_for_sid(sid: str, freq: str) -> list[str]     # 新增：sid→symbol；SM按category查（stock→astock_daily等），加密按后缀；未登记不进
sid_for_integrity_rows(rows: list[dict]) -> list[dict] # 新增：批量 symbol→sid，零N+1，复用sid_for_symbol映射
read_page(freq, page=1, size=200, sid: str|None=None) -> tuple[list[dict],dict]  # 加sid过滤+summary按sid；sid=None全freq兼容Dashboard
latest_scan_time(freq, sid: str|None=None) -> str|None  # 加sid
replace_all(freq, rows: list[dict]) -> None             # 改：DELETE WHERE freq=%s AND symbol=ANY(待插集) 后 INSERT(带sid)；不按sid删(幽灵行UNIQUE冲突)
upsert_one(row: dict) -> None                           # ON CONFLICT(freq,symbol) DO UPDATE 补 sid=EXCLUDED.sid
aggregate_for_sync_ids(sync_ids_by_freq) -> dict       # 改：按sid聚合（快照现有sid列），每sid独立完整度
```
读写表：`integrity_snapshot`（读写）、`security_master`（读 category/vt_symbol）、`trade_cal`/`suspend_calendar`（经 integrity.py 间接读，不改）。

### 层4 `web_api/routes/risk.py`
```
GET  /api/data-integrity/checkable-sids   # 新增，Depends(require_perm("read"))；返回[{sid,market_key,freq}] + __unclassified__伪页签；不返回中文name
GET  /api/data-integrity?freq=&sid=&page=&size=   # sid可选，透传read_page/latest_scan_time；sid须checkable且freq匹配否则400；sid省略=全freq读(Dashboard)
POST /api/data-integrity/scan?freq=1D&sid=astock_daily  # sid必填(缺400)；symbols_for_sid→_compute_integrity(freq,sid)→填sid→replace_all；锁 integrity:scan:{freq}:{sid}
GET  /api/data-integrity/gaps?freq=&sid=&symbol=   # read_all(freq,sid)收窄
_compute_integrity(freq, sid: str|None=None) -> dict   # 加sid：WHERE symbol=ANY(symbols_for_sid)；配套repair_suggestions/suspend_days随rows收窄；delist_map_bulk加密传categories=()
```
_validate_sid（sync.py:59）读 body 顶层 sid，前端 doRepair 必须传顶层 sid（放 target 内会 SYNC_SID_INVALID）。

### 前端
```
api.js: getDataIntegrity(freq,page,size,sid) / scanDataIntegrity(freq,sid) / getCheckableSids()；删 getSmReconcile
DataCheck.vue: 单级 TabsShell(tabs=checkable-sids派生, memory-key=datacheck.tab, 默认queryKey=tab)；删quality tab+QualityCheck import
DataIntegrity.vue: 删freq radio；页签列表=getCheckableSids()；每页签扫描按钮→scanDataIntegrity(activeSid.freq, activeSid)；doRepair顶层sid=activeSid,target={symbol,freq}；未分类行无回补按钮
```

## 验收标准
- `cd server && python -m pytest tests/test_integrity_sid.py -q` → 全绿（迁移回填对拍 category×后缀×freq 含NULL、symbols_for_sid↔sid_for_integrity_row 双向、read_page(sid=)、幽灵行补登记不撞UNIQUE、checkable-sids auth、scan缺sid→400、单sid覆盖隔离、upsert_one更新sid）
- `cd server && python -m pytest -q` → 全量绿（当前基线 3917 passed）
- `cd server && python -m py_compile <改动文件>` → OK；`python -c "import src.web_api.main"` → OK（删quality路由后无悬空）
- 守门：`pytest tests/test_route_auth_gate.py tests/test_no_sql_in_new_routes.py tests/test_layering.py -q` → 全绿
- 全仓 `grep -rn "getSmReconcile\|sm_reconcile_check\|routes.quality\|data_platform.quality\|QualityCheck" server/src web/src` → 零命中（除允许的历史文档）；`grep "grp_quality\|validate_bar_quality"` **仍有命中**（防误删）
- build：`cd web && npm run build` → 绿
- 上产后 curl：GET checkable-sids 返回5+未分类、label=market_key；POST scan 缺sid→400；扫astock_daily后 cb_daily 行数不变；sync/config 各sid完整度各异；Dashboard 1D 全景正常
- 上产前 EXPLAIN ANALYZE：`WHERE symbol=ANY(9587)` 实测是否走索引（退化则记录实情，不夸大性能）

## mock 方式
- DB：mock_conn=MagicMock，patch `src.data_platform.integrity_snapshot.get_conn`；迁移回填对拍用 SQL mock 返回 vs Python 函数对比。
- 扫描：patch `src.web_api.routes.risk._compute_integrity` 返回固定 items；patch `symbols_for_sid` 返回 symbol 集；验 replace_all 的 DELETE 参数含 symbol=ANY。
- 幽灵行：mock 一条 sid=NULL 行 + 日后补登记的 symbol，验证 DELETE symbol=ANY 清掉它、INSERT 不撞 UNIQUE（mock cur.execute 断言）。
- auth：用 conftest 的 client + 无权限 token 打 checkable-sids，断言 403。
- 不连真实 DB/Tushare/Valkey。
