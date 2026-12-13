"""同源作业提交函数（数据同步重构 §4 M0，层3）。

职责：端点（层4 M1）与 scheduler 派发（层3）共用的唯一提交入口（I11）。
放层3 是因为 scheduler 不得 import web_api（test_layering FORBIDDEN_EDGES）。

层3 禁 ApiError（分层铁律）——校验失败返回 SubmitResult{ok=False,error_code,...}
由层4 M1 转 HTTP 码。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.data_platform.db import get_conn
from src.data_platform.sync_constraints import check_retention
from src.data_platform.job_lifecycle import (
    QUEUED, job_key, latest_key, now_iso, queued_age_s, should_block_submit)
from src.quant_common.redis_client import business_redis

_SID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_DATE_RE = re.compile(r"^\d{8}$")
_TEMPORALS = ("increment", "history", "rebuild")
_SCOPES = ("dataset", "symbol")
_DECISIONS = ("explicit", "auto")

# 参考数据类 sid（无 history 时态）——能力真源=sync_config.supports_backfill
# 这里仅做"已知无回补能力"的静态集；动态能力由 supports_backfill 列判定。
_REF_DATA_IDS = frozenset({
    "trade_cal", "astock_list", "astock_basic", "cb_basic", "listed_fund_list",
    "static_symbols", "convertible_terms",
})


@dataclass(frozen=True)
class SubmitResult:
    ok: bool
    job_id: str | None = None
    error_code: str | None = None
    detail: str | None = None


def _validate(body: dict) -> SubmitResult:
    sid = str(body.get("sid") or "")
    temporal = body.get("temporal")
    scope = body.get("scope", "dataset")
    target = body.get("target") or {}
    decision = body.get("decision", "explicit")
    if not _SID_RE.match(sid):
        return SubmitResult(False, error_code="SYNC_SID_INVALID", detail=f"sid 非法: {sid[:40]!r}")
    with get_conn() as conn:
        cfg_row = conn.execute("SELECT supports_backfill FROM sync_config WHERE id=%s", (sid,)).fetchone()
    if not cfg_row:
        return SubmitResult(False, error_code="SYNC_SID_INVALID", detail=f"未知同步项: {sid}")
    if temporal not in _TEMPORALS:
        return SubmitResult(False, error_code="SYNC_TEMPORAL_INVALID", detail=f"temporal 非法: {temporal}")
    # history 能力真源=sync_config.supports_backfill（静态集仅兜底无该列的旧库）
    supports_backfill = bool(cfg_row[0]) if cfg_row[0] is not None else (sid not in _REF_DATA_IDS)
    if temporal == "history" and not supports_backfill:
        return SubmitResult(False, error_code="SYNC_TEMPORAL_UNSUPPORTED",
                            detail=f"{sid} 无历史段回补能力（supports_backfill=false）")
    if scope not in _SCOPES:
        return SubmitResult(False, error_code="SYNC_SCOPE_INVALID", detail=f"scope 非法: {scope}")
    if decision not in _DECISIONS:
        return SubmitResult(False, error_code="SYNC_DECISION_SCOPE_INVALID", detail=f"decision 非法: {decision}")
    if scope == "symbol" and decision == "auto":
        return SubmitResult(False, error_code="SYNC_DECISION_SCOPE_INVALID",
                            detail="单标的无需系统全权画像，请用 explicit+scope=symbol")
    if scope == "symbol" and not target.get("symbol"):
        return SubmitResult(False, error_code="SYNC_TARGET_INVALID", detail="scope=symbol 须有 target.symbol")
    if temporal == "history":
        frm = str((target.get("window") or {}).get("from") or "")
        if not _DATE_RE.match(frm):
            return SubmitResult(False, error_code="SYNC_TARGET_INVALID", detail="history 须有 target.window.from (YYYYMMDD)")
        import datetime as _dt
        try:
            _dt.datetime.strptime(frm, "%Y%m%d")   # 真日期校验（20261345 这类非法值）
        except ValueError:
            return SubmitResult(False, error_code="SYNC_TARGET_INVALID", detail=f"非法日期: {frm}")
        rc = check_retention(sid, frm)
        if not rc.ok:
            return SubmitResult(False, error_code="SYNC_BACKFILL_RETENTION_CONFLICT", detail=rc.reason)
    # 分钟族全量重建一律拒（含 _15min/_30min 等，双盲审 A-P2：旧 endswith 漏 _15min）
    if re.search(r"_(\d+min|minute)$", sid) and temporal == "rebuild":
        return SubmitResult(False, error_code="SYNC_TEMPORAL_UNSUPPORTED",
                            detail="分钟线全量不走 job 契约（per-api 3600s 超任务时限）")
    return SubmitResult(True)


def submit_job(body: dict, *, queue: str | None = None,
               expires: int | None = None) -> SubmitResult:
    """唯一提交入口：校验 + 409 防重入 + apply_async。层4 端点与 scheduler 共用。

    queue/expires 仅 scheduler 定时派发用（防积压）；手动端点不传走任务默认路由。
    """
    body = dict(body)  # 不修改调用方；下方可能注入服务端解析的 sid
    # sid="auto"：按标的+频率走服务端 category+freq 真源解析（双盲审 P0：
    # DataIntegrity 前端按后缀猜 sid 把 convertible/fund 误投 astock_daily）
    if str(body.get("sid") or "") == "auto":
        target0 = body.get("target") or {}
        from src.data_platform.integrity_snapshot import sid_for_integrity_row
        resolved = sid_for_integrity_row(str(target0.get("symbol") or ""),
                                         str(target0.get("freq") or "1D"))
        if not resolved:
            return SubmitResult(False, error_code="SYNC_SID_INVALID",
                                detail=f"无法从标的+频率解析 sid: {target0.get('symbol')}/{target0.get('freq')}")
        body["sid"] = resolved
    result = _validate(body)
    if not result.ok:
        return result
    sid = str(body["sid"])
    scope = body.get("scope", "dataset")
    symbol = (body.get("target") or {}).get("symbol")
    lock_key = (f"sync:lock:symbol:{sid}:{symbol}" if scope == "symbol" else f"sync:lock:{sid}")
    from src.data_platform.job_lifecycle import live_lock_key
    r = business_redis(socket_timeout=2, socket_connect_timeout=2)
    # 第一层：物理数据锁仍在 → 确在写（best-effort 快速拒绝）
    if r.exists(lock_key):
        return SubmitResult(False, error_code="SYNC_ALREADY_RUNNING", detail=f"{sid} 正在运行（防重入）")
    # 第二层（权威）：最新作业生命周期判定——queued/running 且存活才阻塞；
    # terminal/cancel/stale 一律放行（根治取消后永久 409、queued 被误判 stale）。
    latest = r.get(latest_key(sid))
    if latest:
        jid = latest.decode() if isinstance(latest, bytes) else latest
        data = r.hgetall(job_key(jid))
        if data:
            st = data.get(b"status", data.get("status"))
            st = st.decode() if isinstance(st, bytes) else st
            qa = data.get(b"queued_at", data.get("queued_at"))
            qa = qa.decode() if isinstance(qa, bytes) else qa
            if should_block_submit(st, bool(r.exists(live_lock_key(jid))), queued_age_s(qa)):
                return SubmitResult(False, error_code="SYNC_ALREADY_RUNNING",
                                    detail=f"{sid} 正在排队或运行（防重入）")
    from .tasks import repair_sync_task
    kwargs = {}
    if queue:
        kwargs["queue"] = queue
    if expires:
        kwargs["expires"] = expires
    task = repair_sync_task.apply_async(
        args=[sid, body.get("temporal"), scope, body.get("target") or {},
              body.get("decision", "explicit"), body.get("origin", "manual")],
        **kwargs)
    # 入队态=queued（非 running）：worker 尚未领取，绝不能判为 running/stale。
    # status=running + 真实存活探针由 M2 在任务开头写入（生命周期真源 job_lifecycle）。
    # 不在此猜测 data 锁键——auto 策略走逐标的时不持 sid 锁（E2E 两 bug 根因）。
    r.hset(job_key(task.id), mapping={"status": QUEUED, "queued_at": now_iso(), "sid": sid})
    r.expire(job_key(task.id), 9000)
    r.set(latest_key(sid), task.id, ex=9000)
    return SubmitResult(True, job_id=task.id)
