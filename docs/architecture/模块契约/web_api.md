# 模块契约 · web_api（Web 后端 API）

> **批189 目标态**：`/api/md-interfaces` `/api/td-interfaces` + code 入参；本契约描述现行端点族，实施后改写。
> 本模块的 public API + 依赖 + 被调 + 读写表 + 不变量。任务改本模块前读本文件，不用读整个项目。
> 配套：`docs/architecture/接口契约.md`（6 大接口 + 数据结构）。本文件不重复数据结构定义，只列"本模块暴露什么端点"。

> **最近变更**（模块代码 git 史前 3 条；本节为导航快照，真相源=git log）：
> - 2026-10-19　批129步3/4：0158 DROP sync_config.data_type（contract pair=0154）+ 双档去列 + exp
> - 2026-10-19　测试 warning 清零：FastAPI lifespan 迁移 + redis setex 弃用清理（批 128b）
> - 2026-10-18　僵尸清理 Z4：4 个死依赖移除 + data_type 零读点（收尾）
## 最近变更（web-design 重设计施工,2026-08-30）

- **风控**:GET `/api/risk/state` 扩展 `metrics{total_drawdown,daily_loss,available,snapshot_age_s}`（水位仪表+fail-closed 可见,P1-1）；GET `/api/risk/log?action=&limit=`（risk_log 决策面板——check_order 出口统一写入 approve/reject/adjust）
- **对账处置台**（P1-2,迁移 0055 reconcile_issue 表,旧 issues 字符串双写兼容期保留）：GET `/api/reconcile/issues`；POST `/api/reconcile/issues/{id}/verify|ignore|exempt`（exempt 仅 user_mgmt=admin,标的级豁免基准 exempt_qty/until,差异超基准重开——scheduler 双写处过滤）；POST `/api/reconcile/manual-order`（场外单登记,admin）；POST `/api/reconcile/reset`（清零基线,admin）
- **实盘任务**：GET `/api/live-task` 每行合并 worker 心跳（md_mode/lag/bars/frozen/hb_age_s——Valkey quant:hb:task:{id}）
- **权限 A+B**（P3-7,迁移 0056；**批33a 单源化**：subject_type CHECK 锁 'role' 单维/user 端点退役；**批33b 注册表化**：GET `/api/permissions` 供形切 `perm_registry`（nav.items 带 aliases/enabled 增量/id·group 原名保序）；`/auth/me` 下发 `nav_aliases`（别名真源=me 面——守卫服务全员）；注册表 enabled=false 合并 hidden；**批39 nav 幽灵行读侧剥离**（load_nav_map+_load_dim 白名单——菜单改名残留行不卡保存））：GET `/api/permissions`（admin,矩阵）/ POST `/api/permissions/{role}`（admin,全量重写,admin 地板含 alerts_config）/ **GET `/api/perm-resources`（system_config,三段+绑定反查 175 处）+ PATCH `/api/perm-resources/{kind}/{id}`（仅 nav 四字段）**（批33b 新增,详见 data_platform 契约 perm_registry 节）
- **告警订阅（批30 用户化/批34 通道级/批39 webhook 退役/批48 全通道恒显）**：GET `/api/alerts/config`（行 channels_sel 剥离失效键+channels_avail 用户三通道明细——**批48 avail.bots 含停用 bot 带 enabled 标志**，前端四态 chip 恒显）；POST/PUT `/api/alerts/config{/{id}}`（channels 三态 null/[]/勾选——`_validate_channels` 缺键=沿用/自有停用**保留**（批48，dispatch enabled 过滤不发复启自动恢复）/实体消失剥离/不属用户 400）；DELETE；POST `/api/alerts/test`（按勾选过滤 60s 冷却）；`/api/alerts/sms-config` GET·PUT（**批38 三段语义**：缺键=不改/密钥空=不改/明文三键空=真清空——所见即所得；批37 从告警页迁集成中心页签）
- **风控规则（批36a schema 化）**：GET `/api/risk-rules/types` 下发六类 schema 元数据（active 标注+lo/hi/step/precision/enum——前端动态表单纯渲染）；POST `/api/risk-rules{/{id}}` validate_params→400 RISK_PARAM_INVALID；消费侧 Sanitizer 三层钳位（详见 risk_control 契约）
- **回测**：GET `/api/backtest` 列表 `_safe_json` 防御（坏 JSON 行降级不 500,H11）
- **引擎**（strategy_framework/backtest.py,P2-5）：费用摩擦参数化 `set_fees(stamp_tax/transfer_fee/limit_lock)`——印花税仅卖出 0.05%+过户费双边 0.001%+一字板（high==low）不可成交拒单返回 None（调用方已兼容）

