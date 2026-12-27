# 批243 安全扫描 source 残留定点修复 · 方案（实施后终态）

> 事实依据：`flow/审查/批243-事实附录.md`。范围：后端采集 SQL + 前端提示/来源图例 + 守门测试 + 架构文档。
> 设计思维对齐：真源唯一（`scanner` 为 `security_finding` 唯一扫描器列，与 0213 迁移及 `schema_expectations.txt` 一致）；失败语义显式（删列漂移由 AST 守门测试拦在编码期）；可观测（过期提示报真实小时数）；不堆兼容层、不做迁移治理。

## 1. 后端根因修复
`server/src/health_monitor/security_collector.py`：
- `_upsert_findings` INSERT 去掉 `source` 列与 `'grype'` 值，只写 `scanner`（11 列/11 值/9 参数对齐）；docstring `source='grype'` → `scanner='grype'`，删去已过期的批185「双写/下一发布 contract 删 source」批注（0213 已落地）。
- `_backfill_descriptions` SELECT 加 `scanner='grype'`（对齐 UPDATE 条件、防存量行占满 20 行补齐上限）；UPDATE `WHERE source='grype'` → `WHERE scanner='grype'`。
- 不改任何迁移：生产 head 0234 已删列；本批纯代码对齐唯一真源。
- 保留 `_backfill_descriptions` 既有 fail-soft（批126 设计契约，由 `test_exception_fail_soft` 守门）；SQL 正确性由 AST 守门 + 真库扫描验收保证。

## 2. 守门测试
`server/tests/test_batch120_security.py` 增 `TestNoFindingSourceColumn`（2 例）：
- AST 遍历 `server/src/**/*.py` 的 `Constant`/`BinOp(Add)`/`JoinedStr` 字符串，筛出以 SQL 关键字开头且含 `security_finding` 的语句，断言不出现 `source` 标识符（查得 9 条 SQL，非空守门）；可拦 `SELECT source`/`WHERE source IN`/`ORDER BY source` 等形态。
- 断言 `_upsert_findings` INSERT 与 `_backfill_descriptions` UPDATE 均使用 `scanner`。

## 3. 前端同源修正
`web/src/components/SecurityTab.vue`：
- `srcCounts` / 模板 `:key` / `srcDotClass`：`f.source` → `f.scanner`（`_enrich_findings` 只返 `scanner`，修掉 `undefined N` 图例）；色点映射改 `'grype': 'info'`。
- 过期提示：`staleAgeHours`（无效 `created_at` → `Infinity`，保证 `stale=true` 不丢告警；未来时刻钳 0）；`stale` 阈值仍 >26h；`staleHours` 输出整小时或 `'—'`。模板 `t('secpage.stale', { h: staleHours })`。
- 三语 `web/src/locales/index.js:1531/3090/5154`：`数据过期（已 {h}h 未扫）` / `Data stale (no scan for {h}h)` / `資料過期（已 {h}h 未掃）`。
- 不做「更新漏洞库触发扫描」合并：批190 三任务拆分是刻意设计，刷新扫描结果应点「重新扫描」。

## 4. 文档
`docs/architecture/A07-系统安全态势页.md:52`：唯一键 `source+pkg+vuln_id` → `scanner+pkg+vuln_id`。
`docs/design/D18-表结构参考-生成.md` 为 2026-10-23 生成快照（头部注明「勿手改，随迁移重跑」），不动。

## 5. 验收结果
- 步 2 方案双盲审 A/B：A FAIL（P1 前端 `f.source` 漏改、P2 空值/文档/异常语义），B FAIL（P1 守门覆盖与验收可执行性、UI 边界）；全部在编码期闭合。
- 步 4 代码双盲审 A/B：A PASS（P2 守门正则），B FAIL（P1 真库验收待执行、P2 UI 脏值/`_backfill` SELECT 范围）；P2 当场闭合，P1 由步 8 生产真跑闭合。
- 测试：`pytest` 全量 4254 passed, 4 skipped（新增 2 例安全守门）；ruff F/E9 净增 0；`npm run build` 绿。
- 发布与真库证据：见 `flow/审查/批243-真库验收证据.md`。
