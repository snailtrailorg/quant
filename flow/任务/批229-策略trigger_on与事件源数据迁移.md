# 批 229 · 策略数据模型迁移：trigger_on / factors[].source / snapshot / backtest_verified

> 立项 2026-12-21（方案 §3.3/§3.4/§8 P1）。
> 关联：批223（factor_def input）、批225（预置因子行）

## 目标

strategy_config 新增 trigger_on 列并重建只读 trigger；回填 strategy_config 与 live_task.strategy_snapshot 的 factors[].source/trigger_on；重置 combo backtest_verified；不可推导的存量配置 fail-closed 列清单。

## 现状（已实证）

| # | 事实 | 锚点 |
|---|---|---|
| 1 | strategy_config 无 trigger_on/factors[].source；signal_trigger 是 0202 pre_open CHECK 锁旧列 | web_api/routes/strategy.py:202；0202 迁移 |
| 2 | strategy_config_readonly_guard 由 0226 重建，受保护列含 factor_ids 等，不含 trigger_on | 0226 迁移 |
| 3 | live_task.strategy_snapshot 创建时固化（trading.py:181-190），0228 已同步迁移 type/params | 0228 迁移 |
| 4 | 预置策略 preset_combo_trend_confirm / preset_combo_ma_dev / preset_py_cb_double_low 定义在 0224/0227，0228 改 type | 0224/0227/0228 迁移 |
| 5 | 多频 combo 现由每个 freq 回调驱动同一批因子，source 不可唯一推导 | strategy.py:299-317 |

## 依赖（就绪）

- 批223（0229 schema/校验）；批225（0230 预置因子与预设策略 factors 更新）。迁移序列：0229→0230→0231。

## 引用（设计 / 方案）

- flow/方案/策略多事件源因子缓存与组合架构-方案-20261220.md §3.3、§3.4、§8 P1

## 产出

- 迁移 server/migrations/versions/0231_strategy_trigger_on_and_sources.py：加列、重建只读 trigger、回填 strategy_config + live_task.strategy_snapshot、重置 combo backtest_verified、扫描歧义/双低引用。
- 改 server/src/data_platform/migration_policy.py（若需 offline-atomic/声明；当前不新增破坏性 DDL 则按普通迁移）与 schema_expectations.txt（strategy_config 列更新）。
- 新增 server/tests/test_231_strategy_event_source_migration.py；改 test_batch102b_okx.py head 断言。

## 限定范围

只做迁移/数据模型回填与迁移测试。**不碰** API/前端字段展示（232）、运行时消费（231）、预置因子定义内容（225）。

## 接口契约

- DDL：ALTER TABLE strategy_config ADD COLUMN trigger_on TEXT NULL；UPDATE strategy_config_readonly_guard 重写，将 OR NEW.trigger_on IS DISTINCT FROM OLD.trigger_on 加入受保护列；其他受保护列保持不变（含 factor_ids）。
- 回填输入映射：factor_def 表提供 identifier -> (type,input,window)；策略 rows：id,type,factors,params,drive_freq,freqs,trigger_on（新列）,backtest_verified；live_task rows：id,strategy_id,snapshot。
- 回填算法（strategy_config 与 snapshot 各自独立应用，幂等）：
  1. type=python：factors=[]（不写 source），trigger_on=NULL；snapshot 同步。
  2. type=combo：对每个 factors 条目 name -> factor_def：
     - input in (tick_orderbook,tick_trade)：source = input；
     - input=bar：若 freqs 为空 -> source=normalize_source(drive_freq)（drive_freq 仅 bar_minute/bar_daily 映射 bar_1min/bar_daily）；若 freqs 恰 1 个 -> source=normalize_source(freqs[0])；若 freqs 多个 -> 无法唯一推导 -> 加入 ambiguous 列表并最终 raise RuntimeError 列清单，不写入；
     - factor_def 不存在/双低引用：加入 unmapped 列表并 raise RuntimeError。
  3. 特殊预置：preset_combo_trend_confirm 显式 source：preset_ma_dev->bar_1min、preset_daily_ma_dev->bar_daily，trigger_on=bar_1min；preset_combo_ma_dev source=bar_1min；preset_py_tick_obi 等 Python trigger_on=NULL。
  4. 计算策略事件源集合 sources={slots.source}；若 |sources|==1 -> trigger_on=NULL（缺省唯一源）；>1 -> trigger_on 若显式规则未给则取 normalize_source(drive_freq) 若其在 sources 中，否则加入 ambiguous 列表并 raise；校验 trigger_on∈sources 或 'any'。
  5. combo：UPDATE backtest_verified=false（含 read_only 行，需 GUC allow_template_write='on'）；enabled 不改；snapshot 不存在 trigger_on 字段时补 null/规则值。
  6. 迁移结束断言：所有 combo factors[].source 非空且合法；无 preset_double_low 引用；combo backtest_verified=false；snapshot 与规则一致。
- 迁移错误语义：发现歧义/unmapped/双低引用 -> 事务回滚 + RuntimeError 列出具体 strategy ids / task ids；由上线前扫描脚本先输出清单（scripts/ 可加一次性检查，非运行时）。
- 上线顺序（写进任务验收/部署清单）：停所有 type=combo 的 running live_task -> 执行迁移 -> 重启任务；不自动改 live_task.status。

## 验收标准

- cd server && pytest tests/test_231_strategy_event_source_migration.py -q → 全绿（单源/多源/多频歧义/python/预置/snapshot/backtest_verified/trigger reset/只读 trigger 保护）
- 迁移在测试库 upgrade 0229->0230->0231 + downgrade 0231->0228 幂等可执行（strict）
- cd server && pytest tests/ -q → 全绿
- 预迁移扫描脚本对 dev 库输出 0 条歧义（或实际清单）

## mock 方式

迁移测试库用现有 alembic fixture/临时 schema（参考已有迁移测试）；纯回填函数可用 dict rows 单测；不连生产。