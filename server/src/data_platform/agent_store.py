"""M05 agent_* 业务表唯一 SQL 归属与受控事务供给（D35 P0-2，层1）。

所有 agent_conversation / agent_message / agent_channel_session_ref / agent_approval
读写仅在本模块；受控动作共用调用方从 controlled_transaction() 取得的同一显式 conn，
并在同一事务内经 commit_controlled_action → M06.append_audit 写审计。
只接收已验 actor_user_id 并据此做归属过滤；游标查询一律显式 ORDER BY。
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
from contextlib import contextmanager

from src.quant_common.agent_dto import (
    ApprovalIntent, ApprovalRequest, AuditEntry, AuditEvent, ConversationRef, Outcome,
)
from src.quant_common.errors import ApiErrorBase

from . import agent_audit
from .agent_event_vocab import (
    APPROVAL_STATES, CHANNEL_KINDS, MESSAGE_ROLES,
    PENDING_APPROVAL_STATE, RECONCILABLE_APPROVAL_STATES,
)
from .db import get_conn

_logger = logging.getLogger("data_platform.agent_store")


@contextmanager
def controlled_transaction():
    """受控动作同一显式 conn 事务唯一供给原语（M10/M11/M18/M19/M20 仅经此获取 conn）。"""
    with get_conn() as conn:
        with conn.transaction():
            yield conn


def _own_conversation(conn, actor_user_id: str, conversation_id: str) -> None:
    row = conn.execute(
        "SELECT actor_user_id FROM agent_conversation WHERE conversation_id = %s",
        (conversation_id,),
    ).fetchone()
    if not row or str(row[0]) != str(actor_user_id):
        raise ApiErrorBase(403, "PERM_DENIED", "会话归属不匹配")


def create_conversation(actor_user_id: str, channel: str) -> ConversationRef:
    cid = "conv_" + secrets.token_hex(16)
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO agent_conversation (conversation_id, actor_user_id, origin_channel) "
                "VALUES (%s, %s, %s)",
                (cid, str(actor_user_id), str(channel)),
            )
    return ConversationRef(conversation_id=cid, actor_user_id=str(actor_user_id),
                           origin_channel=str(channel))


def append_message(actor_user_id: str, conversation_id: str, role: str, content: str) -> None:
    if role not in MESSAGE_ROLES:
        raise ApiErrorBase(403, "PERM_DENIED", "消息角色非法")
    with get_conn() as conn:
        with conn.transaction():
            _own_conversation(conn, actor_user_id, conversation_id)
            conn.execute(
                "INSERT INTO agent_message (conversation_id, actor_user_id, role, content) "
                "VALUES (%s, %s, %s, %s)",
                (conversation_id, str(actor_user_id), role, content),
            )


def get_conversation(actor_user_id: str, conversation_id: str) -> ConversationRef | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT conversation_id, actor_user_id, origin_channel FROM agent_conversation "
            "WHERE conversation_id = %s AND actor_user_id = %s",
            (conversation_id, str(actor_user_id)),
        ).fetchone()
    if not row:
        return None
    return ConversationRef(conversation_id=row[0], actor_user_id=row[1], origin_channel=row[2])


def upsert_channel_session_ref(actor_user_id: str, conversation_id: str, channel_ref: str) -> None:
    prefix = str(channel_ref).split(":", 1)[0]
    if prefix not in CHANNEL_KINDS:
        raise ApiErrorBase(403, "PERM_DENIED", "通道类别非法")
    with get_conn() as conn:
        with conn.transaction():
            _own_conversation(conn, actor_user_id, conversation_id)
            conn.execute(
                "INSERT INTO agent_channel_session_ref "
                "(actor_user_id, conversation_id, channel, channel_ref) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (actor_user_id, conversation_id, channel, channel_ref) "
                "DO UPDATE SET updated_at = now()",
                (str(actor_user_id), conversation_id, prefix, str(channel_ref)),
            )


def _intent_from_row(row) -> ApprovalIntent:
    return ApprovalIntent(
        approval_id=row[0], conversation_id=row[1], actor_user_id=row[2],
        tool_name=row[3], normalized_args=row[4], request_hash=row[5],
        approval_nonce=row[6], state=row[7],
    )


_INTENT_COLS = ("approval_id, conversation_id, actor_user_id, tool_name, normalized_args, "
                "request_hash, approval_nonce, state")


def insert_approval_intent(conn, actor_user_id: str,
                           request: ApprovalRequest) -> ApprovalIntent:
    """approval_id 唯一分配落库点；调用方持有同一受控 conn 事务。"""
    _own_conversation(conn, actor_user_id, request.conversation_id)
    approval_id = "apr_" + secrets.token_hex(16)
    nonce = "nonce_" + secrets.token_hex(24)
    canonical = json.dumps(request.args, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), allow_nan=False)
    request_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    conn.execute(
        "INSERT INTO agent_approval (approval_id, conversation_id, actor_user_id, tool_name, "
        "normalized_args, request_hash, approval_nonce, state) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (approval_id, request.conversation_id, str(actor_user_id), request.tool_name,
         json.dumps(request.args, ensure_ascii=False), request_hash, nonce, PENDING_APPROVAL_STATE),
    )
    return ApprovalIntent(approval_id=approval_id, conversation_id=request.conversation_id,
                          actor_user_id=str(actor_user_id), tool_name=request.tool_name,
                          normalized_args=request.args, request_hash=request_hash,
                          approval_nonce=nonce, state=PENDING_APPROVAL_STATE)


def get_approval_intent(actor_user_id: str, approval_id: str) -> ApprovalIntent | None:
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT {_INTENT_COLS} FROM agent_approval "
            "WHERE approval_id = %s AND actor_user_id = %s",
            (approval_id, str(actor_user_id)),
        ).fetchone()
    return _intent_from_row(row) if row else None


def update_approval_state(conn, approval_id: str, state: str, lease) -> None:
    if state not in APPROVAL_STATES:
        raise ValueError(f"非法审批状态: {state}")
    cur = conn.execute(
        "UPDATE agent_approval SET state = %s, lease_owner = COALESCE(%s, lease_owner), "
        "updated_at = now() WHERE approval_id = %s",
        (state, lease, approval_id),
    )
    if cur.rowcount == 0:
        raise ApiErrorBase(403, "PERM_DENIED", "审批不存在")


def acquire_approval_lease(approval_id: str, owner: str, ttl: int) -> bool:
    with get_conn() as conn:
        with conn.transaction():
            cur = conn.execute(
                "UPDATE agent_approval SET lease_owner = %s, "
                "lease_expires_at = now() + (%s * interval '1 second') "
                "WHERE approval_id = %s AND (lease_owner IS NULL OR lease_owner = %s "
                "OR lease_expires_at < now())",
                (owner, int(ttl), approval_id, owner),
            )
            return cur.rowcount > 0


def release_approval_lease(approval_id: str, owner: str) -> None:
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE agent_approval SET lease_owner = NULL, lease_expires_at = NULL "
                "WHERE approval_id = %s AND lease_owner = %s",
                (approval_id, owner),
            )


def write_execution_result(actor_user_id: str, approval_id: str, result_key: str,
                           outcome: Outcome) -> bool:
    with get_conn() as conn:
        with conn.transaction():
            cur = conn.execute(
                "UPDATE agent_approval SET result_key = %s, outcome_status = %s, "
                "outcome_result = %s, outcome_error = %s, updated_at = now() "
                "WHERE approval_id = %s AND actor_user_id = %s "
                "AND (result_key IS NULL OR result_key = %s)",
                (result_key, outcome.status,
                 json.dumps(outcome.result, ensure_ascii=False) if outcome.result is not None else None,
                 outcome.error, approval_id, str(actor_user_id), result_key),
            )
            return cur.rowcount > 0


def list_reconcilable_approvals(limit: int, older_than) -> list[ApprovalIntent]:
    with get_conn() as conn:
        placeholders = ", ".join(["%s"] * len(RECONCILABLE_APPROVAL_STATES))
        rows = conn.execute(
            f"SELECT {_INTENT_COLS} FROM agent_approval "
            f"WHERE state IN ({placeholders}) AND updated_at < %s "
            "ORDER BY updated_at ASC LIMIT %s",
            (*RECONCILABLE_APPROVAL_STATES, older_than, int(limit)),
        ).fetchall()
    return [_intent_from_row(r) for r in rows]


def write_pending_manual(conn, approval_id: str, reason: str) -> None:
    conn.execute(
        "UPDATE agent_approval SET outcome_status = 'pending_manual', outcome_error = %s, "
        "updated_at = now() WHERE approval_id = %s",
        (reason, approval_id),
    )


def commit_controlled_action(conn, event: AuditEvent) -> AuditEntry:
    """受控动作同一 conn 事务内唯一审计调用点；M06 错误码原样透传（整笔回滚）。"""
    return agent_audit.append_audit(conn, event)
