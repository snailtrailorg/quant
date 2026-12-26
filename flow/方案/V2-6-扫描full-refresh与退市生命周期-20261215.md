# V2-6 扫描 full refresh + 退市标的生命周期管理（设计层方案）

> 状态：**已定稿上产**（`1335254`/`7836851`，见 `flow/进展/2026-W51.md`）。立项 2026-12-15。来源＝V2-5 上产后未分类页签实证。
> 裁定脉络：①用户"'删 bar 后清快照'糟糕透顶，扫描前清对应类别快照保持最新"（full refresh）；②用户"退市选方案二：补退市标记+时间，正常维护，退市后不算缺口，退市前照常回补"；③用户"先清 158008.OF"（并入本批迁移）；④用户 UI 三点（2026-12-15）：页签多语种、扫描按钮**放页签行下方的标题栏**（非页签同行）、圆形图标、删界面废话；⑤用户"按 sid 扫描"决策回顾——性能理由已被证伪（实测 25s vs 全表 18s+），但**隔离+full refresh 价值独立成立**，维持按 sid。
> 纪律：不破坏注册/分层、不糊弄、全面性。

## 1. 问题与目标

### 1.1 现状事实（两份勘查 + 主会话实测，带证据）
- **未分类页签**：prod 实测 6 条＝5 退市股（000004/002808/002898/300029/920305，bar 停在退市前、pct=100%）+ 158008.OF（旧代码格式孤例，bar 已删但快照滞留）。dev 库 sid=NULL 278 条（2026-12-11 旧回填未重扫的生产前态，与 prod 6 条是环境/时间点差异，不可混用）。
- **退市股无入口**：`pull_stock_basic_raw` 硬编码 `list_status="L"`（tushare_adapter.py:392），astock_list/static_symbols 只拉在市股（engine.py:848/1014）。实测 `pro.stock_basic('D')` 返 347 只含全部 5 只 + delist_date、ts_code `.SZ/.SH/.BJ`。
- **SM 已具备退市能力**：`_sync_astock_list` 已传 delist_date 给 `_sm_upsert`（engine.py:866），`SMClient.upsert_rows` 13 列第 12 列=delist_date（security_master.py:181）、`delist_date=EXCLUDED` 恒覆盖（:220，"退市事实只进不退":185）。SM 侧基本无需改（除 P2 加固）。
- **退市截断现成但不触发**：`delist_map_bulk`（integrity.py:128）读 SM `category IN(...) AND delist_date IS NOT NULL`；`_compute_integrity` 用 `min(last,delist_date)` 截断（risk.py:992）。实测 5 只 delist_date=bar last+1 交易日>last → 截断不触发、pct=100%（靠"无退市后 bar"而非截断）。
- **快照滞留**：V2-5 replace_all 按 symbol 集删（integrity_snapshot.py:25），删 bar 的 symbol 不在任何 sid 的 symbol 来源→永不重扫命中→快照行永久滞留（实测删 158008.OF bar+重扫后快照仍在）。
- **回补链无退市拦截**：plan_repair（integrity_snapshot.py:115-136）/repair_sync_task（tasks.py:3142-3179）无 delist 过滤；`backfill_symbol` 对拉空返回 status="empty" 不删旧（engine.py:4560-4561 实证）——退市前缺口照常回补、拉空不破坏，符合方案二。

### 1.2 目标
1. 扫描 full refresh：扫描前 truncate 目标 sid + 清 symbol 漂移旧行，同事务原子提交，根治"在册 symbol 删 bar 后快照滞留"+防补登记撞 UNIQUE。
2. 退市股补登记进 SM（只写 SM 不写 asset_static_info，只补本地有 bar 的），归入 astock_daily，退市后无 bar 自然无缺口，退市前缺口照常回补。
3. 158008.OF 孤例清理并入迁移 0219。
4. UI 三点：页签多语种验证、扫描按钮放**页签行下方的标题栏**（DataIntegrity card header，IconBtn 圆形统一风格，非页签同行——不改全局 TabsShell）、删界面废话。
5. 不破坏注册/分层、不糊弄、全面性。

## 2. 核心架构决策