## 职责
FastAPI Web 后端，166 端点（12 个 APIRouter 分组）。RBAC 认证（JWT + 四角色）+ 策略/持仓/风控/实盘开关/LLM/飞书/同步/回测业务端点 + 平台化管理端点（数据源/通道/任务/规则/模型）。
启动 `uvicorn src.web_api.main:app --port 8000`；前端 Vue3 调用；飞书 router 内嵌。

## 文件结构
```
server/src/web_api/
├── main.py           # FastAPI 引导（~125 行，app 创建 + CORS + startup + include_router）
├── auth.py           # JWT + RBAC + 用户管理 + 邀请/重置 + audit_log
├── errors.py         # ApiError(status, CODE, 中文兜底) → {detail, code[, params]} 错误码机制（批 71 插值通道）
├── terms.py          # i18n 条款 re-export（注册表本体在 quant_common/terms.py）
├── models.py         # Pydantic 请求体模型（22 个，从 main.py 迁出）
├── routes/
│   ├── system.py     # /health /readyz /metrics /系统配置 /通知 /邮件 /条款 /帮助
│   ├── auth_routes.py # /api/auth/* /api/user /api/invites /api/log
│   ├── strategy.py   # /api/strategy* /api/factors* /api/strategy_account
│   ├── trading.py    # /api/live-task /api/live-trading /api/position /api/account /api/dashboard
│   ├── risk.py       # /api/risk* /api/risk-rules /api/reconcile /api/audit /api/data-integrity
│   ├── sync.py       # /api/sync/* /api/data-source-usage
│   ├── backtest.py   # /api/backtest* /api/pool* /api/broker-usage
│   ├── stock.py      # /api/stock/* /api/kline /api/screen* /api/convertible
│   ├── chat.py       # /api/chat /ws/* /api/llm-* /api/astock/selection
│   ├── interfaces_api.py # 接口中心三表 CRUD/providers/映射（/api/md-interfaces /api/td-interfaces /api/data-sources）
│   ├── mgmt.py       # /api/datasource 限流 / /api/tasks / /api/accounts 权限 / /api/specs
│   └── im_bots.py    # /api/im-bots/*（arch-19 批 2）
└── __init__.py
```
> 2026-08-19 模块归位：`crypto_utils.py` → `quant_common/crypto.py`（encrypt/decrypt/mask）；`email_service.py` → 顶层 `src/email_service/`——两者均已不在本目录。（P3 回写 2026-08-20）
> 飞书 router 经 `src.feishu_bot.router` 以 `app.include_router` 内嵌（非本目录文件，但 URL 空间归 web_api）——URL 前缀 `/lark`（webhook/card 回调），旧 `/api/feishu/*` 管理端点已删（arch-19 IM 统一接入取代，P3 回写 2026-09-03）。

---

## 一、public API（端点，稳定）

### RBAC 守卫（auth.py，所有受保护端点用）
```python
require_role(*roles) -> Depends    # 角色 gate（viewer/analyst/trader/admin）
require_perm(perm: str) -> Depends  # 权限 gate（user_mgmt/strategy_control/halt/...）
PERMISSIONS: dict[str, set[str]]    # 角色 -> 权限集
# 返回 payload = {"sub": user_id, "username": , "role": }
```

