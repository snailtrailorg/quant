# 多市场混合量化交易平台 · 协作约定(Claude Code / Codex 共用入口)

> `AGENTS.md` 软链到本文件，两个工具读同一份。**真相源在文件里，不在对话里。**
> 本文件是**运行时合同**：精要规则 + 约束 + 指针。完整详规在 `flow/规范/`。
>
> **分层铁律**（2026-08-19 模块归位，tests/test_layering.py 断言守门）：`quant_common`（层 0 底座，禁业务依赖）← 数据/服务层 ← 应用层 ← 入口层（web_api/feishu_bot 组合根）；下层禁 import 上层（lazy 计入）；共享工具放 `quant_common`、业务逻辑不寄生 HTTP 入口（**新路由禁内联 SQL/get_conn——SQL 下沉 `data_platform` 等层 1-2 模块，`tests/test_no_sql_in_new_routes.py` 断言守门**）。
> **路由认证守门**（2026-09-30，`tests/test_route_auth_gate.py` 断言守门）：每条 HTTP/WS 路由必须挂 `require_authenticated`/`require_perm` checker，且**必须经 `Depends()` 包裹**——直接写成参数默认值（`_u=require_perm("k")`）=依赖工厂静默短路，checker 永不运行、裸请求 200（批79 遗留坑，全仓仅 2 处），绑定扫描扫不到这类漏挂。合法无认证端点（login/register/health/metrics/webhook 等 15 条）须精确命中白名单，白名单反向校验防腐化；**新增或改动端点后必跑本测试**。
> 项目记忆在 `~/.claude/projects/-home-bernard-Projects-quant/memory/MEMORY.md`（持久化，跨会话）。
  - 服务器部署信息：`server-info.md`（IP/OS/路径/分库/备份/密钥）
  - 部署机制：**`docs/architecture/A06-部署管道架构.md`（真源：架构/账号权限/八阶段/回滚语义/炸半径清单）** + 记忆 `deploy-mechanism.md`（速记，可能滞后于 A06）
  - **部署机制操作纪律**（批 121 立）：**不越权尝试、不绕架构自创脚本/命令**——权限不够（sudoers 白名单只认 wrapper）停下要通道（michael/用户），连上服务器换姿势重试是纯浪费；**常规操作（部署/回滚/查日志）走 `deploy/DEPLOY.md` 速查节**（一页，不读全档）；**改机制（release/bootstrap/wrapper/sudoers/nginx conf）必先通读 A06 + §11 输入→消费者地图**（改输入先查表知下游），权限全景见 A06 §3.6
  - 服务列表：`server-services.md`（systemd/Polkit/Nginx/日志）

## 目录地图

- `flow/` — 控制层（项目"怎么跑"）：章程 / 计划 / **`待办.md`（未闭合项索引，单一真相源）** / 进展 / 决策 / 踩坑 / 规范（索引 `规范/README.md`）/ **`任务/`（任务执行规格，批号命名 `批xxx-描述.md`，被待办索引引用；完成后归档 `docs/obsolete/任务归档/`）** / `方案/`（待定稿方案）
- `docs/` — 内容层（项目"做出什么"），五层（2026-09-24 文档体系重构）：
  - `docs/architecture/` — **架构级真相**：总体方案（`A01-总体设计` ～ `A05-多账号源架构设计`）+ **部署管道（`A06-部署管道架构`）** + 跨模块契约（`接口契约.md` + `模块契约/` 19 份）
  - `docs/design/` — **模块设计 + 横切规范（纯知识，D 系列编号）**（`D01-llm-gateway` ～ `D26-市场接入架构`）——任务规格已迁 `flow/任务/`（2026-09-25 规则变更）
  - `docs/manual/` — **操作手册**（面向使用者，索引+因子/策略/回测/实盘/数据源切换/编程手册六册，`server/docs` 镜像随 rsync 部署 + Web 内置 `/help`）
  - `docs/reference/` — **外部参考资料**（第三方 SDK/协议/客户竞品，非原创——`README.md` 有索引）
  - `docs/obsolete/` — **过时归档**（已废弃/已吸收文档 + 已完成任务文件，保留历史不删除——`README.md` 有归档清单与替代对照）
