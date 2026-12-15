# V2-6 扫描 full refresh + 退市标的生命周期管理（设计层方案）

> 状态：待双盲审。立项 2026-12-15（用户裁定）。来源＝V2-5 上产后未分类页签实证（5 退市股 + 158008.OF 孤例）。
> 约束：用户裁定①"'删 bar 后清快照'糟糕透顶，应在每次扫描前清除对应类别快照保持最新"；②"退市选方案二：增加退市标记+退市时间，正常维护，退市后不算缺口，退市前缺口照常扫描回补"；③"先清 158008.OF 再立项"（清理并入本批迁移）；④延续 V2 全批纪律：不破坏注册机制/分层、不糊弄、全面性。

## 1. 问题与目标

### 1.1 现状事实（两份勘查 + 主会话实测，带证据）

- **未分类页签 6 条**：5 只已退市股（000004/002808/002898/300029/920305，bar 停在退市前、pct=100%）+ 158008.OF（旧代码格式孤例，已删 bar 但快照滞留）。均不在 SM（API "未上市或未回填"）→ V2-5 sid 派生失败归 `__unclassified__`。
- **退市股无入口**：`pull_stock_basic_raw` 硬编码 `list_status="L"`（tushare_adapter.py:392），`astock_list`/`static_symbols` 只拉在市股（engine.py:848/1014）——退市股永不进 asset_static_info/SM。实测 `pro.stock_basic(list_status='D')` 一次返 347 只、含全部 5 只、delist_date 可用、ts_code 格式 .SZ/.SH/.BJ。
- **SM 已具备退市能力**：`_sync_astock_list` 已把 delist_date 传 `_sm_upsert`（engine.py:866），`SMClient.upsert_rows` 13 列第 12 列=delist_date、`delist_date=EXCLUDED.delist_date` 恒覆盖（security_master.py:181/220，":185 退市事实只进不退"）。**SM 侧无需改**。
- **退市截断口径现成**：`delist_map_bulk`（integrity.py:128）读 SM `category IN (stock,listed_fund,convertible) AND delist_date IS NOT NULL`；`_compute_integrity` 用 `min(last, delist_date)` 截断（risk.py:991）。**实测关键**：5 只的 delist_date = bar last + 1 交易日 > last → `min(last,delist_date)=last`，截断不触发、expected=[first,last] 与 local 对齐 → pct=100%。即退市后本就无 bar、自然无缺口，截断逻辑对它们不生效但无害。
- **回补链无退市拦截**：plan_repair 跳过条件仅 pct≥100/floor/retention/in_source_range（integrity_snapshot.py:115-136），无 delist 过滤；repair_sync_task 逐标的 `sync_symbol`/`backfill_symbol` 也无退市拦截（tasks.py:3142-3179）。退市前若有缺口，照常回补——符合用户方案二诉求。

### 1.2 快照滞留机制缺口（V2-5 引入，本批根治）

- V2-5 `replace_all` 按"本次扫到的 symbol 集"删（integrity_snapshot.py:25 `DELETE WHERE freq=? AND symbol=ANY`）。删除 bar 的 symbol 不在任何 sid 的 symbol 来源里 → 永不重扫命中 → 快照行永久滞留（实测：删 158008.OF 的 59 根 bar + 重扫 listed_fund_daily 后，快照行仍在、未分类页签仍显示）。
- 用户裁定：改为扫描前 full refresh，从机制上保持最新，不在删除路径耦合快照清理。

### 1.3 目标

1. 扫描改 full refresh：扫描前清目标 sid 全部快照 + 清本次 symbol 集 sid 漂移旧行，同事务原子提交（根治滞留 + 防补登记撞 UNIQUE）。
2. 退市股补登记进 SM（带 delist_date），归入 astock_daily 页签、正常维护；退市后无 bar 自然无缺口（delist_date 截断兜底），退市前缺口照常回补。
3. 158008.OF 孤例清理并入本批迁移（DELETE 该快照行）。
4. 不破坏注册机制/分层；退市信息源走既有 adapter 契约，不硬编码。

## 2. 核心架构决策（本批灵魂）

### 2.1 决策 D1：扫描 full refresh —— 两个 DELETE，同事务

