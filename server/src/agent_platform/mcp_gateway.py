"""M16 标准 MCP SDK 工具面（D35 P0-4，层2 可信独立单元）。

- MCP SDK JSON-RPC 2.0 / Streamable-HTTP over UDS（stateless + JSON response）；
- 唯一工具裁剪点：tools_list / tools_call 验签 tools_digest、bound handle/channel/hash/TTL
  并按 M03 权限 ∩ M14 通道能力逐工具钳取；
- 类① `issue_tools_digest` 从 M09 已验 claim 投影 `claims["channel"]` 推导能力并经 M02.tools_hash 唯一输入形状；
- 五条只读工具等价落点：config_store 只读查询、RiskControl、astock_analysis。
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import socket
import time
from typing import Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, TextContent, Tool as MCPTool

from src.quant_common import errors, jcs
from src.quant_common.agent_dto import SigningKey, ToolsDigestToken, UserRequestToken
from src.data_platform import agent_event_vocab as vocab
from src.data_platform import config_store
from src.data_platform.perms import permissions_for_user_id

from . import agent_tool_registry as tool_registry
from . import entry_gate, peer_auth, tools_digest_payload as tdp, uds_launcher

_logger = logging.getLogger("agent_platform.mcp_gateway")

_SELF_REPORTED = frozenset({"peer_pid", "act", "client_id", "user_id"})
_TOOL_CTX: contextvars.ContextVar[tuple] = contextvars.ContextVar("m16_authorized_ctx", default=None)

_signing_key: SigningKey | None = None
_verify_keys: dict[str, bytes] = {}
_now_fn: Callable[[], float] = time.time


def _default_token_verifier(peer, target, method, token: UserRequestToken):
    """M16 → M09 类① UDS 无状态验签 helper（经 M07 行选择，零同进程直调）。"""
    resp = uds_launcher.uds_json_call(peer_auth.SOCKET_PATHS["token_broker"], {
        "op": "verify_user_request_token", "params": {"token": token},
    })
    if resp.get("ok") is True:
        return resp.get("result")
    decoded = errors.rebuild_from_uds_error(resp)
    if isinstance(decoded, errors.ApiErrorBase):
        raise decoded
    return decoded


_token_verifier: Callable = _default_token_verifier


def configure(*, signing_key: SigningKey | None = None,
              verify_keys: dict[str, bytes] | None = None,
              token_verifier: Callable | None = None,
              now_fn: Callable[[], float] | None = None) -> None:
    """组合根按用途注入 M28 密钥、M09 无状态验签 helper 端口与可信时钟。"""
    global _signing_key, _verify_keys, _token_verifier, _now_fn
    if signing_key is not None:
        _signing_key = signing_key
    if verify_keys is not None:
        _verify_keys = dict(verify_keys)
    if token_verifier is not None:
        _token_verifier = token_verifier
    if now_fn is not None:
        _now_fn = now_fn


def _deny(reason: str) -> None:
    _logger.warning("M16 拒绝 reason=%s", reason)
    raise errors.ApiErrorBase(403, vocab.REASON_TO_CODE.get(reason, "TOOL_DENIED"), f"工具面拒绝: {reason}")


# === 五条只读工具等价执行落点 ===

def _tool_impl(name: str, args: dict) -> str:
    if name == "query_risk_state":
        from src.risk_control import RiskControl
        rc = RiskControl.get()
        return f"熔断: {rc.is_halted()}, 原因: {rc.halt_reason()}"
    if name == "get_astock_analysis":
        from src.astock_analysis.stock_ai import (
            LLMUnavailable, SymbolNotFound, analyze_stock_text,
        )
        sym = str(args.get("symbol") or "").strip() if isinstance(args, dict) else ""
        if not sym:
            return "请告诉我要研判的标的（如 603118 或 共进股份）"
        try:
            return analyze_stock_text(sym, caller="web_chat_analysis")
        except (SymbolNotFound, LLMUnavailable) as e:
            return f"研判暂不可用: {e}"
    if name == "query_position":
        return config_store.readonly_positions()
    if name == "query_pnl":
        return config_store.readonly_pnl()
    if name == "query_strategy_status":
        return config_store.readonly_strategy_status()
    _deny("permission_denied")


# === MCP SDK 低层 Server + Streamable HTTP ASGI 应用 ===

_mcp_server = Server("quant-agent-tools")


@_mcp_server.list_tools()
async def _sdk_list_tools() -> list[MCPTool]:
    ctx = _TOOL_CTX.get()
    if ctx is None:
        _deny(vocab.PEER_DENIED_REASON)
    authorized, digest = ctx
    return list(tools_list(authorized, digest))


@_mcp_server.call_tool()
async def _sdk_call_tool(name: str, arguments: dict) -> CallToolResult:
    ctx = _TOOL_CTX.get()
    if ctx is None:
        _deny(vocab.PEER_DENIED_REASON)
    authorized, digest = ctx
    try:
        return tools_call(authorized, digest, name, arguments or {})
    except errors.ApiErrorBase as e:
        # MCP SDK 吞 handler 异常转 isError=True；显式带码便于 UdsToolPort 精确映射 403 TOOL_DENIED
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(
            errors.api_error_response(e), ensure_ascii=False))], isError=True)


def _make_asgi():
    """每次无状态请求构造独立 session_manager（SDK 要求 lifespan run() 单实例仅一次）。"""
    fastmcp = FastMCP("quant-agent-tools", stateless_http=True, json_response=True)
    fastmcp._mcp_server = _mcp_server
    return fastmcp.streamable_http_app()


def _authorized_tool_names(authorized, *, group_readonly: bool = False) -> list[str]:
    """M03 权限 ∩ M14 通道能力唯一裁剪点（不在此处之外另做工具授权）。"""
    channel = authorized.session_anchor.get("channel")
    if not isinstance(channel, str) or not channel:
        _deny("permission_denied")
    perms = getattr(authorized.ctx, "perms", None)
    if not isinstance(perms, set):
        _deny("permission_denied")
    return tool_registry.authorized_tools(perms, channel, group_readonly=group_readonly)


def _verify_digest(authorized, digest: ToolsDigestToken) -> tdp.ToolsDigestPayload:
    """验签 tools_digest 与句柄/通道/hash/TTL 全部绑定，失败统一 403 TOOL_DENIED。"""
    if not isinstance(digest, str) or not digest:
        _deny("digest_invalid")
    payload = tdp.decode_tools_digest(digest, _verify_keys)
    if payload is None:
        _deny("digest_invalid")
    claims = authorized.cred_claims or {}
    anchor = authorized.session_anchor or {}
    now = int(_now_fn())
    if (payload.handle_ref != claims.get("handle_ref")
            or payload.channel != anchor.get("channel")
            or jcs.digest_hash(digest) != anchor.get("tools_digest_hash")
            or not (payload.issued_at <= now < payload.exp <=
                    payload.issued_at + tool_registry.TOOLS_DIGEST_TTL)):
        _deny("tools_digest_mismatch")
    expected_hash = jcs.tools_hash([
        {"name": name, "description": tool_registry.TOOLS[name]["description"],
         "inputSchema": tool_registry.TOOLS[name]["input_schema"]}
        for name in _authorized_tool_names(authorized)
    ])
    if payload.tools_hash != expected_hash:
        _deny("tools_digest_mismatch")
    return payload


def issue_tools_digest(peer, target, method, token: UserRequestToken,
                       handle_ref: str, issued_at: int, exp: int) -> ToolsDigestToken | errors.UdsFailure:
    """类① 摘要签发：M07 门 + M09 无状态验签 + M02.tools_hash 唯一输入形状。"""
    if not peer_auth.authorize_peer(peer, target, method):
        return errors.UdsFailure(vocab.PEER_DENIED_REASON, "M07 peer 单元未授权")
    claims = _token_verifier(peer, target, method, token)
    if isinstance(claims, errors.UdsFailure) or not isinstance(claims, dict):
        return claims if isinstance(claims, errors.UdsFailure) else errors.UdsFailure(
            "token_invalid", "UserRequestToken 验签失败")
    if claims.get("channel") is None or _signing_key is None:
        return errors.UdsFailure("digest_invalid", "摘要签发上下文不可用")
    channel = str(claims["channel"])
    perms = permissions_for_user_id(str(claims["sub"])).perms
    names = tool_registry.authorized_tools(perms, channel)
    if not names:
        return errors.UdsFailure("permission_denied", "通道能力钳取工具集为空")
    now = _now_fn()
    if (not isinstance(issued_at, int) or isinstance(issued_at, bool)
            or not isinstance(exp, int) or isinstance(exp, bool)
            or not (issued_at <= now < exp <= issued_at + tool_registry.TOOLS_DIGEST_TTL)):
        return errors.UdsFailure("digest_invalid", "issued_at/exp 越界")
    tools_schemas = [
        {"name": name, "description": tool_registry.TOOLS[name]["description"],
         "inputSchema": tool_registry.TOOLS[name]["input_schema"]}
        for name in names
    ]
    payload = tdp.build_tools_digest(handle_ref, jcs.tools_hash(tools_schemas), channel, issued_at, exp)
    return tdp.encode_tools_digest(payload, _signing_key)


def tools_list(authorized, digest: ToolsDigestToken) -> list[MCPTool]:
    """类② 工具清单（已按 M03/M14 唯一裁剪）。"""
    _verify_digest(authorized, digest)
    return [
        MCPTool(name=name, description=tool_registry.TOOLS[name]["description"],
                inputSchema=tool_registry.TOOLS[name]["input_schema"])
        for name in _authorized_tool_names(authorized)
    ]


def tools_call(authorized, digest: ToolsDigestToken, rpc_method, args) -> CallToolResult:
    """类② 工具执行：逐工具权限交集与 digest 绑定校验，返回 MCP CallToolResult。"""
    _verify_digest(authorized, digest)
    if not isinstance(rpc_method, str) or rpc_method not in tool_registry.TOOLS:
        _deny("permission_denied")
    if rpc_method not in _authorized_tool_names(authorized):
        _deny("permission_denied")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        _deny("permission_denied")
    return CallToolResult(content=[TextContent(type="text", text=_tool_impl(rpc_method, args))], isError=False)


# === UDS 类①/类② 分发与 Streamable-HTTP over UDS 桥 ===

def _decode_response(data: dict) -> dict:
    if isinstance(data, dict) and "reason" in data and data.get("reason"):
        return errors.uds_error_envelope(errors.UdsFailure(
            str(data["reason"]), str(data.get("detail") or "工具面拒绝")))
    return {"ok": True, "result": data}


def dispatch_uds(peer, target: str, method: str, body: dict) -> dict:
    """类① UDS JSON 分发器（target/method 由服务端 accept 侧注入）。"""
    if not isinstance(body, dict):
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "UDS 请求体非法"))
    all_keys = set(body) | set(body.get("params") or {}) if isinstance(body.get("params"), dict) else set(body)
    if all_keys & _SELF_REPORTED:
        return errors.uds_error_envelope(errors.UdsFailure(vocab.SELF_REPORTED_FIELD_REASON, "自报身份字段拒放"))
    op = body.get("op")
    if op != "issue_tools_digest":
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", f"未知类①方法: {op}"))
    params = body.get("params")
    if not isinstance(params, dict):
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "params 非法"))
    try:
        result = issue_tools_digest(
            peer, target, method, params.get("token"), params.get("handle_ref"),
            params.get("issued_at"), params.get("exp"),
        )
        return _decode_response(result)
    except errors.ApiErrorBase as e:
        return errors.uds_error_envelope(e)
    except Exception as e:
        _logger.error("M16 类①分发异常 fail-closed: %s", e)
        return errors.uds_error_envelope(errors.ApiErrorBase(503, "FAIL_CLOSED", "M16 处理失败"))


def _parse_http_request(raw: bytes) -> tuple[dict, bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    if not lines:
        raise ValueError("空 HTTP 请求")
    parts = lines[0].split(" ")
    if len(parts) != 3:
        raise ValueError("非法请求行")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        k, sep, v = line.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError as e:
        raise ValueError("非法 Content-Length") from e
    if length < 0 or length > (1 << 20) or len(body) < length:
        raise ValueError("非法请求体长度")
    return {"method": parts[0], "path": parts[1], "http_version": parts[2], "headers": headers}, body[:length]


def _run_asgi(scope: dict, body: bytes, authorized, digest: str) -> tuple[int, dict[str, str], bytes]:
    token = _TOOL_CTX.set((authorized, digest))
    received = False

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": body, "more_body": False}

    out: dict = {"status": 500, "headers": {}, "body": b""}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = int(message["status"])
            out["headers"] = {k.decode("latin-1").lower(): v.decode("latin-1")
                              for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    async def _serve():
        app = _make_asgi()
        async with app.router.lifespan_context(app):
            await app(scope, receive, send)

    try:
        asyncio.run(_serve())
    finally:
        _TOOL_CTX.reset(token)
    return out["status"], out["headers"], out["body"]


def handle_http_over_uds(conn_fd: int, peer, *, target: str, method: str) -> None:
    """M08.accept_with_peer 回调：HTTP/1.1 + MCP Streamable-HTTP JSON-RPC 2.0 over UDS。"""
    try:
        with socket.socket(fileno=os.dup(conn_fd)) as conn:
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < (1 << 20):
                part = conn.recv(65536)
                if not part:
                    break
                raw += part
            head, sep, body = raw.partition(b"\r\n\r\n")
            if not sep:
                raise ValueError("缺 HTTP 头结束标记")
            head_fields: dict[str, str] = {}
            for line in head.decode("latin-1").split("\r\n")[1:]:
                k, s, v = line.partition(":")
                if s:
                    head_fields[k.strip().lower()] = v.strip()
            try:
                clen = int(head_fields.get("content-length", "0"))
            except ValueError as e:
                raise ValueError("非法 Content-Length") from e
            if clen < 0 or clen > (1 << 20):
                raise ValueError("非法 Content-Length")
            while len(body) < clen:
                part = conn.recv(65536)
                if not part:
                    break
                body += part
            if len(body) < clen:
                raise ValueError("HTTP 请求体不完整")
            req, rpc_body = _parse_http_request(head + sep + body)
            headers = req["headers"]
            rpc = json.loads(rpc_body.decode("utf-8")) if clen else {}
            rpc_method = rpc.get("method") if isinstance(rpc, dict) else None
            if rpc_method not in (errors.RPC_TOOLS_LIST, errors.RPC_TOOLS_CALL):
                raise ValueError("非法 JSON-RPC 方法")
            rpc_params = rpc.get("params") if isinstance(rpc, dict) else None
            if isinstance(rpc_params, dict) and (set(rpc_params) & _SELF_REPORTED):
                raise errors.ApiErrorBase(403, "TOOL_DENIED", "自报身份字段拒放")
            credential = headers.get("x-quant-credential", "")
            digest = headers.get("x-quant-tools-digest", "")
            authorized = entry_gate.authorize_entry(peer, credential, target, method, rpc_method)
            scope = {
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": req["http_version"], "method": req["method"],
                "scheme": "http", "path": req["path"], "raw_path": req["path"].encode("latin-1"),
                "query_string": b"", "root_path": "",
                "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
                "client": None, "server": None, "state": {},
            }
            status, resp_headers, resp_body = _run_asgi(scope, rpc_body, authorized, digest)
            reason = "OK" if status < 400 else "Denied"
            head_out = (f"HTTP/1.1 {status} {reason}\r\n"
                        f"Content-Type: {resp_headers.get('content-type', 'application/json')}\r\n"
                        f"Content-Length: {len(resp_body)}\r\nConnection: close\r\n\r\n").encode("latin-1")
            conn.sendall(head_out + resp_body)
    except errors.ApiErrorBase as e:
        payload = json.dumps(errors.api_error_response(e), ensure_ascii=False).encode("utf-8")
        status = int(e.status_code)
        with socket.socket(fileno=os.dup(conn_fd)) as conn:
            conn.sendall((f"HTTP/1.1 {status} Denied\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode("latin-1") + payload)
    except Exception as e:
        _logger.error("M16 HTTP/UDS 处理 fail-closed: %s", e)
        payload = json.dumps(errors.api_error_response(
            errors.ApiErrorBase(503, "FAIL_CLOSED", "M16 服务不可用")), ensure_ascii=False).encode("utf-8")
        with socket.socket(fileno=os.dup(conn_fd)) as conn:
            conn.sendall((b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                          + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("latin-1")
                          + payload))


def serve_uds(sock_fd: int, *, target: str, method: str) -> None:
    """M16 UDS 监听：M08.accept_with_peer 单次转调 M07.bind_peer。"""
    uds_launcher.accept_with_peer(sock_fd, lambda peer, conn_fd: handle_http_over_uds(
        conn_fd, peer, target=target, method=method))