### 端点分组（~45 组，163 路由；P3 回写 2026-08-20：原"27 组 ~85 路由"为 2026-08-10 时点数，下表只列主干部，完整清单以 main.py 路由注册为准）

| 组 | 前缀 | 方法 | RBAC | 说明 |
|---|---|---|---|---|
| 系统 | `/health` | GET | 无 | 健康检查 |
| 认证 | `/api/auth/*` | POST/GET | viewer+（部分 user_mgmt） | login/me/logout/invite/invite/verify/register/forgot/reset/change-password |
| 用户管理 | `/api/user` `/api/user/{uid}` | POST/GET/POST/DELETE | user_mgmt（Admin） | create/list + 改角色/禁用（不动自己守卫）+ 软删（脱敏+清头像，批次 D） |
| 用户自助 | `/api/user/profile` `/api/user/avatar` `/api/user/deactivate` | GET/POST | viewer+（本人） | 资料读 + 改昵称（仅昵称自助）/头像上传/自助停用（批次 C）。**批30**：profile 响应加 `phone`；`/api/user/phone-request`+`/api/user/phone-change`（POST，require_authenticated——手机号验证码修改，码绑手机存 Valkey {code,phone}，change 不收 body 手机号；密码验证+phonechg 3/h 按 uid+60s 冷却+码错 5 次作废） |
| 告警订阅 | `/api/alerts/config` `/api/alerts/sms-config` `/api/alerts/test` | GET/POST/PUT/DELETE | alerts_config（admin 专属） | **批30 订阅用户化**：config 维度=user_id（alert_user_sub 表，全表 10 行上限）；GET 响应 {subs,users,sms_configured,legacy,quota}（users=可订阅清单+三通道可用性）；test=按订阅用户三通道各试发；sms-config 加 verify_template_code 第 5 字段 |
| 策略 | `/api/strategy` `/api/strategy/{sid}/{start,stop,verify}` | GET/POST/POST/POST | viewer+ / strategy_control | CRUD + 启停 + 回测验证标记 |
| 持仓/盈亏/订单/账户 | `/api/position` `/api/pnl` `/api/orders` `/api/account` `/api/account/{aid}` | GET | viewer+ | 读查询（XTP query） |
| 日志/告警 | `/api/log` `/api/alert` | GET | viewer+ | 系统/告警日志 |
| **聊天（AI）** | `/api/chat` | POST | strategy_control | M20 服务端钉死 `channel="web"`；M27 类①凭证链 + M17 类③ UDS → M16 `tools/list` 五只读工具；M13 模型面 `caller="web_chat"`；`ChatReq={content, conversation_id?, channel?}`（`channel` 自报拒放 `403 TOOL_DENIED`） |
| **WS 流式（AI）** | `/ws/chat?token=...` | WS | strategy_control | M26 `require_perm_ws("strategy_control")` accept 前 1008；零工具纯文本流（M12+M13 `proxy_chat_stream(tools=None)`），`ChatChunk={delta,done}`；HTTP 预检 `GET /api/runbook` 取 `{detail, code}` |
| A股分析 | `/api/astock/selection` | GET | viewer+ | `DailySelectionEngine.run` |
| 风控 | `/api/risk/state` `/api/risk/halt` `/api/risk/resume` | GET/POST | viewer+ / halt | RiskControl 查/熔断/恢复 |
| 实盘开关 | `/api/live-trading` `/api/live-trading/{market}` | GET/POST | viewer+ / strategy_control | 三级第二级（5 分项） |
| LLM模型管理 | `/api/llm-models` `/api/llm-models/{mid}/{test}` | GET/POST/POST/DELETE | admin | CRUD 经 `data_platform/config_store.py`；测试与 reload 经 M13 UDS；`/api/llm-models/reorder`（拖拽行序=容灾链序）；priority 字段退役（position 接管） |
| IM 统一接入 | `/api/im-bots` `/api/im-bots/providers` `/api/im-bots/onboarding/{provider}` `/api/im-bots/onboarding-status/{ticket}` `/api/im-bots/{bid}` `/api/im-bots/{bid}/{start,stop,test}` `/api/im-bots/{bid}/users[/{im_user_id}]` | GET/POST/DELETE | im_bots_config | arch-19：多 IM CRUD + 接入向导状态机（interactive 平台）+ 启停/测试 + bound_users 管理（取代已删的 `/api/feishu/*`） |
| Lark 回调 | `/lark/{webhook,card/callback,test}` | POST/GET | 无（事件体/签名内校验） | feishu_bot.router 内嵌：Lark 事件回调入口 |
| 数据同步 | `/api/sync/{config,config/{sid},trigger/{sid}/progress,symbols/{sid},symbol/{sid}/{ts_code}/backfill,all/{sid}/progress,data/{sid},log}` | GET/POST/POST/DELETE | viewer+ / **data_sync**（P3 回写 2026-08-20：原写 strategy_control 有误，实况 require_perm("data_sync")，analyst/admin 有此权限） | 同步配置 + 触发 + 标的 + 进度 |
| 池深度同步（三档二档） | `/api/sync/pool-data/{trigger,progress}` + `/api/sync/pool-minute/{trigger,progress}`（注释态） | POST/GET | data_sync / viewer+ | trigger 支持 `?full=true` 全量校准；progress 读 sync_log 最新一轮（2026-08-20 修正，原读错键恒 idle）；入池端点 POST /api/pool/{pid}/symbol 对 astock 池自动投 symbols 回补 |
| K线 | `/api/kline/{symbol}` | GET | viewer+ | `get_bars` + `to_vt_symbol` |
| 标的搜索（三档项 13） | `/api/stock/search?q=` | GET | viewer+ | static_symbols 前缀/模糊 LIMIT 20，返回 [{ts_code,name,industry,symbol}] |
| 标的详情（三档项 14） | `/api/stock/{symbol}/detail` | GET | viewer+ | 薄壳→`data_platform/stock_detail.get_stock_detail`（聚合禁寄生 web_api） |
| AI 标的分析（三档项 15） | `/api/stock/{symbol}/analyze` | POST | analyst+ | LLM 网关 caller=stock_analyze，10min 缓存，SYMBOL_NOT_FOUND/LLM_UNAVAILABLE |
| 筛选 | `/api/screen/{astock,cb,etf}` | GET | viewer+ | 标的筛选（daily_basic） |
| **LLM用量** | `/api/llm-usage/series` | GET | viewer+ | 批50：每模型今日汇总+48h×小时曲线（generate_series 补零；原 summary 退役） |
| **接口中心** | `/api/data-sources` `/api/md-interfaces` `/api/td-interfaces`（含 `/providers`、`/{code}`、`/{code}/enable`、`/{td_code}/mappings`） | GET/POST/PATCH/DELETE | read / system_config | 三表接口 CRUD/providers/映射（iface_store）；列表按 deploy_markets 收窄（virtual 恒保留）；capabilities 按接口类型过滤；providers 派生自注册表并带 market/ready |
/api/interfaces` `?cap=` `{iid}/{test}` `/api/interfaces/reorder` `/api/interfaces/providers` | GET/POST/DELETE | admin | 批55a：统一表 CRUD+分域 reorder（**批189 起改三接口族 / 行=接口 / code 身份**；本条为现行形态）；GET 按能力过滤（GIN @>）+漂移告警+附 code_capabilities；批55b：providers=新建下拉目录（注册表派生） | GET/POST | viewer+ | PT1（list/get/终止/强删/卡死检测） |
| 消息通道 | `/api/channels` `/api/channels/{cid}/{test}` | GET/POST/POST/DELETE | admin | PT4（channel_config CRUD） | GET/POST/POST/DELETE | admin | PT6（risk_rules CRUD） |
| 因子 | `/api/factors` `/api/factors/{name}` `/api/factors/validate` | GET/POST/POST/DELETE | viewer+ / strategy_control | 因子 CRUD（预置+自定义）+ 代码校验 |
| 策略校验 | `/api/strategy/validate-python` `/api/strategy/validate-params` | POST | analyst+ | Python 代码 AST 校验 + parameter_defs 校验 |
| **实盘任务** | `/api/live-task` `/api/live-task/{tid}/{start,stop}` `/api/live-task/{tid}` | GET/POST/DELETE | viewer+ / strategy_control | 策略与标的分离（live_task CRUD，一标的一进程） |
| 对账 | `/api/reconcile` | GET | viewer+ | `scheduler.reconcile_three_books`（三账） |
| 审计 | `/api/audit` | GET | admin | audit_log 查询 |
| 数据完整性 | `/api/data-integrity` | GET | viewer+ | A3（freq 1D/1min/5min + 标的数） |
| 数据源用量 | `/api/data-source-usage` | GET | viewer+ | A4（data_source_usage 看板） |
| 回测 | `/api/backtest` `/api/backtest/{run_id}` `/api/backtest/{run_id}/{symbol}/stream` `/api/backtest/{run_id}/summary` | POST/GET | analyst+ | B3（创建含 symbol_params/列表/详情/SSE 流/汇总） |
| 标的池 | `/api/pool` `/api/pool/{pid}` `/api/pool/{pid}/{symbol,minute-status}` | GET/POST/DELETE | viewer+ / strategy_control | 池 CRUD + 入池（astock 池自动投 symbols 回补）+ 池分钟状态 |
| 策略-账户绑定 | `/api/strategy_account` `/api/strategy_account/{said}` | GET/POST/DELETE | viewer+ / strategy_control | #27 绑定关系 CRUD | GET/POST | viewer+ | 通知中心（active 历史 + 全部已读） |
| 通知 runbook | `/api/runbook` | GET | strategy_control | runbook 映射单源（通知 chip/处置行消费；暂仅中文——多语言债） |
| 系统配置 | `/api/system-config` `/api/system-config/{key}` | GET/POST | viewer+ | system_config 键值（md_mode/celery_concurrency 等）；批36b-α 数值键 bounds 随 GET 下发 `{lo,hi,lo_open,percent}`（批45 加 percent=True 五键=0~1 比例，前端显示层 ×100 百分比化，存储仍 0~1）；description 前端词条优先（`systemConfig.desc.*`）DB 兜底 |
| SMTP 通道 | `/api/smtp-providers` `/api/smtp-providers/{id}` `/api/smtp-providers/reorder` `/api/email/test` `/api/email-outbox` | GET/POST/DELETE | user_mgmt（admin） | **批47 多通道**（smtp_provider 表——行序即 failover 顺序；旧 /api/smtp-config 单实例端点退役）+ 测试（站名主题）+ 发件箱；凭证三段语义（批38） |
| 邀请管理 | `/api/invites` `/api/invites/{tid}/revoke` | GET/POST | user_mgmt（admin） | 邀请链接列表 + 撤销 |
| Dashboard | `/api/dashboard` | GET | viewer+ | 账户快照/持仓聚合看板 |
| 可转债条款 | `/api/convertible/terms` | GET | viewer+ | D3（cb_basic 拉取 + LLM 解读） |
| 通道用量 | `/api/broker-usage` | GET | viewer+ | #37（broker_usage 聚合看板） |
| i18n 条款 | `/api/terms` | GET | viewer+ | TERMS 注册表全语言 |
| 分时（三档项 16） | `/api/stock/{symbol}/intraday` | GET | viewer+ | 当日分时（腾讯全天优先→bar_hub 兜底） |
| 预算告警检查 | `check_budget_alerts`（非 HTTP，llm_gateway/budget.py） | - | - | beat `budget_alert_check` 1h 调（2026-08-19 已迁出本模块） |

> 上表为 2026-08-20 P3 回写补全的缺失组（原表漏列 13 组）；`/api/help/{topic}` `/api/health/*` `/api/risk-rules` 等见各增量节。

### Pydantic 模型（main.py，请求体）
`LoginReq` / `UserCreate` / `StrategyConfig` / `InviteReq` / `RegisterReq` / `ForgotReq` / `ResetReq` / `ChangePwdReq` / `ChatReq`(message) / `LLMModelReq` / `IMBot*Req` / `RateLimitOverrideReq` / `AccountPermissionReq` / `RiskRuleReq` / `PoolReq`

### auth.py public API
```python
create_jwt(user_id, username, role) -> str
authenticate(username, password) -> dict | None      # 返回 user 行
create_user(username, password, role) -> int         # 抛 ValueError（重复）
require_role(*roles) / require_perm(perm) -> Depends  # 守卫
audit_log(username, action, target="", detail="")    # 写 audit_log
ensure_default_admin() -> bool     # 启动建 admin（实况 SD1：实盘模式密码=secrets.token_urlsafe(12) 随机生成、仅启动日志打印一次；非实盘 fallback "admin123"）（P3 回写 2026-08-20，原"admin/admin123"描述会误导登录）
init_users_table() -> None                           # 幂等建 users
invite_user / register_user / forgot_password / reset_password / change_password / verify_token
PERMISSIONS: dict[str, set[str]]                     # 角色 -> 权限集
```

### crypto（已迁 quant_common，P3 回写 2026-08-20）
```python
# web_api/crypto_utils.py 已不存在；凭证加解统一走 quant_common.crypto：
from src.quant_common.crypto import encrypt, decrypt, mask
# ApiError 错误码机制见 web_api/errors.py：ApiError(status, CODE, 中文兜底) → {detail, code}（批 71：可选 params dict → 顶层 params，前端 apiErr 词条插值 {max}；params=保留键，extra 之后写）
```

---

## 二、内部 API（不保证稳定）

- `startup()`：`init_users_table` + `ensure_default_admin`（`@app.on_event("startup")`）
- 各端点函数内 `from src.X import Y` 延迟 import（破循环依赖 + 减启动开销）
- 平台化端点用 `_REGISTRY`（data_source/broker/channel/risk_rule）枚举 provider/type 可选项
- `__import__("datetime")` 内联（个别端点避免顶部 import）

---

## 三、依赖（import 其他模块什么）

| 依赖 | 用途 |
|---|---|
| `src.data_platform.db.get_conn` | 几乎所有端点读写 DB |
| `src.data_platform.db.get_bars` | K线端点 |
| `src.data_platform.schema.to_vt_symbol` | K线/筛选端点 |
| `src.data_platform.settings.is_live_trading_enabled` | 实盘开关端点（第一级） |
| `src.data_platform.data_source._REGISTRY` | 数据源端点枚举 provider |
| `src.web_api.auth` / `errors` + `src.quant_common.crypto` + `src.email_service` | 认证 + 错误码 + 凭证加解 + 邮件（P3 回写 2026-08-20：crypto/email 已迁出本目录） |
| `src.feishu_bot.router` / `.tasks` | 飞书 router 内嵌 + register 任务 |
| `src.strategy_framework.factor`（list_factors / get_factor） | 因子端点 |
| `src.strategy_framework.broker._REGISTRY` | 交易通道端点枚举 provider |
| `src.astock_analysis.DailySelectionEngine` | A股选股端点 |
| `src.risk_control.RiskControl` / `risk_rule._REGISTRY` | 风控端点 + 规则端点 |
| `src.agent_platform.{credential_bootstrap,orchestrator,mcp_gateway,llm_proxy,agent_tool_registry}` / `src.data_platform.config_store` | /api/chat + /ws/chat + /api/llm-models* + /api/llm-usage/series |
| `src.data_sync.engine`（list_symbols/sync_symbol/backfill_symbol/delete_symbol） | 同步端点 |
| `src.scheduler.tasks`（sync_via_celery/sync_all_symbols/reconcile_three_books/backtest_run_task） | 同步触发 + 对账 + 回测 |
| `src.scheduler.app`（celery_app） | 同步进度查询 |
| `src.task_manager`（list_tasks/get_task/terminate_task/log_task/force_delete_task/list_task_types/TASK_STATUSES/batch_delete_tasks/detect_stuck） | 后台任务端点（含批250/251 按类别/状态/时间段三条件 AND 批量删除） |
| `src.alert_notify.channel._REGISTRY` | 消息通道端点枚举 provider |
| FastAPI / pydantic / psycopg / jwt（外部） | 框架 + 请求体 + DB + 令牌 |

> web_api 是**依赖汇聚点**（几乎所有业务模块）。改下游签名优先加默认值不破旧。

---

## 四、被谁调用（改端点签名/路径要同步改这些）

| 调用方 | 调什么 |
|---|---|
| 前端 Vue3（`web/src/api.js`） | 全部 `/api/*` 端点（fetch/axios） |
| 飞书 | `app.include_router(feishu_router)`（内嵌，非 HTTP 调用） |
| systemd `quant-web` 服务 | `uvicorn src.web_api.main:app`（启动入口） |

> 改端点路径/方法/请求体 -> 同步改 `web/src/api.js` + 前端对应组件。加端点不影响现有。

---

## 五、读写表

| 表 | 写（端点） | 读（端点） |
|---|---|---|
| `users` / `audit_log` | auth（create_user/invite/register + audit_log） | /api/user / /api/audit |
| `strategy_config` | /api/strategy POST/POST | /api/strategy GET + /api/live-task POST（读快照） |
| `live_task` | /api/live-task POST/DELETE + start/stop | /api/live-task GET + strategy_runner 启动读 |
| `factor_def` | /api/factors POST/POST/DELETE | /api/factors GET + load_factors_from_db |
| `live_trading_config` | /api/live-trading/{market} POST | /api/live-trading GET |
| `llm_model_config` | /api/llm-models CRUD | gateway._load_models_from_db（间接） |
| `llm_usage` | gateway._log_usage（间接） | /api/llm-usage/summary |
| `llm_budget` | /api/llm-budget CRUD（UPDATE provider/daily_token_limit/monthly_cost_limit 等） | /api/llm-budget + budget.check_budget_alerts（llm_usage 聚合比对）（P3 回写 2026-08-20：原"待加"已过时） |
| `im_bot_config` / `im_bot_users` | /api/im-bots CRUD + /api/im-bots/{bid}/users | im_bot 运行读 + 首见 open_id 登记 |
| `data_source` / `market_interface` / `trade_interface`（三接口表，code 身份） | 接口中心端点（/api/data-sources、/api/md-interfaces、/api/td-interfaces）；限流端点（_load_ds_params 按 code） | get_data_source / get_td_identity / get_broker（间接） |
| `data_source_usage` | record_usage（间接） | /api/data-source-usage |
| `channel_config` | /api/channels CRUD | get_channel（间接） |
| `risk_rules` | /api/risk-rules CRUD | risk_control._load_rules（间接） |
| `sync_config` / `sync_log` | /api/sync/* | /api/sync/* |
| `accounts` | - | /api/account |
| `tasks` / `task_logs` | task_manager（间接） | /api/tasks/* |
| `backtest_runs` / `backtest_symbols` / `pool_symbols` | /api/backtest POST | /api/backtest GET |
| `daily_basic` | - | /api/screen/* |
| `bar_1D` / `bar_1min` / `bar_5min` | - | /api/kline / 数据完整性 |
| `trade_cal` | - | is_trading_day（间接） |

---

## 六、不变量

- **RBAC 守卫**：所有受保护端点 `Depends(require_role(...))` 或 `Depends(require_perm(...))`；`/health` 无守卫
- **JWT**：`create_jwt` 签发；前端 `Authorization: Bearer <token>`；payload = `{sub, username, role}`
- **audit_log**：所有操作类端点（create/update/delete/halt/start/stop）写 audit_log
- **启动初始化**：`startup` 建 users 表 + 默认 admin（SD1 实况：实盘模式密码随机生成仅日志打印一次；非实盘才用 admin123，需改密码）（P3 回写 2026-08-20）
- **CORS**：白名单（F-58/SD2）——`CORS_ORIGINS` 环境变量（逗号分隔），缺省 `https://quant.snailtrail.cc`；非白名单域拒跨域（P3 回写 2026-08-20，原 `allow_origins=["*"]` 已改）
- **延迟 import**：端点函数内 `from src.X import Y`（破循环 + 减启动开销）
- **凭证加密**：所有 `_encrypted` 字段经 `crypto_utils.encrypt/decrypt`（data_source/broker/channel/llm_model/feishu）
- **平台化 _REGISTRY**：数据源/通道/规则端点用 `_REGISTRY.keys()` 枚举可选 provider/type
- **SSE/WS**：回测流 `/api/backtest/{run_id}/{symbol}/stream`（SSE）+ `/ws/chat`（WebSocket）
- **caller 标识**：由已验上下文与单源常量推导 `caller="web_chat"`（llm_usage 归因）；SQL 全下沉 `data_platform/config_store.py`，`chat.py` 内联 SQL 0

---

## 七、扩展指南

### 加新端点
1. `main.py` 内 `@app.{method}("/api/...")` + `Depends(require_role/require_perm)`
2. 请求体用 Pydantic BaseModel（顶部定义）
3. DB 读写用 `get_conn()`（`with` 退出还池）
4. 操作类写 `audit_log`
5. 同步改前端 `web/src/api.js` + 组件

### 加新 RBAC 权限（批33a 后：组层单源）
1. 管理面：系统管理→用户管理→用户群组→组弹窗 PermMatrix 勾选（写 permission 表 role 行——`auth.PERMISSIONS` 字典仅为 DB 故障回退底座+新组兜底，不是授权入口）
2. 端点用 `Depends(require_perm(perm))`

### 加新平台化配置端点（如新通道类型）
1. 对应接口 `_REGISTRY` 注册实现
2. migration 建 `*_config` 表（credentials_encrypted/params/enabled）
3. main.py 加 CRUD 端点（参照 /api/channels 模式）

### D4 日志归因 / D5 预算端点（已存在，P3 回写 2026-08-20：原"待加"过时）
- D4：`POST /api/log/analyze` 已退役（批23 AI 归因下线，2026-09-15）
- D5：`GET /api/llm-budget` + `POST /api/llm-budget/{bid}`（预算 CRUD）+ `POST /api/llm-budget/check`（手动检查）；告警逻辑在 `llm_gateway/budget.check_budget_alerts()`（beat `budget_alert_check` 1h 调，2026-08-19 模块归位迁出 web_api）

---

## 修订记录
- 2026-08-21 P4 大项：main.py 拆 12 个 APIRouter（routes/ 目录），models.py 迁出 Pydantic 模型，main.py 缩至 125 行
- 2026-08-10 初版（基于代码核实：main.py 路由 grep 85 条 + import 依赖 + DB 表操作 + 抽样端点 chat/llm-usage/auth/strategy）
- 2026-08-11 加 live_task（策略与标的分离）+ 因子 CRUD（factor_def）+ validate-params/validate-python + 回测 symbol_params

> ⚠️ 2026-08-17 语义变更（WAL 时序/order_prefix/fail-closed/verify 证据门禁等）：见 `docs/architecture/接口契约.md` 末节「今日语义变更」。


## 增量（2026-08-19 链条打磨）
- 新端点：`POST /api/factors/preview`（试算）/ `GET /api/help/{topic}`（指导书 md）/ backtest 详情 v2 形状（顶层四卡+task_id+symbols 对象数组）
- 因子删除引用守卫（409 FACTOR_IN_USE）；策略 create/update 品类校验（symbol 空按 type 推断）
- 本链 17 处 HTTPException→ApiError（14 码）；指导书内容源 server/docs/manual（rsync 部署）