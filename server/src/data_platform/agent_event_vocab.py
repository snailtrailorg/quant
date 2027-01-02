"""M04 事件/审批/审计/拒绝 reason 唯一可执行词表（D35 P0-2，层1）。

本模块是 L1 唯一字面量真源：迁移 CHECK、M05/M06/M09/M25 与前端码表向下/向上共读。
取值推导依据：审批 11 态沿用 D35 v18 §10.2（见决策史）；通道四类沿用 D19；
风险四层沿用 L0 §5；reason 集合覆盖 §2 三类门与 §5 拒绝路径；
GENESIS_PREV_HASH 取 64 位十六进制零串（无密钥创世锚，链完整性由 HMAC 后续条目保证）。
零层2依赖，迁移只读本模块。
"""
from __future__ import annotations

EVENT_TYPES: tuple[str, ...] = (
    "conversation_created",
    "message_appended",
    "channel_ref_upserted",
    "approval_intent_created",
    "approval_state_changed",
    "approval_lease_acquired",
    "approval_lease_released",
    "execution_result_written",
    "pending_manual_written",
    "credential_issued",
    "credential_consumed",
    "tool_called",
)

AUDIT_ACTIONS: tuple[str, ...] = (
    "create_conversation",
    "append_message",
    "upsert_channel_session_ref",
    "insert_approval_intent",
    "update_approval_state",
    "acquire_approval_lease",
    "release_approval_lease",
    "write_execution_result",
    "write_pending_manual",
    "issue_credential",
    "consume_credential",
    "execute_approval",
    "entry_denied",
)

AUDIT_OUTCOMES: tuple[str, ...] = ("ok", "denied", "failed", "unknown")

# 审批状态全集 = v18 §10.2 11 态；建表 CHECK 一次到位，按批启用可达子集（M10 于 P2 落地）
APPROVAL_STATES: tuple[str, ...] = (
    "pending", "approved", "rejected", "expired", "executing", "executed",
    "failed", "cancelled", "unknown", "reconciling", "processing",
)
PENDING_APPROVAL_STATE: str = "pending"
RECONCILABLE_APPROVAL_STATES: tuple[str, ...] = ("unknown", "reconciling", "processing")

# L0 §5 工具风险四层；L3 永不注册为模型工具
TOOL_RISK_TIERS: tuple[str, ...] = (
    "l0_read", "l1_research_write", "l2_business_write", "l3_trade_risk",
)

# D19 四通道类别
CHANNEL_KINDS: tuple[str, ...] = ("web", "feishu", "dingtalk", "wecom")

MESSAGE_ROLES: tuple[str, ...] = ("user", "assistant", "system", "tool")

# 类③ peer 拒放 reason 字面量唯一真源；组合根按用途注入 M01 PEER_DENIED_REASON
PEER_DENIED_REASON: str = "peer_denied"
SELF_REPORTED_FIELD_REASON: str = "self_reported_field"
CREDENTIAL_REPLAY_REASON: str = "credential_replay"

# CredentialCheck.reason / UdsFailure.reason 全集（字面量唯一真源）
UDS_FAILURE_REASONS: tuple[str, ...] = (
    PEER_DENIED_REASON,
    SELF_REPORTED_FIELD_REASON,
    "token_invalid",
    "token_expired",
    "handle_invalid",
    "handle_expired",
    "handle_ref_mismatch",
    "target_not_allowed",
    "cred_invalid",
    "cred_expired",
    CREDENTIAL_REPLAY_REASON,
    "digest_invalid",
    "tools_digest_mismatch",
    "permission_denied",
)

CREDENTIAL_CHECK_REASONS: tuple[str, ...] = UDS_FAILURE_REASONS

# reason → 错误码映射（M25/M20 类②/类③判码唯一读点；严格模式三码不在此映射内）
REASON_TO_CODE: dict[str, str] = {
    r: ("CREDENTIAL_REPLAY" if r == CREDENTIAL_REPLAY_REASON else "TOOL_DENIED")
    for r in UDS_FAILURE_REASONS
}

# agent_audit 创世 prev_hash（唯一字面量声明；64 位零十六进制）
GENESIS_PREV_HASH: str = "0" * 64
