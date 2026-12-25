"""runbook 单源映射（W3 通知收官批 2026-09-01）。

code → {label, guide}：通知结构化标识 → 展示名+一句话处置。
- 消费方①：站内通知（前端 GET /api/runbook → MainLayout 缓存 → chip/guide 渲染）
- 消费方②：订阅推送（dispatch 发送链组装"▸ 处置"行——批39 webhook 退役后唯一组装点）
- **暂仅中文**（多语言债：governed by multilang-architecture，en 版本批后补）
一致性防线：直调打码点 code 字面量 ⊆ RUNBOOK 键（tests/test_notify.py 一致性测试跑 collect 断言；
wrapper 变量透传链测不到——main._alert / make_alert 注入链靠人工对照，见测试盲区声明）。
"""

RUNBOOK: dict[str, dict] = {
    # ——— L3/SA4 自愈族（scheduler） ———
    "l3.failed":        {"label": "L3 拉起失败", "guide": "systemctl start 非零退出——查 journalctl -u <unit> 与 StartLimit 窗口；L3 按 300s 周期重试。"},
    "l3.pull":          {"label": "L3 自动拉起", "guide": "期望源在而 systemd 无实例——若非预期，先在 Web 停任务或打 hub 维护标记。"},
    "l3.skip-valkey":   {"label": "L3 fail-closed 跳过", "guide": "Valkey 不可达无法验租约，本轮不拉起（防盲拉第二实例破坏 fencing）——查 Valkey。"},
    "sa4.restart":      {"label": "SA4 自动重启", "guide": "崩溃退避拉起中；连续出现查该单元 journalctl 归因首个异常。"},
    "hub.maint":        {"label": "hub 维护窗跳过", "guide": "维护标记在场 hub 不自动拉起——维护完成删标记（TTL 4h 自动过期）。"},
    "unit.failed":      {"label": "单元 Failed", "guide": "OnFailure 钩子告警——journalctl -u <unit> 归因；EX_CONFIG(78) 类不重启需人工。"},
    "unit.config-err":  {"label": "单元配置错", "guide": "EX_CONFIG 78 配置错误不自动重启——核对任务配置/凭证后手动 start。"},
    # ——— 批 7 告警分发（2026-09-02） ———
    "alert.push-failed": {"label": "告警推送失败", "guide": "外推通道发送失败——设置→告警 查通道状态并测试；连续失败查 risk worker journalctl 归因。"},
    "alert.test":        {"label": "告警测试", "guide": "设置→告警 的通道测试消息（人工触发），无行动项。"},
    "im.first-seen":     {"label": "飞书新用户首见", "guide": "首次给 bot 发消息者已按 default_role 自动登记（同时成告警收件人）——非预期则到 设置→集成→IM→用户管理 调整。"},
    # ——— 数据面（hub/worker） ———
    "deps.exhausted":   {"label": "依赖探活耗尽", "guide": "PG 持续不可达超 10 分钟——查 PG 服务与网络；runner 已退出待 systemd 重试。"},
    # ——— 批 159 备份收编（2026-10-31） ———
    "backup.failed":    {"label": "数据库备份失败", "guide": "pg_dump/gzip 双 rc 校验或空间预检不过（四道防线详情方案批159）——查 journalctl -u quant-celery-worker 备份段与磁盘余量；恢复前旧备份仍在 /home/quant/backups（保 3 份）。"},
    "backup.stale":     {"label": "数据库备份水位异常", "guide": "最新成功备份超 26h（步4盲审：expires 静默丢弃/队列占满的观测面）——查 beat 状态与 data 队列积压；必要时手动触发 backup_db。"},
    "warmup.degraded":  {"label": "暖机供给不足", "guide": "因子声明窗大于实得历史（瞬态，同步层追；批 118 判定三分支）——任务已降级启动，查数据同步缺口（sync_gap）与标的是否过新；因子窗口内值可能不准。"},
    "frozen.stream":    {"label": "流异常冻结", "guide": "流序号跳变/不可信 bar（数据污染事实）——流衔接自动解/人工解（Web 或 IM 发起→Web 确认）；SELL 不受限。"},
    # 批 76 F2：解冻两通道（自动/人工）——冻结不再以重启为唯一解
    "frozen.auto":      {"label": "冻结自动解除", "guide": "seq 跳变冻结随流衔接自动解（rewarm 已补历史）——无需行动；反复出现查源侧断流。"},
    "frozen.manual":    {"label": "人工解冻", "guide": "管理员已确认当前数据状态（Web 或 IM→Web 确认链）——冻结解除、BUY 恢复；非预期则查风控/审计。"},
    "frozen.intercept": {"label": "冻结期拦截 BUY", "guide": "不可信 bar/流 gap（数据污染事实）——流衔接自动解或人工解冻（Web/IM→Web 确认）；SELL 不受限。"},
    "buy.blocked":      {"label": "BUY 拦截(数据不新鲜)", "guide": "bar 停更>300s 或 hub 心跳丢失——查 hub 状态与行情流；恢复后自动放行。"},
    # 批237：执行意图（exec_intent）运行时告警码
    "intent.expired":      {"label": "执行意图过期", "guide": "执行窗结束无成交——不隔日补单；查窗口分钟 bar/停牌/一字板与 td_exec 成交回报。"},
    "intent.rejected":     {"label": "执行意图拒单", "guide": "paper 风控或 WAL 拒绝——查 risk_log/order_log 与账户资金可卖仓；不伪报成交。"},
    "intent.planner_error": {"label": "执行计划器异常", "guide": "单条意图或游标写入异常——查 exec-planner 日志与 Valkey exec:intent:signals:*；防重复切片。"},
    "buy.blind":        {"label": "任务盲视", "guide": "hub 心跳丢失或 bar 停更——数据面不驱动决策中；查 hub 与流消费。"},
    "hub.xadd-fail":    {"label": "hub XADD 失败", "guide": "bar 写流失败即丢当根——查 Valkey 流。"},
    "hub.lease-lost":   {"label": "hub 租约丢失", "guide": "另一实例在位或存储异常，实例已退出——systemd 接管；持续出现查是否双实例。"},
    "emq.md-error":     {"label": "EMQ 行情错误", "guide": "EMQ 行情服务器返回错误（OnError）——查 hub journalctl 归因 error_id；连接已标记断开，需重启 hub 恢复（自动重连待后续版本）。"},
    "emq.sub-fail":     {"label": "EMQ 订阅失败", "guide": "EMQ 行情订阅被拒（返回非 0 或 error_id 非 0）——核对标的是否有效/在支持范围，或在集成中心查东财极速行行情权限。"},
    "runtime.fatal":    {"label": "运行时致命退出", "guide": "事件线程死亡/看门狗类致命——systemd 自动重启；journalctl 归因首个异常。"},
    "runtime.guard":    {"label": "运行时守卫拦截", "guide": "handler 异常被守卫拦截（一次异常=永久失聪防线）——journalctl 看首个 traceback。"},
    # ——— 对账/交易域 ———
    "reconcile.error":  {"label": "三账对账异常", "guide": "对账台账有差异——到风控-对账处置台逐条处置。"},
    "reconcile.open-orders": {"label": "在场委托残留", "guide": "对账发现未成交在场委托——确认是否预期；非预期人工撤单。"},
    "reconcile.wal":    {"label": "WAL 残留", "guide": "订单时序日志残留未闭环——核对订单终态，处置台账。"},
    "risk.halt-edge":   {"label": "熔断沿撤单", "guide": "进入熔断瞬间已撤全部在场委托——查熔断归因（风控面板）。"},
    "risk.cancel-query-failed": {"label": "券商在途查询失败（撤单跳过）", "guide": "在途查询 None/异常，批205 fail-closed 未盲撤；查券商会话与 queryUnfinishedOrdersEx，人工核对柜台在途单。"},
    # ——— 数据/同步 ———
    "data.disconn":     {"label": "数据断连", "guide": "行情/数据源连接断开——查 dataops 数据源页与适配器状态。"},
    "data.adj-degrade": {"label": "复权因子降级", "guide": "积分不足复权接口降级——跨除权日因子暂不可用；积分到账后触发回补。"},
    "sync.status":      {"label": "同步状态", "guide": "数据同步完成/失败状态——dataops 同步日志归因。"},
    "sync.gap":         {"label": "数据缺口", "guide": "对账检出缺口（per-date 已内联重拉、仍缺者落 sync_gap）——dataops 查 `sync_gap` 表 state='open' 行；长期停留＝存量缺口，须人工裁定（补拉/改 retention/换源）。**取数配方（批 110）**：`sudo -n /usr/local/sbin/quant-journal -u quant-celery-worker@quant --since \"1 week ago\" | grep gap_reconcile` ⇒ 每 scope 一行结构化摘要（含 `round_id`/`N`/`hit_ge_N`/`sm_covered/sm_total`/`budget_exceeded`）；母设计 §八.5 的删除门控判据由该摘要自动判定（连续 N 轮同缺口＝`hit_rounds>=N`）。"},
    "sync.universe_missing": {"label": "对账宇宙缺失", "guide": "per-symbol 对账的标的宇宙取自 `security_master`，**该 category/exchange 零行** ⇒ 期望集为空、对账静默失效（列表同步未跑/未写 SM）。查 dataops 数据源页该 provider 的列表同步与 SM 填充链；**不得**用外部 instruments 列表替代（对账是本地审计动作）。"},
    "sync.inception_cover_low": {"label": "inception 可及性异常", "guide": "两种形态：① `security_master.list_date` 覆盖率**连续多轮**不足（≥2 轮）⇒ 该 scope 缺口被 §5.4 的 uncertain **永久静默抑制**（抑制本是安全网，失修即变盲区）——查刷新链是否持续探不到源（crypto 看代理出口）；② **互证闸不符**：`engine._RECONCILE_UNKNOWN_INCEPTION` 的声明与实测「有 symbol 且 list_date 空」漂移 ⇒ 复核声明集（源可及性可能已变）。"},
    "sync.local_unreadable": {"label": "对账本地不可读", "guide": "`_local_dates_map` 对 bar 表**整 scope**读取失败（表未建/权限/连接）⇒ 该 scope 全族转 `uncertain`（**不是**「无缺口」）——bar 表系统性不可读时，真实大段缺失会被压成不确定且**只**在 journal 摘要留 `uncertain=N`。查该表是否存在、连接与权限；这是**观测盲区的补救告警**（与 `sync.universe_missing` 同级）。"},
    "sync.reconcile_budget": {"label": "对账体量超阈", "guide": "本轮该 scope 的**落表行数**超 `engine._GAP_ROW_BUDGET[kind]` ⇒ **不落主张**（该 scope 当轮缺口**不报**＝显名取舍「用漏报换稳定」，以本告警替代静默）＋ 其判据不许过门。通常预示窗口下界/期望集算错或库被污染——查 floor 计算与 bar 表；确需放宽时调 `_GAP_ROW_BUDGET`（按族字典，daily/minute 量级差大）。"},
    "data.pollution": {"label": "复权因子污染扩大", "guide": "批 171j：bar_1D stock 品类 NULL adj_factor 较前日**递增**（近 3 日窗）——attach 静默降级信号（`pull_adj_factor` 返回 None/空 ⇒ adj_map={} 部分缺失无告警——supply 路径 base.py :505 间歇形态）。查 journal 当日 16:30 波次 adj_factor 接口调用；修数=慢扫 `POST /api/sync/adj-factor-backfill`（积分保护：手动触发）；连续多日 warn=attach 持续失败，属修复映射面。fund/cb/binance NULL=预期形态不告（因子覆盖面差异）。"},
    "disk.warning":     {"label": "磁盘告警", "guide": "磁盘余量触警——清理 var/log 与旧 release（GC 保 N=5）。"},
    # ——— 健康监控 ———
    "health.iface-down":   {"label": "接口健康异常", "guide": "PG/Valkey 有离线——查 /observe 健康页与对应服务。（LLM 离线已拆 health.llm-degraded。）"},
    "health.llm-degraded": {"label": "LLM 网关主备全挂", "guide": "批 171k：gateway.chat 返回空内容=所有 provider 不可用（单点抖动由 N 行容灾链吸收——见到本告警即主备全挂）。查 /observe 健康页 llm 分区与 llm_gateway 日志（DeepSeek 主/GLM 备的 key 与网络）。"},
    "health.channel-down": {"label": "通道连通异常", "guide": "数据/通知通道离线——查 dataops 数据源页与通道配置。"},
    "health.schema-drift": {"label": "schema 漂移", "guide": "列级校验发现缺失列——核对迁移是否全跑（alembic current）。"},
    "health.schema-off":   {"label": "schema 校验禁用", "guide": "校验开关被关——确认是否有意，防漂移盲区。"},
    "health.recovery":     {"label": "健康恢复", "guide": "组件恢复正常（信息性）。"},
    "health.component":    {"label": "组件阈值告警", "guide": "健康组件指标越限——/observe 健康页看趋势归因。"},
    # ——— 安全态势（批 120） ———
    "security.baseline_change": {"label": "安全基线变更", "guide": "安全扫描基线 diff 检出变化（新增监听端口/lock 外新增包/ssh 配置翻转）——/observe 安全 Tab 看当日 diff 项；非预期变更须归因（部署引入 or 环境漂移），ssh 翻转优先处置。"},
    "security.stale":      {"label": "安全扫描停摆", "guide": "vulns 分区连续 2 轮 degraded（缺 grype/syft、grype DB 拉取失败或 worker 异常）——装位见 bootstrap.yml 扫描器断言；查 quant-celery-worker 日志与 shared/grype-db，处理后手动重扫（安全 Tab 刷新按钮）。"},
    "security.recovered":  {"label": "安全采集已恢复", "guide": "vulns 分区恢复正常（此前连续 ≥2 轮 degraded）——无需行动；若反复出现，查 grype DB 更新与 data 队列稳定性。"},
    "security.vuln_new":   {"label": "新漏洞", "guide": "grype 检出当日新漏洞（first_seen=当日，只告一次）——/observe 安全 Tab 漏洞列表看详情与修复版本；升级走正常发布管道。"},
    # ——— 平台杂项 ———
    "task.failed":      {"label": "后台任务失败", "guide": "任务管理器登记失败——任务列表看错误详情，重试或修配置。"},
    "llm.budget":       {"label": "LLM 预算预警", "guide": "用量接近预算上限——设置页调额或收敛调用方。"},
    "email.failed":     {"label": "邮件最终失败", "guide": "发件箱最终失败——查 SMTP 配置与收件域投递链（发件箱页有 last_error）。"},
    "factor.drift":     {"label": "因子漂移", "guide": "实盘 vs 回测因子偏差超限——核对数据口径与因子参数。"},
    # ——— 批 171s 急停全平（2026-11-10） ———
    "emergency.incomplete": {"label": "急停全平未竟", "guide": "重试用尽/绝对超时/连续无同源行情仍未平完——按紧急处置页 pending/no_quote 清单人工核对券商持仓与在场委托，必要时补挂平仓。"},
    "emergency.interrupted": {"label": "急停线程中断", "guide": "进程退出前 drain 超时、在飞平仓已中断——人工核对券商委托与持仓，必要时补挂平仓。"},
    "emergency.valkey_down": {"label": "急停同源行情全断", "guide": "Valkey 不可达致急停无同源报价、已停止空转——查 Valkey 服务与网络，恢复后重发一键清仓。"},
    "rules.missing": {"label": "交易规格缺失", "guide": "security_master/band_rules 无该标行=开仓 fail-closed。补规格行（系统管理→系统权限/规格）后 cfg:version 自动生效。"},
    "md.license_denied": {"label": "行情授权拒绝", "guide": "该标的未在账号 data_license 白名单内，hub 跳过订阅并告警。到 规格→账户 data-license 补类别或标的（空值=不限制）。"},
    "slot.lost": {"label": "会话号被抢占", "guide": "本实例的 TD terminal_id 租约被另一进程接管，已立即退出避免双会话。查是否有重复任务实例；systemd 会退避重拉。"},
    "iface.mapping_missing": {"label": "交易接口缺取价映射", "guide": "已启用交易接口无 td_md_map——清仓将报 MAPPING_MISSING。到集成中心→交易接口→编辑映射补主备；保存后进程 2–45s 重启生效。"},
    "iface.subscription_fail": {"label": "行情订阅失败", "guide": "hub 订阅异常计数增长——查该 md 接口的标的/授权与网关日志；EMQ/XTP 拒收详情见 journalctl -u quant-md-hub@<code>。"},
    "iface.idle_dispatch": {"label": "向空闲接口下发", "guide": "命令命中 enabled=false 的接口，已按 IFACE_IDLE 拒绝（不写 order_log）。核对下发目标是否包含停用接口，或恢复该接口 enabled。"},
    "mapping.changed": {"label": "取价映射变更", "guide": "td_md_map 已变，任务进程退出重启以切换取价源（防 hub 订阅与任务取价双源分叉）。无需处置；若反复告警查映射编辑是否循环触发 cfg:version。"},
    "rules.stale": {"label": "规则快照过期", "guide": "规格表读取失败，进程沿用上次成功值并告警。查 PG 连通性；恢复后 cfg:version 变更会自动重载。"},
    "rules.tick_unverified": {"label": "tick 未核验", "guide": "该品种 tick_size 是历史填充（非交易所事实）。实盘前校正 security_master.tick_size，否则取整价可能非法。"},
    "rules.preflight": {"label": "规则预检失败", "guide": "启动时规则加载异常（规格表不可读/动态规则未注册）。查日志首个异常；修复前开仓一律拒单。"},
    "emergency.worker_error": {"label": "急停线程异常", "guide": "急停专用线程顶层异常（已留痕+告警）——journalctl 查该任务首个异常，必要时人工处置持仓。"},
}
