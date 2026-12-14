"""同源作业提交函数（数据同步重构 §4 M0，层3）。

职责：端点（层4 M1）与 scheduler 派发（层3）共用的唯一提交入口（I11）。
放层3 是因为 scheduler 不得 import web_api（test_layering FORBIDDEN_EDGES）。

层3 禁 ApiError（分层铁律）——校验失败返回 SubmitResult{ok=False,error_code,...}
由层4 M1 转 HTTP 码。

V2 breaking 契约（2026-12-14）：`temporal×scope×decision` → 单一 `action` 枚举
（sync/backfill/rebuild/auto-repair）+ scope；两段提交 confirm_token 走本函数。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from src.data_platform.db import get_conn
from src.data_platform.sync_constraints import check_retention
from src.data_platform.job_lifecycle import (
    QUEUED, job_key, latest_key, now_iso, queued_age_s, should_block_submit)
from src.quant_common.redis_client import business_redis

_SID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_DATE_RE = re.compile(r"^\d{8}$")
_ACTIONS = ("sync", "backfill", "rebuild", "auto-repair")
_SCOPES = ("dataset", "symbol")

# 参考数据类 sid（无 history 时态）——能力真源=sync_config.supports_backfill
_REF_DATA_IDS = frozenset({
    "trade_cal", "astock_list", "astock_basic", "cb_basic", "listed_fund_list",
    "static_symbols", "convertible_terms",
})


@dataclass(frozen=True)
class SubmitResult:
    ok: bool
    job_id: str | None = None
    sid: str | None = None
    confirm_token: str | None = None
    error_code: str | None = None
    detail: str | None = None


def _fail(code: str, detail: str) -> SubmitResult:
    return SubmitResult(False, error_code=code, detail=detail)


def _validate(body: dict) -> SubmitResult:
    """V2 8 格契约矩阵校验（其余 fail-closed 400）。

    sid='auto' 已在 submit_job 解析为真实 sid 后才进本函数。
    """
    sid = str(body.get("sid") or "")
    action = body.get("action")
    scope = body.get("scope", "dataset")
    target = body.get("target") or {}
    if not _SID_RE.match(sid):
        return _fail("SYNC_SID_INVALID", f"sid 非法: {sid[:40]!r}")
    with get_conn() as conn:
        cfg_row = conn.execute(
            "SELECT supports_backfill FROM sync_config WHERE id=%s", (sid,)).fetchone()
    if not cfg_row:
        return _fail("SYNC_SID_INVALID", f"未知同步项: {sid}")
    if action not in _ACTIONS:
        return _fail("SYNC_ACTION_INVALID", f"action 非法: {action!r}")
    if scope not in _SCOPES:
        return _fail("SYNC_SCOPE_INVALID", f"scope 非法: {scope!r}")

    supports_backfill = bool(cfg_row[0]) if cfg_row[0] is not None else (sid not in _REF_DATA_IDS)

    # 8 格矩阵：rebuild+symbol 全局禁（禁止降级为增量）；minute 全量禁。
    if action == "rebuild" and scope == "symbol":
        return _fail("SYNC_ACTION_SCOPE_INVALID", "rebuild+symbol 非法（禁静默降级为增量）")
    if action in ("backfill", "rebuild") and not supports_backfill:
        return _fail("SYNC_ACTION_INVALID", f"{sid} 无历史段/全量回补能力（supports_backfill=false）")
    if re.search(r"_(\d+min|minute)$", sid) and action == "rebuild":
        return _fail("SYNC_ACTION_INVALID", "分钟线全量不走 job 契约（per-api 3600s 超任务时限）")

    # scope=symbol 必填 target.symbol。
    if scope == "symbol" and not target.get("symbol"):
        return _fail("SYNC_TARGET_INVALID", "scope=symbol 须有 target.symbol")
    # sid=auto（解析后若是 auto 说明 target 解析失败）不达此处——submit_job 已挡。
    # backfill 必填 window.from（真日期）并过 retention 闸。
    if action == "backfill":
        frm = str((target.get("window") or {}).get("from") or "")
        if not _DATE_RE.match(frm):
            return _fail("SYNC_TARGET_INVALID", "backfill 须有 target.window.from (YYYYMMDD)")
        import datetime as _dt
        try:
            _dt.datetime.strptime(frm, "%Y%m%d")
        except ValueError:
            return _fail("SYNC_TARGET_INVALID", f"非法日期: {frm}")
        rc = check_retention(sid, frm)
        if not rc.ok:
            return _fail("SYNC_BACKFILL_RETENTION_CONFLICT", rc.reason)
    return SubmitResult(True)


def _reentry_blocked(r, sid: str, scope: str, symbol: str | None) -> bool:
    """物理数据锁 + 最新作业生命周期判定（与 M1 progress 同源）。"""
    lock_key = (f"sync:lock:symbol:{sid}:{symbol}" if scope == "symbol" else f"sync:lock:{sid}")
    if r.exists(lock_key):
        return True
    latest = r.get(latest_key(sid))
    if latest:
        jid = latest.decode() if isinstance(latest, bytes) else latest
        data = r.hgetall(job_key(jid))
        if data:
            st = data.get(b"status", data.get("status"))
            st = st.decode() if isinstance(st, bytes) else st
            qa = data.get(b"queued_at", data.get("queued_at"))
            qa = qa.decode() if isinstance(qa, bytes) else qa
            if should_block_submit(st, bool(r.exists(f"sync:lock:job:{jid}")), queued_age_s(qa)):
                return True
    return False


def _enqueue(r, *, sid: str, action: str, scope: str, target: dict,
             origin: str, gen: int, extra: dict | None = None,
             queue: str | None = None, expires: int | None = None) -> str:
    """统一入队：apply_async + queued 态 + latest 指针。返回 job_id。"""
    from .tasks import repair_sync_task
    kwargs = {}
    if queue:
        kwargs["queue"] = queue
    if expires:
        kwargs["expires"] = expires
    task = repair_sync_task.apply_async(
        args=[sid, action, scope, target, origin, gen], **kwargs)
    mapping = {"status": QUEUED, "queued_at": now_iso(), "sid": sid,
               "action": action, "scope": scope, "checkpoint_generation": gen}
    if extra:
        mapping.update(extra)
    r.hset(job_key(task.id), mapping=mapping)
    r.expire(job_key(task.id), 9000)
    r.set(latest_key(sid), task.id, ex=9000)
    return task.id


def submit_job(body: dict, *, queue: str | None = None,
               expires: int | None = None) -> SubmitResult:
    """唯一提交入口：契约校验 + 409 防重入 + 入队。层4 端点与 scheduler 共用。

    confirm_token 存在时走两段提交：GETDEL 原子消费 → 校验指纹 → 子 job 继承 gen、
    携带 confirmed 标记跳过 can_auto，不做 409/重入检查（原 awaiting_input job 不算活动占用）。
    """
    from src.data_platform import sync_confirm

    token = str(body.get("confirm_token") or "")
    r = business_redis(socket_timeout=2, socket_connect_timeout=2)

    if token:
        payload = sync_confirm.consume_confirm_token(token)
        if not payload or not sync_confirm.payload_intact(payload):
            return _fail("SYNC_CONFIRM_INVALID", "确认令牌无效/已过期/载荷损坏（防重放）")
        sid = str(payload["sid"])
        action = str(payload["action"])
        scope = str(payload["scope"])
        target = payload.get("target") or {}
        gen = int(payload["gen"])
        plan = payload.get("plan") or {}
        origin = str(body.get("origin", "manual"))
        # 原 job 落终态（P1-1）：awaiting_input → CANCELLED（can_transition 允许）。
        # 否则原 job 永远停 awaiting_input、进度面板"采纳"常亮，二次点击 token 已被 GETDEL→400。
        from src.data_platform.job_lifecycle import CANCELLED, can_transition, job_key as _jk
        parent_id = str(payload.get("parent_job_id") or "")
        if parent_id:
            pdata = r.hgetall(_jk(parent_id))
            pst = pdata.get(b"status", pdata.get("status")) if pdata else None
            pst = pst.decode() if isinstance(pst, bytes) else pst
            if can_transition(pst, CANCELLED):
                r.hset(_jk(parent_id), mapping={
                    "status": CANCELLED, "note": "用户已确认，转子 job 执行"})
                r.expire(_jk(parent_id), 9000)
        # 子 job：继承 gen + confirmed 标记 + plan 摘要（M2 跳过 can_auto、反查 plan 直接执行）。
        extra = {"confirmed": 1, "parent_job_id": parent_id,
                 "plan_json": json.dumps(plan, ensure_ascii=False)}
        jid = _enqueue(r, sid=sid, action=action, scope=scope, target=target,
                       origin=origin, gen=gen, extra=extra)
        return SubmitResult(True, job_id=jid, sid=sid)

    body = dict(body)  # 不修改调用方
    # sid='auto'：按标的+频率走服务端 category+freq 真源解析（禁前端后缀猜）。
    if str(body.get("sid") or "") == "auto":
        target0 = body.get("target") or {}
        sym0 = str(target0.get("symbol") or "")
        freq0 = str(target0.get("freq") or "")
        # 方案 §2.1：sid=auto 时 target.symbol 与 target.freq 均必填（禁静默按 1D 猜错 sid）。
        if not sym0 or not freq0:
            return _fail("SYNC_TARGET_INVALID",
                         "sid=auto 须显式提供 target.symbol 与 target.freq")
        from src.data_platform.integrity_snapshot import sid_for_integrity_row
        resolved = sid_for_integrity_row(sym0, freq0)
        if not resolved:
            return _fail("SYNC_SID_INVALID",
                         f"无法从标的+频率解析 sid: {sym0}/{freq0}")
        body["sid"] = resolved
    result = _validate(body)
    if not result.ok:
        return result
    sid = str(body["sid"])
    scope = body.get("scope", "dataset")
    symbol = (body.get("target") or {}).get("symbol")

    # 顺序写死：过 409 守卫 → incr gen → apply_async。409 拒绝不增 gen。
    if _reentry_blocked(r, sid, scope, symbol):
        return _fail("SYNC_ALREADY_RUNNING", f"{sid} 正在排队或运行（防重入）")
    gen = int(r.incr(f"sync:gen:{sid}"))
    jid = _enqueue(r, sid=sid, action=body["action"], scope=scope,
                   target=body.get("target") or {},
                   origin=body.get("origin", "manual"), gen=gen,
                   queue=queue, expires=expires)
    return SubmitResult(True, job_id=jid, sid=sid)
