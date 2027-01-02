"""LLM 网关 -- 平台所有 AI 调用的唯一入口。

国内模型 DeepSeek(主) + GLM(备)，路由+容灾+工具白名单+用量日志。
按 llm_model_config.position N 行链容灾（行级熔断 + 指数退避）；核心结构化失败信号供 P0-4 代理映射 503 FAIL_CLOSED。
熔断半开探测 + 指数退避（P1.9）；用量写 llm_usage（PG，架构 §8）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, Literal

import yaml
from dotenv import load_dotenv
from openai import AsyncOpenAI, OpenAI

load_dotenv()
logger = logging.getLogger("llm_gateway")

Role = Literal["viewer", "analyst", "trader", "admin"]


@dataclass
class Tool:
    """Function calling 工具声明（网关只声明 schema，执行由上层，P3.13 移除 handler）。"""
    name: str
    description: str
    input_schema: dict


# --- 核心结构化失败信号（D35 P0-3：层2 D01 核心单源，不进 M04 词表） ---

LLM_FAILURE_REASON_ALL_PROVIDERS_UNAVAILABLE = "all_providers_unavailable"
LLM_FAILURE_DETAIL_ALL_PROVIDERS_UNAVAILABLE = "（所有 provider 不可用）"


@dataclass(frozen=True)
class LLMFailureSignal:
    """LLMGateway 核心结构化失败信号：同步与流式共用，纯 stdlib JSON 可序列化。

    P0-4 M13 代理按类型映射 503 FAIL_CLOSED，禁按文案匹配；旧链逐字冻结。
    """
    reason: str = LLM_FAILURE_REASON_ALL_PROVIDERS_UNAVAILABLE
    detail: str = LLM_FAILURE_DETAIL_ALL_PROVIDERS_UNAVAILABLE

    def to_dict(self) -> dict[str, str]:
        return {"reason": self.reason, "detail": self.detail}


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[dict] | None = None
    usage: dict = field(default_factory=dict)
    raw: Any = None
    failure: LLMFailureSignal | None = None


# --- 工具白名单（分层，按 RBAC 角色） ---

# 读类（所有人，直接执行，Web+飞书）
READ_TOOLS = [
    Tool(name="query_position",     description="查当前持仓",
         input_schema={"type": "object", "properties": {}, "required": []}),
    Tool(name="query_pnl",          description="查盈亏",
         input_schema={"type": "object", "properties": {"from": {"type": "string"}}, "required": []}),
    Tool(name="query_strategy_status", description="查策略运行状态",
         input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": []}),
    Tool(name="query_risk_state",   description="查风控状态",
         input_schema={"type": "object", "properties": {}, "required": []}),
    Tool(name="get_astock_analysis", description="查 A 股研判结论",
         input_schema={"type": "object", "properties": {"symbol": {"type": "string"}}, "required": []}),
]

# 熔断类（批 77 续后 **admin 独占**，需确认卡片）。仅剩 `emergency_halt`——键 `halt`。
# ⚠️ 放行条件已收紧为 `if "halt" in perms`（见 `_filter_tools`）——**不再由 `trade` 连坐**：
#    修前任何能下单的角色都自动获得全站急停权，halt 收回 admin 后该连坐必须断开。
# ⚠️ 档位归属别压平（批 77 教训）：`strategy_start`/`strategy_stop` 曾混在本组靠 `halt` 放行，
#    实为起停 `quant-strategy@N` 真实盘进程 ⇒ 已迁入 LIVE_TOOLS 挂 `live_control` 键。
TRADER_TOOLS = [
    Tool(name="emergency_halt",    description="一键熔断，停止所有自动开仓",
         input_schema={"type": "object", "properties": {"reason": {"type": "string"}}, "required": []}),
]

# 实盘面工具（起停 systemd 实盘进程 / 解冻）——判 `live_control` 键（trader+admin）。
# 合并 UNFREEZE_TOOLS 成同一档：解冻与策略启停同属「改真实盘执行状态」，键相同、工具分开列。
# 判据（批 77 §四立法）：动作是否**启动真实盘进程或改变实盘执行状态**——是 ⇒ live_control；
# 只写库内资产（策略/因子/回测/校验）不动进程 ⇒ strategy_control。analyst 只持后者。
LIVE_TOOLS = [
    Tool(name="strategy_stop",     description="停某策略",
         input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}),
    Tool(name="strategy_start",    description="启某策略",
         input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}),
    # 批76 F2 解冻（与风控急停不同域：数据冻结=per-task 行情面，熔断=全站交易面，
    # 故不复用 halt/resume 档——P2-2 裁决点 a）。不直接执行：回执带一次性 token 的
    # Web 深链，管理员在 Web 登录态确认。
    # ⚠️ 档位归属必须与 HTTP/IM 面同源（批 77 拆出 LIVE_TOOLS 就是为了把三面钉在一键上）。
    Tool(name="task_unfreeze",     description="解冻实盘任务（回 Web 确认链）",
         input_schema={"type": "object",
                       "properties": {"id": {"type": "string", "description": "实盘任务 id"}},
                       "required": ["id"]}),
]

# Admin 专属（resume 仅 Admin）
ADMIN_TOOLS = [
    Tool(name="risk_resume",       description="恢复交易（仅 Admin）",
         input_schema={"type": "object", "properties": {}, "required": []}),
]

# 永不注册（高危参数修改类）。注：聊天/IM 面无下单工具（曾有"place_order 已放开"的
# 过时注释——实无此工具，批15 双盲审证伪）；真实下单唯一链=策略 runner → check_order。
# 未来若加聊天下单：operator=聊天登录用户/IM bot owner（批15 方案预写语义）
FORBIDDEN_TOOLS = {"modify_risk_rule", "modify_strategy_params", "place_order", "cancel_order"}

# 操作类合集（TRADER+ADMIN+LIVE），供外部判断"需确认卡片"的工具
OPERATIONAL_TOOLS = TRADER_TOOLS + ADMIN_TOOLS + LIVE_TOOLS

# 向后兼容别名（批76 引入 UNFREEZE_TOOLS；批77 并入 LIVE_TOOLS 同档）——测试/消费方按语义取用
UNFREEZE_TOOLS = [t for t in LIVE_TOOLS if t.name == "task_unfreeze"]


# --- LLM 网关核心 ---

class LLMGateway:
    """LLM 网关。"""

    def __init__(self, config_path: str | Path | None = None):
        self._models = self._load_models_from_db()  # list[dict] 按 position 排序
        if not self._models:
            logger.warning("LLM 网关初始化：无 enabled 模型")
        self._failover = self._load_failover_config(config_path)
        self._fo_cache: dict = {}   # 批50：failover 三参数缓存（TTL 60s——锁外读库；reload_models 顺带刷新）
        self._failed_counts: dict[str, int] = {}
        self._last_fail_time: dict[str, float] = {}
        self._half_open: dict[str, bool] = {}  # 半开状态标记（P1.9）
        self._lock = threading.Lock()  # 熔断状态并发安全（单例+线程池）

    def _load_models_from_db(self) -> list[dict]:
        """从 DB 读 enabled 模型（批50：按 position 排序——拖拽行序即容灾链序），API key 解密。"""
        from src.data_platform.db import get_conn
        from src.quant_common.crypto import decrypt
        try:
            with get_conn() as conn:
                cur = conn.execute(
                    "SELECT id, name, provider, model, api_key_encrypted, base_url, "
                    "context_window, supports_tools, max_input_tokens, max_output_tokens, temperature, position "
                    "FROM llm_model_config WHERE enabled=true ORDER BY position, id"
                )
                rows = cur.fetchall()
        except Exception as e:
            logger.warning(f"DB 读 LLM 模型失败: {e}")
            return []
        models = []
        for r in rows:
            try:   # 批50 dev 实测抓出存量缺陷：坏密文（key 轮换/跨环境）炸单例构造=整个 chat 链断——单行失败跳过+warning
                api_key = decrypt(r[4]) if r[4] else ""
            except Exception as e:
                logger.warning(f"模型 {r[2]}/{r[3]} api_key 解密失败跳过: {e}")
                continue
            models.append({
                "id": r[0], "name": r[1], "provider": r[2], "model": r[3],
                "api_key": api_key,
                "base_url": r[5], "context_window": r[6], "supports_tools": r[7],
                "max_input_tokens": r[8], "max_output_tokens": r[9], "temperature": r[10],
            })
        return models

    def reload_models(self) -> None:
        """Web 改配置后刷新缓存（批50：顺带刷 failover 参数缓存）。"""
        self._models = self._load_models_from_db()
        self._fo_cache = {}

    def _failover_params(self) -> dict:
        """批50：failover 三参数（system_config 新真源：llm_cooldown_min 默认 30/
        llm_fail_threshold 默认 5/llm_retry_wait_s 默认 2；未配=缺省——config.yaml 降为读库失败
        兜底）。TTL 60s 实例缓存——chat 主路径高频调用不读库、熔断锁外读。"""
        now = time.time()
        if self._fo_cache and now - self._fo_cache.get("_ts", 0) < 60:
            return self._fo_cache
        out = {}
        try:
            from src.data_platform.db import get_conn
            with get_conn() as conn:
                cur = conn.execute(
                    "SELECT key, value FROM system_config WHERE key IN "
                    "('llm_cooldown_min','llm_fail_threshold','llm_retry_wait_s')")
                cfg = dict(cur.fetchall())
            out["cooldown_min"] = max(1, int(cfg.get("llm_cooldown_min", 30)))
            out["fail_threshold"] = max(1, int(cfg.get("llm_fail_threshold", 5)))
            out["retry_wait_s"] = max(0, int(cfg.get("llm_retry_wait_s", 2)))
        except Exception as e:
            logger.warning(f"读 failover 配置失败回落 config.yaml: {e}")
            cb = self._failover.get("circuit_breaker", {})
            out["cooldown_min"] = cb.get("pause_s", 300) // 60 or 5
            out["fail_threshold"] = cb.get("fail_threshold", 5)
            out["retry_wait_s"] = self._failover.get("retry_wait_s", 2)
        out["_ts"] = now
        self._fo_cache = out
        return out

    # ── 路由逻辑 ──

    def _ensure_models(self) -> None:
        """批50：N 行链守卫（原 _get_primary_fallback 二元组退役——failover 硬编码
        primary/fallback 两级=拖到第 3 行起永不参与，方案盲审 A-P1-1 实锤）。"""
        if not self._models:
            raise RuntimeError("无 enabled LLM 模型，请 Admin 在 Web 配置")

    # ── 输入 token 限制（程序控制） ──

    def _check_input_chars(self, messages: list[dict]) -> None:
        """入口字符过滤：超 50 万字符直接拒（防恶意长输入）。"""
        total = sum(len(m.get("content", "") or "") for m in messages)
        if total > 500_000:
            raise ValueError(f"输入字符数 {total} 超过 50 万上限")

    def _estimate_tokens(self, messages: list[dict]) -> int:
        """估算输入 token（字符数 ×1.5，中文保守估，无依赖）。"""
        total_chars = sum(len(m.get("content", "") or "") for m in messages)
        return int(total_chars * 1.5)

    def _truncate_messages(self, messages: list[dict], max_input: int | None) -> list[dict]:
        """超 max_input_tokens 截断：保留 system + 最新一条，删中间历史。"""
        if not max_input:
            return messages
        if self._estimate_tokens(messages) <= max_input:
            return messages
        logger.warning(f"输入 token 超限 {max_input}，截断保留 system+最新")
        system_msgs = [m for m in messages if m.get("role") == "system"]
        non_system = [m for m in messages if m.get("role") != "system"]
        if not non_system:
            return messages
        latest = [non_system[-1]]
        middle = non_system[:-1]
        while middle and self._estimate_tokens(system_msgs + middle + latest) > max_input:
            middle.pop(0)
        if self._estimate_tokens(system_msgs + middle + latest) > max_input:
            c = latest[0].get("content", "") or ""
            latest[0] = {**latest[0], "content": c[: max_input * 2 // 3]}
        return system_msgs + middle + latest

    def _get_client(self, conf: dict) -> tuple[OpenAI, str]:
        """构建 OpenAI 客户端（api_key 已解密）。"""
        client = OpenAI(
            api_key=conf["api_key"],
            base_url=conf["base_url"],
            timeout=30,
        )
        return client, conf["model"]

    def _is_circuit_open(self, provider: str) -> bool:
        """熔断检查（closed/open/half_open，P1.9 半开探测）。
        批50：threshold/pause 读 system_config 真源（`_failover_params` TTL 缓存——
        cooldown_min=切换后冷却时长；期满半开试探=恢复路径）。"""
        cfg = self._failover_params()
        threshold = cfg["fail_threshold"]
        pause = cfg["cooldown_min"] * 60
        with self._lock:
            n = self._failed_counts.get(provider, 0)
            if n < threshold:
                return False  # closed
            # n >= threshold：open 或 half_open
            if self._half_open.get(provider):
                return True  # 半开中已有试探请求在跑，其他跳过
            if time.time() - self._last_fail_time.get(provider, 0) > pause:
                self._half_open[provider] = True  # 放一个试探请求
                return False
            return True  # open，跳过

    def _record_fail(self, provider: str):
        """记录失败（试探失败或正常失败 -> 回 open）。"""
        with self._lock:
            self._failed_counts[provider] = self._failed_counts.get(provider, 0) + 1
            self._last_fail_time[provider] = time.time()
            self._half_open[provider] = False  # 回 open

    def _reset_fail(self, provider: str):
        """试探成功 -> closed（全开）。"""
        with self._lock:
            self._failed_counts[provider] = 0
            self._half_open[provider] = False

    # ── 工具过滤（按角色；传入 tools 取交集，不能越权） ──

    def _filter_tools(self, role: Role, tools: list[Tool] | None,
                      perms: set | None = None) -> list[dict]:
        """按角色过滤可用工具 -> OpenAI 格式。

        角色白名单：viewer/analyst=读类；trader=读+live_control（起停实盘/解冻）+trade；
        admin=+halt（全站熔断）+resume（风控恢复）。viewer/analyst **无** live_control
        （批 77 原则：analyst 只回测与实盘测试，不执行实盘交易）。
        传入 tools 时与角色白名单取交集（调用方只能缩小范围，不能越权）。
        批11C（B-P1-1）：perms 非空时按**权限键档位**（trade=下单档，halt=熔断档（admin），
        resume=管理档（admin），live_control=实盘面档（起停实盘任务/策略/解冻），
        strategy_control=研究面档，与 require_perm / IM 卡片面同键）——动态组用户按组
        权限拿工具；None=旧 role 档位。
        """
        if perms is not None and "read" not in perms:
            return []   # 代码盲审 A-P1-3：无 read 键=零权限用户（Web 面同被拒）——IM 面不给读工具
        allowed = list(READ_TOOLS)
        # 批207 双盲审 A-P1：持仓/盈亏是财务面数据，群聊钳 {"read"} 与 viewer/analyst
        # 不应经 LLM 拿到——与 Web 实盘页 live_control 门同键；perms=None 走旧 role 档位。
        _finance = {"query_position", "query_pnl"}
        _may_finance = (("live_control" in perms) if perms is not None
                        else role in ("trader", "admin"))
        if not _may_finance:
            allowed = [t for t in allowed if t.name not in _finance]
        # 批211：个股 AI 研判触发 LLM 计费，收口到 strategy_control（与网页分析按钮同键）。
        # 群聊钳 read 后不含该键 → 工具集不带研判（防群成员刷计费）。
        _may_analyze = (("strategy_control" in perms) if perms is not None
                        else role in ("analyst", "trader", "admin"))
        if not _may_analyze:
            allowed = [t for t in allowed if t.name != "get_astock_analysis"]
        if perms is not None:
            # ⚠️ 批 77 续：`emergency_halt` 挂 `halt` 键（**admin 独占**），**不再**由 `trade`
            # 连坐放行——修前条件 `"trade" in perms or "halt" in perms` 让任何能下单的角色
            # 自动获得全站急停权（halt 收回 admin 后该连坐必须断开）。
            if "halt" in perms:
                allowed += TRADER_TOOLS
            if "resume" in perms:
                allowed += ADMIN_TOOLS
            if "live_control" in perms:
                allowed += LIVE_TOOLS
        else:
            if role == "admin":
                allowed += TRADER_TOOLS + ADMIN_TOOLS
            if role in ("trader", "admin"):
                allowed += LIVE_TOOLS
        allowed = [t for t in allowed if t.name not in FORBIDDEN_TOOLS]
        # None=角色默认白名单；[]=显式无工具（三档 analyze 踩到：空列表意图被无视
        # → LLM 看到工具集自发请求"查询更多信息"，非循环 chat 直接吐过渡语）
        if tools is not None:
            req_names = {t.name for t in tools}
            allowed = [t for t in allowed if t.name in req_names]
        return [
            {"type": "function", "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            }}
            for t in allowed
        ]

    # ── 主接口 ──

    def chat(self, messages: list[dict], *,
             tools: list[Tool] | None = None,
             role: Role = "viewer",
             timeout: float = 30.0,
             retries: int = 1,
             caller: str | None = None,
             perms: set | None = None) -> LLMResponse:
        """同步聊天。caller=调用方标识（写 llm_usage，如 feishu/web_chat/daily_report）。
        批11C：perms=权限键集（非空走权限档位工具过滤，None 走旧 role 档位）。"""
        self._check_input_chars(messages)
        openai_tools = self._filter_tools(role, tools, perms)
        self._ensure_models()   # 批50：N 行链——_do_chat 迭代全列表
        messages = self._truncate_messages(messages, self._models[0].get("max_input_tokens"))   # 批50：按首行窗口截断
        return self._do_chat(messages, openai_tools, timeout, retries, caller)

    async def chat_stream(self, messages: list[dict], *,
                          tools: list[Tool] | None = None,
                          role: Role = "viewer",
                          perms: set | None = None,
                          caller: str | None = None,
                          ) -> AsyncGenerator[str, None]:
        """流式聊天。"""
        self._check_input_chars(messages)
        openai_tools = self._filter_tools(role, tools, perms)
        self._ensure_models()   # 批50：N 行链——_do_chat 迭代全列表
        messages = self._truncate_messages(messages, self._models[0].get("max_input_tokens"))   # 批50：按首行窗口截断
        async for chunk in self._do_chat_stream(messages, openai_tools, caller):
            yield chunk

    async def chat_stream_signaled(self, messages: list[dict], *,
                                   tools: list[Tool] | None = None,
                                   role: Role = "viewer",
                                   perms: set | None = None,
                                   caller: str | None = None,
                                   ) -> AsyncGenerator[str | LLMFailureSignal, None]:
        """结构化信号流：正常产出 str 帧，所有 provider 失败末帧产出且仅产出一次 LLMFailureSignal。"""
        self._check_input_chars(messages)
        openai_tools = self._filter_tools(role, tools, perms)
        self._ensure_models()
        messages = self._truncate_messages(messages, self._models[0].get("max_input_tokens"))
        async for item in self._do_chat_stream_signaled(messages, openai_tools, caller):
            yield item

    # ── 内部执行 ──

    def _do_chat(self, messages: list[dict],
                 openai_tools: list[dict],
                 timeout: float, retries: int, caller: str | None) -> LLMResponse:
        """实际调 LLM，带容灾（指数退避 + 半开熔断 + 用量日志）。
        批50：N 行链——迭代 self._models 全列表（position 序即链序，原 [primary, fallback]
        二级硬编码=第 3 行起永不参与）；熔断键行级 f"{provider}:{id}"。"""
        max_attempts = max(retries, 1)
        for attempt in range(max_attempts + 1):
            for conf in self._models:
                prov = f"{conf['provider']}:{conf['id']}"
                if self._is_circuit_open(prov):
                    logger.warning(f"熔断跳过: {prov}")
                    continue
                t0 = time.time()
                try:
                    client, model = self._get_client(conf)
                    kwargs = dict(model=model, messages=messages, timeout=timeout)
                    if openai_tools:
                        kwargs["tools"] = openai_tools
                        kwargs["tool_choice"] = "auto"
                    if conf.get("max_output_tokens"):
                        kwargs["max_tokens"] = conf["max_output_tokens"]
                    resp = client.chat.completions.create(**kwargs)
                    latency = int((time.time() - t0) * 1000)
                    self._reset_fail(prov)
                    parsed = self._parse_response(resp)
                    self._log_usage(conf["provider"], model, parsed.usage.get("input_tokens", 0),
                                    parsed.usage.get("output_tokens", 0), latency,
                                    success=True, caller=caller)
                    return parsed
                except Exception as e:
                    latency = int((time.time() - t0) * 1000)
                    logger.warning(f"prov={prov} 失败: {e}")
                    self._record_fail(prov)
                    self._log_usage(conf["provider"], conf["model"], 0, 0, latency,
                                    success=False, error_type=type(e).__name__, caller=caller)
                    continue
            # 指数退避（最后一次不睡）——批50：retry_wait_s 读参数缓存（system_config 真源）
            if attempt < max_attempts:
                time.sleep(self._failover_params()["retry_wait_s"] * (2 ** attempt))
        return LLMResponse(content="",
                           usage={"error": "所有 provider 不可用"},
                           failure=LLMFailureSignal())

    async def _do_chat_stream(self, messages: list[dict],
                              openai_tools: list[dict], caller: str | None) -> AsyncGenerator[str, None]:
        """旧链包装：将结构化失败信号还原为既有文案帧，consumer-visible 行为逐字不变。"""
        async for item in self._do_chat_stream_signaled(messages, openai_tools, caller):
            yield item.detail if isinstance(item, LLMFailureSignal) else item

    async def _do_chat_stream_signaled(self, messages: list[dict],
                                       openai_tools: list[dict], caller: str | None
                                       ) -> AsyncGenerator[str | LLMFailureSignal, None]:
        """流式调 LLM。批50：N 行链（同 _do_chat）+行级熔断键；失败末帧为结构化信号。"""
        for conf in self._models:
            prov = f"{conf['provider']}:{conf['id']}"
            if self._is_circuit_open(prov):
                continue
            t0 = time.time()
            try:
                client = AsyncOpenAI(
                    api_key=conf["api_key"],
                    base_url=conf["base_url"],
                )
                kwargs = dict(model=conf["model"], messages=messages, stream=True)
                # P2 修复（2026-08-20 双盲审计 A-D 组）：include_usage 让末 chunk 带 token 用量
                # ——原流式恒记 0，ws_chat 全部 token 不入 llm_usage（预算检查系统性低估）
                kwargs["stream_options"] = {"include_usage": True}
                if openai_tools:
                    kwargs["tools"] = openai_tools
                    kwargs["tool_choice"] = "auto"
                if conf.get("max_output_tokens"):
                    kwargs["max_tokens"] = conf["max_output_tokens"]
                stream = await client.chat.completions.create(**kwargs)
                usage_in = usage_out = 0
                async for chunk in stream:
                    if getattr(chunk, "usage", None):   # include_usage 的末 chunk
                        usage_in = getattr(chunk.usage, "prompt_tokens", 0) or 0
                        usage_out = getattr(chunk.usage, "completion_tokens", 0) or 0
                    delta = chunk.choices[0].delta if chunk.choices else None
                    if delta and delta.content:
                        yield delta.content
                latency = int((time.time() - t0) * 1000)
                self._reset_fail(prov)
                self._log_usage(conf["provider"], conf["model"], usage_in, usage_out, latency,
                                success=True, caller=caller)
                return
            except Exception as e:
                latency = int((time.time() - t0) * 1000)
                logger.warning(f"stream prov={prov} 失败: {e}")
                self._record_fail(prov)
                self._log_usage(conf["provider"], conf["model"], 0, 0, latency,
                                success=False, error_type=type(e).__name__, caller=caller)
                continue
        yield LLMFailureSignal()

    # ── 辅助 ──

    def _parse_response(self, resp) -> LLMResponse:
        """解析 OpenAI 响应。"""
        choice = resp.choices[0]
        content = choice.message.content or ""
        tool_calls = []
        if choice.message.tool_calls:
            for tc in choice.message.tool_calls:
                tool_calls.append({
                    "id": tc.id,
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                })
        return LLMResponse(
            content=content,
            tool_calls=tool_calls or None,
            usage={
                "input_tokens": getattr(resp.usage, "prompt_tokens", getattr(resp.usage, "input_tokens", 0)),
                "output_tokens": getattr(resp.usage, "completion_tokens", getattr(resp.usage, "output_tokens", 0)),
                "model": resp.model,
            },
            raw=resp,
        )

    def _log_usage(self, provider: str, model: str, input_tokens: int, output_tokens: int,
                   latency_ms: int, success: bool, error_type: str | None = None,
                   caller: str | None = None) -> None:
        """写 llm_usage（PG），架构 §8 用量日志。失败不影响主流程。

        批 71（L4）：同点并入 data_source_usage 记账（api_name='llm:chat'，calls 粒度——
        与数据源用量同表可观测，/api/data-source-usage 自动上板）。两段独立 try：llm_usage
        失败不连带跳过 data_source_usage（v2 #13）；interface_code NULL 合法（裸构造/LLM 调用无接口行）。
        本批只做记账，限速/熔断语义按总方案另裁。
        """
        try:
            from src.data_platform.db import get_conn
            with get_conn() as conn:
                conn.execute("SELECT 1 FROM llm_usage LIMIT 1")
                conn.execute(
                    "INSERT INTO llm_usage (provider, model, input_tokens, output_tokens, "
                    "latency_ms, success, error_type, caller) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (provider, model, input_tokens, output_tokens, latency_ms, success, error_type, caller))
                conn.commit()
        except Exception as e:
            logger.warning(f"llm_usage 写失败: {e}")
        try:
            from src.data_platform.db import get_conn
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO data_source_usage (provider, api_name, calls, success, latency_ms) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (provider, "llm:chat", 1, success, latency_ms))
                conn.commit()
        except Exception as e:
            logger.warning(f"data_source_usage 记账写失败（L4，不阻主流程）: {e}")

    def _load_failover_config(self, config_path: str | Path | None) -> dict:
        """failover 策略读 config.yaml（模型配置已 DB 化，tiers/providers 段已删）。"""
        path = config_path or Path(__file__).parent / "config.yaml"
        try:
            with open(path, encoding='utf-8') as f:
                cfg = yaml.safe_load(f)
            return cfg.get("failover", {})
        except Exception:
            return {"retry_wait_s": 2, "circuit_breaker": {"fail_threshold": 5, "pause_s": 300}}


# 单例
gateway = LLMGateway()
