"""M15 tools_digest 载荷形状与用途命名空间唯一声明（D35 P0-4，层2）。

只定义载荷形状、前缀格式与用途命名空间；全部签验委托 M02 `jcs_sign`/`jcs_verify`，
不实现第二套 crypto，不导入 M28（密钥由组合根按用途注入）。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.quant_common.agent_dto import SigningKey, ToolsDigestToken
from src.quant_common import jcs

PREFIX_TOOLS_DIGEST: str = "td1."
PREFIX_IM_IDENTITY: str = "ii1."
PURPOSE_TOOLS_DIGEST: str = "tools_digest"
PURPOSE_IM_IDENTITY: str = "im_identity"


@dataclass(frozen=True)
class ToolsDigestPayload:
    """tools_digest 已验载荷投影；channel 与 SessionAnchor.channel 同源原始串。"""
    handle_ref: str
    tools_hash: str
    channel: str
    issued_at: int
    exp: int

    def to_dict(self) -> dict:
        return {
            "handle_ref": self.handle_ref,
            "tools_hash": self.tools_hash,
            "channel": self.channel,
            "issued_at": self.issued_at,
            "exp": self.exp,
        }


def build_tools_digest(handle_ref: str, tools_hash: str, channel: str,
                       issued_at: int, exp: int) -> ToolsDigestPayload:
    """构造纯值对象载荷；形状与字段类型在此唯一校验。"""
    if (not isinstance(handle_ref, str) or not handle_ref
            or not isinstance(tools_hash, str) or not tools_hash
            or not isinstance(channel, str) or not channel
            or not isinstance(issued_at, int) or isinstance(issued_at, bool)
            or not isinstance(exp, int) or isinstance(exp, bool)
            or exp <= issued_at):
        raise ValueError("M15 ToolsDigestPayload 字段非法")
    return ToolsDigestPayload(handle_ref, tools_hash, channel, issued_at, exp)


def encode_tools_digest(payload: ToolsDigestPayload, key: SigningKey) -> ToolsDigestToken:
    """经 M02 签发不透明 ToolsDigestToken 串（带用途命名空间前缀）。"""
    # 兼容 M28 轮换 kid 形态 `<purpose>-<epoch>-<rand>` 与命名空间形态 `<purpose>:...`
    if (key.kid != PURPOSE_TOOLS_DIGEST
            and not key.kid.startswith(f"{PURPOSE_TOOLS_DIGEST}:")
            and not key.kid.startswith(f"{PURPOSE_TOOLS_DIGEST}-")):
        raise ValueError("M15 tools_digest 密钥用途不匹配")
    return ToolsDigestToken(PREFIX_TOOLS_DIGEST + jcs.jcs_sign(payload.to_dict(), key))


def decode_tools_digest(token: ToolsDigestToken,
                        keys: dict[str, bytes]) -> ToolsDigestPayload | None:
    """仅经 M02 验签并解出载荷；失败统一返 None，禁默认密钥回退。"""
    if not isinstance(token, str) or not token.startswith(PREFIX_TOOLS_DIGEST):
        return None
    decoded = jcs.jcs_verify(token[len(PREFIX_TOOLS_DIGEST):], keys)
    if decoded is None:
        return None
    try:
        return build_tools_digest(
            decoded["handle_ref"], decoded["tools_hash"], decoded["channel"],
            decoded["issued_at"], decoded["exp"],
        )
    except (KeyError, TypeError, ValueError):
        return None
