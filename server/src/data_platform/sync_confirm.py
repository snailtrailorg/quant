"""数据同步两段提交的一次性确认 token（层1，纯 Redis 契约）。

设计真源：V2 方案 §4「confirm_token 路径跳过 can_auto」——
can_auto=false 落 awaiting_input 时生成 token（绑原 job_id + plan 指纹），用户确认后
子 job 带 token 提交，M0 用 GETDEL 原子消费、校验指纹后跳过自动闸直接执行。

沿用 freeze_event.py 的 GETDEL 模式（本模块不 import trading 层，层1 自实现）。
token 是一次性授权凭据，非密码——即使泄露也只能触发一次已展示给用户的计划。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time

TOKEN_KEY = "sync:confirm:{token}"
TOKEN_TTL_S = 300          # 5 分钟：用户看到计划摘要→确认的合理窗口


def _valkey():
    from src.quant_common.redis_client import business_redis
    return business_redis(decode_responses=True, socket_timeout=2, socket_connect_timeout=2)


def plan_fingerprint(plan) -> str:
    """plan 指纹（短 sha256）——绑 token 防「确认时被换成另一计划」。"""
    raw = json.dumps(plan, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def make_confirm_token(*, job_id: str, sid: str, action: str, scope: str,
                       target: dict, plan: dict, gen: int) -> str:
    """生成一次性确认 token（awaiting_input 时由 M2 调用）。

    payload 含原 job_id（parent）+ plan 指纹 + gen；consume 时校验。
    """
    token = secrets.token_urlsafe(24)
    payload = {
        "job_id": job_id, "parent_job_id": job_id,
        "sid": sid, "action": action, "scope": scope,
        "target": target, "plan": plan,
        "plan_hash": plan_fingerprint(plan), "gen": int(gen),
        "created_at": int(time.time()),
    }
    _valkey().set(TOKEN_KEY.format(token=token),
                  json.dumps(payload, ensure_ascii=False), ex=TOKEN_TTL_S)
    return token


def peek_confirm_token(token: str) -> dict | None:
    """只读预览（进度面板展示「要确认哪个计划」用）；无效/过期返回 None。"""
    if not token:
        return None
    raw = _valkey().get(TOKEN_KEY.format(token=token))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def consume_confirm_token(token: str) -> dict | None:
    """一次性消费（GETDEL 原子防重放）：返回 payload；用过/过期返回 None。"""
    if not token:
        return None
    r = _valkey()
    try:
        raw = r.getdel(TOKEN_KEY.format(token=token))   # redis-py ≥4/Valkey：原子取删
    except AttributeError:                              # 老驱动回退（非原子——测试 fake 兼容）
        raw = r.get(TOKEN_KEY.format(token=token))
        if raw:
            r.delete(TOKEN_KEY.format(token=token))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None



def payload_intact(payload: dict) -> bool:
    """校验 token 载荷完整性与 plan 指纹（防 Redis 中 payload 被篡改/损坏后误执行）。

    payload 是 server 写入、用户只持 token 字符串——本校验是防御纵深（非安全边界），
    确保 consume 出的 plan_hash 与内嵌 plan 一致、关键字段齐全（P2-1：plan_hash 不再是死字段）。
    """
    try:
        plan = payload["plan"]
        return (bool(payload.get("sid")) and bool(payload.get("action"))
                and bool(payload.get("scope"))
                and payload.get("plan_hash") == plan_fingerprint(plan)
                and int(payload.get("gen", -1)) >= 0)
    except (ValueError, TypeError, KeyError):
        return False
