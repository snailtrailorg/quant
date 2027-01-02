"""M00 纯值对象 DTO 唯一声明（D35 P0-2，层0）。

零 crypto / SQL / 权限逻辑；低信任域禁导入。
四枚签名令牌均为 str 新类型；claim+sig/kid 形状只由 M02 jcs_verify 解包。
枚举取值归层1 agent_event_vocab.py；UserAuthContext 取 M03；PeerContext 取 M07；
UdsFailure/OrchestrationTurn 取 M01；AuthorizedCall 取 M25；CredentialCheck/SessionAnchor 取 M09。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import NewType, TypedDict

UserRequestToken = NewType("UserRequestToken", str)
RequestHandle = NewType("RequestHandle", str)
CallCredential = NewType("CallCredential", str)
ToolsDigestToken = NewType("ToolsDigestToken", str)

# 规范化 (aud, target_endpoint, rpc_method) 三元组，与 M07.normalize_target_triple 同源
CredTarget = tuple[str, str, str | None]


@dataclass(frozen=True)
class SigningKey:
    kid: str
    key: bytes


@dataclass(frozen=True)
class CredentialBundle:
    credential: CallCredential
    digest: ToolsDigestToken
    handle: RequestHandle


@dataclass(frozen=True)
class ConversationRef:
    conversation_id: str
    actor_user_id: str
    origin_channel: str


@dataclass(frozen=True)
class ApprovalRequest:
    actor_user_id: str
    conversation_id: str
    tool_name: str
    args: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ApprovalIntent:
    approval_id: str
    conversation_id: str
    actor_user_id: str
    tool_name: str
    normalized_args: dict
    request_hash: str
    approval_nonce: str
    state: str


@dataclass(frozen=True)
class AuditEvent:
    actor_user_id: str
    action: str
    target: str
    outcome: str
    ts: str


@dataclass(frozen=True)
class AuditEntry:
    event_seq: int
    prev_hash: str
    entry_hash: str
    actor_user_id: str
    action: str
    target: str
    outcome: str
    ts: str


@dataclass(frozen=True)
class ChatRequest:
    actor_user_id: str
    conversation_id: str
    content: str
    channel: str = "web"


class ChatChunk(TypedDict):
    delta: str
    done: bool


@dataclass(frozen=True)
class ChatResult:
    content: str
    conversation_id: str
    chunks: list[ChatChunk] = field(default_factory=list)


@dataclass(frozen=True)
class Outcome:
    approval_id: str
    status: str
    result: dict | None = None
    error: str | None = None


@dataclass(frozen=True)
class InboundMessage:
    channel: str
    open_id: str
    text: str
    identity_token: str | None = None


@dataclass(frozen=True)
class OutboundMessage:
    channel: str
    open_id: str
    text: str
