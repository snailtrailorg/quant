"""M09 令牌链与 UDS 凭证验签唯一归属（D35 P0-2，层2）。

UserRequestToken → RequestHandle → CallCredential：
- 句柄状态存于 Valkey 非 SQL 独立命名空间（M09 唯一写归属），进程级 epoch 前缀使重启即
  fail-closed；无 agent_* / agent_audit SQL；
- 兑换域 UserRequestToken.jti（exchange_for_handle）与目标消费域 CallCredential.jti
  （verify_credential）为两个独立原子幂等域，已消费不静默重签；
- 四枚签名令牌均为 str 签名串，唯一解码边界为 M02 jcs_verify；不解析签名串属性；
- 所有带 peer 的签名先经 M07 authorize_peer；target/method 仅服务端 accept 侧注入；
- 入口进程仅可同进程调 issue_user_request_token / derive_handle_ref，其余方法走类①/类② UDS。
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
import uuid
from typing import TypedDict

from src.quant_common.agent_dto import (
    CallCredential, CredTarget, RequestHandle, SigningKey, UserRequestToken,
)
from src.quant_common.errors import ApiErrorBase, UdsFailure, uds_error_envelope
from src.quant_common.jcs import digest_hash, jcs_sign, jcs_verify
from src.quant_common.redis_client import business_redis

from src.data_platform import agent_event_vocab as vocab
from src.data_platform.perms import permissions_for_user_id  # M03 账号有效性单源

from . import peer_auth, uds_launcher  # M07 / M08

_logger = logging.getLogger("agent_platform.token_broker")

USER_REQUEST_TOKEN_TTL_S = 120
REQUEST_HANDLE_TTL_S = 600
CALL_CREDENTIAL_TTL_S = 60
_SELF_REPORTED_FIELDS = frozenset({"peer_pid", "act", "client_id", "user_id"})
_UDS_METHODS = frozenset({
    "exchange_for_handle", "verify_user_request_token", "attach_digest",
    "mint_credential", "verify_credential",
})


class SessionAnchor(TypedDict):
    sub: str
    channel: str
    conversation_id: str | None
    allowed_targets: list
    tools_digest_hash: str | None


class CredentialCheck(TypedDict):
    credential: str | None
    cred_claims: dict
    session_anchor: SessionAnchor | None
    reason: str | None


def _deny(reason: str, detail: str) -> UdsFailure:
    _logger.warning("M09 deny reason=%s detail=%s", reason, detail)
    return UdsFailure(reason, detail)


def _check_deny(reason: str, detail: str) -> CredentialCheck:
    _logger.warning("M09 credential check deny reason=%s detail=%s", reason, detail)
    return {"credential": None, "cred_claims": {}, "session_anchor": None,
            "reason": reason, "detail": detail}


def _default_namespace():
    return business_redis(decode_responses=True, socket_timeout=2, socket_connect_timeout=2)


class TokenBroker:
    """可注入密钥/命名空间/epoch 的令牌链实现；模块级函数委托到 _ACTIVE 实例。"""

    def __init__(self, *, signing_key: SigningKey | None = None,
                 verify_keys: dict[str, bytes] | None = None,
                 namespace=None, epoch: str | None = None,
                 now=None):
        self.signing_key = signing_key
        self.verify_keys = dict(verify_keys or {})
        if signing_key is not None:
            self.verify_keys.setdefault(signing_key.kid, signing_key.key)
        self.namespace = namespace
        self.epoch = epoch or uuid.uuid4().hex   # 进程级 epoch：重启后旧句柄全部 fail-closed
        self.now = now or time.time

    def _keys(self) -> dict[str, bytes]:
        if not self.verify_keys:
            raise ApiErrorBase(503, "FAIL_CLOSED", "令牌验签密钥未注入")
        return self.verify_keys

    def _sign(self, payload: dict) -> str:
        if self.signing_key is None:
            raise ApiErrorBase(503, "FAIL_CLOSED", "令牌签发密钥未注入")
        return jcs_sign(payload, self.signing_key)

    def _verify(self, token: str) -> dict | None:
        if not isinstance(token, str) or not token:
            return None
        return jcs_verify(token, self._keys())

    def _store(self):
        if self.namespace is not None:
            return self.namespace
        try:
            return _default_namespace()
        except Exception as e:
            _logger.error("M09 Valkey 不可用（句柄状态 fail-closed）: %s", e)
            raise ApiErrorBase(503, "FAIL_CLOSED", "句柄状态存储不可用") from e

    def _set_nx(self, key: str, value: str, ttl: int) -> bool:
        try:
            return bool(self._store().set(key, value, nx=True, ex=int(ttl)))
        except ApiErrorBase:
            raise
        except Exception as e:
            _logger.error("M09 幂等域写入失败（fail-closed）: %s", e)
            raise ApiErrorBase(503, "FAIL_CLOSED", "幂等域写入不可用") from e

    def _get_json(self, key: str) -> dict | None:
        try:
            raw = self._store().get(key)
        except Exception as e:
            _logger.error("M09 句柄读取失败（fail-closed）: %s", e)
            raise ApiErrorBase(503, "FAIL_CLOSED", "句柄状态读取不可用") from e
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _handle_key(self, handle_ref: str) -> str:
        return f"agent:handle:{self.epoch}:{handle_ref}"

    def _redeem_key(self, jti: str) -> str:
        return f"agent:redeem:{self.epoch}:{jti}"

    def _consume_key(self, jti: str) -> str:
        return f"agent:consume:{self.epoch}:{jti}"

    @staticmethod
    def _peer_ok(peer, target, method) -> bool:
        return peer_auth.authorize_peer(peer, target, method)

    def derive_handle_ref(self, token: UserRequestToken) -> str:
        claims = self._verify(token)
        jti = claims.get("jti") if isinstance(claims, dict) else None
        if not isinstance(jti, str) or not jti:
            _logger.warning("M09 derive_handle_ref 验签失败")
            raise ApiErrorBase(403, "CREDENTIAL_ISSUANCE_DENIED", "UserRequestToken 验签失败")
        return hashlib.sha256(("handle_ref:" + jti).encode("utf-8")).hexdigest()

    def issue_user_request_token(self, ctx, channel: str,
                                 conversation_id: str | None) -> UserRequestToken:
        sub = str(getattr(ctx, "user_id", ""))
        if not sub:
            raise ApiErrorBase(401, "ACCOUNT_UNAVAILABLE", "缺已验 user_id")
        now = int(self.now())
        return UserRequestToken(self._sign({
            "sub": sub, "channel": str(channel), "conversation_id": conversation_id,
            "exp": now + USER_REQUEST_TOKEN_TTL_S, "jti": uuid.uuid4().hex,
        }))

    def verify_user_request_token(self, peer, target, method,
                                  token: UserRequestToken) -> dict | UdsFailure:
        if not self._peer_ok(peer, target, method):
            return _deny(vocab.PEER_DENIED_REASON, "M07 peer 单元未授权")
        claims = self._verify(token)
        if not claims:
            return _deny("token_invalid", "UserRequestToken 验签失败")
        if int(claims.get("exp", 0)) <= int(self.now()):
            return _deny("token_expired", "UserRequestToken 已过期")
        return {"sub": claims.get("sub"), "channel": claims.get("channel"),
                "conversation_id": claims.get("conversation_id")}

    def exchange_for_handle(self, peer, target, method, token: UserRequestToken,
                            handle_ref: str) -> RequestHandle | UdsFailure:
        if not self._peer_ok(peer, target, method):
            return _deny(vocab.PEER_DENIED_REASON, "M07 peer 单元未授权")
        claims = self._verify(token)
        if not claims:
            return _deny("token_invalid", "UserRequestToken 验签失败")
        if int(claims.get("exp", 0)) <= int(self.now()):
            return _deny("token_expired", "UserRequestToken 已过期")
        # 先验签 → 再派生 → 再断言 handle_ref 等值（不直接访问签名串属性）
        derived = self.derive_handle_ref(token)
        if handle_ref != derived:
            return _deny("handle_ref_mismatch", "handle_ref 与已验 claim jti 派生不等")
        # 账号有效性校验（M03 严格模式异常原码抛出，经 M01 信封原码拒放，不额外拒放权限集）
        permissions_for_user_id(claims["sub"])
        jti = claims.get("jti")
        if not isinstance(jti, str) or not jti:
            return _deny("token_invalid", "缺 jti")
        if not self._set_nx(self._redeem_key(jti), "1", REQUEST_HANDLE_TTL_S):
            return _deny(vocab.CREDENTIAL_REPLAY_REASON, "兑换域 UserRequestToken.jti 已消费")
        now = int(self.now())
        allowed = [
            list(peer_auth.normalize_target_triple(t[0], t[1], t[2] if len(t) > 2 else None))
            for t in sorted(peer_auth.allowed_targets_for_peer(peer, target, method))
        ]
        claim = {
            "sub": claims["sub"], "channel": claims["channel"],
            "conversation_id": claims.get("conversation_id"),
            "handle_ref": handle_ref, "exp": now + REQUEST_HANDLE_TTL_S,
            "target": str(target), "allowed_targets": allowed, "jti": uuid.uuid4().hex,
        }
        handle = RequestHandle(self._sign(claim))
        try:
            self._store().set(self._handle_key(handle_ref), json.dumps(claim),
                              ex=REQUEST_HANDLE_TTL_S)
        except Exception as e:
            _logger.error("M09 句柄状态写入失败（fail-closed）: %s", e)
            raise ApiErrorBase(503, "FAIL_CLOSED", "句柄状态写入不可用") from e
        return handle

    def _load_handle(self, handle: str) -> tuple[dict, dict] | UdsFailure:
        claims = self._verify(handle)
        if not claims:
            return _deny("handle_invalid", "RequestHandle 验签失败")
        if int(claims.get("exp", 0)) <= int(self.now()):
            return _deny("handle_expired", "RequestHandle 已过期")
        ref = claims.get("handle_ref")
        state = self._get_json(self._handle_key(ref)) if isinstance(ref, str) else None
        if not state or state.get("jti") != claims.get("jti"):
            return _deny("handle_invalid", "句柄状态不存在或重启失效")
        return claims, state

    def attach_digest(self, peer, target, method, handle: RequestHandle,
                      digest: str) -> RequestHandle | UdsFailure:
        if not self._peer_ok(peer, target, method):
            return _deny(vocab.PEER_DENIED_REASON, "M07 peer 单元未授权")
        loaded = self._load_handle(handle)
        if isinstance(loaded, UdsFailure):
            return loaded
        claims, _state = loaded
        claims = dict(claims)
        claims["tools_digest_hash"] = digest_hash(digest)
        new_handle = RequestHandle(self._sign(claims))
        try:
            self._store().set(self._handle_key(claims["handle_ref"]), json.dumps(claims),
                              ex=max(1, int(claims["exp"]) - int(self.now())))
        except Exception as e:
            _logger.error("M09 句柄摘要绑定写入失败（fail-closed）: %s", e)
            raise ApiErrorBase(503, "FAIL_CLOSED", "句柄状态写入不可用") from e
        return new_handle

    def mint_credential(self, peer, target, method, handle: RequestHandle,
                        cred_target: CredTarget) -> CallCredential | UdsFailure:
        if not self._peer_ok(peer, target, method):
            return _deny(vocab.PEER_DENIED_REASON, "M07 peer 单元未授权")
        loaded = self._load_handle(handle)
        if isinstance(loaded, UdsFailure):
            return loaded
        claims, _state = loaded
        normalized = peer_auth.normalize_target_triple(
            cred_target[0], cred_target[1], cred_target[2] if len(cred_target) > 2 else None)
        allowed_handle = {
            peer_auth.normalize_target_triple(t[0], t[1], t[2] if len(t) > 2 else None)
            for t in (claims.get("allowed_targets") or [])
        }
        allowed_peer = peer_auth.allowed_targets_for_peer(peer, target, method)
        # cred_target 交集校验唯一归本方法
        if normalized not in (allowed_handle & allowed_peer):
            return _deny("target_not_allowed", "cred_target 越出句柄与 peer 允许目标交集")
        now = int(self.now())
        cred = {
            "sub": claims["sub"], "aud": normalized[0], "target_endpoint": normalized[1],
            "rpc_method": normalized[2], "handle_ref": claims["handle_ref"],
            "jti": uuid.uuid4().hex, "exp": min(int(claims["exp"]), now + CALL_CREDENTIAL_TTL_S),
        }
        return CallCredential(self._sign(cred))

    def verify_credential(self, peer, target, method, cred_token: str,
                          expected_aud: str, expected_target_endpoint: str,
                          expected_rpc_method: str | None) -> CredentialCheck | UdsFailure:
        if not self._peer_ok(peer, target, method):
            return _deny(vocab.PEER_DENIED_REASON, "M07 peer 单元未授权")
        cred = self._verify(cred_token)
        if not cred:
            return _check_deny("cred_invalid", "CallCredential 验签失败")
        if int(cred.get("exp", 0)) <= int(self.now()):
            return _check_deny("cred_expired", "CallCredential 已过期")
        aud, endpoint = cred.get("aud"), cred.get("target_endpoint")
        if (aud != expected_aud or endpoint != expected_target_endpoint
                or cred.get("rpc_method") != expected_rpc_method):
            return _check_deny("cred_invalid", "凭证下游绑定目标不匹配")
        ref = cred.get("handle_ref")
        state = self._get_json(self._handle_key(ref)) if isinstance(ref, str) else None
        if not state or int(state.get("exp", 0)) <= int(self.now()):
            return _check_deny("handle_invalid", "句柄状态不存在/过期/重启失效")
        jti = cred.get("jti")
        if not isinstance(jti, str) or not jti:
            return _check_deny("cred_invalid", "凭证缺 jti")
        if not self._set_nx(self._consume_key(jti), "1", max(1, int(cred["exp"]) - int(self.now()))):
            return _check_deny(vocab.CREDENTIAL_REPLAY_REASON, "目标消费域 CallCredential.jti 已消费")
        anchor: SessionAnchor = {
            "sub": state["sub"], "channel": state["channel"],
            "conversation_id": state.get("conversation_id"),
            "allowed_targets": state.get("allowed_targets") or [],
            "tools_digest_hash": state.get("tools_digest_hash"),
        }
        return {
            "credential": str(cred_token),
            "cred_claims": {k: cred[k] for k in
                            ("sub", "handle_ref", "aud", "target_endpoint", "rpc_method")},
            "session_anchor": anchor,
            "reason": None,
        }


_ACTIVE = TokenBroker()


def configure(*, signing_key: SigningKey, verify_keys: dict[str, bytes] | None = None,
              namespace=None, epoch: str | None = None, now=None) -> None:
    """组合根按用途注入当前签发密钥、验签多键窗口与句柄命名空间。"""
    global _ACTIVE
    _ACTIVE = TokenBroker(signing_key=signing_key, verify_keys=verify_keys,
                          namespace=namespace, epoch=epoch, now=now)


def derive_handle_ref(token: UserRequestToken) -> str:
    return _ACTIVE.derive_handle_ref(token)


def issue_user_request_token(ctx, channel: str, conversation_id: str | None) -> UserRequestToken:
    return _ACTIVE.issue_user_request_token(ctx, channel, conversation_id)


def verify_user_request_token(peer, target, method, token: UserRequestToken) -> dict | UdsFailure:
    return _ACTIVE.verify_user_request_token(peer, target, method, token)


def exchange_for_handle(peer, target, method, token, handle_ref) -> RequestHandle | UdsFailure:
    return _ACTIVE.exchange_for_handle(peer, target, method, token, handle_ref)


def attach_digest(peer, target, method, handle, digest) -> RequestHandle | UdsFailure:
    return _ACTIVE.attach_digest(peer, target, method, handle, digest)


def mint_credential(peer, target, method, handle, cred_target) -> CallCredential | UdsFailure:
    return _ACTIVE.mint_credential(peer, target, method, handle, cred_target)


def verify_credential(peer, target, method, cred_token, expected_aud,
                      expected_target_endpoint, expected_rpc_method) -> CredentialCheck | UdsFailure:
    return _ACTIVE.verify_credential(peer, target, method, cred_token, expected_aud,
                                     expected_target_endpoint, expected_rpc_method)


def dispatch_uds(peer, target: str, method: str, body: dict) -> dict:
    """类①/类② UDS 服务端唯一 JSON 分发器（target/method 由服务端 accept 侧注入）。"""
    if not isinstance(body, dict):
        return uds_error_envelope(ApiErrorBase(503, "FAIL_CLOSED", "UDS 请求体非法"))
    all_keys = set(body)
    params = body.get("params")
    if isinstance(params, dict):
        all_keys |= set(params)
    if all_keys & _SELF_REPORTED_FIELDS:
        return uds_error_envelope(_deny(vocab.SELF_REPORTED_FIELD_REASON, "自报身份字段拒放"))
    op = body.get("op")
    if op not in _UDS_METHODS:
        return uds_error_envelope(ApiErrorBase(503, "FAIL_CLOSED", f"未知 UDS 方法: {op}"))
    if not isinstance(params, dict):
        return uds_error_envelope(ApiErrorBase(503, "FAIL_CLOSED", "UDS params 非法"))
    try:
        fn = getattr(_ACTIVE, op)
        if op == "exchange_for_handle":
            result = fn(peer, target, method, params.get("token"), params.get("handle_ref"))
        elif op == "verify_user_request_token":
            result = fn(peer, target, method, params.get("token"))
        elif op == "attach_digest":
            result = fn(peer, target, method, params.get("handle"), params.get("digest"))
        elif op == "mint_credential":
            result = fn(peer, target, method, params.get("handle"), params.get("cred_target"))
        else:
            result = fn(peer, target, method, params.get("cred_token"),
                        params.get("expected_aud"), params.get("expected_target_endpoint"),
                        params.get("expected_rpc_method"))
    except ApiErrorBase as e:
        return uds_error_envelope(e)   # 严格模式原码直编，不降级
    except Exception as e:
        _logger.error("M09 UDS 分发异常 fail-closed: %s", e)
        return uds_error_envelope(ApiErrorBase(503, "FAIL_CLOSED", "M09 处理失败"))
    try:
        if isinstance(result, UdsFailure):
            return uds_error_envelope(result)
        if isinstance(result, dict) and "reason" in result and result.get("reason"):
            return uds_error_envelope(UdsFailure(
                result["reason"], result.get("detail") or "凭证校验拒绝"))
        return {"ok": True, "result": result}
    except Exception as e:
        _logger.error("M09 信封构造异常 fail-closed: %s", e)
        return uds_error_envelope(ApiErrorBase(503, "FAIL_CLOSED", "M09 信封不可用"))


def serve_uds(sock_fd: int, *, target: str, method: str) -> None:
    """M09 类①/类② UDS 监听：M08.accept_with_peer 单次转调 M07.bind_peer。"""
    import socket

    def _handler(peer, conn_fd: int) -> None:
        with socket.socket(fileno=conn_fd) as conn:
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
                if len(data) > 1 << 20:
                    break
            line = data.split(b"\n", 1)[0]
            try:
                body = json.loads(line.decode("utf-8")) if line else {}
            except Exception:
                body = {}
            resp = dispatch_uds(peer, target, method, body)
            conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")

    uds_launcher.accept_with_peer(sock_fd, _handler)
