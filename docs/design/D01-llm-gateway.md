# D01 - LLM 网关

> 进程外 UDS 代理与工具裁剪以 `docs/design/D35-模块分解与接口契约.md` 为准，本文管 `LLMGateway` 核心。

## 1. 目的与边界

平台所有 AI 调用的核心入口，屏蔽 DeepSeek / GLM 的厂商差异，集中路由、容灾、工具白名单与用量统计；运行期只用国内模型，不接 Claude/OpenAI（Claude Code 仅开发助手）。

- **进程内核心**：`server/src/llm_gateway/gateway.py` 单例 `gateway = LLMGateway()`；预算告警由 Web 站内铃铛承载。
- **不做**：模型微调、本地推理托管、计费分摊、多租户；不暴露外网；上层不 import DeepSeek/GLM SDK。
- **D35 划界**：进程外 UDS 代理（M13）、工具面（M14/M16）与凭证门（M25）归 `D35-模块分解与接口契约.md`；核心仅产出结构化失败信号，不引入 `503 FAIL_CLOSED`、不判用户权限、不解密 D35 令牌。

## 2. 公开接口（代码真源 `gateway.py`）

```python
Role = Literal["viewer", "analyst", "trader", "admin"]

@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict          # JSON Schema；工具执行归上层

@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict] | None = None
    usage: dict = field(default_factory=dict)
    raw: Any = None
    failure: LLMFailureSignal | None = None   # P0-3 纯增量可选字段

@dataclass(frozen=True)
class LLMFailureSignal:
    reason: str = LLM_FAILURE_REASON_ALL_PROVIDERS_UNAVAILABLE
    detail: str = LLM_FAILURE_DETAIL_ALL_PROVIDERS_UNAVAILABLE
    def to_dict(self) -> dict[str, str]        # {"reason", "detail"}

gateway.chat(messages: list[dict], *,
             tools: list[Tool] | None = None,
             role: Role = "viewer",
             timeout: float = 30.0,
             retries: int = 1,
             caller: str | None = None,
             perms: set | None = None) -> LLMResponse

async gateway.chat_stream(messages, *, tools=None, role="viewer",
                          perms=None, caller=None) -> AsyncGenerator[str, None]

async gateway.chat_stream_signaled(messages, *, tools=None, role="viewer",
                                   perms=None, caller=None
                                   ) -> AsyncGenerator[str | LLMFailureSignal, None]

gateway.reload_models() -> None
```

- `chat`：全 provider 失败时既有 `content=""`、`usage={"error": "所有 provider 不可用"}` 逐字不变，并新增 `failure=LLMFailureSignal()`。
- `chat_stream_signaled`：正常产出 `str` delta；全 provider 失败末帧产出且仅产出一次 `LLMFailureSignal`，成功流不产出信号。
- `chat_stream`：包装 `chat_stream_signaled`，在输出边界将 `LLMFailureSignal.detail` 还原为 `"（所有 provider 不可用）"` 文案帧；`scheduler/tasks.py`、`alert_notify/runbook.py` 与 IM 过渡消费者 `im_bot/handlers.py` 消费此接口。
- `LLMFailureSignal` 类型与 `reason` 字面量由 `gateway.py` 单源定义（D01 核心，不进 M04 智能体词表）；Web 通道经 M20→M17→M13 `proxy_chat_stream` 消费 `chat_stream_signaled`，按类型映射 `503 FAIL_CLOSED` 并留痕，禁按文案匹配。
- `embed()` 走 bge-m3 独立 worker 进程，不经本网关。

## 3. 模型配置与路由容灾

- `llm_model_config` DB 化；`position` 拖拽行序即 N 行容灾链序，`config.yaml` 仅留 failover 兜底。
- `reload_models()` 刷新 `_models` 与 failover 参数缓存；坏密文单行跳过并 warning，不炸单例构造。
- 熔断三态 closed/open/half_open，键为行级 `f"{provider}:{id}"`；`llm_cooldown_min`（默认 30）、`llm_fail_threshold`（默认 5）、`llm_retry_wait_s`（默认 2）取 `system_config` 真源，TTL 60s 缓存，读库失败回落 `config.yaml`；指数退避重试。
- 入口 50 万字符拒；超 `max_input_tokens` 截断保留 system + 最新一条；输出传 `max_tokens=max_output_tokens`；流式 `stream_options={"include_usage": True}` 记末帧用量。

## 4. 工具白名单与权限

`_filter_tools(role, tools, perms)` 产出 OpenAI tools 格式；`perms` 非空走权限键档位（含群聊 `{"read"}` 钳制与财务/研判键收紧），`None` 走旧 role 档位；传入 `tools` 与白名单取交集（`[]` 表示显式零工具）。

| 常量 | 工具 | 放行键 / 角色 |
|---|---|---|
| `READ_TOOLS` | `query_position` / `query_pnl` / `query_strategy_status` / `query_risk_state` / `get_astock_analysis` | `read`；财务两工具需 `live_control`，研判需 `strategy_control` |
| `TRADER_TOOLS` | `emergency_halt` | `halt`（admin 独占） |
| `LIVE_TOOLS` | `strategy_stop` / `strategy_start` / `task_unfreeze` | `live_control` |
| `ADMIN_TOOLS` | `risk_resume` | `resume`（admin 独占） |
| `FORBIDDEN_TOOLS` | `modify_risk_rule` / `modify_strategy_params` / `place_order` / `cancel_order` | 永不注册 |

`OPERATIONAL_TOOLS = TRADER_TOOLS + ADMIN_TOOLS + LIVE_TOOLS`；`UNFREEZE_TOOLS` 为 `task_unfreeze` 别名。下单类工具永不注册是 AI 层权限隔离硬保障；工具执行归上层/P0-4 M16，网关只声明 schema。

## 5. 用量与日志

每次调用成功或失败经 `_log_usage` 独立两段写 `llm_usage` 与 `data_source_usage`（`api_name="llm:chat"`，calls 粒度），记账失败不阻断主流程；无运行时 DDL，schema 全走 alembic。
