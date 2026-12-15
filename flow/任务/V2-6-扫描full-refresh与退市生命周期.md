# V2-6 · 扫描 full refresh + 退市标的生命周期 + UI 精简

> 立项 2026-12-15（用户裁定）。来源＝V2-5 上产后未分类页签实证（5 退市股 + 158008.OF 孤例）。
> 关联：V2-5 收官。设计真源＝`flow/方案/V2-6-扫描full-refresh与退市生命周期-20261215.md`（commit f3b43d3，双盲审闭合）。

## 目标
扫描改 full refresh（扫描前清对应类别快照，源数据删了重扫自然消失）；退市股补登记进 SM（带 delist_date、只写 SM 不写 asset_static_info、只补有 bar 的）、归入 astock_daily；清 158008.OF 孤例；UI 三点（页签多语验证/扫描按钮放页签行下方标题栏（圆形图标）/删界面废话）。做完：未分类页签清空、退市股正常归类、快照不再滞留、UI 清爽。

## 现状（已实证）
| # | 事实 | 锚点 |
|---|---|---|
| 1 | prod 未分类 6 条＝5 退市股（bar 停退市前、pct=100%）+ 158008.OF（bar 已删、快照滞留）；dev 278 条是旧回填前态（环境差异） | prod API 实测；dev psycopg 只读 |
| 2 | V2-5 replace_all 按 symbol 集删；删 bar 的 symbol 不在任何 sid 来源→永不重扫命中→快照滞留（删 158008.OF bar+重扫后快照仍在） | integrity_snapshot.py:25；prod 实测 |
| 3 | 无过滤 fallback `SELECT ts_code FROM asset_static_info` 喂 `DELETE FROM bar_1D WHERE symbol=ANY` + sync_all；static_symbols 未同步时触发 | engine.py:4169/4672/4702；stock.py:30 注释 |
| 4 | stock.py:40-44 搜索 / stock_detail.py:219-221 详情读 asset_static_info 无 list_status 过滤 | 源码 |
| 5 | pro.stock_basic 硬编码 list_status='L'；实测 'D' 返 347 只含 5 只 + delist_date、.SZ/.SH/.BJ | tushare_adapter.py:392；prod 实测 |
| 6 | SM 已支持 delist_date（_sm_upsert 传值:866；upsert_rows 13 列:181；恒覆盖:220）；delist_map_bulk/expected_bars 截断现成 | engine.py:866；security_master.py:181/220；integrity.py:128；risk.py:992 |
| 7 | 实测 delist_date=bar last+1 交易日 > last→min(last,delist_date)=last 截断不触发、pct=100%（靠无退市后 bar） | prod 实测 |
| 8 | 回补链无退市拦截；backfill_symbol 拉空返 status="empty" 不删旧 | integrity_snapshot.py:115-136；tasks.py:3142-3179；engine.py:4560 |
| 9 | 页签 label 走 i18nKey(market_key)，locales 三语 mk_*/unclassified 齐全；扫描按钮在每页签 card header；界面有标题/上次扫描/repairHint 三处"废话" | DataCheck.vue:19；DataIntegrity.vue:5-21；locales:1423/2914/4862 |
| 10 | IconBtn 全站圆形图标按钮统一组件（--icon-btn 令牌）；扫描按钮当前在 DataIntegrity card header（页签行下方标题栏），每页签一个 | IconBtn.vue；DataIntegrity.vue:11 |

## 依赖（就绪）
V2-5 已上产（`dc4a9fc`）；方案定稿（`f3b43d3`）；prod API/迁移通道就绪；dev 库只读可查。

## 引用（设计/方案，只指针不复述）
- `flow/方案/V2-6-扫描full-refresh与退市生命周期-20261215.md` §2（决策 D1-D4）/§3（契约）/§5（DoD）/§6（审稿闭合）——全部实施依据。

## 产出
**后端**：迁移 `0219_purge_orphan_of_snapshot.py`（清 158008.OF）；`integrity_snapshot.py`（replace_all 加 sid+两 DELETE+空 rows guard）；`risk.py`（scan 空集 skipped + 调 replace_all(freq,sid,rows)）；`engine.py`（_sync_astock_list 两次 fetch L+D、D 行只写 SM+只补有 bar 交集+D 后写）；`security_master.py`（delist_date 改 COALESCE）。
**前端**：`DataIntegrity.vue`（card header 删三处废话、扫描按钮改 IconBtn 圆形图标、onScan 留本组件）；`locales`（删废话 i18n 键三语）。**TabsShell.vue / DataCheck.vue 不改**（按钮放页签行下方标题栏＝DataIntegrity card header，非页签同行——避免改全局共享组件）。
**测试**：新增/改 `tests/test_integrity_sid.py`（full refresh 两 DELETE+空集+回滚、退市只写 SM、COALESCE、迁移 0219）；既有相关测试更新。

## 限定范围
只做上述 full refresh + 退市补登记 + 孤例清理 + UI 三点。**明确不碰**：①delist_map_bulk/expected_bars 截断逻辑；②repair_sync_task 回补逻辑；③static_symbols 拉取清单（退市股不进）；④asset_static_info 写入（P0：fallback 删 bar + 搜索污染）；⑤sync_config 注册（方案 B 零新增）；⑥markets.py category 词表；⑦V2-5 的 sid 派生单一真源（补登记走既有 _sid_from_cat_freq，category=stock→astock_daily）。

