"""批256 D35 P0-4 运行期 UDS 链单测与反向注入自证（M01/M13–M17/M27）。"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from src.quant_common import errors, jcs
from src.quant_common.agent_dto import SigningKey
from src.data_platform import agent_event_vocab as vocab
from src.agent_platform import (
    agent_tool_registry as tool_registry,
    credential_bootstrap as bootstrap,
    entry_gate,
    hmac_identity,
    llm_proxy,
    mcp_gateway,
    orchestrator,
    peer_auth,
    tools_digest_payload as tdp,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_KEY = SigningKey("tools_digest", b"k" * 32)
_ID_KEY = SigningKey("im_identity", b"i" * 32)


def _ctx(perms=None, uid="7"):
    from src.data_platform.perms import UserAuthContext
    return UserAuthContext(
        user_id=uid, username="u", role="trader", enabled=True, deleted_at=None,
        perms=perms if perms is not None else set(tool_registry.TOOLS[k]["perm"]
                                                 for k in tool_registry.TOOLS),
        sources={},
    )


def _authorized(digest: str, *, perms=None, handle_ref="h1", channel="web"):
    claims = {"sub": "7", "handle_ref": handle_ref, "aud": "a", "target_endpoint": "t", "rpc_method": None}
    anchor = {"sub": "7", "channel": channel, "conversation_id": "c1",
              "allowed_targets": [], "tools_digest_hash": jcs.digest_hash(digest)}
    return entry_gate.AuthorizedCall("cred", claims, _ctx(perms), anchor)


def _make_digest(*, handle_ref="h1", channel="web", issued_at=1000, exp=1100,
                 tools_hash=None, key=_KEY):
    if tools_hash is None:
        schemas = [
            {"name": n, "description": tool_registry.TOOLS[n]["description"],
             "inputSchema": tool_registry.TOOLS[n]["input_schema"]}
            for n in tool_registry.authorized_tools(_ctx().perms, channel)
        ]
        tools_hash = jcs.tools_hash(schemas)
    payload = tdp.build_tools_digest(handle_ref, tools_hash, channel, issued_at, exp)
    return tdp.encode_tools_digest(payload, key)


# === M01 / M07 线字面量与拓扑单源 ===

def test_m01_line_literals_and_peer_topology_single_source():
    assert errors.PEER_DENIED_ENV_VAR == "QUANT_AGENT_PEER_DENIED_REASON"
    assert errors.RPC_TOOLS_LIST == "tools/list" and errors.RPC_TOOLS_CALL == "tools/call"
    assert errors.MODEL_RPC_CHAT == "proxy_chat"
    assert errors.MODEL_RPC_CHAT_STREAM == "proxy_chat_stream"
    assert errors.MODEL_RPC_RELOAD_CONFIG == "proxy_reload_config"
    assert errors.MODEL_RPC_TEST_MODEL == "proxy_test_model"
    assert set(peer_auth.SOCKET_PATHS) == {
        "token_broker", "session", "llm_proxy", "mcp_gateway", "orchestrator"}
    assert entry_gate._DEFAULT_BROKER_UDS == peer_auth.SOCKET_PATHS["token_broker"]
    assert all(p.startswith("/run/quant/") for p in peer_auth.SOCKET_PATHS.values())


# === M17 低信任 AST 白名单、env 注入与单步门 ===

def test_m17_ast_whitelist_only_m01_m07_stdlib():
    tree = ast.parse((_SRC / "agent_platform/orchestrator.py").read_text(encoding="utf-8"))
    stdlib = set(sys.stdlib_module_names)
    src_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(("src.", "quant_common", "agent_platform",
                                          "data_platform", "web_api", "llm_gateway")):
                    src_imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.startswith("src."):
                for a in node.names:
                    src_imports.add(f"{mod}.{a.name}")
            elif mod.split(".")[0] in {"quant_common", "agent_platform", "data_platform",
                                       "web_api", "llm_gateway"}:
                src_imports.add(f"{mod}.{','.join(a.name for a in node.names)}")
    assert src_imports == {"src.quant_common.errors", "src.agent_platform.peer_auth"}
    # 非 src 顶层导入必须全部是 stdlib
    top_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            top_imports.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and not (node.module or "").startswith("src."):
            top_imports.add((node.module or "").split(".")[0])
    assert top_imports <= stdlib


def test_m17_bootstrap_env_and_dropin_fail_fast(monkeypatch):
    monkeypatch.delenv(errors.PEER_DENIED_ENV_VAR, raising=False)
    monkeypatch.setattr(orchestrator, "_DROPIN_GLOB", "/nonexistent/*.conf")
    with pytest.raises(RuntimeError):
        orchestrator.bootstrap_from_env()
    monkeypatch.setenv(errors.PEER_DENIED_ENV_VAR, vocab.PEER_DENIED_REASON)
    assert orchestrator.bootstrap_from_env() == vocab.PEER_DENIED_REASON
    assert errors.PEER_DENIED_REASON == vocab.PEER_DENIED_REASON
    monkeypatch.setattr(orchestrator, "_DROPIN_GLOB", "/etc/hosts")  # glob 非空
    with pytest.raises(RuntimeError, match="drop-in"):
        orchestrator.bootstrap_from_env()


def test_m17_single_step_gate_and_peer_denial(monkeypatch):
    monkeypatch.setattr(peer_auth, "authorize_peer", lambda *a, **kw: False)
    errors.PEER_DENIED_REASON = vocab.PEER_DENIED_REASON
    resp = orchestrator.dispatch(peer_auth.PeerContext(1, "x"),
                                 {"action": "forward", "rpc_method": errors.MODEL_RPC_CHAT},
                                 {}, target="agent-orchestrator.sock", method="POST")
    assert resp["reason"] == vocab.PEER_DENIED_REASON and resp["detail"]
    monkeypatch.setattr(peer_auth, "authorize_peer", lambda *a, **kw: True)
    seen = []
    ports = {errors.MODEL_RPC_CHAT: lambda p: (seen.append(p), {"content": "ok"})[1]}
    bad = orchestrator.run({"action": "approve", "rpc_method": errors.MODEL_RPC_CHAT,
                            "payload": {}, "credential": None, "digest": None, "turn_id": "t"},
                           ports, peer=peer_auth.PeerContext(1, "x"))
    assert bad["reason"] == vocab.PEER_DENIED_REASON and not seen
    ok = orchestrator.dispatch(peer_auth.PeerContext(1, "x"), {
        "action": "forward", "rpc_method": errors.MODEL_RPC_CHAT,
        "credential": "opaque-cred", "digest": "opaque-digest", "params": {"messages": []},
    }, ports, target="agent-orchestrator.sock", method="POST")
    assert ok == {"content": "ok"}
    assert seen[0]["credential"] == "opaque-cred" and seen[0]["digest"] == "opaque-digest"


# === M14 / M15 声明与摘要 ===

def test_m14_tools_and_capabilities():
    assert set(tool_registry.TOOLS) == {
        "query_position", "query_pnl", "query_strategy_status",
        "query_risk_state", "get_astock_analysis"}
    assert all(s["risk_tier"] == vocab.TOOL_RISK_TIERS[0] for s in tool_registry.TOOLS.values())
    assert tool_registry.CHANNEL_CAPABILITIES["web"].channel_kind == vocab.CHANNEL_KINDS[0]
    assert tool_registry.authorized_tools({"read"}, "web") == [
        "query_risk_state", "query_strategy_status"]
    assert tool_registry.authorized_tools({"read", "live_control", "strategy_control"}, "web") == [
        "get_astock_analysis", "query_pnl", "query_position", "query_risk_state",
        "query_strategy_status"]
    # M14 权限键与冻结核心 _filter_tools(perms=None) 的角色档位对齐（唯一裁剪点不漂移）
    from src.llm_gateway.gateway import Tool as CoreTool, gateway as core_gateway
    requested = [CoreTool(name=n, description="", input_schema={}) for n in tool_registry.TOOLS]
    for role, perms in (
        ("viewer", {"read"}),
        ("analyst", {"read", "strategy_control"}),
        ("trader", {"read", "live_control", "strategy_control"}),
        ("admin", {"read", "live_control", "strategy_control"}),
    ):
        core_names = {t["function"]["name"]
                      for t in core_gateway._filter_tools(role, requested, None)}
        assert core_names == set(tool_registry.authorized_tools(perms, "web")), role
    assert tool_registry.authorized_tools(set(), "web") == []
    assert tool_registry.authorized_tools({"read", "strategy_control"}, "unknown_channel") == []


def test_m15_digest_and_identity_purpose_isolation():
    digest = _make_digest()
    assert tdp.decode_tools_digest(digest, {"tools_digest": _KEY.key}).handle_ref == "h1"
    assert tdp.decode_tools_digest(digest, {"tools_digest": b"x" * 32}) is None
    assert tdp.decode_tools_digest(digest, {"token": _KEY.key}) is None
    with pytest.raises(ValueError):
        tdp.encode_tools_digest(tdp.build_tools_digest("h1", "hh", "web", 1, 2),
                                SigningKey("token", b"k" * 32))
    ident = hmac_identity.sign_identity({"sub": "7"}, _ID_KEY)
    assert hmac_identity.verify_identity(ident, {"im_identity": _ID_KEY.key}) == {"sub": "7"}
    assert hmac_identity.verify_identity(ident, {"tools_digest": _ID_KEY.key}) is None
    assert hmac_identity.verify_identity(digest, {"im_identity": _ID_KEY.key}) is None


# === M27 唯一凭证签发编排 ===

def test_m27_full_chain_and_error_mapping(monkeypatch):
    calls = []
    ctx = _ctx()
    monkeypatch.setattr(bootstrap.token_broker, "issue_user_request_token",
                        lambda *a, **kw: "user-token")
    monkeypatch.setattr(bootstrap.token_broker, "derive_handle_ref", lambda t: "h1")
    ok = {"ok": True, "result": "handle-1"}

    def broker(op, params):
        calls.append(("broker", op))
        if op == "mint_credential":
            return {"ok": True, "result": "cred-1"}
        return ok

    def mcp(op, params):
        calls.append(("mcp", op))
        return {"ok": True, "result": "digest-1"}

    bootstrap.configure(broker_port=broker, mcp_port=mcp, now_fn=lambda: 1000.0)
    bundle = bootstrap.establish_credential(
        ctx, "agent-orchestrator.sock", "POST", rpc_method="forward",
        channel="web", conversation_id="c1")
    assert bundle.credential == "cred-1" and bundle.digest == "digest-1" and bundle.handle == "handle-1"
    assert [c[1] for c in calls] == [
        "exchange_for_handle", "issue_tools_digest", "attach_digest", "mint_credential"]
    # 复签仅 mint_credential，绝不重启整链
    calls.clear()
    bundle2 = bootstrap.establish_credential(
        ctx, "agent-orchestrator.sock", "POST", rpc_method="forward",
        channel="web", conversation_id="c1", handle=bundle.handle, digest=bundle.digest)
    assert [c[1] for c in calls] == ["mint_credential"] and bundle2.credential == "cred-1"

    # 兑换域重放 → 409 CREDENTIAL_CONSUMED
    bootstrap.configure(broker_port=lambda op, p: errors.uds_error_envelope(
        errors.UdsFailure(vocab.CREDENTIAL_REPLAY_REASON, "replay")),
        mcp_port=mcp)
    with pytest.raises(errors.ApiErrorBase) as ei:
        bootstrap.establish_credential(ctx, "agent-orchestrator.sock", "POST",
                                       rpc_method="forward", channel="web", conversation_id="c1")
    assert (ei.value.status_code, ei.value.code) == (409, "CREDENTIAL_CONSUMED")

    # 其他 reason → 403 CREDENTIAL_ISSUANCE_DENIED
    bootstrap.configure(broker_port=lambda op, p: errors.uds_error_envelope(
        errors.UdsFailure("target_not_allowed", "denied")), mcp_port=mcp)
    with pytest.raises(errors.ApiErrorBase) as ei2:
        bootstrap.establish_credential(ctx, "agent-orchestrator.sock", "POST",
                                       rpc_method="forward", channel="web", conversation_id="c1")
    assert (ei2.value.status_code, ei2.value.code) == (403, "CREDENTIAL_ISSUANCE_DENIED")

    # 严格模式原码透传
    bootstrap.configure(broker_port=lambda op, p: errors.uds_error_envelope(
        errors.ApiErrorBase(503, "FAIL_CLOSED", "down")), mcp_port=mcp)
    with pytest.raises(errors.ApiErrorBase) as ei3:
        bootstrap.establish_credential(ctx, "agent-orchestrator.sock", "POST",
                                       rpc_method="forward", channel="web", conversation_id="c1")
    assert (ei3.value.status_code, ei3.value.code) == (503, "FAIL_CLOSED")


# === M16 工具面等价与摘要绑定 ===

def test_m16_five_readonly_tools_equivalence_and_digest_binding(monkeypatch):
    mcp_gateway.configure(signing_key=_KEY, verify_keys={"tools_digest": _KEY.key},
                          now_fn=lambda: 1000.0)
    digest = _make_digest()
    authorized = _authorized(digest)
    tools = mcp_gateway.tools_list(authorized, digest)
    assert {t.name for t in tools} == set(tool_registry.TOOLS)

    # 五工具坏 JSON / 缺 symbol 等价结论
    res = mcp_gateway.tools_call(authorized, digest, "get_astock_analysis", {})
    assert "请告诉我要研判的标的" in res.content[0].text
    import src.astock_analysis.stock_ai as sd
    monkeypatch.setattr(sd, "analyze_stock_text", lambda sym, caller="": f"结论:{sym}:{caller}")
    res2 = mcp_gateway.tools_call(authorized, digest, "get_astock_analysis", {"symbol": "共进股份"})
    assert res2.content[0].text == "结论:共进股份:web_chat_analysis"
    monkeypatch.setattr(tool_registry, "TOOLS", dict(tool_registry.TOOLS))
    # 逐工具权限键负例：仅 read 无 strategy_control → get_astock_analysis 拒放
    low = _authorized(digest, perms={"read"})
    with pytest.raises(errors.ApiErrorBase) as ei:
        mcp_gateway.tools_call(low, digest, "get_astock_analysis", {"symbol": "共进股份"})
    assert (ei.value.status_code, ei.value.code) == (403, "TOOL_DENIED")

    # 句柄/channel/hash/TTL 失配均 403 TOOL_DENIED
    for bad_authorized, bad_digest in (
        (_authorized(digest, handle_ref="other"), digest),
        (_authorized(digest, channel="feishu_group"), digest),
        (_authorized(digest), _make_digest(issued_at=900, exp=1100)),
        (_authorized(digest), "td1.bad"),
    ):
        with pytest.raises(errors.ApiErrorBase) as ei2:
            mcp_gateway.tools_list(bad_authorized, bad_digest)
        assert (ei2.value.status_code, ei2.value.code) == (403, "TOOL_DENIED")


def test_m16_class1_issue_tools_digest(monkeypatch):
    monkeypatch.setattr(mcp_gateway, "permissions_for_user_id", lambda sub: _ctx())
    mcp_gateway.configure(signing_key=_KEY, verify_keys={"tools_digest": _KEY.key},
                          token_verifier=lambda *a, **kw: {"sub": "7", "channel": "web"},
                          now_fn=lambda: 1000.0)
    peer = peer_auth.PeerContext(1, "quant-web-api@quant.service")
    digest = mcp_gateway.issue_tools_digest(
        peer, "agent-mcp-gateway.sock", "POST", "token", "h1", 1000, 1100)
    assert isinstance(digest, str) and digest.startswith(tdp.PREFIX_TOOLS_DIGEST)
    assert tdp.decode_tools_digest(digest, {"tools_digest": _KEY.key}).handle_ref == "h1"
    bad_exp = mcp_gateway.issue_tools_digest(
        peer, "agent-mcp-gateway.sock", "POST", "token", "h1", 1000, 9999)
    assert isinstance(bad_exp, errors.UdsFailure) and bad_exp.reason == "digest_invalid"


# === M13 独立配置读探测与核心结构化失败 ===

def test_m13_independent_config_probe_and_typed_failure(monkeypatch):
    from src.llm_gateway import gateway as core
    reloads = []
    monkeypatch.setattr(core.gateway, "reload_models", lambda: reloads.append(1))
    calls = {"version": ["v1", "v2"], "models": [[{"id": 1}], [{"id": 1}]]}
    llm_proxy.configure(
        version_probe=lambda: calls["version"].pop(0),
        models_probe=lambda: calls["models"].pop(0),
    )
    llm_proxy._version_state = None
    llm_proxy.proxy_reload_config(authorized=object())
    llm_proxy.proxy_reload_config(authorized=object())
    assert len(reloads) == 1   # 仅版本变化触发

    # 读探测失败 / 空集 → 503 FAIL_CLOSED
    llm_proxy.configure(version_probe=lambda: "v3", models_probe=lambda: [])
    with pytest.raises(errors.ApiErrorBase) as ei:
        llm_proxy.proxy_reload_config(authorized=object())
    assert (ei.value.status_code, ei.value.code) == (503, "FAIL_CLOSED")
    llm_proxy.configure(version_probe=lambda: "v3", models_probe=lambda: [{"id": 1}])
    assert llm_proxy.proxy_reload_config(authorized=object()) is None

    # 核心 LLMFailureSignal 按类型映射 503（禁文案匹配）
    seen = {}

    def fake_chat(**kw):
        seen.update(kw)
        return core.LLMResponse(content="", failure=core.LLMFailureSignal())
    monkeypatch.setattr(core.gateway, "chat", fake_chat)
    with pytest.raises(errors.ApiErrorBase) as ei2:
        llm_proxy.proxy_chat([{"role": "user", "content": "hi"}], authorized=object(), tools=None)
    assert (ei2.value.status_code, ei2.value.code) == (503, "FAIL_CLOSED")
    assert seen["tools"] == [] and "perms" not in seen


# === 真实行选择 / 端口 stdlib / 拒绝映射（Gate2 实证） ===

def test_m17_composition_root_stdlib_only():
    entry = Path(__file__).resolve().parents[1] / "scripts/agent_orchestrator_entry.py"
    tree = ast.parse(entry.read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("src."):
            imports.add(node.module)
    assert imports == {"src.quant_common", "src.agent_platform"}
    text = entry.read_text(encoding="utf-8")
    assert "llm_proxy" not in text and "mcp_gateway" not in text
    assert "uds_launcher.UdsModelPort" in text and "uds_launcher.UdsToolPort" in text


def test_m25_real_whitelist_own_socket_and_expected_triple(monkeypatch):
    seen = []

    class _Verifier:
        def __call__(self, cred_token, expected_aud, expected_target_endpoint, expected_rpc_method):
            seen.append((expected_aud, expected_target_endpoint, expected_rpc_method))
            return {"ok": True, "result": {
                "cred_claims": {"sub": "7", "handle_ref": "h1", "aud": expected_aud,
                                "target_endpoint": expected_target_endpoint,
                                "rpc_method": expected_rpc_method},
                "session_anchor": {"sub": "7", "channel": "web", "conversation_id": "c1"},
                "reason": None,
            }}

    monkeypatch.setattr(entry_gate, "_verifier", _Verifier())
    monkeypatch.setattr(entry_gate, "permissions_for_user_id", lambda sub: _ctx())
    web = peer_auth.PeerContext(1, peer_auth.UNIT_NAMES["web_api"])
    orch = peer_auth.PeerContext(2, peer_auth.UNIT_NAMES["orchestrator"])
    # Web → M12 会话（真实 WHITELIST 行含 open_session）
    auth = entry_gate.authorize_entry(web, "cred", "agent-session.sock", "POST", "open_session")
    assert auth.cred_claims["aud"] == "agent-session.sock"
    assert seen[-1] == ("agent-session.sock", "POST", "open_session")
    # M17 → M13 模型面 / M16 工具面（真实 WHITELIST 行含服务端解析方法）
    auth2 = entry_gate.authorize_entry(orch, "cred", "agent-llm-proxy.sock", "POST", "proxy_chat")
    assert seen[-1] == ("agent-llm-proxy.sock", "POST", "proxy_chat")
    assert auth2.ctx.user_id == "7"
    entry_gate.authorize_entry(orch, "cred", "agent-mcp-gateway.sock", "POST", "tools/list")
    assert seen[-1] == ("agent-mcp-gateway.sock", "POST", "tools/list")
    # 反向：非白名单方法/peer 组合必拒
    with pytest.raises(errors.ApiErrorBase) as ei:
        entry_gate.authorize_entry(orch, "cred", "agent-session.sock", "POST", "open_session")
    assert (ei.value.status_code, ei.value.code) == (403, "TOOL_DENIED")


def test_m27_call_orchestrator_peer_denial_maps_403(monkeypatch):
    from src.agent_platform import uds_launcher
    monkeypatch.setattr(uds_launcher, "uds_json_call",
                        lambda *a, **kw: errors.uds_error_envelope(vocab.PEER_DENIED_REASON))
    bundle = __import__("src.quant_common.agent_dto", fromlist=["CredentialBundle"]).CredentialBundle(
        "cred", "td1.digest", "handle")
    with pytest.raises(errors.ApiErrorBase) as ei:
        bootstrap.call_orchestrator(bundle, errors.MODEL_RPC_CHAT, {"messages": []})
    assert (ei.value.status_code, ei.value.code) == (403, "TOOL_DENIED")
    # reason ≡ M04 解码边界：漂移一律 503 FAIL_CLOSED，不按任意 reason 放行 403
    monkeypatch.setattr(uds_launcher, "uds_json_call",
                        lambda *a, **kw: errors.uds_error_envelope("dropin_denied"))
    with pytest.raises(errors.ApiErrorBase) as ei2:
        bootstrap.call_orchestrator(bundle, errors.MODEL_RPC_CHAT, {"messages": []})
    assert (ei2.value.status_code, ei2.value.code) == (503, "FAIL_CLOSED")


def test_m12_sanitize_context_uds_op_and_self_reported_params():
    """M12 类② UDS 脱敏操作：受保护值取自已验 AuthorizedCall，params 自报身份拒放。"""
    from src.agent_platform import session_service
    digest = _make_digest()
    auth = _authorized(digest)
    body = {"op": "sanitize_context", "params": {
        "messages": [{"role": "user", "content": f"用户 {auth.cred_claims['sub']} 持仓"}]}}
    out = session_service.dispatch(auth, body)
    assert out["ok"] is True
    assert auth.cred_claims["sub"] not in out["result"]["messages"][0]["content"]
    bad = dict(body, params=dict(body["params"], user_id="attacker"))
    out2 = session_service.dispatch(auth, bad)
    assert out2["status_code"] == 403 and out2["code"] == "TOOL_DENIED"


def test_m16_default_token_verifier_uses_class1_uds(monkeypatch):
    from src.agent_platform import uds_launcher
    calls = []
    monkeypatch.setattr(uds_launcher, "uds_json_call", lambda path, body: (
        calls.append((path, body)), {"ok": True, "result": {"sub": "7", "channel": "web"}})[1])
    claims = mcp_gateway._default_token_verifier(
        peer_auth.PeerContext(1, peer_auth.UNIT_NAMES["mcp_gateway"]),
        "agent-token-broker.sock", "POST", "token")
    assert claims == {"sub": "7", "channel": "web"}
    assert calls[0][0] == peer_auth.SOCKET_PATHS["token_broker"]
    assert calls[0][1]["op"] == "verify_user_request_token"


def test_m17_dispatch_forwards_method_and_opaque_credentials():
    from src.agent_platform import uds_launcher
    seen = []
    ports = {errors.RPC_TOOLS_LIST: lambda p: (seen.append(p), {"tools": []})[1]}
    resp = orchestrator.dispatch(peer_auth.PeerContext(1, peer_auth.UNIT_NAMES["web_api"]), {
        "action": "forward", "rpc_method": errors.RPC_TOOLS_LIST,
        "credential": "opaque-c", "digest": "opaque-d", "params": {},
    }, ports, target="agent-orchestrator.sock", method="POST")
    assert resp == {"tools": []}
    assert seen[0]["rpc_method"] == errors.RPC_TOOLS_LIST
    assert seen[0]["credential"] == "opaque-c" and seen[0]["digest"] == "opaque-d"
    src = (_SRC / "agent_platform/uds_launcher.py").read_text(encoding="utf-8")
    assert "Host: localhost:8001" in src and "Accept: application/json, text/event-stream" in src


def test_m16_real_mcp_sdk_asgi_list_and_call():
    """真跑 MCP SDK lifespan + tools/list + tools/call（不模拟，防 Task group 未初始化）。"""
    mcp_gateway.configure(signing_key=_KEY, verify_keys={"tools_digest": _KEY.key},
                          now_fn=lambda: 1000.0)
    digest = _make_digest()
    authorized = _authorized(digest)
    token = mcp_gateway._TOOL_CTX.set((authorized, digest))
    try:
        for method, body in (
            ("tools/list", b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'),
            ("tools/call", b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
                           b'"params":{"name":"get_astock_analysis","arguments":{}}}'),
        ):
            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": "/mcp", "raw_path": b"/mcp", "query_string": b"", "root_path": "",
                "headers": [(b"host", b"localhost:8001"), (b"content-type", b"application/json"),
                            (b"accept", b"application/json, text/event-stream")],
                "client": None, "server": None, "state": {},
            }
            received = False

            async def receive():
                nonlocal received
                if received:
                    return {"type": "http.disconnect"}
                received = True
                return {"type": "http.request", "body": body, "more_body": False}

            status, _headers, resp = mcp_gateway._run_asgi(scope, body, authorized, digest)
            data = json.loads(resp)
            assert status == 200 and "error" not in data, (method, resp[:300])
            if method == "tools/list":
                assert {t["name"] for t in data["result"]["tools"]} == set(tool_registry.TOOLS)
            else:
                assert "请告诉我要研判的标的" in data["result"]["content"][0]["text"]
    finally:
        mcp_gateway._TOOL_CTX.reset(token)


def test_trusted_composition_roots_provision_m28_keys(monkeypatch, tmp_path):
    """组合根按用途注入 M28 密钥；缺密钥 fail-closed，注入后真签发可过。"""
    import importlib.util
    from src.agent_platform import key_supply, token_broker

    monkeypatch.setenv("QUANT_AGENT_KEY_DIR", str(tmp_path))
    for purpose in key_supply.KEY_PURPOSES:
        key_supply.rotate_signing_key(purpose)
    entry = _SRC.parent / "scripts/agent_service_entry.py"
    spec = importlib.util.spec_from_file_location("agent_service_entry", entry)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for service in ("token-broker", "mcp-gateway"):
        mod.configure_keys(service)
    _kid, _key = key_supply.active_signing_key("token")
    tok = token_broker.issue_user_request_token(_ctx(), "web", "c1")
    assert isinstance(tok, str) and len(tok.split(".")) == 3
    claims = token_broker.verify_user_request_token(
        peer_auth.PeerContext(1, peer_auth.UNIT_NAMES["web_api"]),
        "agent-token-broker.sock", "POST", tok)
    assert claims["sub"] == "7" and claims["channel"] == "web"


def test_m13_tools_dict_to_core_dataclass_and_rpc_error_mapping():
    """M16 MCPTool JSON 须转核心 Tool dataclass；MCP SDK HTTP200 JSON-RPC error 须拒放。"""
    from src.agent_platform import uds_launcher
    from src.llm_gateway.gateway import Tool as CoreTool

    schemas = [{"name": n, "description": "d", "inputSchema": {"type": "object"}}
               for n in tool_registry.TOOLS]
    core = llm_proxy._core_tools(schemas)
    assert len(core) == len(schemas) and all(isinstance(t, CoreTool) for t in core)
    assert core[0].input_schema == {"type": "object"}
    assert llm_proxy._core_tools(None) == []
    with pytest.raises(errors.ApiErrorBase) as ei:
        llm_proxy._core_tools([{"description": "缺 name"}])
    assert ei.value.status_code == 503 and ei.value.code == "FAIL_CLOSED"
    env = uds_launcher._error_envelope(
        200, {"jsonrpc": "2.0", "id": 1, "error": {"code": 0, "message": "denied"}})
    assert env["status_code"] == 403 and env["code"] == "TOOL_DENIED"


def test_web_api_and_launcher_key_injection_single_exec_prefix():
    """M27 同进程签发方与 launcher 均经 ExecStart env 注入 M28 密钥目录（绕开 EnvironmentFile 优先级）。"""
    root = _SRC.parent.parent
    web_main = (_SRC / "web_api/main.py").read_text(encoding="utf-8")
    assert 'active_signing_key("token")' in web_main
    assert 'token_broker.configure(' in web_main
    assert "QUANT_ENFORCE_DEPLOY_MARKETS" in web_main
    for rel in ("server/scripts/systemd/quant-web-api@.service",
                "server/scripts/systemd/quant-agent-launcher@.service"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "ExecStart=/usr/bin/env QUANT_AGENT_KEY_DIR=" in text
        assert "\nEnvironment=QUANT_AGENT_KEY_DIR=" not in text
    run_current = (root / "deploy/run-current").read_text(encoding="utf-8")
    assert 'export PYTHONPATH="$CUR' in run_current
    assert "ExecStart=/usr/bin/env QUANT_AGENT_KEY_DIR=" in "".join(
        (root / rel).read_text(encoding="utf-8") for rel in
        ("server/scripts/systemd/quant-web-api@.service",
         "server/scripts/systemd/quant-agent-launcher@.service"))


def test_m16_http_over_uds_loopback_and_denial_mapping(monkeypatch):
    """真 HTTP/UDS 环回：tools/list 200、坏工具/坏摘要不得当成功结果放行。"""
    import socket
    import threading

    from src.agent_platform import uds_launcher

    mcp_gateway.configure(signing_key=_KEY, verify_keys={"tools_digest": _KEY.key},
                          now_fn=lambda: 1000.0)
    digest = _make_digest()
    authorized = _authorized(digest)
    monkeypatch.setattr(mcp_gateway.entry_gate, "authorize_entry",
                        lambda peer, credential, target, method, rpc_method: authorized)

    def _call(rpc_body: dict, *, digest_token: str = digest) -> tuple[int, dict]:
        srv, cli = socket.socketpair()
        t = threading.Thread(target=mcp_gateway.handle_http_over_uds,
                             args=(srv.fileno(), object()),
                             kwargs={"target": "agent-mcp-gateway.sock", "method": "POST"},
                             daemon=True)
        t.start()
        try:
            raw = json.dumps(rpc_body, ensure_ascii=False).encode("utf-8")
            head = (f"POST /mcp HTTP/1.1\r\nHost: localhost:8001\r\nContent-Type: application/json\r\n"
                    f"Accept: application/json, text/event-stream\r\nContent-Length: {len(raw)}\r\n"
                    f"X-Quant-Credential: c-probe\r\nX-Quant-Tools-Digest: {digest_token}\r\n"
                    f"Connection: close\r\n\r\n").encode("latin-1")
            cli.settimeout(5)
            cli.sendall(head + raw)
            out = b""
            while b"\r\n\r\n" not in out:
                part = cli.recv(65536)
                if not part:
                    break
                out += part
            status_line, _, rest = out.partition(b"\r\n\r\n")
            clen = 0
            for line in status_line.decode("latin-1").split("\r\n"):
                k, s, v = line.partition(":")
                if s and k.strip().lower() == "content-length":
                    clen = int(v.strip())
            while len(rest) < clen:
                part = cli.recv(65536)
                if not part:
                    break
                rest += part
            t.join(5)
            status = int(status_line.split(b" ")[1])
            return status, json.loads(rest[:clen])
        finally:
            srv.close()
            cli.close()

    status, data = _call({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert status == 200 and "error" not in data
    assert {t["name"] for t in data["result"]["tools"]} == set(tool_registry.TOOLS)

    status, data = _call({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "emergency_halt", "arguments": {}}})
    assert status == 200 and data["result"]["isError"] is True
    mapped = uds_launcher._error_envelope(status, data)
    assert mapped["status_code"] == 403 and mapped["code"] == "TOOL_DENIED"

    status, data = _call({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                         digest_token="bad-digest")
    mapped = uds_launcher._error_envelope(status, data)
    assert mapped["status_code"] == 403 and mapped["code"] == "TOOL_DENIED"
    status, data = _call({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "query_position", "arguments": {}, "peer_pid": 1}})
    assert status == 403 and data["code"] == "TOOL_DENIED"
    out = llm_proxy.dispatch(object(),
                             {"op": errors.MODEL_RPC_CHAT, "params": {"user_id": "attacker"}})
    assert out["status_code"] == 403 and out["code"] == "TOOL_DENIED"


def test_launcher_unit_argv_matches_uds_launcher_main():
    """launcher 单元唯一位置参数是 %i（__main__ 把 sys.argv[1] 当实例名，多一字即崩）。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    unit = (root / "server/scripts/systemd/quant-agent-launcher@.service").read_text(encoding="utf-8")
    lines = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
    assert len(lines) == 1
    assert lines[0].endswith("/bin/run-current -m src.agent_platform.uds_launcher %i")


def test_launcher_main_maps_systemd_instance_to_socket_key(monkeypatch):
    """%i 连字符实例名须映射到 M07 下划线规范键，四实例逐一绑对 socket 并交接正确服务名。"""
    from src.agent_platform import uds_launcher

    calls = []
    monkeypatch.setattr(uds_launcher, "bind_uds",
                        lambda path, group, mode: (calls.append(("bind", path, group, mode)), 42)[1])
    monkeypatch.setattr(uds_launcher, "handoff_fd",
                        lambda fd, argv: calls.append(("exec", fd, argv)))
    for inst, key in (("token-broker", "token_broker"), ("session", "session"),
                      ("llm-proxy", "llm_proxy"), ("mcp-gateway", "mcp_gateway")):
        calls.clear()
        uds_launcher.main(inst)
        assert calls[0] == ("bind", peer_auth.SOCKET_PATHS[key], "quant-agent", 0o660)
        assert calls[1][0] == "exec" and calls[1][1] == 42
        argv = calls[1][2]
        assert argv[1].endswith("/scripts/agent_service_entry.py")
        assert argv[2] == inst
        assert argv[4] == "42" and argv[6] == peer_auth.SOCKET_NAMES[key]