`replace_all(freq, rows)` 改为：
```sql
BEGIN;
DELETE FROM integrity_snapshot WHERE freq=%s AND sid=%s;          -- ①truncate 目标类别（用户核心洞察：快照=该类别扫描时刻全量照片）
DELETE FROM integrity_snapshot WHERE freq=%s AND symbol=ANY(%s);  -- ②清 sid 漂移旧行（补登记后 symbol 从 NULL/旧 sid 归位，防 INSERT 撞 UNIQUE）
INSERT ... (本次 rows，带 sid);
COMMIT;
```
- **为何两个 DELETE 都要**：①是用户要的 full refresh（源数据删了、重扫自然消失）；②防审稿 P1 当年的坑——sid=NULL 未分类行补登记后 sid 变成 astock_daily，若只删 sid=? 会残留旧行、INSERT 同 (freq,symbol) 撞 UNIQUE。②按 symbol 删（不论旧 sid 是什么）精确清掉。
- **事务性**：单 `with get_conn()` + 末尾一次 commit（integrity_snapshot.py:21-35 现状即为单事务）。两 DELETE + INSERT 全在 commit 前，失败整体回滚，不会"truncate 成功但 INSERT 失败=快照清空"。READ COMMITTED 隔离下其他连接看不到中间态（勘查 B 实证）。
- **并发**：锁 `integrity:scan:{freq}:{sid}` 按 sid 隔离；①只删本 sid、②只删本次 symbol 集（来自 symbols_for_sid(sid)，SM 单 symbol 单归一），并发不同 sid 不互删（勘查 B 实证）。
- **sid=NULL 孤例**：两个 DELETE 都碰不到 NULL 行（SQL 三值逻辑 + symbol 不在任何本次集）——机制上接受 NULL 行滞留（历史孤例），由本批迁移一次性清 158008.OF。未来若再有 NULL 孤例，按同样方式迁移清理或人工介入（低频，不为此加扫描后清理步骤——避免过度工程）。

### 2.2 决策 D2：退市股补登记 —— 走 adapter 契约，不硬编码

**信息源策略（待双盲审裁定，我倾向方案 A）**：
- **方案 A（推荐）**：扩展 `pull_stock_basic_raw` 支持 `list_status` 参数透传（adapter 契约内），新增一个 sync 项 `delisted_list`（list_status='D' → asset_static_info + SM），与 `astock_list`（'L'）并列。理由：语义清晰（在市/退市两个数据源）、不改现有 astock_list 行为、可独立启停。代价：多一个 sync_config 行 + 一次 API 调用。
- **方案 B**：改 `astock_list` 一次拉 'L'+'D' 合并（Tushare stock_basic 单值 list_status，需 adapter 内两次调用合并）。理由：不新增 sync 项。代价：改变 astock_list 语义（它在册=在市，混退市股可能影响其他消费者如 `_get_symbols_for_kind` 取 static_symbols 的范围？——注意 delisted_list 也写 asset_static_info，同样有此风险，见下）。

**关键边界（两方案都要处理）**：补登记写 `asset_static_info` + SM，但 **不能让退市股进入 daily 拉取清单**。`_get_symbols_for_kind`（engine.py:4163）取的是 `static_symbols WHERE coalesce(delisted,false)=false`，**不是** asset_static_info——所以退市股即使写进 asset_static_info+SM，也不会被 astock_daily 拉取（正确：退市后不拉新 bar）。SM 有登记只是让 sid 派生/完整性扫描能识别它。这个"SM 有、static_symbols 无"的状态是职责分离的预期结果，不是 bug。

**delist_date 口径**：实测 5 只 delist_date=bar last+1 交易日 > last，`min(last,delist_date)=last` 截断不触发、pct=100%。所以补登记后它们归入 astock_daily 页签显示 pct=100%（数据齐全），不需要特殊"退市后不算缺口"处理——数据本身就没有退市后 bar。delist_date 截断逻辑（已存在）作为"万一有退市后误拉 bar"的兜底保留。

### 2.3 决策 D3：158008.OF 孤例清理并入迁移

- 新增迁移 0219（head 0218→0219）：`DELETE FROM integrity_snapshot WHERE freq='1D' AND symbol='158008.OF'`。bar 已删（V2-5 后手工）、快照滞留，本迁移清掉。
- downgrade no-op（旧缓存无独立价值、下次扫描按真源重建）。当前阶段无正式用户。

### 2.4 决策 D4：未分类页签文案（可选，待裁定）

- 补登记退市股 + 清 158008.OF 后，未分类页签理论上为空（0 条）。空页签是否保留？我倾向保留（fail-safe 兜底：未来再有未登记 symbol 仍有去处），并在 i18n `unclassifiedHint` 注明"含退市/场外等非追踪标的，其状态非同步缺口"。审稿裁定保留 or 隐藏空页签。

## 3. 契约（自包含）

