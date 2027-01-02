"""批256 D35 P0-4 Web 通道与 WS 守门单测（M20/M26/M22 后端面）。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from src.quant_common import errors
from src.web_api.auth import require_perm_ws
from src.web_api.models import ChatReq
from src.web_api.routes import chat as chat_route


class _FakeWS:
    def __init__(self, *, accept_denied: bool = False):
        self.path = "/ws/chat"
        self.url = SimpleNamespace(path="/ws/chat")
        self.accepted = False
        self.closed = None
        self.sent = []
        self.accept_denied = accept_denied

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        self.closed = code

    async def send_json(self, data):
        self.sent.append(data)


def test_chat_req_channel_pin_and_extra_forbid():
    assert ChatReq(content="hi").channel is None
    assert ChatReq(content="hi", conversation_id="c1").conversation_id == "c1"
    assert ChatReq(content="hi", channel="web").channel == "web"
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        ChatReq(content="hi", peer_pid=1)


def test_ws_checker_perm_key_and_denial_before_accept(monkeypatch):
    checker = require_perm_ws("strategy_control")
    assert checker._perm_key == "strategy_control"
    monkeypatch.setattr("src.web_api.auth.verify_jwt", lambda t: (_ for _ in ()).throw(
        errors.ApiErrorBase(401, "ACCOUNT_UNAVAILABLE", "bad")))
    ws = _FakeWS()
    with pytest.raises(WebSocketDisconnect) as ei:
        asyncio.run(checker(ws, None))
    assert ei.value.code == 1008 and not ws.accepted and ws.closed == 1008


def test_api_chat_channel_self_report_403_before_422(monkeypatch):
    called = []
    monkeypatch.setattr(chat_route, "_open_or_continue", lambda *a: (called.append(1), ({}, ""))[1])
    auth = {"sub": "7", "_auth_ctx": SimpleNamespace(user_id="7", role="trader")}
    for body in ({"content": "hi", "channel": "web"},
                 {"content": "hi", "channel": "web", "unknown": 1}):
        resp = chat_route.chat(body, auth)
        assert resp.status_code == 403 and json.loads(resp.body)["code"] == "TOOL_DENIED"
    # 其余未知字段仍 422
    resp422 = chat_route.chat({"content": "hi", "unknown": 1}, auth)
    assert resp422.status_code == 422 and not called


def test_ws_chat_zero_tool_and_business_error_frame(monkeypatch):
    from src.agent_platform import credential_bootstrap

    ws = _FakeWS()
    frames = iter([{"content": "你好", "conversation_id": None}])

    async def _recv():
        try:
            return next(frames)
        except StopIteration:
            raise WebSocketDisconnect() from None

    monkeypatch.setattr(ws, "receive_json", _recv, raising=False)
    monkeypatch.setattr(chat_route, "_open_or_continue",
                        lambda ctx, content, cid: ({"conversation_id": "c1"}, content))
    calls = []
    monkeypatch.setattr(chat_route, "_orchestrate",
                        lambda ctx, rpc, params, cid, bundle=None: (
                            calls.append(rpc),
                            ({"chunks": [{"delta": "你", "done": False}, {"delta": "", "done": True}]}, None),
                        )[1])
    asyncio.run(chat_route.ws_chat(ws, {"sub": "7", "_auth_ctx": SimpleNamespace(user_id="7", role="trader")}))
    assert calls == [errors.MODEL_RPC_CHAT_STREAM]
    assert ws.sent == [{"delta": "你", "done": False}, {"delta": "", "done": True}]

    # 业务失败：{detail, code} + 1011
    ws2 = _FakeWS()

    async def _recv2():
        return {"content": "hi", "conversation_id": None}

    monkeypatch.setattr(ws2, "receive_json", _recv2, raising=False)
    monkeypatch.setattr(chat_route, "_open_or_continue",
                        lambda *a: (_ for _ in ()).throw(errors.ApiErrorBase(503, "FAIL_CLOSED", "down")))
    asyncio.run(chat_route.ws_chat(ws2, {"sub": "7", "_auth_ctx": SimpleNamespace(user_id="7", role="trader")}))
    assert ws2.sent[-1] == {"detail": "down", "code": "FAIL_CLOSED"} and ws2.closed == 1011


def test_decode_resp_reason_drift_fail_closed():
    from src.data_platform import agent_event_vocab as vocab
    good = {"reason": vocab.PEER_DENIED_REASON, "detail": "denied"}
    with pytest.raises(errors.ApiErrorBase) as ei:
        chat_route._decode_resp(good)
    assert ei.value.status_code == 403 and ei.value.code == "PERM_DENIED"
    bad = {"reason": "drifted_reason", "detail": "denied"}
    with pytest.raises(errors.ApiErrorBase) as ei2:
        chat_route._decode_resp(bad)
    assert ei2.value.status_code == 503 and ei2.value.code == "FAIL_CLOSED"


def test_chat_with_tools_parses_openai_arguments_to_mcp_dict(monkeypatch):
    """核心 tool_calls.arguments 为 JSON 字符串；MCP tools/call 必须收 dict。"""
    ctx = SimpleNamespace(user_id="7", role="trader")
    seen = []
    n_chat = [0]

    def _orch(_ctx, rpc, params, cid, bundle=None):
        seen.append((rpc, params))
        if rpc == errors.RPC_TOOLS_LIST:
            return {"tools": [{"name": "query_position", "description": "d", "inputSchema": {}}]}, None
        if rpc == errors.MODEL_RPC_CHAT:
            n_chat[0] += 1
            if n_chat[0] == 1:
                return {"content": "", "tool_calls": [
                    {"name": "query_position", "arguments": '{"symbol": "603118"}'},
                ]}, None
            return {"content": "结论", "tool_calls": []}, None
        return {"content": [{"type": "text", "text": "pos"}]}, None

    monkeypatch.setattr(chat_route, "_orchestrate", _orch)
    out = chat_route._chat_with_tools(ctx, {"conversation_id": "c1"}, "持仓")
    assert out["content"] == "结论"
    assert any("[工具 query_position 结果]" in m["content"] for m in
               [p for rpc, p in seen if rpc == errors.MODEL_RPC_CHAT][1]["messages"])
    call = [p for rpc, p in seen if rpc == errors.RPC_TOOLS_CALL]
    assert call == [{"name": "query_position", "arguments": {"symbol": "603118"}}]

    monkeypatch.setattr(chat_route, "_orchestrate", lambda *_a, **_kw: (
        {"tools": [{"name": "query_position"}]}, None) if _a[1] == errors.RPC_TOOLS_LIST else (
        {"content": "", "tool_calls": [{"name": "query_position", "arguments": "not-json"}]}, None))
    with pytest.raises(errors.ApiErrorBase) as ei:
        chat_route._chat_with_tools(ctx, {"conversation_id": "c1"}, "持仓")
    assert ei.value.status_code == 503 and ei.value.code == "FAIL_CLOSED"


def test_open_or_continue_sanitizes_via_class2_uds(monkeypatch):
    """M20 不 import M12：脱敏经类② UDS，受保护值由 M12 从已验凭证取。"""
    import inspect
    src = inspect.getsource(chat_route)
    assert "import session_service" not in src and "from src.agent_platform import session_service" not in src
    calls = []

    def _session_call(ctx, op, params, cid):
        calls.append((op, params))
        if op == "sanitize_context":
            return {"messages": [{"role": "user", "content": "已脱敏"}]}
        return {"conversation_id": cid or "c-new", "actor_user_id": "7", "origin_channel": "web"}

    monkeypatch.setattr(chat_route, "_session_call", _session_call)
    ref, clean = chat_route._open_or_continue(
        SimpleNamespace(user_id="7"), "用户 7 内容", None)
    assert ref["conversation_id"] == "c-new" and clean == "已脱敏"
    assert [c[0] for c in calls] == ["sanitize_context", "open_session"]