### 2.1 D1 扫描 full refresh —— 两个 DELETE，同事务
```sql
BEGIN;
DELETE FROM integrity_snapshot WHERE freq=%s AND sid=%s;          -- ①truncate 目标类别（用户核心：快照=该类别扫描时刻全量照片）
DELETE FROM integrity_snapshot WHERE freq=%s AND symbol=ANY(%s);  -- ②清 sid 漂移旧行（防补登记后 INSERT 撞 UNIQUE）
INSERT ... (本次 rows 带 sid);
COMMIT;
```
- **为何两个**：①是用户要的 full refresh（源数据删了重扫自然消失）；②防审稿 P1 历史坑——sid=NULL 行补登记后变 astock_daily，只删 sid=? 会残留旧行、INSERT 同 (freq,symbol) 撞 UNIQUE，②按 symbol 删（不论旧 sid）精确清掉。
- **空集保护（审稿 B P1 必修）**：`_compute_integrity` 在 symbol 集为空时返回 items=[] 无 error（risk.py:936-937），scan 端点若无条件 replace_all 会把该 sid 快照整片清 0。**修法**：scan 端点在 replace_all 前判断——symbols_for_sid 为空 → 返 `{"status":"skipped","reason":"sid 无 symbol，跳过 full refresh"}`；或 replace_all 内 `if not rows: 告警并 return`（保留现网 guard 语义）。两处都做更稳。
- **事务性**：单 `with get_conn()` + 末尾一次 commit（integrity_snapshot.py:21-35 现状）。两 DELETE+INSERT 全在 commit 前，失败整体回滚，不会"truncate 成功 INSERT 失败=清空"。READ COMMITTED 下其他连接看不到中间态（勘查 B 实证）。
- **并发**：锁 `integrity:scan:{freq}:{sid}` 按 sid 隔离；①只删本 sid、②只删本次 symbol 集（symbols_for_sid(sid) 来自 SM 单归一），并发不同 sid 不互删。
- **sid=NULL 孤例**：两 DELETE 都碰不到 NULL（三值逻辑+symbol 不在本次集）——机制上接受 NULL 滞留（历史孤例），由迁移 0219 清。不为低频孤例加"扫描后清 NULL"步骤（避免过度工程）。
- **DELETE 顺序**：先后无语义差异（DELETE 不产 UNIQUE、并集相同、INSERT 在后），审稿确认不需单测钉顺序。

### 2.2 D2 退市股补登记 —— 只写 SM，不写 asset_static_info
**信息源（审稿 A 裁定方案 B 变体）**：在 `_sync_astock_list` 内两次 `fetch_supply`（L 原逻辑 + D 新增），**D 行只 `_sm_upsert` 写 SM、不写 asset_static_info**。
- **为何不写 asset_static_info（审稿 A P0 必避）**：`_list_static_ts_codes`（engine.py:4169）有**无过滤 fallback** `SELECT ts_code FROM asset_static_info`，喂给 `delete_by_sync_item`（:4672 `DELETE FROM bar_1D WHERE symbol=ANY`）和 `sync_all`（:4702）；static_symbols 未同步时该 fallback 实测触发（stock.py:30 注释自证）。写 347 退市股进 asset_static_info → fallback 命中→**删历史 bar 数据丢失**。另有 `stock.py:40-44` 搜索、`stock_detail.py:219-221` 详情无 list_status 过滤→搜索联想返回退市股空页（审稿 B P1）。**只写 SM 一次性避开这两处**。
- **为何方案 B（审稿 A 裁定，与我原倾向 A 相反）**：项目立法"行=接口"（CLAUDE.md），pro.stock_basic 是一个接口，新增 delisted_list sync_config 行=同接口两行违立法；且 A 需改 `_LITERAL_SUPPLY`/`_HANDLERS`/sync_config/sync_kind_config/init-seed/守门测试 5-6 处，过度工程。B 在 `_sync_astock_list` 内两次调用合并，零注册变更。
- **B 的坑（审稿 A 指出）**：`delist_date=EXCLUDED` 恒覆盖（security_master.py:220），L 行空 delist_date 后写会抹掉 D 行退市日 → 合并须 **D 行后写/去重 D 胜**；并加固为 `delist_date=COALESCE(EXCLUDED.delist_date, security_master.delist_date)`（审稿 B P2，防 L 同步抹除既有退市日）。
- **只补本地有 bar 的（审稿 A P1）**：D 行 347 只中，过滤 `bar_1D` 里实际存在的 symbol（当前 5 只）才写 SM——避免 347 只无 bar 标的进 `symbols_for_sid` 使面板 +347 行、DoD 矛盾。实现：fetch_supply D 行字段是 `ts_code`（.SZ/.SH/.BJ）、**无 vt_symbol**，须经 `_ts_to_vt_prefix(ts_code)`（engine.py:792）转成 `.XSHE/.XSHG/.BJSE` 再 `SELECT symbol FROM bar_1D WHERE symbol=ANY(vts)` 取交集（终审 P1-1）。有 bar 的才写 SM（正常维护：未来新退市股若有本地 bar 自动纳入）。
- **"SM 有、static_symbols 无"是职责分离的预期**：`_list_static_ts_codes('astock')` 快路径取 static_symbols（在市）→退市股不会被 daily 拉取（正确：退市后不拉新 bar）；SM 有登记只供 sid 派生/完整性扫描/退市截断识别。不写 asset_static_info 后这个分离更干净。
- **delist_date 诚实性（审稿 A/B P2）**：截断不触发（靠无退市后 bar），且截断只减分母不减分子（risk.py:992/996）→未来若误拉退市后 bar 会 pct>100%（仍 complete、无假缺口、数字略失真）。方案注明此语义，不改逻辑（§4 守）。

