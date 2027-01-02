"""M25 类② UDS 凭证消费入口唯一组合门（D35 P0-2，层2）。

由目标服务 accept 框架注入当跳 peer（M07 唯一 Producer）并同进程调用 authorize_entry：
1. M07.authorize_peer（False 独立映射 403 TOOL_DENIED 并留痕）；
2. 经 §4 UDS 调 M09.verify_credential（M25 不导入该函数、不解码凭证串），
   expected_* 由 M07.normalize_target_triple 从服务端已解析下游绑定目标得出；
3. 按 CredentialCheck.reason / 重建 UdsFailure.reason 映射 403 TOOL_DENIED 或
   401 CREDENTIAL_REPLAY，M03 严格模式错误经 M01 信封原码透传；
4. 在可信域按已验 sub 经 M03 解析 ctx，唯一产出 AuthorizedCall。
"""
from __future__ import annotations

import json
import logging
import socket
from dataclasses import dataclass

from src.quant_common.agent_dto import CallCredential
from src.quant_common.errors import ApiErrorBase, UdsFailure, rebuild_from_uds_error
from src.data_platform import agent_event_vocab as vocab
from src.data_platform.perms import UserAuthContext, permissions_for_user_id  # M03

from . import peer_auth
from .token_broker import CredentialCheck, SessionAnchor  # M09 仅类型引用

_logger = logging.getLogger("agent_platform.entry_gate")

_FORBIDDEN_CLAIM_KEYS = frozenset({"peer_pid", "act", "client_id", "user_id"})
_DEFAULT_BROKER_UDS = peer_auth.SOCKET_PATHS["token_broker"]


@dataclass(frozen=True)
class AuthorizedCall:
    """类②门验签通过后的唯一已验调用上下文；credential 为签名串，claim 只读 cred_claims。"""
    credential: CallCredential
    cred_claims: dict
    ctx: UserAuthContext
    session_anchor: SessionAnchor


class UdsCredentialVerifier:
    """M25 → M09 verify_credential 的 UDS 客户端端口（纯 stdlib JSON 报文）。"""

    def __init__(self, path: str = _DEFAULT_BROKER_UDS, *, timeout: float = 3.0):
        self.path = path
        self.timeout = timeout

    def __call__(self, cred_token: str, expected_aud: str,
                 expected_target_endpoint: str, expected_rpc_method: str | None) -> dict:
        body = {
            "op": "verify_credential",
            "params": {
                "cred_token": cred_token,
                "expected_aud": expected_aud,
                "expected_target_endpoint": expected_target_endpoint,
                "expected_rpc_method": expected_rpc_method,
            },
        }
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(self.timeout)
                conn.connect(self.path)
                conn.sendall(json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\n")
                chunks = []
                while True:
                    part = conn.recv(65536)
                    if not part:
                        break
                    chunks.append(part)
                    if b"\n" in part:
                        break
            return json.loads(b"".join(chunks).split(b"\n", 1)[0].decode("utf-8"))
        except Exception as e:
            _logger.error("M25 UDS 调 M09.verify_credential 不可用（fail-closed）: %s", e)
            raise ApiErrorBase(503, "FAIL_CLOSED", "凭证验签服务不可用") from e


_verifier = UdsCredentialVerifier()


def configure(verifier=None) -> None:
    """组合根注入 UDS 验签端口（离线单测可注 fake）。"""
    global _verifier
    _verifier = verifier or UdsCredentialVerifier()


def _raise_reason(reason: str) -> None:
    code = vocab.REASON_TO_CODE.get(reason, "TOOL_DENIED")
    status = 401 if code == "CREDENTIAL_REPLAY" else 403
    _logger.warning("M25 entry denied reason=%s code=%s", reason, code)
    raise ApiErrorBase(status, code, f"凭证消费拒绝: {reason}")


def authorize_entry(peer, cred_token, target, method, rpc_method) -> AuthorizedCall:
    if not isinstance(cred_token, str) or not cred_token:
        _raise_reason("cred_invalid")
    # 当跳 M07 行选择：目标服务 socket + 服务端已解析 op/JSON-RPC 方法（凭证 claim 绝不入行选择）
    if not peer_auth.authorize_peer(peer, target, method, rpc_method):
        _raise_reason(vocab.PEER_DENIED_REASON)
    # 下游绑定三元组只传给 M09.verify_credential 做 cred.aud/endpoint/rpc_method 等值校验
    expected_aud, expected_target_endpoint, expected_rpc_method = (
        peer_auth.normalize_target_triple(target, method, rpc_method)
    )
    resp = _verifier(cred_token, expected_aud, expected_target_endpoint, expected_rpc_method)
    if not isinstance(resp, dict):
        raise ApiErrorBase(503, "FAIL_CLOSED", "UDS 验签响应非法")
    if resp.get("ok") is True:
        check = resp.get("result")
        if not isinstance(check, dict):
            raise ApiErrorBase(503, "FAIL_CLOSED", "CredentialCheck 形状非法")
        reason = check.get("reason")
        if reason:
            _raise_reason(str(reason))
        claims = check.get("cred_claims") or {}
        anchor = check.get("session_anchor") or {}
        if (not isinstance(claims, dict) or not isinstance(anchor, dict)
                or (set(claims) | set(anchor)) & _FORBIDDEN_CLAIM_KEYS):
            _raise_reason(vocab.SELF_REPORTED_FIELD_REASON)
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            _raise_reason("cred_invalid")
        # M03 授权单源；严格模式错误原码透传（401 AUTH_UNAVAILABLE / ACCOUNT_UNAVAILABLE / 503 FAIL_CLOSED）
        ctx = permissions_for_user_id(sub)
        return AuthorizedCall(
            credential=CallCredential(cred_token), cred_claims=claims,
            ctx=ctx, session_anchor=anchor,  # type: ignore[arg-type]
        )
    decoded = rebuild_from_uds_error(resp)
    if isinstance(decoded, UdsFailure):
        _raise_reason(decoded.reason)
    raise decoded   # ApiErrorBase 原 status_code/code 透传，绝不降级
