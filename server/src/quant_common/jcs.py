"""M02 RFC 8785 JCS 规范化与 HMAC 签/验签唯一原语（D35 P0-2，层0）。

只消费组合根从 M28 按用途注入的 SigningKey / keys；禁跨用途或默认密钥回退；
验签失败统一返 None，绝不静默换密钥重试。
令牌形状 = base64url(canonical_json_payload) "." base64url(hmac_sha256) "." kid，
四枚签名令牌均以此串传递，claim 只由 jcs_verify 解包。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
from typing import Any

from .agent_dto import SigningKey

def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _canonical_number(value: int | float) -> str:
    """ES6 Number::toString 有限数值规范化（RFC 8785 §3.2.2.3）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("非数值")
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValueError("NaN/Infinity 不可 JCS 规范化")
    if value == 0:
        return "0"
    # Python repr 对常规双精度与 ES6 最短往返表示一致（e-07 → e-7 等需规整）
    s = repr(value)
    if "e" in s:
        mant, exp = s.split("e")
        n = int(exp)
        if n == 0:
            return mant
        return f"{mant}e{'+' if n > 0 else ''}{n}"
    return s


def _canonical_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def canonicalize(value: Any) -> str:
    """RFC 8785 JSON Canonicalization Scheme（键按 UTF-16 码元序、无空白）。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _canonical_number(value)
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonicalize(v) for v in value) + "]"
    if isinstance(value, dict):
        items = []
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("JCS 对象键须为 str")
            items.append((k.encode("utf-16-be"), k, v))
        items.sort(key=lambda t: t[0])
        return "{" + ",".join(_canonical_string(k) + ":" + canonicalize(v)
                              for _, k, v in items) + "}"
    raise ValueError(f"JCS 不支持的类型: {type(value).__name__}")


def jcs_sign(payload: dict, key: SigningKey) -> str:
    """签发不透明三元组令牌串；payload 须为 dict。"""
    if not isinstance(payload, dict) or not key.kid or not key.key:
        raise ValueError("jcs_sign 入参非法")
    body = _b64u_encode(canonicalize(payload).encode("utf-8"))
    sig = hmac.new(key.key, body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64u_encode(sig)}.{key.kid}"


def jcs_verify(token: str, keys: dict[str, bytes]) -> dict | None:
    """按 kid 在 keys 中选键一次验签；失败统一返 None，绝不换默认密钥重试。"""
    if not isinstance(token, str) or not isinstance(keys, dict):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    body, sig_b64, kid = parts
    key = keys.get(kid)
    if not key:
        return None
    try:
        want = hmac.new(key, body.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64u_decode(sig_b64), want):
            return None
        payload = json.loads(_b64u_decode(body).decode("utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def digest_hash(token: str) -> str:
    """对签名令牌串计算 tools_digest_hash 的唯一原语（M09/M16 共调）。"""
    if not isinstance(token, str) or not token:
        raise ValueError("digest_hash 入参非法")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tools_hash(tools) -> str:
    """对已授权工具集经 JCS + SHA256 计算 tools_hash，与 digest_hash 用途分离。"""
    return hashlib.sha256(canonicalize(tools).encode("utf-8")).hexdigest()


def hmac_chain_hash(payload: dict, key: SigningKey) -> str:
    """审计链条目哈希唯一原语：JCS 规范化 + HMAC-SHA256 摘要（hex）。"""
    if not isinstance(payload, dict) or not key.kid or not key.key:
        raise ValueError("hmac_chain_hash 入参非法")
    return hmac.new(key.key, canonicalize(payload).encode("utf-8"), hashlib.sha256).hexdigest()
