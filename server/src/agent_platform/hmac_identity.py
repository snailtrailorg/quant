"""M15 IM 身份 HMAC 原语（D35 P0-4，层2）。

仅定义用途命名空间与载荷形状；签验全部委托 M02 `jcs_sign`/`jcs_verify`，
验签失败统一返 None，禁跨用途或默认密钥回退。
"""
from __future__ import annotations

from src.quant_common.agent_dto import SigningKey
from src.quant_common import jcs

from . import tools_digest_payload as tdp


def sign_identity(payload: dict, key: SigningKey) -> str:
    """按 IM 身份用途签发不透明令牌串。"""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("M15 sign_identity 入参非法")
    if (key.kid != tdp.PURPOSE_IM_IDENTITY
            and not key.kid.startswith(f"{tdp.PURPOSE_IM_IDENTITY}:")
            and not key.kid.startswith(f"{tdp.PURPOSE_IM_IDENTITY}-")):
        raise ValueError("M15 IM 身份密钥用途不匹配")
    return tdp.PREFIX_IM_IDENTITY + jcs.jcs_sign(payload, key)


def verify_identity(token: str, keys: dict[str, bytes]) -> dict | None:
    """按 IM 身份用途多键窗口验签并解出已验载荷；失败统一返 None。"""
    if not isinstance(token, str) or not token.startswith(tdp.PREFIX_IM_IDENTITY):
        return None
    return jcs.jcs_verify(token[len(tdp.PREFIX_IM_IDENTITY):], keys)