- `server/` - 后端（`src/` Python 3.12 代码 + `scripts/init-seed.sql` + `scripts/systemd/`（单元与 polkit 规则）+ `requirements.txt` + `.env` + `venv/`）。本地开发 + 部署源，整体 rsync（P3 回写 2026-08-20：systemd 实际在 `scripts/systemd/`，根下无该目录）
- `web/` - 前端（Vue3 + Vite，原 `src/web_ui/`）。`npm run build` 后部署 `dist/`
- `deploy/` - **工件化交付（现行，2026-08-26 起在管生产）**：Ansible playbooks（release/rollback/bootstrap 三剧本八阶段+自动回滚）+ inventory（quant-prod/quant-staging 彩排：同路径/同权限/同 sudoers/真 ssh）+ wrappers（**15 只特权通道**，sudoers 白名单唯一真源；仓库另含不装位沙箱专用 `quant-hbfile`）+ collections vendor + 六场景失败注入。**发布=彩排绿后跑 release.yml**（机制全貌详见 `docs/architecture/A06-部署管道架构.md`）
- `scripts/` - 本地 dev 脚本（`dev-init-db.sh`/`dev-init-valkey.sh`/`dev-start.sh`/`verify.sh`）+ 独立运维工具（`migrate-encryption-key.sh`/`test-live-pipeline.sh`/`test_xtp_connect.py`/**`test-migration-roundtrip.sh`**——破坏性/改写过的迁移在 scratch schema 里真跑 upgrade+downgrade 的往返回归，为什么必须存在见 `docs/obsolete/任务归档/批85-破坏性迁移两步走立法.md`）。**不传服务器**。旧 bash 部署链已删除（2026-08-27 git 史可考 40fb5fa，Ansible 接管后回滚周期已过）
- **判据**：协调/推进项目的 → `flow/`；要交付的内容 → `docs/`（知识/文档）或 `server/src/`（代码）

## 开工前必读

1. `flow/charter.md` — 目标 / 范围 / 约束 / 成功标准
2. `flow/plan.md` — 当前计划（**契约**，未确认不要偏离）
3. `flow/进展.md` **「最近 3 条」顶部一条**（历史按周归档 `flow/进展/`）— 上一棒交接棒（做了啥 / 产出路径 / 下一步）
4. `flow/待办.md` - 当前待办跟踪表（**单一真相源**，进展/decisions 不再重复列待办）
5. 项目记忆: `~/.claude/projects/-home-bernard-Projects-quant/memory/MEMORY.md`（跨会话持久化，含所有关键决策与选型）
6. **`flow/交接/`** — **若有当前批的「冷启动简报」，先读它**（一页纸：进行中批次在哪 / 下一步 / 命令配方 / 坑；**指针层、非真源**，重写制、批次上产后淘汰）。**新会话 / 换 agent 接手时这一条最能省时间。**

## 收工前必做

0. **`git push`**（大陆网络 `spe git push`）——远端不同步=收工未完成（教训：118 commits 堆七天跨会话无人发现，2026-08-28）。
1. 在 `flow/进展/<当前ISO周>.md`（周号=`date +%G-W%V`）**最上面追加一条进展**（做了什么/为什么/产出路径/问题→解决/下一步），同步更新 `flow/进展.md` 索引的「最近 3 条」，**并把这条同时贴在回复里**——这就是交接棒。
0.5 **批次收尾五步（2026-10-30 立法，顺序强制——验证通过那一刻执行不得推迟）**：①方案整篇重写为实施后终态（状态文档=重写制，禁头注/附录/时间线补丁；追加制仅限进展/踩坑/decisions） ②待办删完结行 ③任务文件 git mv 归档（当日，禁滞留 flow/任务/） ④进展条+索引顶部条 ⑤push。前置批方案被后批演进的，头注加指针指向后批真源（禁两真源）。
2. 决策追加 `flow/decisions.md`；问题/踩坑追加 `flow/踩坑记录.md`。
3. 文档自检：本轮若动了结构/方向/约定，主动提议更新本文件。

## 核心约束（铁律）

### 平台架构约束
- **实盘三级开关**（AND）：`.env ENABLE_LIVE_TRADING` 总闸 + Web `live_trading_config` 分项（convertible/etf/astock/binance_perp/okx_perp）+ 策略 `enabled`+`backtest_verified`。任一关即拒单（`risk_control.check_order` 前置，拒单/覆写/放行落 `risk_log` 表供风控决策面板审计）。A 股/可转债/场内基金统一走中泰 XTP（`XTPAdapter`），加密走币安/OKX（分项键 `etf`=场内基金全体）。
- **可转债/场内基金（ETF/LOF/封基/REITs）实盘**：走中泰 XTP + vnpy_xtp（Linux 原生），需中泰开户+签协议+资产门槛（待券商确认）。
- **加密合约**：币安/OKX 永续，vnpy 加密网关，低杠杆+逐仓。
- **XTP 每日连接窗**（2026-08-28）：A 股 MD/TD 连接按交易日窗管理——`system_config` 键 `xtp_session_lead_min`/`xtp_session_lag_min`（默认 10/10，即 9:05 建连/15:10 断开，锚点=集合竞价 9:15/收盘 15:00）；任一 ≤0 =禁用（永久连接）。日历读不到=当自然日（fail-open，weekday 故障点消除）。窗内单原语建连（renew→relogin CREATED 直登），窗外 guard `suspend()` 挂起（logout 保持 CREATED）。worker TD 侧窗开沿 60s 节流建连（`_td_connect_due` 纯函数）。
- **运行期 AI 只用国内模型**：DeepSeek（主）+ GLM（备），**不接 Claude/OpenAI 运行期**。Claude Code 仅作开发助手。LLM 网关按 `priority` 全局主备容灾。
- **单系统 RBAC**：四内置组 Admin/Trader/Analyst/Viewer（`user_group` builtin 锁名）+自定义组（新组零权限起步），非多租户。运行期授权真源=`permission` 表（subject_type='role' 单维，0082 CHECK 锁；维度=api allow/deny + nav hidden/readonly/readwrite + market_op allow/deny 下单卡口），join 键=组名；唯一解析器 `data_platform/perms.py:permissions_for_user_id`（`int(users.id) ↔ str(user_id)` 唯一转换处），全链消费 `UserAuthContext`。**字面量真源=`data_platform/role_permission_seed.json`**：16 api 键有序、首 `read`，派生 `API_PERM_KEYS`/`PERMISSIONS`/`LOCKED_PERM_KEYS`/`ADMIN_ROLE_FLOOR`（`admin`=全键，`locked_keys ⊆ admin_floor`）；nav 20 条、market_op 5 键、路由别名由 `perm_registry` 声明，`perm_resource` 覆盖表只改显示四字段（条目集恒代码单源）。**全站严格模式**：`load_role_permissions`/`load_registry`/`load_nav_map`/`_load_dim`/`_all_group_names`/`assert_task_perm` 读失败一律 `503 FAIL_CLOSED` 并留痕，零 fail-open 回退；401 分 `ACCOUNT_UNAVAILABLE`（清 token）与 `AUTH_UNAVAILABLE`（保留 token），403=`PERM_DENIED`，层0 `quant_common/errors.py:ApiErrorBase` 唯一文本字段 `detail`、层4 `web_api/errors.py:ApiError` 继承，前端 `web/src/auth401.js:isLoginExpired401` 单一判定；绑定扫描 router-walk + 防漂移闸（startup 键集⊆注册表告警），nav 幽灵行读侧剥离。身份类 7 端点走 `require_authenticated`，功能端点 `require_perm` 全站统一（**须 `Depends()` 包裹 + 断言守门，见文件头『路由认证守门』**）；锁键组层单锁+admin 地板（含 alerts_config）；组 rename 三表级联。管理=系统管理→用户管理（组弹窗 PermMatrix=**权限配置唯一入口**）+**系统权限页（三页签=菜单权限/功能权限/交易权限——绑定反查只读+菜单项编辑四字段）**；设置页=运行配置+告警通道两 tab；集成中心按 tab 权限键显隐。
- **部署 OS**：Alibaba Cloud Linux 3（OpenAnolis, al8/RHEL8 系，内核 5.10.134-19.7.al8）。开发机 Fedora（同 dnf/RPM 系）。
- **回测与实盘 schema 对齐**：数据中台 schema 现在就和未来 XTP 实时行情一致，零迁移。回测费用摩擦：佣金可配+印花税(卖出 0.05%)+过户费(0.001%)+涨跌停一字板不可成交约束（`BacktestAdapter.set_fees`）。
- **配置驱动非硬编码**：策略因子组合/权重/参数走 Web 配置 + DSL 表达式，每个策略都改代码是错误做法。
- **外部接口配置模型**（批55 立法、**批189 修订**，详 A02/D25/D26）：**行的边界=接口**——数据源 / 行情接口 / 交易接口三类各一行；同一券商/交易所的 MD 与 TD 是**两条独立配置**（各自凭证/启停/生命周期），页签按接口类型（数据源/行情/交易），不再按能力过滤。能力集 5 token=`hist_quote/rt_quote/trading/ref_data/inst_event`（**trading 保词**），三域互斥且并集=全集；能力由 provider manifest 派生、页面只读，写侧校验类型 ⊆ 声明。**身份=code**（`md-*/td-*`/`ds-*`）：接口主键、业务表外键、systemd 实例名、Redis 键、API/日志/UI 一律用它；数字 id 不再作为身份。进程随接口常驻，`enabled` 只决定干活/空转；无插件载体的接口不可启用。**配置存放立法**：`.env` 只放加密密钥，其余配置入库加密；鸡生蛋例外=DB/Valkey/Celery 连接串；迁移次序=先建库行验证再清 .env 值。
- **实体设计双判据**（2026-09-29/30 用户裁定）：①**抽象判据**——功能类似或有继承才抽象成一类实体，无继承不揉合（数据源/交易账号拆批 83）；②**分层判据**——不同的下沉到插件（数据源特定拉取=`adapter.fetch` 契约）、通用的保留在上层（游标/调度/幂等/质量/血缘=引擎编排），多源=新增 adapter 实现 fetch + 注册，引擎零改动。
- **平台化通用接口**：6 大接口抽象（DataSource/Broker/MessageChannel/Task/RiskRule/LLMProvider），结构接口按通用方向设计，实现可简化。业务菜单保留，管理设置类按通用化设计。

- **部署窗三段**（2026-09-01 用户裁定）：交易日 盘前启动截止 8:55 / 午休 11:35 起-12:40 启动截止 / 盘后 15:05 起；闸拦启动时刻（pipeline `deploy_trading_windows`）；staging 彩排绿前提；部署命令一律落文件、输出为空先验状态再动。

### 技术栈约束
- **Python 版本**：应用 venv 统一 **3.12**；唯一声明真源=`deploy/inventory/group_vars/all.yml:venv_python`（`/usr/bin/python3.12`），与 Ansible 模块自用 `ansible_python_interpreter` 正交。批 246/247 实证：cp312 `vnpy_xtp` wheel、EMQ/EMT cp312 绑定、全量 `--require-hashes` 锁与 pytest 4260 passed 全绿；切解释器走 `-e venv_rebuild=true`（preflight 版本断言+禁快车道+跨 ABI 回滚）。**不用 3.14**——根因：vnpy 4.4.0 硬 pin `pyside6==6.8.2.1`，该版本 `requires_python <3.14`，3.14 上 pip 装不上 vnpy 4.4.0；resolver 回退 vnpy 4.0.0 与 vnpy_binance 2026.7.23 错配（`Exchange.GLOBAL` 缺失致 import 崩）。纯 Python 依赖在 3.14 全 OK，卡点单一在上游 vnpy 的 PySide6 pin，等 vnpy 放宽即解（2026-08-03 实测）。改版本要严格评估 + 客户确认，不擅动。
- **PostgreSQL 18 + pgvector + Valkey**（三环境统一 valkey 8.x——批 162 后 prod 实装 8.0.11@6379，redis 6.2 已退役）。弃 TimescaleDB / 重型向量库。
- **vnpy 核心 + vnpy_xtp**（交易+行情接口）为第三方成熟组件，不重复造轮；**回测自建 BacktestEngine**（纯 Python，不依赖 vnpy CtaBacktestingEngine）。
- **Schema 版本管理用 alembic**（对齐 safebox）：变更走迁移文件（`alembic revision` + 手写 upgrade/downgrade，产上经 `quant-alembic-wrapper` 随 Ansible 管道执行），不手动 ALTER。`init-schema.sql` 保留作手工运维参考。**运行时不再 `CREATE TABLE IF NOT EXISTS`**（2026-08-13 清零，原 30 处全部入迁移 0027；`bar_{freq}` 8 表 2026-09-03 由迁移 0064 补齐）；`db.py` 的 `verify_schema()` 启动时校验表存在并告警，`ensure_table()` 仅 `to_regclass` 校验存在+告警（`_verified_tables` 缓存），不建表。
- **策略实盘化架构（终态，2026-09-01 批 6b 收官）**：每任务独立子进程（systemd `quant-live-task@{tid}`）+ XTPAdapter 下单；**hub 模式唯一**（worker=TD-only+消费 `hub:bars:*` 流，暖机=PG bar_1min **1 天**（2026-10-31 用户裁定，30 天→7 天→1 天随批 158 保留窗对齐）+流回放 240 根双源；EVENT_LOG 注册→`[gw]` TD 会话日志可见）；direct 已退役——`md_mode=direct → EX_CONFIG(78)` fail-fast，回滚仅整版本 rollback。bar_shadow 冻结（历史表）。回测走自建 BacktestEngine（PG 历史 bar）。详见记忆 strategy-live-architecture。
- **Web 前端**：Vue3 + Element Plus + 设计令牌体系（`web/src/styles/tokens.css`，D24-web设计系统全文：四令牌四色相/暗色变体/六级字号/EP 整组 ramp）。**前端已纳入 Ansible 管道**（web 工件化批 2026-08-30：控制机 build→dist 同步到 `releases/<id>/web/`→`quant-flip-web` wrapper 原子切换→rollback/GC 配套），`web` 符号链接与 `server` 同层同版。菜单 v2.1 四组 16 项（策略研究/实盘交易/风险控制/系统管理）。旧路由 21 条全 redirect 到新壳。

### 协作约束
- **禁直接 ssh/scp 服务器**：bernard 持 deploy 密钥能连但仅白名单受限——连上也是死路，失败后换姿势重试纯浪费 token；服务器一切操作唯一通道=`deploy/.venv` 的 ansible（账号权限全景见记忆 accounts-permissions）。
- **交付彻底性（2026-11-16 立法，详 `flow/规范/交付彻底性.md`）**：动手前**三问**（真源层 / 全部消费者 grep 名单 / 既有机制是否已表达）；**六面 DoD**（数据·写入·读展示·可观测·测试·文档）缺一不提交；上产前必须有**一条可执行验收证据**（不接受"测试绿"当唯一证据）；同功能六面**同批上产**；用户指出问题先给**影响面+修法**再动手，禁止听到哪里不对就改哪里。
- **产出落文件**，不留在对话里。
- **给用户的命令必带五要素**：机器/账号/密码（写指针如记忆 server-info，禁明文）/前置（2026-08-30 三次环境不匹配教训）。
- 先 plan 后 act，计划即契约；要改先改 `flow/plan.md`。
- 一会话一焦点。
- 产物本身是真相唯一来源；文档只补"看产物看不出的为什么"。
- 解决问题从根本上解，不打补丁。
- **代码定位/影响面优先 `codegraph_explore`**：查函数/类位置、调用链、改动影响面先用 MCP `codegraph_explore`（query + projectPath），拿到符号/blast radius 后只 Read 目标文件；其返回的逐字源码可直接当 Read 结果，不重复读。
- 进展条/交接只带「指针 + 增量」，不重抄内容。
- **联网核实**走本机 `spe curl`（WebSearch 不可用，返回幻觉；WebFetch 域安全校验后端不通）。
- **多语言国际化（N 语言架构）**：注册表驱动（en 为缺省），加语言=只加条目零逻辑改动。页面按浏览器语言自动切换；条款全语言纵向堆叠；邮件跟操作者界面语言；LLM 按输入语言自然回复。详见记忆 `multilang-architecture`。
- **后端错误码化**：用户流程错误统一 `ApiError(status, CODE, 中文兜底)` → `{detail, code}`；前端 `apiErr(e)` 优先 `err.<CODE>` 本地化。加新码=后端定码+前端 err 命名空间加条目。
- **任务流转（2026-10-04 立法，详 `flow/规范/工作流程.md`）**：① **待办=索引**——`flow/待办.md` 一行=一个未闭合项（一句话概要 + 状态 + 指向任务文件），**禁堆实施细节 / 上产记录 / 裁定推理**（那些各有归宿，见 `flow/规范/工作流程.md` §四）。② **任务文件=引用式**——`flow/任务/批xxx-描述.md` 按 `flow/规范/任务模板.md` 写；正文只写**实施步骤 / 限定范围 / 验收 / mock**，**设计取舍一律引用**（`docs/architecture/`·`docs/design/`·`flow/方案/` 的具体章节）**不复制**；而**契约写全**（签名 / 表结构 / 读写表），做到免翻代码。③ **设计变更先改设计文档、且重写整篇使其自洽**（不追加时间线补丁），再写任务文件——顺序反了就是两处真源。④ **完成后**：待办**删行**、`flow/进展/<ISO周>.md` 写简述 + 引用、任务文件归档 `docs/obsolete/任务归档/`。硬约束：限定范围 ≤3 文件 + 引用 ≤2 份；**基础设施批口径**：≤3 文件约束主改代码模块，同批消费者、测试基线与状态文档按「同批清单」另列并与主改同批上产，引用 ≤2 份按主设计锚点计（详 `flow/规范/任务模板.md` §三、`flow/审查/D35-顶层复审与重分层计划.md` §三/§四）。
### 外部 gate（状态见 `flow/待办.md` 外部 gate 表，单一真相源；P3 回写 2026-08-20 改已确认态）
- ~~中泰 XTP 门槛/品种放行/费率~~ ✅ 已确认（2026-08-10 用户确认：测试账户能当正式账号用，无差别）
- ~~Tushare 积分是否到 2000~~ ✅ 已确认：积分 200 日线够用；分钟线从 XTP 测试平台自攒（stk_mins 产品包 2000 元/年可选后启）
- 币安/欧易 API ⛔ 未开通（加密实盘待接，不阻塞开发）

## 文档维护（精要）

出现新的设计哲学/心智模型/方向、结构或契约调整、长期约定、需持续参考的外部资料 → 主动**提议**修改点等确认，不擅自写。只沉淀"看产物看不出的为什么"；就近写；保持精简。**关键分野（2026-10-04 立）**：设计文档 / 规范 / `CLAUDE.md` 属**状态文档**——改就**重写整篇使其自洽**；只有进展 / 踩坑 / decisions 是**追加制**（详见 `flow/规范/工作流程.md` §三「两制式」）。

完整规范：`flow/规范/文档维护SOP.md`。

## 详规索引

- **工作流程（§一 项目主流程 / §二 单任务流程 / 两制式 / 分层归属）**：`flow/规范/工作流程.md`——**规范总索引见 `flow/规范/README.md`**
- **八步法（单任务流程的强制门禁，2026-08-26 起）**：`flow/规范/八步法.md`（方案→双盲审→编码→双盲审→单测→提交→部署→集成测试，顺序强制，审核一律独立双盲）；**设计思维三闸（步 2/4/8 强制审单模板与六原则判据）**：`flow/规范/设计思维与兑现检查.md`（跨会话逐字证据见 `flow/审计/用户设计要求的跨会话证据表.md`）
- 运行时架构对标与重构依据：`docs/obsolete/20-运行时架构对标与差距分析.md`（三根源）+ `docs/design/D12-实盘稳定性设计.md` §2.9/2.10（批次表）
- 文档自检 hook：`flow/规范/hook机制.md`
- 任务模板（任务文件写法：**引用式 + 契约自包含**，8 字段 + mock 库）：`flow/规范/任务模板.md`
- **架构文档导航（智能体按需读取入口）**：`docs/architecture/README.md`（"要做什么读什么"场景表 + 六层文档分层 + 状态注记约定）
- 架构设计：`docs/architecture/A01-总体设计.md`（总体设计 10 节，14 份参考文档已合并）
- **数据供给总线蓝图（A03，理想态北极星，双专家三审 9.2/9.0 定稿）**：`docs/architecture/A03-数据供给总线设计.md`——五层供给栈/能力模型（kind×时态×范围）/双注册表（映射住代码·偏好住 DB·例外住属性库）/路由解析（硬过滤+软排序+审计）/流协议与水位线/SecurityMaster+节奏域；实施按 A04《实施模块与契约》（四审冻结后开工）
- 外部接口与市场维度（A02，批189 修订）：`docs/architecture/A02-外部接口与市场维度设计.md`（行=接口三类/能力派生/页签=类型；配置存放立法——.env 只放密钥）
- **市场接入架构（D26 v6 接口级修订 + D32 定稿）**：`docs/design/D26-市场接入架构.md`（接口级 hub/exec 拓扑 / M5 退役 / 迁移清单）+ `docs/design/D32-接入插件架构.md`（**接入面目标架构**：端口契约/声明式规格 MarketSpec·InstrumentSpec/注册表/插件 manifest/能力协商；**vnpy 收进插件内部 + 规则声明式数据**；含非结构化研究子域规划）；实施=下次接入面动工触发，按 D32 P1–P5 分批（研究域 P6 另立项）
- 实盘稳定性：`docs/design/D12-实盘稳定性设计.md`（风险清单/监控/守则）；稳定性检查台账 `flow/稳定性检查/`（F-1~F-59 与批号检查档案）
- 服务监控（S6 修订）：`docs/design/D15-服务监控设计.md`（断流不自杀/下单时刻判定/health_monitor 内层+Zabbix@NAS 外层//healthz /readyz /metrics=Prometheus）
- 操作指导书（面向使用者）：`docs/manual/`（索引+因子/策略/回测/实盘/编程手册六册，server/docs 镜像）+ Web 内置 `/help`（`/api/help/{topic}`）
- 多频率数据（D16 v2.1 定稿，影子门禁后实施）：`docs/design/D16-多频率数据设计.md`（慢路径日线直读+日界沿/快路径分钟；复权逐行因子链；NULL 因子=1.0 降级；盘口 Phase 2）
- 三档数据与详情页（D17，U 审 21 项）：`docs/design/D17-三档数据与详情页.md`（2026-08-20 三档 6 项+项 5 选股全上线；剩项 18 监控/项 11 质量/项 4 时点实测；含 U 审裁定与坑）
- 数据库操作规范（D18，2026-08-21 定稿）：`docs/design/D18-数据库操作规范.md`（全仓写路径盘点/写路径五规范：executemany+事务禁跨网络+DDL CONCURRENTLY/超时分层 web 10s·同步 60s·idle_tx 5min/长事务告警 R7/pg_stat_activity 诊断钥匙——锁链事件根治）
- **破坏性迁移门·起源与书签档案**（2026-10-21 固化）：`flow/稳定性检查/批111门-起源与书签档案.md`（9-24 分裂事故→0116 一步到位→83a 手工兜底→9-30 立项 84/85→10-07 门自撞的完整时间线；五条书签定位与使用规则；**contract 型迁移上产前必读**）
- IM 统一接入（D19，2026-09-09 批11C 归属化+pool 化终态）：`docs/design/D19-IM统一接入设计.md`（IMBotProvider 抽象/凭证异构 JSON/动态 FIELD_SCHEMA/接入向导）。**批11C 裁定**：`im_bot_config.owner_user_id`（NULL=平台级/非空=自助归属，admin 面创建=平台级）；身份源=`im_bot_users.user_id` 绑定（im_user_id→平台账号，未绑定 fail-closed 拒答并回显 open_id；role 列回落/env 兜底已从身份面摘除）；pool=子进程管理器 `quant-im-pool@quant`（lark SDK 全局单 loop 限制——每 bot spawn ws_client 子进程，30s 对账+坏 bot 退避）；自助面 `/api/my/im-bots`（require_authenticated，owner/default_role 服务端钉死）；**批11D 方式两层模型**：通道注册 `ONBOARDING_METHODS`（方式集合：qr 扫码/form 手填并存，UI 据注册自动生成；旧 `ONBOARDING` 派生=any(interactive) 顺序无关）+自助扫码向导（频控 1 活 ticket/bot 配额 5/ticket 归属绑定/重扫三分支：他人 error·平台只刷凭证·自己现状）+Profile 三 tab（TabsShell queryKey 嵌套隔离）；卡片确认面归用户 bot（**批29 六轮 2026-09-16：平台级概念整体退役**——handlers `tools=None` 纯 perms 档位/ws 面五闸=时效·身份·权限·dedup·exec/回执 per-bot fid；HTTP `/lark/card/callback` 桩化；**批29b 卡片终态化**：任一被处理点击 PATCH 原地更新摘按钮+六态文案 executed/cancelled/expired/denied/unavailable/failed，execute_confirmed_tool 返 bool）；聊天工具档位=D35 M14 `agent_tool_registry.authorized_tools` 声明 + M16 `tools/list` 唯一 schema 来源（五只读工具 `query_position`/`query_pnl`/`query_strategy_status`/`query_risk_state`/`get_astock_analysis`，逐工具权限键交集；IM 过渡期冻结 `gateway.py` 操作类面供旧链，P2 同批退役）；权限解析已下沉 `data_platform/perms.py`（web_api/auth re-export）；**批12A 去 celery 化（2026-09-10）**：扫码出码同步返回（web 线程 run_onboarding+Event≤5s，实测 0.69s——原 celery 排队+10s 轮询双税）+Semaphore(8) 全局帽+confirming=register_app 返回后（SDK 无确认前置信号）+绑定码横条/pending 归零感知 onBindComplete/频控 existing_ticket 解锁；**批13 钉钉/企微接入（2026-09-11）**：三平台页签（注册驱动，页签内容=方式+FIELD_SCHEMA 动态生成；飞书 form 砍除=扫码唯一路径）/钉钉=官方 dingtalk-stream（凭证预检 fail-fast 防 SDK 无限重连僵尸）/企微=自实现 ws（`wecom_ws.py`，协议依据 `docs/reference/企微智能机器人协议参考.md`——官方仅 Node SDK；认证错 fail-fast/心跳 30s missedPong≥2/回复统一流式帧）/通用消息链 `handlers.handle_incoming`（bindcode 留飞书壳/caller=provider/操作类降级文本拒答）/身份解析 per-bot 收口（企微 userid/钉钉 staffId 企业内命名空间——provider 级 join 跨企业串号）/route_key 单点 `routing.py`（app_key/bot_id 进名单）/pool `_RUNNER_MODULES` 多平台映射/建启双闸 CREDENTIALS_INCOMPLETE+自助配额补齐；**五轮终态·IM 全面用户化（2026-09-11）**：**绑定机制全平台取消**（"防陌生人抢占"=越俎代庖——自有 bot 发消息 resolve owner 直通=创建者身份，owner 顺手落绑定行供告警反向收件人；bindcode/待绑定/首见留痕整链退役，扫码 done 即终态）；**admin 全局 IM 设置删除**（功能已移植用户级——ImBots.vue+集成中心 im 页签+admin 组 12 ... [truncated]
- 共享行情 Hub：**终态设计=`docs/design/D26-市场接入架构.md`**（接口级 hub 拓扑+进程模型统一+M5 退役；hub=纯数据面 MD、exec=TD-only、Valkey Streams 分发+boot 守卫/gen）；旧需求/设计（D13/D14 单活双实例形态）已归档 obsolete；现行代码形态见模块契约/md_hub.md
- 接口契约字典（跨模块签名 + 数据结构，任务自包含基础）：`docs/architecture/接口契约.md`
- 模块契约（逐模块 public API + 依赖 + 被调 + 读写表）：`docs/architecture/模块契约/`（19 份，2026-08-21 增 web_api）+ im_bot
- 本地开发部署（一键脚本 + 排错）：`scripts/LOCAL-DEPLOY.md`（用 `bash scripts/dev-start.sh start`，不要手动起服务）
- **发布/回滚/彩排**：`deploy/` 目录（现行 Ansible 管道，含前端 dist 同步+双链原子切换）；**改这条链之前先读 `docs/architecture/A06-部署管道架构.md` §9 炸半径清单**（拆表须扫 wrapper、加单元须进波次、加 server 输入须双写指纹+白名单、改 wrapper 须重装位）
- **Web 重设计**（2026-08-30 定稿实施）：唯一现行设计规范 = `docs/design/D24-web设计系统.md`（设计令牌体系，原 web-design 04 号）；过程记录（体验审计/信息架构/页面重设计/权限体系/各轮验收）归档 `docs/obsolete/web-design过程/`。前端已按设计令牌全站替换（品牌/涨跌色/字体/暗色）+ 核心页面重做（选股器三合一/交易台/风控/对账/设置四 tab）。遗留清单见 `flow/待办.md` web backlog。

## 项目知识（durable，随项目积累 ↓）

全局记忆索引：`~/.claude/projects/-home-bernard-Projects-quant/memory/MEMORY.md`（每条一行+指向，新增记忆必须同步索引）