### 2.3 D3 迁移 0219 清 158008.OF 孤例（并入本批，用户已定）
- `DELETE FROM integrity_snapshot WHERE freq='1D' AND symbol='158008.OF'`。dev/prod 均实证 .OF 全表仅 1 条，精确删不误删 158008.XSHE（审稿 B 实证）。downgrade no-op（旧缓存无独立价值、下次扫描按真源重建）。DELETE 不在 ROLLBACK_UNSAFE_PATTERNS，不触发破坏性门。

### 2.4 D4 UI 三点（用户 2026-12-15）
- **页签多语种**：V2-5 已用 `i18nKey: market_key` 走 TabsShell `t()`，locales 三语 mk_*（1423/2914/4862）+ unclassified（648/2163/3903）齐全——**底子已有，本批不重复造**，改为验收钉死：切 en/zh-tw 页签 label 随之变化。若实测某语言不生效再修（可能是浏览器语言切换机制问题，非本方案范围）。
- **扫描按钮放页签行下方标题栏（用户 2026-12-15 修正）**：按钮保留在 DataIntegrity.vue 的 el-card header（页签行正下方的标题栏），删掉标题/上次扫描/提示三处废话后，header 里只剩这一个按钮。用 `IconBtn`（圆形图标，`Refresh`/`RefreshRight`，全站统一 `--icon-btn` 令牌，title 走 i18n）。作用=当前页签 sid（无全量扫描）；未分类页签（sid=__unclassified__）不显示。
  - **为何不放页签同行（撤销原 #actions 槽方案）**：TabsShell 是 5 个容器页共用的全局组件，给它加 `#actions` 槽 + flex 包裹会影响其他 4 页布局；且 DataCheck 持 scanning/onScan 与 DataIntegrity 联动引入跨组件数据流复杂度。放 card header 零全局改动、数据流不变（onScan 仍在 DataIntegrity 内），更简单。
- **删界面废话**：删 DataIntegrity.vue 的 ①标题 `t('dataIntegrity.title',{n})`、②"上次扫描: … · 缓存新鲜"行（scannedAt/stale 提示）、③ repairHint el-alert 提示。空态 CTA 文案 `notScanned` 是否保留待定（我倾向保留——空态引导有用，非"废话"）。
- **i18n 清理**：删 title/lastScan/stale/fresh/repairHint 键（三语）——若 became 孤儿键会被 check-orphans 门拦，必须同步删。build 绿为验收。

## 3. 契约（自包含）
### 3.1 层1 `data_platform/integrity_snapshot.py`
```
replace_all(freq, sid: str, rows) -> None   # 加 sid；两 DELETE + INSERT 单事务；空 rows 告警 return
```
### 3.2 层2/3 `data_sync/engine.py` + adapter
```
_sync_astock_list: fetch_supply(kind,sub) [L] + fetch_supply(kind,sub,list_status='D') [D]
  L 行: 照旧写 asset_static_info + _sm_upsert(category='stock', delist_date=L空)
  D 行: 仅对 bar_1D 中有 bar 的交集，_sm_upsert(category='stock', delist_date=D值)；不写 asset_static_info
  D 行后写/去重 D 胜（防 delist_date 被 L 空值抹除）
security_master.py:220: delist_date=COALESCE(EXCLUDED.delist_date, security_master.delist_date)  # 加固
```
读写表：`security_master`（写退市股属性）、`integrity_snapshot`（full refresh）。**不动 asset_static_info 写入**。
### 3.3 迁移 0219（head 0218→0219）
- upgrade: `DELETE FROM integrity_snapshot WHERE freq='1D' AND symbol='158008.OF'`；downgrade no-op。
### 3.4 层4 `risk.py`
- scan 端点：symbols_for_sid 空→skipped；调 `replace_all(freq, sid, rows)`（多传 sid）。
### 3.5 前端
- TabsShell: **不改**（全局共享组件，避免影响其他 4 容器页）。
- DataCheck: **不改**（仅保留 v-if=tabs.length 延迟挂载，V2-5）。
- DataIntegrity: el-card header 删标题/上次扫描行/repairHint，**保留扫描按钮并改为 IconBtn 圆形图标**（`:icon="Refresh"`、`:title="t('dataIntegrity.scanNow')"`、`:circle`、`:loading="scanning"`）；onScan 仍在本组件内（数据流不变）。未分类页签不显示按钮。
- api.js/locales: 无新端点；删三处废话的 i18n 键（三语）。
### 3.6 消费者（不变，事务隔离保证）
read_page/read_all/latest_scan_time/aggregate_for_sync_ids/plan_repair/GET data-integrity/sync-config/Dashboard 全不变。

