"""M12 会话服务库级能力（D35 P0-3，层2）。

仅做会话归属与隔离、跨通道指针映射、上下文脱敏；仅接受 M25 `authorize_entry`
产出的 `AuthorizedCall`，SQL 全部经 M05 `agent_store`，本模块不建 UDS 监听、
不构造 `AuthorizedCall`、不重复声明 M04 枚举字面量。
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable

from src.quant_common.agent_dto import ConversationRef
from src.quant_common.errors import ApiErrorBase

from . import entry_gate  # M25 仅 AuthorizedCall 类型引用，不构造
from src.data_platform import agent_store  # M05 唯一 SQL 归属

_logger = logging.getLogger("agent_platform.session_service")

_ALLOWED_MESSAGE_KEYS = frozenset({"role", "content"})
_REDACTED = "[REDACTED]"

# 敏感内容模式：密钥/令牌/句柄/堆栈/SQL/内部路径（P0-3 L2 脱敏向量）
_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)sk-[^\s\"'，。]+"),
    re.compile(r"(?i)token-[^\s\"'，。]+"),
    re.compile(r"(?i)handle_[^\s\"'，。]+"),
    re.compile(r"(?i)(Authorization\s*:\s*)?Bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)(api[_-]?key|secret|password|token)[\"']?\s*[:=]\s*[\"']?[^\s\"'，。]+"),
    re.compile(r"(?i)Traceback\s*\(most recent call last\)"),
    re.compile(r"(?is)\b(SELECT|INSERT|UPDATE|DELETE|DROP)\b.*?\b(FROM|INTO|TABLE)\b"),
    re.compile(r"(?:/data/websites|/home/[A-Za-z0-9_]+|/run/quant|/etc|/var/lib/quant|/tmp)/[A-Za-z0-9_.\-/]+"),
)


def _deny(reason: str) -> None:
    _logger.warning("M12 session denied reason=%s", reason)
    raise ApiErrorBase(403, "PERM_DENIED", "会话归属不匹配")


def _verified_identity(authorized: entry_gate.AuthorizedCall) -> tuple[str, str, dict]:
    """从 M25 已验 AuthorizedCall 取三处一致的 sub、原始 channel 串与锚。"""
    if not isinstance(authorized, entry_gate.AuthorizedCall):
        _deny("authorized_call_type_invalid")
    claims = getattr(authorized, "cred_claims", None)
    anchor = getattr(authorized, "session_anchor", None)
    if not isinstance(claims, dict) or not isinstance(anchor, dict):
        _deny("claims_or_anchor_invalid")
    sub = anchor.get("sub")
    channel = anchor.get("channel")
    ctx_uid = getattr(authorized.ctx, "user_id", None)
    if (not isinstance(sub, str) or not sub
            or not isinstance(channel, str) or not channel
            or claims.get("sub") != sub or ctx_uid != sub):
        _deny("identity_mismatch")
    return sub, channel, anchor


def open_session(authorized: entry_gate.AuthorizedCall) -> ConversationRef:
    """按已验会话锚创建或读回会话；跨通道续聊写指针但不改写 origin_channel。"""
    sub, channel, anchor = _verified_identity(authorized)
    cid = anchor.get("conversation_id")
    if cid is None:
        ref = agent_store.create_conversation(sub, channel)
    else:
        if not isinstance(cid, str) or not cid:
            _deny("conversation_id_invalid")
        ref = agent_store.get_conversation(sub, cid)
        if ref is None:
            _deny("conversation_not_found")
    if ref.origin_channel != channel:
        agent_store.upsert_channel_session_ref(sub, ref.conversation_id, channel)
    return ref


def continue_session(authorized: entry_gate.AuthorizedCall,
                     ref: ConversationRef) -> ConversationRef:
    """续聊校验归属与 origin_channel，跨通道仅追加指针，不改写原会话发起通道。"""
    sub, channel, anchor = _verified_identity(authorized)
    if (not isinstance(ref, ConversationRef) or ref.actor_user_id != sub
            or not isinstance(ref.conversation_id, str) or not ref.conversation_id):
        _deny("ref_mismatch")
    if anchor.get("conversation_id") != ref.conversation_id:
        _deny("anchor_conversation_mismatch")
    db_ref = agent_store.get_conversation(sub, ref.conversation_id)
    if db_ref is None or db_ref.origin_channel != ref.origin_channel:
        _deny("origin_channel_mismatch")
    if channel != db_ref.origin_channel:
        agent_store.upsert_channel_session_ref(sub, db_ref.conversation_id, channel)
    return db_ref


def _redact(content: str, protected: tuple[str, ...]) -> str:
    out = content
    for value in protected:
        out = out.replace(value, _REDACTED)
    for pattern in _SENSITIVE_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    return out


def sanitize_context(messages, protected_values: Iterable[str]) -> list[dict]:
    """上下文脱敏：键白名单 + 必填受保护值真值剔除 + 敏感内容模式脱敏。"""
    if protected_values is None:
        _deny("protected_values_missing")
    protected = tuple(sorted(
        (str(v) for v in protected_values if v is not None and str(v)),
        key=len, reverse=True,
    ))
    if not protected:
        _deny("protected_values_missing")
    out: list[dict] = []
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        allowed = {k: msg[k] for k in _ALLOWED_MESSAGE_KEYS if k in msg}
        role = allowed.get("role")
        content = allowed.get("content")
        if not isinstance(role, str) or not isinstance(content, str):
            continue
        out.append({"role": _redact(role, protected),
                    "content": _redact(content, protected)})
    return out
