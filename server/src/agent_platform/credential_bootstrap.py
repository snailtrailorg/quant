"""M27 首轮与复签凭证链唯一签发编排（D35 P0-4，层2 可信库）。

由 M19/M20 同进程调用；按 §4 次序调用 M09/M16 类① UDS 方法，唯一转抛
409 CREDENTIAL_CONSUMED / 403 CREDENTIAL_ISSUANCE_DENIED，严格模式原码透传。
不接收或自报 peer_pid；不经 M25；后续每次下游请求复签新 CredentialBundle。
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from src.quant_common.agent_dto import CredentialBundle
from src.quant_common.errors import ApiErrorBase, UdsFailure, rebuild_from_uds_error
from src.data_platform import agent_event_vocab as vocab

from . import agent_tool_registry as tool_registry
from . import peer_auth, token_broker, uds_launcher

_logger = logging.getLogger("agent_platform.credential_bootstrap")

Port = Callable[[str, dict], dict]


def _default_broker_port(op: str, params: dict) -> dict:
    return uds_launcher.uds_json_call(
        peer_auth.SOCKET_PATHS["token_broker"],
        {"op": op, "params": params},
    )


def _default_mcp_port(op: str, params: dict) -> dict:
    return uds_launcher.uds_json_call(
        peer_auth.SOCKET_PATHS["mcp_gateway"],
        {"op": op, "params": params},
    )


_broker_port: Port = _default_broker_port
_mcp_port: Port = _default_mcp_port
_now_fn: Callable[[], float] = time.time


def configure(*, broker_port: Port | None = None, mcp_port: Port | None = None,
              now_fn: Callable[[], float] | None = None) -> None:
    """组合根/单测注入 UDS 类①端口与可信时钟。"""
    global _broker_port, _mcp_port, _now_fn
    if broker_port is not None:
        _broker_port = broker_port
    if mcp_port is not None:
        _mcp_port = mcp_port
    if now_fn is not None:
        _now_fn = now_fn


def _result(resp: dict, *, consumed_replay: bool = False):
    """解码 UDS 响应；严格模式原码透传，普通拒绝按 reason 唯一转抛 409/403。"""
    if not isinstance(resp, dict):
        raise ApiErrorBase(503, "FAIL_CLOSED", "类① UDS 响应非法")
    if resp.get("ok") is True:
        return resp.get("result")
    decoded = rebuild_from_uds_error(resp)
    if isinstance(decoded, ApiErrorBase):
        raise decoded
    reason = decoded.reason
    if consumed_replay and reason == vocab.CREDENTIAL_REPLAY_REASON:
        _logger.warning("M27 兑换域重复消费 reason=%s -> 409", reason)
        raise ApiErrorBase(409, "CREDENTIAL_CONSUMED", "凭证已消费")
    _logger.warning("M27 类①签发拒绝 reason=%s -> 403", reason)
    raise ApiErrorBase(403, "CREDENTIAL_ISSUANCE_DENIED", f"凭证签发拒绝: {reason}")


def establish_credential(ctx, target: str, method: str, *, channel: str,
                         conversation_id: str | None,
                         rpc_method: str | None = None,
                         cred_target=None,
                         handle=None,
                         digest=None) -> CredentialBundle:
    """产出面向单一目标的一枚凭证、摘要与同轮继承句柄。"""
    norm_target = peer_auth.normalize_target_triple(target, method, rpc_method)
    if cred_target is None:
        cred_target = norm_target
    elif tuple(cred_target) != norm_target:
        raise ApiErrorBase(403, "CREDENTIAL_ISSUANCE_DENIED", "cred_target 与下游绑定目标失配")

    if handle is not None:
        if digest is None:
            raise ApiErrorBase(403, "CREDENTIAL_ISSUANCE_DENIED", "复签缺 tools_digest")
        # 同轮复签：直接 mint_credential 签新凭证，不重启整链、绝不复用旧凭证
        cred = _result(_broker_port("mint_credential", {
            "handle": handle, "cred_target": list(norm_target),
        }))
        if not isinstance(cred, str) or not cred:
            raise ApiErrorBase(503, "FAIL_CLOSED", "复签返回非法凭证")
        return CredentialBundle(credential=cred, digest=digest, handle=handle)

    # 首轮整链：M09 同进程纯签发与派生 → 类① UDS 兑换/摘要/绑定/签发
    token = token_broker.issue_user_request_token(ctx, channel, conversation_id)
    handle_ref = token_broker.derive_handle_ref(token)
    handle = _result(_broker_port("exchange_for_handle", {
        "token": token, "handle_ref": handle_ref,
    }), consumed_replay=True)
    if not isinstance(handle, str) or not handle:
        raise ApiErrorBase(503, "FAIL_CLOSED", "兑换返回非法句柄")

    issued_at = int(_now_fn())
    exp = issued_at + tool_registry.TOOLS_DIGEST_TTL
    digest = _result(_mcp_port("issue_tools_digest", {
        "token": token, "handle_ref": handle_ref,
        "issued_at": issued_at, "exp": exp,
    }))
    if not isinstance(digest, str) or not digest:
        raise ApiErrorBase(503, "FAIL_CLOSED", "摘要签发返回非法摘要")

    handle = _result(_broker_port("attach_digest", {
        "handle": handle, "digest": digest,
    }))
    if not isinstance(handle, str) or not handle:
        raise ApiErrorBase(503, "FAIL_CLOSED", "摘要绑定返回非法句柄")

    credential = _result(_broker_port("mint_credential", {
        "handle": handle, "cred_target": list(norm_target),
    }))
    if not isinstance(credential, str) or not credential:
        raise ApiErrorBase(503, "FAIL_CLOSED", "凭证签发返回非法凭证")
    return CredentialBundle(credential=credential, digest=digest, handle=handle)


def call_orchestrator(bundle: CredentialBundle, rpc_method: str, params: dict) -> dict:
    """M20 → M17 类③ UDS 调用：返回纯 stdlib JSON 结果或重建后抛 M01/403 映射异常。"""
    body = {
        "action": "forward", "rpc_method": rpc_method,
        "credential": bundle.credential, "digest": bundle.digest,
        "params": params if isinstance(params, dict) else {},
    }
    resp = uds_launcher.uds_json_call(peer_auth.SOCKET_PATHS["orchestrator"], body)
    if resp.get("ok") is True:
        return resp.get("result") if isinstance(resp.get("result"), dict) else {}
    decoded = rebuild_from_uds_error(resp)
    if isinstance(decoded, ApiErrorBase):
        raise decoded
    if decoded.reason != vocab.PEER_DENIED_REASON:
        # 运行期后加 drop-in / 自报字段等原因造成 reason 漂移 ⇒ M20 解码边界 fail-closed
        _logger.error("M17 类③ reason 漂移 fail-closed: reason=%s", decoded.reason)
        raise ApiErrorBase(503, "FAIL_CLOSED", "UDS peer 拒放 reason 漂移")
    code = vocab.REASON_TO_CODE.get(decoded.reason, "TOOL_DENIED")
    _logger.warning("M17 类③ peer 拒放 reason=%s code=%s", decoded.reason, code)
    raise ApiErrorBase(403, code, f"编排器拒绝: {decoded.reason}")