## 接口契约（自包含）
### 迁移 0219（head 0218→0219）
- upgrade：`DELETE FROM integrity_snapshot WHERE freq='1D' AND symbol='158008.OF'`（.OF 全表仅 1 条，不误删 158008.XSHE）；downgrade no-op。DELETE 非破坏性门模式，不加 allow_contract。

### 层1 `data_platform/integrity_snapshot.py`
```
replace_all(freq, sid: str, rows: list[dict]) -> None:
    # 单事务：if not rows: 告警+return（空集保护）
    #   DELETE WHERE freq=%s AND sid=%s
    #   DELETE WHERE freq=%s AND symbol=ANY(%s)   # 清 sid 漂移旧行
    #   INSERT(带 sid) executemany
    #   一次 commit（失败整体回滚）
```

### 层2/3 `data_sync/engine.py` + adapter + security_master
```
_sync_astock_list(cfg,...):
    df_L = fetch_supply('static_list','stock')              # 原逻辑，list_status='L'
    df_D = fetch_supply('static_list','stock', list_status='D')  # 新增退市
    # L 行：照旧写 asset_static_info + _sm_upsert(category='stock', delist_date=空)
    # D 行：交集 = [vt for vt in D 的 vt_symbol if vt 在 bar_1D.symbol]
    #       仅这些交集行 _sm_upsert(category='stock', delist_date=D 值)；不写 asset_static_info
    #       D 行后写 / 去重 D 胜（防 delist_date 被 L 空值抹除）
security_master.py:220: delist_date=COALESCE(EXCLUDED.delist_date, security_master.delist_date)
```
读写表：`security_master`（写退市股属性）、`integrity_snapshot`（full refresh）、`bar_1D`（只读交集判定）。**不写 asset_static_info**。

### 层4 `web_api/routes/risk.py`
```
scan_integrity_api: symbols_for_sid 空 → {"status":"skipped","reason":"sid 无 symbol，跳过 full refresh"}（不清空）
                    否则 replace_all(freq, sid, rows)（多传 sid）
```

### 前端
```
TabsShell.vue: 不改（全局共享，避免影响 Screener/DataOps/Observe/Settings 4 页）
DataCheck.vue: 不改（仅 v-if=tabs.length 延迟挂载，V2-5 已有）
DataIntegrity.vue: el-card header 删标题 t('dataIntegrity.title')/上次扫描行 scannedAt+stale/repairHint el-alert；保留扫描按钮并改 <IconBtn :icon="Refresh" :title="t('dataIntegrity.scanNow')" :loading="scanning" :disabled="navReadonly" @click="onScan"/>（v-if="sid!=='__unclassified__'"）；onScan 仍在本组件内调 scanDataIntegrity(props.freq, props.sid)（数据流不变）。空态 el-empty 的扫描按钮保留文字引导（空态需明确 CTA，非"废话"）。
api.js: 无新端点；locales 三语删 dataIntegrity.title/lastScan/stale/fresh/repairHint 键（若成孤儿被 check-orphans 拦则必删）
```
注：页签 label 多语底子已有（market_key + mk_* 三语），本批只验收不重复造。

## 验收标准
- `cd server && python -m pytest tests/test_integrity_sid.py -q` → 全绿（full refresh 两 DELETE 联合效果、空 symbol 集 skipped、单事务回滚、退市只写 SM 不写 asset_static_info、D 行后写 delist_date 不抹、COALESCE、只补有 bar 交集、迁移 0219）
- `cd server && python -m pytest -q` → 全量绿（基线 3930 passed，新增测试后 ≥3930、0 failed）
- 守门：`pytest tests/test_route_auth_gate.py tests/test_no_sql_in_new_routes.py tests/test_layering.py -q` → 全绿
- `cd web && npm run build` → 绿（i18n 三语对称/0 孤儿/0 缺失，删废话键后无残留）
- 全仓 grep：asset_static_info 写入路径无退市股（P0）；无孤儿 i18n 键
- 上产前 EXPLAIN/数据核对：dev 只读查 sid=NULL 278（前态）、prod 6（实测）；确认只清 .OF 孤例
- 上产后 curl：**迁移后 `count(*) WHERE symbol='158008.OF'`=0**；SM 实查 5 只退市股有行+delist_date 非空；**部署后重扫 astock_daily** → 5 只归入 astock_daily（pct=100%）、未分类页签 sid IS NULL 行数=0（前后对比）；sync-config/Dashboard 数字符合预期（新增 N 行=N 只有 bar 退市股）；切 en/zh-tw 页签 label 变化；扫描按钮在页签行下方标题栏（DataIntegrity card header）、圆形图标、未分类不显示；界面无标题/上次扫描/提示废话

## mock 方式
- DB：patch `src.data_platform.integrity_snapshot.get_conn` / `src.data_sync.engine.get_conn` / `src.data_platform.db.get_conn`（函数内 from import 按实际路径）；MagicMock 记录 execute SQL 断言两 DELETE + INSERT + commit。
- full refresh 回滚：mock executemany 抛异常，断言未 commit（快照不空）。
- 退市补登记：mock fetch_supply 返 L+D 两批，patch bar_1D 交集查询返 5 只，断言 SM upsert 只含这 5 只、asset_static_info 写入不含退市股、delist_date 为 D 值。
- 迁移 0219：mock op.execute 断言 DELETE SQL 含 symbol='158008.OF'。
- 前端：build 门验 i18n/孤儿键；页签多语走浏览器语言切换实测（集成测试）。
- 不连真实外部服务（DB/Tushare/Valkey）；EXPLAIN/数据核对属上产前只读真库步骤。