## 4. 不做（范围铁律）
- 不改 delist_map_bulk/expected_bars 截断逻辑（现成、本案不触发、兜底保留）。
- 不改 repair_sync_task 回补逻辑（退市前缺口照常回补是既有行为）。
- 不改 static_symbols 拉取清单（退市股不进，正确）。
- 不写 asset_static_info（P0：fallback 删 bar + 搜索污染）。
- 不新增 sync_config 项（方案 B，零注册变更）。
- 不插件化、不动 markets.py category 词表。
- 不做老链接兼容层。

## 5. DoD（六面，逐条可执行，审稿 B P1 拆分）
| 面 | 验收 |
|---|---|
| 数据 | 迁移 0219 后 prod `count(*) WHERE symbol='158008.OF'`=0；SM 中 5 只退市股有行（category=stock, delist_date 非空，实查非只看 asset_static_info）；asset_static_info **无**退市股写入（守 P0） |
| 写入 | (a) 在册 symbol 删 bar→重扫→快照行消失（full refresh 实证）；(b) NULL-sid 孤儿 158008.OF→迁移后 count=0（不靠重扫）；补登记 sid 漂移不撞 UNIQUE；空 symbol 集→skipped 不清空 |
| 读展示 | 5 只退市股归入 astock_daily 页签（pct=100%）；未分类页签仅剩未来孤例（prod 实测迁移后 count where sid IS NULL 前后对比）；切 en/zh-tw 页签 label 三语变化；扫描按钮在页签行下方标题栏（DataIntegrity card header）、圆形图标、未分类页签不显示；界面无标题/上次扫描/提示废话 |
| 可观测 | 迁移后未分类不含 158008.OF；扫描 warning 语义不变（恒0，未分类为静态视图） |
| 测试 | replace_all 两 DELETE+空集保护+单事务回滚；退市补登记（只写 SM 不写 asset_static_info、D 行后写、COALESCE delist_date、只补有 bar 交集）；迁移 0219；i18n 三语 build 绿；全量+守门绿 |
| 文档 | D28/接口契约.md 补 full refresh + 退市生命周期；V2 主方案留指针 |

## 6. 双盲审裁定与修订记录
### 6.1 审稿 A（1 P0 + 2 P1 + §6裁定）—— 全部纳入
- **P0 职责分离不成立**：asset_static_info 无过滤 fallback（engine.py:4169→4672/4702）会删 bar。修：退市信息只写 SM、不写 asset_static_info（§2.2）。
- **P1 全补 347 矛盾**：只补本地有 bar 的交集（当前5只）（§2.2）。
- **P1 缺重扫步骤**：实施顺序+集成测试加"部署后重扫 astock_daily"（§7）。
- **§6.1 信息源**：裁定方案 B（我原倾向 A 被否——同接口两行违立法+5-6处注册过度工程），采纳 B 变体（§2.2）。
- **P2 delist_date 诚实性**：注明"截断不触发、靠无 bar"，不改逻辑（§2.2/§4）。

### 6.2 审稿 B（5 必修）—— 全部纳入
- **P1 空 symbol 集保护**：scan 端点 skipped + replace_all 空 rows 告警（§2.1）。
- **P1 DoD 矛盾**：拆 (a)在册symbol删bar重扫消失 / (b)NULL孤例靠迁移（§5）。
- **P1 搜索污染**：只写 SM 不写 asset_static_info 一次性避开（§2.2）。
- **P1 NULL规模 278≠6**：dev 278 是旧回填未重扫的前态、prod 实测 6，环境差异；迁移只清已知孤例、DoD 加 sid IS NULL 前后对比（§1.1/§5）。
- **P2 fail-soft + COALESCE**：DoD 实查 SM 行数+delist_date；delist_date 改 COALESCE（§2.2/§5）。
- 其余架构决策（保留空页签/DELETE顺序/0219并入）无异议。

### 6.3 未决（编码期确认，非阻塞）
- 空态 CTA 的 `notScanned` 文案保留（倾向保留，空态引导有用）。

## 7. 实施顺序（八步法）
方案定稿 → 任务文件（契约自包含）→ 任务双盲审 → 编码（迁移0219/full refresh/退市只写SM+COALESCE/UI三点+废话删除/测试）→ 代码双盲审 → 单测守门 → 提交 → staging→prod（**不加 allow_contract，0219 是 DELETE 非破坏性**）→ 集成测试（**部署后重扫 astock_daily**，验 5 只归入、未分类清空）→ 收官五步。
