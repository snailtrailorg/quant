"""D35 P0-4 M20 Web 通道适配器（原地替换旧链，零内联 SQL、零双路由）。

- `/api/chat`：M27 凭证编排 → M17 类③ → M16 `tools/list`+`tools/call`（M14 声明）
  与 M13 `proxy_chat`，服务端钉死 `channel="web"`；
- `/ws/chat`：M26 `require_perm_ws("strategy_control")` query token，零工具纯文本流
  经 M17→M13 `proxy_chat_stream`；
- `/ws/market`：M26 `require_perm_ws("read")`，消除 fail-open；
- 全部 LLM 配置/用量 SQL 下沉 `data_platform/config_store.py`，reload/test 改经 M13。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, Body, Depends, Query, WebSocket
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from src.quant_common import errors
from src.data_platform import config_store
from src.data_platform.perms import permissions_for_user_id

from ..auth import audit_log, require_perm, require_perm_ws
from ..errors import ApiError
from ..models import ChatReq, LLMModelReq

logger = logging.getLogger("web_api")

router = APIRouter(tags=["chat"])

_LLM_USAGE_CACHE: dict = {}
_MAX_TOOL_ROUNDS = 3
_WEB_CHANNEL = "web"
# 类③ 凭证面向 M17 透传的最终下游目标（M17 自身仅 peer 门，不验签、不签发）
_DOWNSTREAM_SERVICE = {
    errors.RPC_TOOLS_LIST: "mcp_gateway",
    errors.RPC_TOOLS_CALL: "mcp_gateway",
    errors.MODEL_RPC_CHAT: "llm_proxy",
    errors.MODEL_RPC_CHAT_STREAM: "llm_proxy",
    errors.MODEL_RPC_RELOAD_CONFIG: "llm_proxy",
    errors.MODEL_RPC_TEST_MODEL: "llm_proxy",
}


def _ctx(payload: dict):
    ctx = payload.get("_auth_ctx") if isinstance(payload, dict) else None
    return ctx or permissions_for_user_id(str((payload or {}).get("sub") or ""))


def _error_response(exc: errors.ApiErrorBase) -> JSONResponse:
    logger.warning("M20 业务拒绝 status=%s code=%s detail=%s",
                   exc.status_code, exc.code, exc.detail)
    return JSONResponse(status_code=int(exc.status_code), content=errors.api_error_response(exc))


def _bundle(ctx, target: str, rpc_method: str, conversation_id: str | None,
            *, handle=None, digest=None):
    from src.agent_platform import credential_bootstrap
    return credential_bootstrap.establish_credential(
        ctx, target, "POST", rpc_method=rpc_method, channel=_WEB_CHANNEL,
        conversation_id=conversation_id, handle=handle, digest=digest,
    )


def _decode_resp(resp: dict, *, denied_code: str = "PERM_DENIED"):
    if not isinstance(resp, dict):
        raise errors.ApiErrorBase(503, "FAIL_CLOSED", "UDS 响应非法")
    if resp.get("ok") is True:
        return resp.get("result")
    decoded = errors.rebuild_from_uds_error(resp)
    if isinstance(decoded, errors.ApiErrorBase):
        raise decoded
    from src.data_platform import agent_event_vocab as vocab
    if decoded.reason != vocab.PEER_DENIED_REASON:
        # 运行期后加 drop-in 等原因造成 reason 漂移 ⇒ M20 解码边界 fail-closed
        raise errors.ApiErrorBase(503, "FAIL_CLOSED", "UDS peer 拒放 reason 漂移")
    raise errors.ApiErrorBase(403, denied_code, f"会话边界拒绝: {decoded.reason}")


def _session_call(ctx, op: str, params: dict, conversation_id: str | None) -> dict:
    from src.agent_platform import peer_auth, uds_launcher
    bundle = _bundle(ctx, peer_auth.SOCKET_NAMES["session"], op, conversation_id)
    resp = uds_launcher.uds_json_call(
        peer_auth.SOCKET_PATHS["session"],
        {"op": op, "credential": bundle.credential, "params": params},
    )
    return _decode_resp(resp)


def _open_or_continue(ctx, content: str, conversation_id: str | None) -> tuple[dict, str]:
    cid = None if conversation_id is None or not str(conversation_id).strip() else str(conversation_id).strip()
    # M12 上下文脱敏经类② UDS（禁止同进程 import M12 绕门）；受保护值由 M12 从已验匿名凭证取
    sanitized = _session_call(ctx, "sanitize_context", {
        "messages": [{"role": "user", "content": content}],
    }, cid)
    msgs = sanitized.get("messages") if isinstance(sanitized, dict) else None
    if not isinstance(msgs, list) or not msgs or not isinstance(msgs[0], dict):
        raise errors.ApiErrorBase(503, "FAIL_CLOSED", "会话脱敏结果非法")
    clean = str(msgs[0].get("content") or "")
    ref = _session_call(ctx, "open_session", {}, cid)
    if not isinstance(ref, dict) or not isinstance(ref.get("conversation_id"), str):
        raise errors.ApiErrorBase(503, "FAIL_CLOSED", "会话引用非法")
    if cid is not None:
        _session_call(ctx, "continue_session", {"ref": ref}, cid)
    return ref, clean


def _orchestrate(ctx, rpc_method: str, params: dict, conversation_id: str,
                 *, bundle=None) -> tuple[dict, object]:
    from src.agent_platform import credential_bootstrap, peer_auth
    service = _DOWNSTREAM_SERVICE.get(rpc_method)
    if service is None:
        raise errors.ApiErrorBase(503, "FAIL_CLOSED", "下游方法未登记")
    prev = bundle
    # 每笔下游请求经 M27 复签面向最终下游 socket 的新凭证；M17 仅不透明透传
    bundle = _bundle(ctx, peer_auth.SOCKET_NAMES[service], rpc_method, conversation_id,
                     handle=getattr(prev, "handle", None), digest=getattr(prev, "digest", None))
    return credential_bootstrap.call_orchestrator(bundle, rpc_method, params), bundle


def _tool_text(result: dict) -> str:
    content = result.get("content") if isinstance(result, dict) else None
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text", ""))
    return str(result)


def _chat_with_tools(ctx, ref: dict, content: str) -> dict:
    messages = [{"role": "user", "content": content}]
    bundle = None
    cid = ref["conversation_id"]
    for _ in range(_MAX_TOOL_ROUNDS):
        tools_resp, bundle = _orchestrate(ctx, errors.RPC_TOOLS_LIST, {}, cid, bundle=bundle)
        schemas = tools_resp.get("tools", []) if isinstance(tools_resp, dict) else tools_resp
        if not isinstance(schemas, list):
            raise errors.ApiErrorBase(503, "FAIL_CLOSED", "工具清单形状非法")
        resp, bundle = _orchestrate(ctx, errors.MODEL_RPC_CHAT, {
            "messages": messages, "tools": schemas, "role": ctx.role, "caller": "web_chat",
        }, cid, bundle=bundle)
        if not isinstance(resp, dict):
            raise errors.ApiErrorBase(503, "FAIL_CLOSED", "模型响应形状非法")
        calls = resp.get("tool_calls") or []
        if not calls:
            return {"content": resp.get("content") or "", "usage": resp.get("usage") or {},
                    "conversation_id": cid}
        messages.append({"role": "assistant", "content": resp.get("content") or ""})
        for tc in calls:
            name = tc.get("name") if isinstance(tc, dict) else ""
            raw_args = tc.get("arguments", "{}") if isinstance(tc, dict) else "{}"
            # 核心 OpenAI tool_calls.arguments 是 JSON 字符串；MCP tools/call 要 dict
            if isinstance(raw_args, str):
                try:
                    arguments = json.loads(raw_args)
                except (TypeError, ValueError) as e:
                    raise errors.ApiErrorBase(503, "FAIL_CLOSED", "工具调用参数非法") from e
            else:
                arguments = raw_args
            if not isinstance(arguments, dict):
                raise errors.ApiErrorBase(503, "FAIL_CLOSED", "工具调用参数非法")
            tc_result, bundle = _orchestrate(ctx, errors.RPC_TOOLS_CALL, {
                "name": name, "arguments": arguments,
            }, cid, bundle=bundle)
            messages.append({"role": "user", "content": f"[工具 {name} 结果] {_tool_text(tc_result)}"})
    raise errors.ApiErrorBase(503, "FAIL_CLOSED", "工具循环超限")


def _chat_stream_zero_tool(ctx, ref: dict, content: str) -> list[dict]:
    resp, _ = _orchestrate(ctx, errors.MODEL_RPC_CHAT_STREAM, {
        "messages": [{"role": "user", "content": content}],
        "tools": [], "role": ctx.role, "caller": "web_chat",
    }, ref["conversation_id"])
    chunks = resp.get("chunks") if isinstance(resp, dict) else None
    if not isinstance(chunks, list):
        raise errors.ApiErrorBase(503, "FAIL_CLOSED", "流式响应形状非法")
    return chunks


def _reload_models(ctx) -> None:
    from src.agent_platform import peer_auth, uds_launcher
    bundle = _bundle(ctx, peer_auth.SOCKET_NAMES["llm_proxy"], errors.MODEL_RPC_RELOAD_CONFIG, None)
    _decode_resp(uds_launcher.uds_json_call(peer_auth.SOCKET_PATHS["llm_proxy"], {
        "op": errors.MODEL_RPC_RELOAD_CONFIG, "credential": bundle.credential,
        "params": {},
    }))


def _test_model(ctx, mid: int) -> dict:
    from src.agent_platform import peer_auth, uds_launcher
    bundle = _bundle(ctx, peer_auth.SOCKET_NAMES["llm_proxy"], errors.MODEL_RPC_TEST_MODEL, None)
    return _decode_resp(uds_launcher.uds_json_call(peer_auth.SOCKET_PATHS["llm_proxy"], {
        "op": errors.MODEL_RPC_TEST_MODEL, "credential": bundle.credential,
        "params": {"mid": mid},
    }))


# ——— 自然语言查询 ———


@router.post("/api/chat")
def chat(body: dict = Body(...), payload: dict = Depends(require_perm("strategy_control"))):
    """Web 对话：channel 服务端钉死（自报判定先于其余字段 422）、M12 会话、M14/M16 工具与 M13 模型。"""
    try:
        if not isinstance(body, dict):
            return JSONResponse(status_code=422, content={"detail": "请求体须为对象"})
        if "channel" in body:
            logger.warning("M20 自报 channel 拒放: %r", body.get("channel"))
            raise errors.ApiErrorBase(403, "TOOL_DENIED", "channel 由服务端钉死")
        try:
            req = ChatReq.model_validate(body)
        except ValidationError as e:
            return JSONResponse(status_code=422, content={"detail": e.errors()})
        ctx = _ctx(payload)
        ref, clean = _open_or_continue(ctx, req.content, req.conversation_id)
        result = _chat_with_tools(ctx, ref, clean)
        return {"content": result["content"], "conversation_id": ref["conversation_id"]}
    except errors.ApiErrorBase as e:
        return _error_response(e)
    except Exception as e:
        logger.exception("M20 /api/chat fail-closed")
        return _error_response(errors.ApiErrorBase(503, "FAIL_CLOSED", "对话服务不可用"))


# ——— WS 流式聊天（零工具纯文本流） ———


@router.websocket("/ws/chat")
async def ws_chat(ws: WebSocket, _auth=Depends(require_perm_ws("strategy_control"))):
    """query token 经 M26 → M03 预认证；零工具流式文本，业务失败 1011 + {detail, code}。"""
    await ws.accept()
    try:
        ctx = _ctx(_auth)
        while True:
            data = await ws.receive_json()
            if not isinstance(data, dict) or not isinstance(data.get("content"), str):
                await ws.send_json(errors.api_error_response(
                    errors.ApiErrorBase(400, "PARAM_INVALID", "WS 请求帧非法")))
                await ws.close(code=1011)
                return
            ref, clean = _open_or_continue(ctx, data["content"], data.get("conversation_id"))
            for chunk in _chat_stream_zero_tool(ctx, ref, clean):
                await ws.send_json({"delta": str(chunk.get("delta", "")),
                                    "done": bool(chunk.get("done", False))})
    except WebSocketDisconnect:
        return
    except errors.ApiErrorBase as e:
        logger.warning("M20 /ws/chat 业务失败 status=%s code=%s", e.status_code, e.code)
        try:
            await ws.send_json(errors.api_error_response(e))
            await ws.close(code=1011)
        except Exception:
            pass
    except Exception as e:
        logger.exception("M20 /ws/chat fail-closed: %s", e)
        try:
            await ws.send_json(errors.api_error_response(
                errors.ApiErrorBase(503, "FAIL_CLOSED", "对话服务不可用")))
            await ws.close(code=1011)
        except Exception:
            pass


@router.websocket("/ws/market")
async def ws_market(ws: WebSocket, _auth=Depends(require_perm_ws("read"))):
    """P3-18 WS 行情推送（占位）；认证统一归 M26，消除 fail-open。"""
    await ws.accept()
    try:
        while True:
            await ws.send_json({"type": "ping", "msg": "行情 WS 待实盘数据接入"})
            await asyncio.sleep(30)
    except WebSocketDisconnect:
        return
    except Exception as e:
        logger.exception("M20 /ws/market fail-closed: %s", e)
        try:
            await ws.send_json(errors.api_error_response(
                errors.ApiErrorBase(503, "FAIL_CLOSED", "行情 WS 不可用")))
            await ws.close(code=1011)
        except Exception:
            pass


# ——— LLM 模型配置（DB 化，Admin 管理；全部 SQL 归 config_store） ———


@router.get("/api/llm-models")
def list_llm_models(payload: dict = Depends(require_perm("llm_config"))):
    """position 接管 priority（拖拽行序=容灾链序）。"""
    return config_store.list_llm_models()


@router.post("/api/llm-models")
def create_llm_model(req: LLMModelReq, payload: dict = Depends(require_perm("llm_config"))):
    mid = config_store.create_llm_model(req)
    audit_log(payload["username"], "llm_model_create", detail=f"{req.provider}/{req.model}")
    _reload_models(_ctx(payload))
    return {"id": mid}


@router.post("/api/llm-models/reorder")
def llm_models_reorder(body: dict = Body(...), payload: dict = Depends(require_perm("llm_config"))):
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise ApiError(400, "BAD_PARAM", "ids 须为整数数组")
    try:
        config_store.reorder_llm_models(ids)
    except ValueError as e:
        raise ApiError(400, "BAD_PARAM", str(e)) from e
    audit_log(payload["username"], "llm_model_reorder", detail=f"order={ids}")
    _reload_models(_ctx(payload))
    return {"ok": True}


@router.post("/api/llm-models/{mid}")
def update_llm_model(mid: int, req: LLMModelReq, payload: dict = Depends(require_perm("llm_config"))):
    config_store.update_llm_model(mid, req)
    audit_log(payload["username"], "llm_model_update", detail=f"id={mid}")
    _reload_models(_ctx(payload))
    return {"id": mid}


@router.delete("/api/llm-models/{mid}")
def delete_llm_model(mid: int, payload: dict = Depends(require_perm("llm_config"))):
    config_store.delete_llm_model(mid)
    audit_log(payload["username"], "llm_model_delete", detail=f"id={mid}")
    _reload_models(_ctx(payload))
    return {"id": mid}


@router.post("/api/llm-models/{mid}/test")
def test_llm_model(mid: int, payload: dict = Depends(require_perm("llm_config"))):
    try:
        return _test_model(_ctx(payload), mid)
    except errors.ApiErrorBase as e:
        return _error_response(e)


# ——— LLM 用量 ———


@router.get("/api/llm-usage/series")
def llm_usage_series(payload: dict = Depends(require_perm("read"))):
    """每模型 {今日汇总 + 日粒度全历史曲线(补零)}；日粒度聚合 60s 缓存。"""
    now = time.time()
    if now - _LLM_USAGE_CACHE.get("ts", 0) < 60:
        return _LLM_USAGE_CACHE["payload"]
    out = config_store.llm_usage_series()
    _LLM_USAGE_CACHE["ts"] = now
    _LLM_USAGE_CACHE["payload"] = out
    return out


# ——— A 股分析 ———


@router.get("/api/astock/selection")
def astock_selection(date: str = "", payload: dict = Depends(require_perm("read"))):
    """当日选股结果（横截面：一档表全市场一次 SQL）。date=YYYYMMDD 历史截面。"""
    import re

    from src.astock_analysis import DailySelectionEngine
    if date and not re.fullmatch(r"\d{8}", date):
        raise ApiError(400, "PARAM_INVALID", "date 需为 YYYYMMDD")
    engine = DailySelectionEngine(top_n=20)
    results = engine.run(trade_date=date or None)
    return [{"symbol": r.symbol, "vt_symbol": r.vt_symbol, "score": r.score,
             "rating": r.rating, "support": r.support, "resistance": r.resistance,
             "conclusion": r.conclusion} for r in results]
