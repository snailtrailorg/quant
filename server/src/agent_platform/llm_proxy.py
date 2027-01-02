"""M13 LLMGateway 进程外 UDS 代理（D35 P0-4，层2 可信独立单元）。

- 核心 `LLMGateway` 真源归 D01/`llm_gateway/gateway.py`（本批冻结不改）；
- 代理独立经层1 `data_platform/config_store.py` 读配置版本/启用模型并做非空校验，
  识别核心 `_load_models_from_db` 吞异常、`_failover_params` 回落 config.yaml、
  `_ensure_models` 裸 RuntimeError，按类型/独立读探测映射 `503 FAIL_CLOSED`；
- 核心结构化失败信号 `LLMFailureSignal` 与流式失败一律按类型映射 `503 FAIL_CLOSED`，
  禁按文案匹配；恒传 `tools or []`、永不传 `perms`。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import AsyncIterator, Callable

from src.quant_common import errors
from src.quant_common.agent_dto import ChatChunk
from src.data_platform import config_store
from src.llm_gateway.gateway import (
    LLMFailureSignal, LLMResponse, Tool as CoreTool, gateway as core_gateway,
)

from . import entry_gate, peer_auth, uds_launcher

_logger = logging.getLogger("agent_platform.llm_proxy")

_SELF_REPORTED = frozenset({"peer_pid", "act", "client_id", "user_id"})
_MODEL_OPS = frozenset({
    errors.MODEL_RPC_CHAT, errors.MODEL_RPC_CHAT_STREAM,
    errors.MODEL_RPC_RELOAD_CONFIG, errors.MODEL_RPC_TEST_MODEL,
})

_version_state: str | None = None
_version_probe: Callable[[], str] = config_store.llm_config_version
_models_probe: Callable[[], list[dict]] = config_store.load_llm_models_for_proxy
_now_fn: Callable[[], float] = time.time


def configure(*, version_probe: Callable[[], str] | None = None,
              models_probe: Callable[[], list[dict]] | None = None,
              now_fn: Callable[[], float] | None = None) -> None:
    """组合根/单测注入配置版本与模型读探测端口。"""
    global _version_probe, _models_probe, _now_fn
    if version_probe is not None:
        _version_probe = version_probe
    if models_probe is not None:
        _models_probe = models_probe
    if now_fn is not None:
        _now_fn = now_fn


def _fail_closed(detail: str, cause: object = None) -> None:
    _logger.error("M13 fail-closed: %s cause=%s", detail, cause)
    raise errors.ApiErrorBase(503, "FAIL_CLOSED", detail)


def _verify_config() -> str:
    """独立配置版本/读探测：读失败、模型空集即 503；版本变化触发核心 reload_models。"""
    global _version_state
    try:
        version = str(_version_probe())
        models = _models_probe()
    except Exception as e:
        _fail_closed("M13 模型配置读探测失败", e)
    if not isinstance(models, list) or not models:
        _fail_closed("M13 无启用模型（配置读探测空集）")
    if _version_state is not None and version != _version_state:
        try:
            core_gateway.reload_models()
        except Exception as e:
            _fail_closed("M13 模型热重载失败", e)
    _version_state = version
    return version


def _core_call(fn: Callable):
    """包住核心调用；按异常类型/结构化失败判 503，不解析文案。"""
    try:
        return fn()
    except errors.ApiErrorBase:
        raise
    except RuntimeError as e:
        _fail_closed("M13 核心模型守卫失败", e)
    except Exception as e:
        _fail_closed("M13 核心调用失败", e)


def _to_json_dict(resp: LLMResponse) -> dict:
    out = {
        "content": resp.content,
        "tool_calls": resp.tool_calls,
        "usage": resp.usage,
        "failure": resp.failure.to_dict() if isinstance(resp.failure, LLMFailureSignal) else None,
    }
    if out["failure"] is not None:
        _fail_closed("M13 核心结构化失败信号", out["failure"])
    return out


def _core_tools(tools: list[dict] | None) -> list[CoreTool]:
    """M16 JSON-RPC 工具声明 dict → 核心 `Tool` dataclass；形状非法即 fail-closed。"""
    if tools is None:
        return []
    if not isinstance(tools, list):
        _fail_closed("M13 工具清单形状非法")
    out: list[CoreTool] = []
    for t in tools:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or not t["name"]:
            _fail_closed("M13 工具声明形状非法")
        # MCP SDK 序列化键为 inputSchema，核心 dataclass 为 input_schema（仅 name 参与裁剪）
        schema = t.get("inputSchema") if "inputSchema" in t else t.get("input_schema")
        out.append(CoreTool(name=t["name"], description=str(t.get("description", "")),
                            input_schema=schema if isinstance(schema, dict) else {}))
    return out


def proxy_chat(messages, *, authorized, timeout: float = 30.0,
               tools: list[dict] | None = None, role: str = "viewer",
               caller: str = "web_chat") -> dict:
    """进程内核心调用的可信代理；authorized 由目标侧 accept 经 M25 注入。"""
    if authorized is None:
        _fail_closed("M13 缺已验 AuthorizedCall")
    _verify_config()
    core_tools = _core_tools(tools)
    resp = _core_call(lambda: core_gateway.chat(
        messages=messages, tools=core_tools, role=role,
        timeout=timeout, retries=0, caller=caller,
    ))
    if not isinstance(resp, LLMResponse):
        _fail_closed("M13 核心返回类型非法")
    return _to_json_dict(resp)


async def proxy_chat_stream(messages, *, authorized, timeout: float = 30.0,
                            tools: list[dict] | None = None, role: str = "viewer",
                            caller: str = "web_chat") -> AsyncIterator[dict]:
    """流式纯文本代理：核心 `chat_stream_signaled` 的 `LLMFailureSignal` 末帧按类型映射 503。"""
    if authorized is None:
        _fail_closed("M13 缺已验 AuthorizedCall")
    _verify_config()
    core_tools = _core_tools(tools)
    try:
        async for item in core_gateway.chat_stream_signaled(
                messages=messages, tools=core_tools, role=role, caller=caller):
            if isinstance(item, LLMFailureSignal):
                _fail_closed("M13 核心结构化流式失败", item.to_dict())
            yield ChatChunk(delta=str(item), done=False)
    except errors.ApiErrorBase:
        raise
    except RuntimeError as e:
        _fail_closed("M13 核心模型守卫失败", e)
    except Exception as e:
        _fail_closed("M13 核心流式调用失败", e)
    yield ChatChunk(delta="", done=True)


def proxy_reload_config(*, authorized) -> None:
    if authorized is None:
        _fail_closed("M13 缺已验 AuthorizedCall")
    _verify_config()


def proxy_test_model(mid: int, *, authorized) -> dict:
    """测试模型连通性；provider key 仅用于调用，绝不进响应。"""
    if authorized is None:
        _fail_closed("M13 缺已验 AuthorizedCall")
    _verify_config()
    from openai import OpenAI
    from src.quant_common.crypto import decrypt

    try:
        row = config_store.get_llm_model_secret(mid)
    except Exception as e:
        _fail_closed("M13 模型配置读失败", e)
    if not row or not row[0]:
        raise errors.ApiErrorBase(400, "BAD_PARAM", "模型未配置 api_key")
    try:
        client = OpenAI(api_key=decrypt(row[0]), base_url=row[1], timeout=15)
        resp = client.chat.completions.create(
            model=row[2], messages=[{"role": "user", "content": "ping"}], max_tokens=5)
        return {"ok": True, "reply": resp.choices[0].message.content}
    except Exception as e:
        _logger.error("M13 模型连通性探测失败: %s", e)
        _fail_closed("M13 模型连通性探测失败", e)


def dispatch(authorized, body: dict) -> dict:
    """类② UDS JSON 分发器；authorized 由 accept 侧经 M25 同进程注入、不进请求体。"""
    if not isinstance(body, dict):
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "UDS 请求体非法"))
    if set(body) & _SELF_REPORTED:
        return errors.uds_error_envelope(errors.UdsFailure("self_reported_field", "自报身份字段拒放"))
    op = body.get("op")
    if op not in _MODEL_OPS:
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", f"未知模型面方法: {op}"))
    params = body.get("params") or {}
    if not isinstance(params, dict):
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "params 非法"))
    if set(params) & _SELF_REPORTED:
        return errors.uds_error_envelope(errors.ApiErrorBase(403, "TOOL_DENIED", "自报身份字段拒放"))
    try:
        if op == errors.MODEL_RPC_CHAT:
            result = proxy_chat(
                params.get("messages"), authorized=authorized,
                timeout=float(params.get("timeout", 30.0)),
                tools=params.get("tools"), role=params.get("role", "viewer"),
                caller=params.get("caller", "web_chat"),
            )
        elif op == errors.MODEL_RPC_CHAT_STREAM:
            chunks = asyncio.run(_collect_stream(
                params.get("messages"), authorized=authorized,
                tools=params.get("tools"), role=params.get("role", "viewer"),
                caller=params.get("caller", "web_chat"),
            ))
            result = {"chunks": chunks}
        elif op == errors.MODEL_RPC_RELOAD_CONFIG:
            proxy_reload_config(authorized=authorized)
            result = {"ok": True}
        else:
            result = proxy_test_model(int(params.get("mid")), authorized=authorized)
        return {"ok": True, "result": result}
    except errors.ApiErrorBase as e:
        return errors.uds_error_envelope(e)
    except Exception as e:
        _logger.error("M13 分发异常 fail-closed: %s", e)
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "M13 处理失败"))


async def _collect_stream(messages, *, authorized, tools, role, caller) -> list[dict]:
    return [chunk async for chunk in proxy_chat_stream(
        messages, authorized=authorized, tools=tools, role=role, caller=caller)]


def serve_uds(sock_fd: int, *, target: str, method: str) -> None:
    """M13 UDS 监听：M08.accept_with_peer 单次转调 M07.bind_peer + M25 类②门。"""
    def _handler(peer, conn_fd: int) -> None:
        try:
            body = uds_launcher.uds_read_line(conn_fd)
            op = body.get("op") if isinstance(body.get("op"), str) else ""
            rpc_method = op if op in _MODEL_OPS else None
            credential = body.get("credential") if isinstance(body.get("credential"), str) else ""
            authorized = entry_gate.authorize_entry(peer, credential, target, method, rpc_method)
            resp = dispatch(authorized, body)
        except errors.ApiErrorBase as e:
            resp = errors.uds_error_envelope(e)
        except Exception as e:
            _logger.error("M13 accept 处理 fail-closed: %s", e)
            resp = errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "M13 服务不可用"))
        uds_launcher.uds_write_line(conn_fd, resp)

    uds_launcher.accept_with_peer(sock_fd, _handler)
