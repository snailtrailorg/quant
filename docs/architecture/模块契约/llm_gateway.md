# 模块契约 · llm_gateway（LLM 网关核心）

> 本模块的 public API + 依赖 + 被调 + 读写表 + 不变量。配套：`docs/design/D01-llm-gateway.md`（核心设计真源）、`docs/architecture/接口契约.md` §6 LLMProvider、D35 §3 M13（进程外代理）。本文件只列「本模块暴露什么」，不重复数据结构定义。

## 职责
平台所有 AI 调用的核心入口。国内模型 DeepSeek/GLM，N 行链容灾 + 行级半开熔断 + 指数退避 + 工具白名单（`perms` 权限键/role）+ 用量日志；运行期只用国内模型，按输入语言自然回复。核心仅产出结构化失败信号，不做用户权限判定、不引入 D35 `503 FAIL_CLOSED`。

## 文件结构
```
server/src/llm_gateway/
├── gateway.py     # LLMGateway 单例 + LLMFailureSignal + 工具白名单常量
├── config.yaml    # failover 兜底配置（模型配置已 DB 化）
└── __init__.py    # 暴露 gateway 单例
```

## 一、public API

```python
gateway = LLMGateway()
Role = Literal["viewer", "analyst", "trader", "admin"]

@dataclass Tool:              name: str; description: str; input_schema: dict
@dataclass LLMResponse:       content: str; tool_calls: list[dict] | None = None
                              usage: dict = field(default_factory=dict)
                              raw: Any = None
                              failure: LLMFailureSignal | None = None
@dataclass(frozen=True) LLMFailureSignal:
    reason: str = LLM_FAILURE_REASON_ALL_PROVIDERS_UNAVAILABLE
    detail: str = LLM_FAILURE_DETAIL_ALL_PROVIDERS_UNAVAILABLE
    def to_dict(self) -> dict[str, str]

gateway.chat(messages: list[dict], *,
             tools: list[Tool] | None = None, role: Role = "viewer",
             timeout: float = 30.0, retries: int = 1,
             caller: str | None = None, perms: set | None = None) -> LLMResponse
async gateway.chat_stream(messages, *, tools=None, role="viewer",
                          perms=None, caller=None) -> AsyncGenerator[str, None]
async gateway.chat_stream_signaled(messages, *, tools=None, role="viewer",
                                   perms=None, caller=None
                                   ) -> AsyncGenerator[str | LLMFailureSignal, None]
gateway.reload_models() -> None
```

- 全 provider 失败：`chat` 既有 `content=""`、`usage={"error": "所有 provider 不可用"}` 不变，附加 `failure=LLMFailureSignal()`；`chat_stream_signaled` 末帧仅一次 `LLMFailureSignal`；`chat_stream` 包装信号流并还原 `"（所有 provider 不可用）"` 文案帧。
- 失败信号类型与 `reason` 字面量由 `gateway.py` 单源定义；M13 `llm_proxy` 按类型映射 `503 FAIL_CLOSED` 并留痕，禁按文案匹配；`scheduler/tasks.py`、`alert_notify/runbook.py` 与 IM 过渡消费者 `im_bot/handlers.py` 消费 `chat_stream`/`chat` 不变。

工具白名单常量：`READ_TOOLS`、`TRADER_TOOLS`、`LIVE_TOOLS`、`ADMIN_TOOLS`、`FORBIDDEN_TOOLS`、`OPERATIONAL_TOOLS`、`UNFREEZE_TOOLS`，放行键与角色档位见 D01 §4。

## 二、内部 API
`_load_models_from_db()`、`_failover_params()`、`_ensure_models()`、`_check_input_chars()`、`_estimate_tokens()`、`_truncate_messages()`、`_get_client()`、`_is_circuit_open()`、`_record_fail()`/`_reset_fail()`、`_filter_tools()`、`_do_chat()`、`_do_chat_stream_signaled()`、`_do_chat_stream()`（旧链包装）、`_parse_response()`、`_log_usage()`、`_load_failover_config()`。

## 三、依赖（import）

| 依赖 | 用途 |
|---|---|
| `openai.OpenAI` / `AsyncOpenAI` | 国内模型 OpenAI 兼容协议 |
| `yaml` / `dotenv` | failover 兜底配置 / .env |
| `src.data_platform.db.get_conn` | 读 `llm_model_config` / `system_config`，写 `llm_usage` + `data_source_usage` |
| `src.quant_common.crypto.decrypt` | 解密 `api_key_encrypted` |

依赖方向：web_api/astock/scheduler/feishu_bot → llm_gateway → data_platform/quant_common；无循环依赖。

## 四、被谁调用

| 调用方 | 调什么 |
|---|---|
| `agent_platform.llm_proxy`（M13，M20 Web 通道经 M17 UDS） | `gateway.chat` / `gateway.chat_stream_signaled` / `gateway.reload_models`；`tools or []`、永不传 `perms`；独立经 `data_platform/config_store.py` 读配置版本与启用模型 |
| `web_api.routes.chat` `/api/stock/{symbol}/analyze` | `gateway.chat(..., caller="stock_analyze")` |
| `astock_analysis` / `scheduler.tasks` / `feishu_bot.bot` / `alert_notify.runbook` | `gateway.chat(...)`（`caller` 写 `llm_usage.caller` 做用量归因） |
| `scheduler.tasks` 健康检测 | 读 `chat` 空内容 |

## 五、读写表

| 表 | 写 | 读 |
|---|---|---|
| `llm_model_config` | `data_platform/config_store.py`（`web_api.routes.chat` CRUD） | `_load_models_from_db`（启动 + `reload_models`）；M13 经 `config_store.llm_config_version()`/`load_llm_models_for_proxy()` 独立读探测 |
| `system_config` | `web_api` 运行配置 | `_failover_params`（三参数 TTL 缓存） |
| `llm_usage` | `_log_usage` | `data_platform/config_store.llm_usage_series()`（`web_api /api/llm-usage/series`） |
| `data_source_usage` | `_log_usage`（`api_name="llm:chat"`） | 数据源用量看板 |

schema 全走 alembic，运行时零 DDL。

## 六、不变量
- 单例 `gateway = LLMGateway()`；改模型配置调 `reload_models()`。
- `llm_model_config.position` N 行链；熔断三态与行级键 `f"{provider}:{id}"`；`self._lock` 保护并发状态。
- `_filter_tools` 按 `perms`/role 与传入 `tools` 取交集；`FORBIDDEN_TOOLS` 永不注册。
- 入口 50 万字符拒、超窗口截断、流式 `include_usage`。
- `chat`/`chat_stream` 既有 consumer-visible 行为不变；`failure`/`chat_stream_signaled` 为纯增量，`LLMFailureSignal.to_dict()` 键集恒 `{"reason", "detail"}` 且不含密钥/堆栈/内部路径。