### 3.1 层1 `data_platform/integrity_snapshot.py`
```python
def replace_all(freq, sid: str, rows: list[dict]) -> None:  # 加 sid 参数（full refresh truncate 目标）
    # DELETE freq=? AND sid=? ; DELETE freq=? AND symbol=ANY(待插集) ; INSERT(带sid) ; 单事务 commit
```

### 3.2 退市补登记（层1 adapter + 层2/3 sync）
```
adapters/tushare_adapter.py: pull_stock_basic_raw 增 list_status 参数透传（已有，:392）——改为由调用方传入
data_sync/engine.py: 新增 _sync_delisted_list(cfg,...) 或扩展 _sync_astock_list 合并 'D'（§2.2 裁定）
  → 写 asset_static_info（list_status='D'）+ _sm_upsert(category='stock', delist_date=r[6])
sync_config/seed: 新增 delisted_list 行（若方案 A），api=pro.stock_basic, pg_table=asset_static_info
```
读写表：`security_master`（写退市股属性）、`asset_static_info`（写退市股静态）、`integrity_snapshot`（扫描 full refresh）。

### 3.3 迁移 0219（server/migrations/versions/0219_...py）
- upgrade：`DELETE FROM integrity_snapshot WHERE freq='1D' AND symbol='158008.OF'`。
- downgrade：no-op（注释说明）。

### 3.4 层4 API（risk.py）
- `POST /api/data-integrity/scan`：调 `replace_all(freq, sid, rows)`（多传 sid）。其余不变。

### 3.5 消费者（无变化，事务隔离保证）
- read_page/read_all/latest_scan_time/aggregate_for_sync_ids/plan_repair/GET data-integrity/sync-config/Dashboard——全部不变（勘查 B 实证：提交前看不到中间态）。

## 4. 不做（范围铁律）
- 不改 `delist_map_bulk`/`expected_bars` 截断逻辑（现成、对本案不触发但保留兜底）。
- 不改 repair_sync_task 回补逻辑（退市前缺口照常回补是既有行为）。
- 不改 V2-5 的 sid 派生单一真源（补登记走既有 `_sid_from_cat_freq`，category=stock→astock_daily）。
- 不改 `static_symbols` 拉取清单（退市股不进，正确）。
- 不插件化、不动 markets.py category 词表（退市股 category=stock 已在词表）。

## 5. DoD（六面，逐条可执行）
| 面 | 验收 |
|---|---|
| 数据 | 迁移 0219 后 prod `SELECT count(*) FROM integrity_snapshot WHERE symbol='158008.OF'`=0；SM 中 5 只退市股有行（category=stock, delist_date 非空）；asset_static_info 有 list_status='D' 行 |
| 写入 | 扫 astock_daily 后快照里 astock 行数正确、无其他 sid 行被误删；删 bar 的 symbol 重扫后快照行消失（full refresh 实证）；模拟补登记（sid 漂移）不撞 UNIQUE |
| 读展示 | 5 只退市股归入 astock_daily 页签（pct=100%）；未分类页签空或仅剩未来孤例；Dashboard/sync-config 数字不变 |
| 可观测 | 迁移后未分类页签不含 158008.OF；扫描 warning 语义不变（恒 0，未分类为静态视图） |
| 测试 | replace_all 两 DELETE 测试（sid truncate + symbol=ANY 清漂移）；单事务回滚测试（INSERT 失败快照不空）；退市补登记测试（delist_date 写入 SM + sid 派生归 astock_daily）；迁移 0219 测试；全量绿 + 守门绿 |
| 文档 | D28/接口契约.md 完整性段补 full refresh 语义 + 退市生命周期；V2 主方案留指针 |

## 6. 待决（双盲审独立裁定，不许照抄我的倾向）
1. **信息源方案 A vs B**（§2.2）：A=新增 delisted_list sync 项；B=扩展 astock_list 合并 L+D。我倾向 A（语义清晰、不改 astock_list 行为）。裁定哪个？
2. **空未分类页签**：补登记+清理后为空，保留（fail-safe）还是隐藏？我倾向保留 + 文案说明。
3. **两个 DELETE 顺序**：先 sid 再 symbol，还是反过来？我查证实 DELETE 不产 UNIQUE 冲突、先后结果集相同（勘查 B），顺序无语义差异——审稿确认是否需固定顺序+单测钉。
4. **迁移 0219 独立性**：并入 V2-6 一次上产（用户已定），确认无异议。

## 7. 实施顺序（八步法）
方案双盲审 → 仲裁整篇重写定稿 → 任务文件（契约自包含）→ 任务双盲审 → 编码（迁移0219/层1 full refresh/退市补登记/测试）→ 代码双盲审 → 单测守门 → 提交 → staging→prod → 集成测试 + 收官五步。
