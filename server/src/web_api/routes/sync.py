"""Web 后端 · 数据同步路由（/api/sync/* + /api/data-source-usage）。"""

import datetime as _dt
import logging
import re as _re

from fastapi import APIRouter, Body, Depends

from src.data_platform.db import get_conn
from src.data_platform.data_source import create_sync_configs, delete_sync_configs   # 批166：任务接入/移出（层1 承载）

from ..auth import audit_log, require_perm
from ..errors import ApiError
from ..redis_pool import redis_client
from src.data_platform.job_lifecycle import (
    CANCELLED, job_key, live_lock_key, queued_age_s, effective_status, is_terminal)

logger = logging.getLogger("web_api")

router = APIRouter(tags=["sync"])

# 健壮性测试（2026-10-11）立的入口闸：sid/日期是 DB 键与窗口下界，只收合法形态。
_SID_RE = _re.compile(r"^[a-z0-9_]{1,64}$")          # sync_config.id 全集形态（snake_case）
_DATE_RE = _re.compile(r"^\d{8}$")                    # YYYYMMDD（引擎契约）

# M0 SubmitResult.error_code → HTTP 码（双盲审 P0：原引用未定义的 _CODE_STATUS 致拒绝提交 500）
_CODE_STATUS = {
    "SYNC_ALREADY_RUNNING": 409,
    "SYNC_SID_INVALID": 400,
    "SYNC_ACTION_INVALID": 400,
    "SYNC_ACTION_SCOPE_INVALID": 400,
    "SYNC_SCOPE_INVALID": 400,
    "SYNC_TARGET_INVALID": 400,
    "SYNC_BACKFILL_RETENTION_CONFLICT": 400,
    "SYNC_CONFIRM_INVALID": 400,
}


def _guard_sync_reentry(lock_key: str | list[str], label: str) -> None:
    """同步提交防重入（用户 2026-12-12 要求）：任务持锁或进度 running ⇒ 409 拒绝重复排队。

    锁键是真相（SyncLock 20s 心跳/60s TTL，进程死自然过期不卡死）；进度键 running 是
    补充（提交到任务拿锁间的 ms 窗口）。多锁键（pool 两路径）任一命中即拒绝。
    """
    r = redis_client()
    keys = [lock_key] if isinstance(lock_key, str) else lock_key
    for key in keys:
        if r.exists(key):
            raise ApiError(409, "SYNC_ALREADY_RUNNING",
                           f"{label} 正在运行，请等待完成（防重入，避免数据混乱）")
        progress_key = key.replace("sync:lock:", "sync:type:", 1)
        data = r.hgetall(progress_key)
        # redis_client() decode_responses=True → 键/值均为 str，按 bytes 比较恒 False（双盲审 A-P1）
        st = data.get("status", data.get(b"status")) if data else None
        if st in ("running", b"running"):
            raise ApiError(409, "SYNC_ALREADY_RUNNING", f"{label} 正在启动，请稍后重试")


def _validate_sid(sid: str) -> None:
    if not _SID_RE.match(sid):
        raise ApiError(400, "SYNC_SID_INVALID",
                       f"同步项 id 非法（须为 snake_case 标识符，≤64 字符）: {sid[:40]!r}")


def _validate_backfill(backfill_from: str | None) -> None:
    if backfill_from is None:
        return
    if not _DATE_RE.match(backfill_from):
        raise ApiError(400, "SYNC_BACKFILL_INVALID",
                       f"backfill_from 须为 YYYYMMDD 八位日期: {backfill_from[:40]!r}")
    try:
        _dt.datetime.strptime(backfill_from, "%Y%m%d")
    except ValueError as e:
        raise ApiError(400, "SYNC_BACKFILL_INVALID", f"backfill_from 非法日期: {e}")


@router.post("/api/sync/jobs")
def submit_job_api(body: dict = Body(...), payload: dict = Depends(require_perm("data_sync"))):
    """提交同步作业（零评估，委托层3 M0）。V2：action 契约 + 两段提交 confirm_token。"""
    from src.scheduler.submit import submit_job
    result = submit_job(body)
    if not result.ok:
        raise ApiError(_CODE_STATUS.get(result.error_code or "", 400),
                       result.error_code or "SYNC_BAD_REQUEST", result.detail or "提交失败")
    # 回显解析后的真实 sid（V1 回显未解析的 'auto' 是 bug）；confirm_token 由 M2 落 awaiting_input 后
    # 经进度返回——此处仅在入队即带 token（未来扩展）时透传。
    return {"status": "submitted", "job_id": result.job_id, "sid": result.sid,
            "action": body.get("action"),
            "progress": f"sync:job:{result.job_id}"}


@router.get("/api/sync/jobs/{job_id}/progress")
def job_progress_api(job_id: str, payload: dict = Depends(require_perm("read"))):
    """查作业进度（V2：job_id 唯一路由；单一源 sync:job:{job_id} + stale 判活 + reconcile_stale）。"""
    r = redis_client()
    _INT = {"done", "total", "pct", "rows_pulled", "rows_saved", "expected_days",
            "actual_days", "failed_dates_count", "api_calls", "rows", "checkpoint_generation"}
    if job_id:
        data = r.hgetall(job_key(job_id))
        if data:
            out = {}
            for k, v in data.items():
                ks = k.decode() if isinstance(k, bytes) else k
                vs = v.decode() if isinstance(v, bytes) else v
                out[ks] = int(vs) if ks in _INT and str(vs).lstrip("-").isdigit() else vs
            # §2.2 契约：awaiting_input 时把 plan_json 解析为 plan 对象返回，供前端展示
            # 成本摘要（strategy/api_calls/rows/reason），让"采纳执行"的二次授权有据可依。
            pj = out.get("plan_json")
            if pj:
                import json as _json
                try:
                    out["plan"] = _json.loads(pj)
                except (ValueError, TypeError):
                    pass
            # 生命周期真源判活（单一决策源，与 submit 重入/guard 同源）：
            #   running 但作业存活锁消失 → stale；queued 超时未领取 → stale；
            #   其余原样（含 terminal）。awaiting_input 非终态，不受存活锁影响。
            live = bool(r.exists(live_lock_key(job_id)))
            age = queued_age_s(out.get("queued_at"))
            eff = effective_status(out.get("status"), live, age)
            if eff != out.get("status"):
                out["status"] = eff
                out["stale_reason"] = ("任务已中断（存活锁释放/排队超时）" if eff == "stale"
                                        else out.get("stale_reason", ""))
            # reconcile_stale：判为 stale 时显式转终态（cancelled）+ 清 ck + 围栏。
            # 终态单调：仅当存储态仍是非终态（running/queued）才落 CANCELLED——
            # 防 M2 刚写 success/cancel 而存活锁释放的竞态被误判 stale 覆盖终态（P2-3）。
            if out["status"] == "stale":
                from src.data_platform.job_lifecycle import reconcile_stale, can_transition
                raw = data.get(b"status", data.get("status"))
                raw = raw.decode() if isinstance(raw, bytes) else raw
                terminal = reconcile_stale("stale", gen=out.get("checkpoint_generation"))
                if terminal and can_transition(raw, terminal):
                    out["status"] = terminal
                    r.hset(job_key(job_id), mapping={"status": terminal,
                           "note": out.get("stale_reason", "任务中断已转终态")})
                    # 清 checkpoint（绑 job_id+gen）
                    from src.data_platform.job_lifecycle import checkpoint_key_v2
                    ck = checkpoint_key_v2(job_id, out.get("checkpoint_generation", 0))
                    r.delete(ck)
                elif terminal:
                    # 已被写终态（success/cancel 竞态）——以存储态为准，不误报 stale。
                    out["status"] = raw or terminal
                    out.pop("stale_reason", None)
            return out
        from src.scheduler.app import app as celery_app
        res = celery_app.AsyncResult(job_id)
        if res.state == "SUCCESS":
            d = res.result or {}
            return {"status": d.get("status", "success"), **{k: d[k] for k in
                    ("strategy", "reason", "rows_pulled", "rows_saved", "error", "note") if k in d}}
        if res.state in ("PENDING", "STARTED", "RETRY"):
            return {"status": "running"}
        if res.state == "FAILURE":
            return {"status": "error", "error": str(res.result)[:120]}
    return {"status": "idle"}


@router.post("/api/sync/jobs/{job_id}/cancel")
def cancel_job_api(job_id: str, body: dict = Body(default={}),
                   payload: dict = Depends(require_perm("data_sync"))):
    """协作式取消（V2：job_id 唯一路由，body 不再需要 job_id）。终态单调不可翻转。"""
    r = redis_client()
    key = job_key(job_id)
    data = r.hgetall(key)
    # redis_client() decode_responses=True → str（双盲审 A-P1）
    st = data.get("status", data.get(b"status")) if data else None
    if is_terminal(st):
        return {"status": "already_done"}
    # 取消即终态：cancel_requested 给运行中的任务在安全点退出；
    # 同时写 status=cancelled，使 M0 重入守卫立刻放行（根治取消后永久 409）。
    r.hset(key, mapping={"cancel_requested": 1, "status": CANCELLED, "note": "用户取消"})
    r.expire(key, 9000)
    job_sid = data.get("sid", data.get(b"sid", "")) if data else ""
    job_sid = job_sid.decode() if isinstance(job_sid, bytes) else job_sid
    audit_log(payload["username"], "cancel_job", f"{job_sid}:{job_id}")
    return {"status": CANCELLED, "job_id": job_id}


@router.patch("/api/data-source/{code}/rate-policy")
def update_rate_policy(code: str, body: dict = Body(...),
                       payload: dict = Depends(require_perm("data_sync"))):
    """改数据源限流配置（rate_limits/pacer 两键，合并不覆盖其他 params 键）。

    身份=code（ds-*，迁移 0192 后 data_source 主键无 id 列）。
    """
    from src.data_platform.sync_constraints import load_source_params, merge_source_params
    if load_source_params(code) is None:
        raise ApiError(400, "SYNC_SID_INVALID", f"无此数据源 code={code}")
    params = merge_source_params(code, body)
    audit_log(payload["username"], "rate_policy", f"data_source:{code}")
    return {"ok": True, "params": params}


@router.get("/api/sync/config")
def list_sync_config(payload: dict = Depends(require_perm("read"))):
    with get_conn() as conn:
        cur = conn.execute("SELECT id, name, tushare_api, pg_table, sync_mode, schedule, trade_day_filter, enabled, last_sync_date, last_sync_ts, last_sync_count, last_status, description, provider, supports_backfill, retention, retention_days FROM sync_config ORDER BY id")
        rows = cur.fetchall()
    # V2-5：完整性聚合按 sid（快照现有 sid 列，每数据集各自完整度；修"同 freq 共享"bug）
    from src.data_platform.integrity_freq_map import SYNC_ID_TO_FREQ
    from src.data_platform.integrity_snapshot import aggregate_for_sync_ids
    from src.web_api.routes.risk import _is_stale   # V2-5：stale 判定复用 risk 层4纯函数（原 import 本批误删，复审 P0 修回）
    freq_ids: dict[str, list[str]] = {}
    for sid0, f0 in SYNC_ID_TO_FREQ.items():
        if f0:
            freq_ids.setdefault(f0, []).append(sid0)
    agg = aggregate_for_sync_ids(freq_ids)   # {sid: integrity|None}
    def _integrity_of(sid0: str):
        a = agg.get(sid0)
        if not a:
            return None
        return {**a, "stale": _is_stale(SYNC_ID_TO_FREQ.get(sid0) or "1D", a.get("scanned_at"))}
    return [{"id": r[0], "name": r[1], "tushare_api": r[2], "pg_table": r[3], "sync_mode": r[4], "schedule": r[5], "trade_day_filter": r[6], "enabled": r[7], "last_sync_date": r[8], "last_sync_ts": str(r[9]) if r[9] else None, "last_sync_count": r[10], "last_status": r[11], "description": r[12], "provider": r[13], "integrity": _integrity_of(r[0]),
            # 批 99：能力真源（项层）——supports_backfill=该 handler 是否消费 backfill_from。
            # 前端回补表单的门由 sync_mode 改判本键（sync_mode 是形态标签、不参与分派）。
            # 批 108·步 3（裁定 H）：`start_floor` 一列三义已拆 ⇒ 本端点改出 `retention`
            # （保留策略下界，YYYYMMDD；NULL=未声明不设下限）。列本身留下版 DROP，
            # 本版起**零读点**（API 是那唯一的读点）。
            # 批 129：data_type 列已随 0158 contract DROP（批 127 Z4 起零读点）。
            "supports_backfill": bool(r[14]),
            "retention": r[15].strftime("%Y%m%d") if r[15] else None,
            # 批 158：滚动保留窗（天，NULL=不裁；与 retention 起点地板正交）
            "retention_days": r[16]}
            for r in rows]


def _validate_provider(sid: str, provider: str):
    """provider 白名单两层校验（26 号收尾批 C，盲审 A-P1/B-P1）：
    provider ∈ _ADAPTERS 且 sid ∈ capabilities[provider]——capabilities 是 sync_id 集合非 provider 名；
    joinquant/ricequant 空集 → 只能选 tushare，stub 不会崩。
    """
    from src.data_platform.adapters.base import _ADAPTERS
    cls = _ADAPTERS.get(provider)
    if not cls:
        raise ApiError(400, "SYNC_PROVIDER_INVALID", f"provider {provider} 未注册")
    if sid not in cls.capabilities:
        raise ApiError(400, "SYNC_PROVIDER_NO_CAPABILITY", f"provider {provider} 不提供同步项 {sid}")


@router.post("/api/sync/config")
def create_sync_configs_api(body: dict, payload: dict = Depends(require_perm("data_sync"))):
    """批166：批量接入同步任务（SQL 下沉 data_platform.data_source.create_sync_configs）。"""
    provider = body.get("provider") or ""
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        raise ApiError(400, "SYNC_CREATE_IDS_INVALID", "items 须为非空数组")
    try:
        result = create_sync_configs(provider, items)
    except ValueError as e:
        msg = str(e)
        code = "SYNC_PROVIDER_UNKNOWN" if msg.startswith("unknown provider") else "SYNC_CAP_NOT_SUPPORTED"
        raise ApiError(400, code, msg)
    audit_log(payload["username"], "create_sync_config", f"{provider}:{result['created']}")
    return {"ok": True, **result}


@router.delete("/api/sync/config")
def delete_sync_configs_api(body: dict, payload: dict = Depends(require_perm("data_sync"))):
    """批166：批量移出同步管理（SQL 下沉 data_platform.data_source.delete_sync_configs）。"""
    provider = body.get("provider") or ""
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids or not all(isinstance(x, str) for x in ids):
        raise ApiError(400, "SYNC_CREATE_IDS_INVALID", "ids 须为非空字符串数组")
    result = delete_sync_configs(provider, ids)
    audit_log(payload["username"], "delete_sync_config", f"{provider}:{result['deleted']}")
    return {"ok": True, **result}


@router.post("/api/sync/config/{sid}")
def update_sync_config_api(sid: str, body: dict, payload: dict = Depends(require_perm("data_sync"))):
    """部分更新同步配置（26 号收尾批 C：条件 SET，旧调用不带 provider 不覆写 NULL；provider 白名单）。"""
    allowed = {"schedule", "enabled", "trade_day_filter", "provider", "retention_days"}
    # 盲审 P1（A/B 同撞）：retention_days 入口闸——负数/0 会把 cutoff 推到未来=该 source 全量删除
    # 的量产按钮；字符串则 psycopg 500。钳 1..3650（与前端 el-input-number 同界）。
    if "retention_days" in body and body["retention_days"] is not None:
        v = body["retention_days"]
        if not isinstance(v, int) or not (1 <= v <= 3650):
            raise ApiError(400, "SYNC_RETENTION_DAYS_INVALID",
                           f"retention_days 须为 1..3650 的整数（天）：{v!r}")
    updates = {k: body[k] for k in allowed if k in body}
    if not updates:
        return {"ok": True}
    if "provider" in updates:
        _validate_provider(sid, updates["provider"])
    sets = ", ".join(f"{k}=%s" for k in updates)
    with get_conn() as conn:
        conn.execute(f"UPDATE sync_config SET {sets} WHERE id=%s", list(updates.values()) + [sid])
        conn.commit()
    audit_log(payload["username"], "update_sync_config", sid)
    return {"ok": True}


@router.post("/api/sync/pool-data/trigger")
def trigger_pool_data_api(full: bool = False, pool_id: str | None = None,
                          payload: dict = Depends(require_perm("data_sync"))):
    """手动触发池内深度数据同步（beat 300s 也自动跑）。

    full=true 全量校准（无视游标窗口）——定期跑防上游改历史漏数据。
    pool_id=单池定向回补（批16 bug4：前端曾传 pool_id 被忽略——语义错位为全池；
    且 URL 打到不存在的 /sync/pool-data 裸路径=404。现端点收 pool_id 查该池标的
    传 symbols 定向，celery 任务本就支持（scheduler/tasks.py:599））。
    注：pools.id/pool_symbols.pool_id 是 TEXT（迁移 0018）——盲审B-P0 实测 int 注解
    双死路（文本 ID→422 / 数字串→PG text=int 500），必须 str。
    """
    _guard_sync_reentry(["sync:lock:pool_data", "sync:lock:pool_data_exec"], "池数据同步")
    from src.scheduler.tasks import pool_data_sync_task
    symbols = None
    if pool_id is not None:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT symbol FROM pool_symbols WHERE pool_id=%s", (pool_id,)).fetchall()
        # 批 131：pool_symbols 存 **vt 形态**（600000.SHSE），而 pool 同步契约收 **ts_code**
        # （run_pool_sync 的日常轮走 _get_pool_ts_codes 已是 ts）——此处原样下发是本 bug 的唯一
        # 生产入口（prod 实证：saved=0 / 「指定数据不存在」）。
        from src.data_platform.schema import vt_to_ts
        symbols = [vt_to_ts(r[0]) for r in rows]
        if not symbols:
            raise ApiError(400, "POOL_EMPTY", f"池 {pool_id} 无标的，无可回补")
    task = pool_data_sync_task.delay(full=full, symbols=symbols)
    audit_log(payload["username"], "trigger_pool_data",
              f"pool={pool_id}" if pool_id is not None else ("full" if full else ""))
    return {"status": "submitted", "task_id": task.id, "full": full, "pool_id": pool_id}


@router.get("/api/sync/pool-data/progress")
def pool_data_progress_api(payload: dict = Depends(require_perm("read"))):
    """池深度数据同步进度——读 sync_log 最新一轮。

    2026-08-20 修正：原读 Valkey sync:pool:minute（池分钟同步的键，pool_data 从不写）→ 恒 idle。
    pool_data 结果落 sync_log（sync_id='pool_data'），rows_pulled 列存标的数。
    批 83b 收编补充：定时轮经 `engine.sync()` 统一留痕 → 错误文本落 **failed_dates**、
    error 列为空（通用口径）；手动定向回补仍经 `pool_data.log_round()` 落 error 列（原口径）。
    故两列取或——否则收编后失败原因在前端静默消失（可观测性回归）。
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT ts, rows_pulled, rows_saved, status, error, failed_dates FROM sync_log "
            "WHERE sync_id='pool_data' ORDER BY ts DESC LIMIT 1")
        r = cur.fetchone()
    if not r:
        return {"status": "idle", "reason": "无同步记录"}
    return {"status": r[3], "symbols": r[1], "saved": r[2],
            "error": r[4] or r[5] or "", "ts": str(r[0]) if r[0] else None}


@router.post("/api/sync/adj-factor-backfill")
def adj_factor_backfill_api(start_date: str | None = None, end_date: str | None = None,
                            payload: dict = Depends(require_perm("data_sync"))):
    """复权因子回填（A/B-F1：bar_1D 历史全 NULL）。Tushare 积分到账后手动触发一次即可。

    降级安全：积分未到账时任务返回 degraded（不抛异常不崩），到账后重新触发续填。
    """
    _guard_sync_reentry("sync:lock:adj-factor", "复权因子回填")
    from src.scheduler.tasks import adj_factor_backfill_task
    task = adj_factor_backfill_task.delay(start_date, end_date)
    audit_log(payload["username"], "adj_factor_backfill", f"{start_date or '全历史'}~{end_date or '今'}")
    return {"status": "submitted", "task_id": task.id, "progress": "sync:adj-factor"}


@router.get("/api/sync/adj-factor-backfill/progress")
def adj_factor_backfill_progress_api(payload: dict = Depends(require_perm("read"))):
    """复权因子回填进度（Valkey sync:adj-factor hash；status=degraded 表示积分未到账降级）。"""
    r = redis_client()
    data = r.hgetall("sync:adj-factor")
    out = {}
    for k, v in data.items():
        ks = k.decode() if isinstance(k, bytes) else k
        vs = v.decode() if isinstance(v, bytes) else v
        out[ks] = int(vs) if ks in ("done", "total", "pct") and vs.lstrip("-").isdigit() else vs
    return out or {"status": "idle"}


@router.get("/api/sync/symbols/{sid}")
def list_symbols_api(sid: str, q: str = "", page: int = 1, size: int = 9999,
                     payload: dict = Depends(require_perm("read"))):
    from src.data_sync.engine import list_symbols
    # 批27-10：page/size 下限钳制——负值致负 OFFSET 直接 PG 500
    return list_symbols(sid, q=q, page=max(1, page), size=max(1, min(size, 9999)))


@router.delete("/api/sync/symbol/{sid}/{ts_code}")
def delete_symbol_api(sid: str, ts_code: str,
                      payload: dict = Depends(require_perm("data_sync"))):
    _validate_sid(sid)
    from src.data_sync.engine import delete_symbol
    result = delete_symbol(sid, ts_code)
    audit_log(payload["username"], "delete_symbol", f"{sid}:{ts_code}")
    return result


@router.delete("/api/sync/data/{sid}")
def delete_sync_data_api(sid: str, payload: dict = Depends(require_perm("data_sync"))):
    with get_conn() as conn:
        cur = conn.execute("SELECT pg_table FROM sync_config WHERE id=%s", (sid,))
        r = cur.fetchone()
    if r and r[0]:
        # 批27-30：标识符白名单校验（存量含 bar_1D 大写——正则须含大写，全局检视 A-P2：DB 行被
        # 污染时 f-string 标识符=注入面；不符跳过 DELETE 但继续游标重置——对齐既有 try/except 容错风格）
        import re as _re
        if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", r[0]):
            logger.warning("sync_config.pg_table 非法标识符（跳过 DELETE 防注入）: %r", r[0])
        else:
            with get_conn() as conn:
                conn.execute(f'DELETE FROM "{r[0]}"')
                conn.execute("UPDATE sync_config SET last_sync_date=NULL, last_sync_ts=NULL, last_sync_count=0, last_status='idle' WHERE id=%s", (sid,))
                conn.commit()
    audit_log(payload["username"], "delete_sync_data", sid)
    return {"ok": True}


@router.post("/api/sync/delete-by-sync-item/{sid}")
def delete_by_sync_item_api(sid: str, payload: dict = Depends(require_perm("data_sync"))):
    """切换 provider 重建原语：删该同步项所有标的 + 重置游标（26 号收尾批 C）。"""
    from src.data_sync.engine import delete_by_sync_item
    r = delete_by_sync_item(sid)
    audit_log(payload["username"], "delete_by_sync_item", sid)
    return r


@router.post("/api/sync/switch-provider/{sid}")
def switch_provider_api(sid: str, body: dict = Body(default={}),
                        payload: dict = Depends(require_perm("data_sync"))):
    """批27-23：切换 provider 原子化——事务内 改 provider + 删旧数据 一次 commit。

    原前端三步链（①删→②改→③重建）两种中间态均不可接受：②失败=旧数据已丢未切换；
    倒置则=新配置+旧源历史混合（多源"一致地错"教训）。重建仍由前端独立调 /sync/all
    （幂等可重试，失败不产生配置错位）。"""
    from src.data_sync.engine import delete_by_sync_item
    provider = str(body.get("provider", "")).strip()
    _validate_provider(sid, provider)
    with get_conn() as conn:
        r = delete_by_sync_item(sid, conn=conn)   # 事务归本端点
        if r.get("status") != "success":
            conn.rollback()
            raise ApiError(500, "SWITCH_DELETE_FAILED", r.get("error", "旧数据删除失败，已回滚未切换"))
        conn.execute("UPDATE sync_config SET provider=%s WHERE id=%s", (provider, sid))
        conn.commit()
    audit_log(payload["username"], "switch_provider", sid, f"→ {provider}, deleted={r.get('deleted')}")
    return r


@router.get("/api/sync/log")
def get_sync_logs_api(payload: dict = Depends(require_perm("read"))):
    with get_conn() as conn:
        # 列名对齐写入侧（engine._log）：start_date/end_date/rows_pulled/rows_saved——
        # 原查询写成 start/end（PG 保留字+列不存在）→ 端点自出生即 500，2026-08-18 生产验证顺带发现
        # 批16 bug2：补 failed_dates/expected_days/actual_days——表里有列且前端渲染已写好，
        # 纯 SELECT 漏列致「交易日/缺口」两列恒 '-'（盲审 B 实测 115/1446 行有值=日线类）
        cur = conn.execute(
            "SELECT id, sync_id, mode, start_date, end_date, rows_pulled, rows_saved, "
            "duration_ms, status, ts, expected_days, actual_days, failed_dates, error "
            "FROM sync_log ORDER BY ts DESC LIMIT 100")
        rows = cur.fetchall()
    return [{"id": r[0], "sync_id": r[1], "mode": r[2],
             "start": str(r[3]) if r[3] else None, "end": str(r[4]) if r[4] else None,
             "rows_pulled": r[5], "rows_saved": r[6], "duration_ms": r[7],
             "status": r[8], "ts": str(r[9]) if r[9] else None,
             # 批 158 步4盲审（B-P2-7）：pruned 行删除量注记在 error 列——不选出则 Web 看不到删了多少
             "note": r[13] or "",
             "expected_days": r[10], "actual_days": r[11],
             "failed_dates": r[12] if r[12] else None} for r in rows]


# --- 数据源用量监控（A4 #36）---

@router.get("/api/data-source-usage")
def data_source_usage_api(payload: dict = Depends(require_perm("read"))):
    """数据源调用量监控：by provider 今日聚合 + 7 天趋势。"""
    with get_conn() as conn:
        try:
            cur = conn.execute("""
                SELECT provider,
                    coalesce(sum(calls), 0) as calls,
                    count(*) as records,
                    sum(case when success then 0 else 1 end) as failures,
                    coalesce(round(avg(latency_ms)), 0) as avg_latency
                FROM data_source_usage
                WHERE ts >= date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai'
                GROUP BY provider ORDER BY calls DESC NULLS LAST
            """)
            today = [{"provider": r[0], "calls": r[1], "records": r[2],
                      "failures": r[3], "avg_latency": r[4]} for r in cur.fetchall()]
            cur = conn.execute("""
                SELECT to_char(date_trunc('day', ts AT TIME ZONE 'Asia/Shanghai'), 'YYYYMMDD') as day,
                       provider, coalesce(sum(calls), 0)
                FROM data_source_usage
                WHERE ts >= now() - interval '7 days'
                GROUP BY day, provider ORDER BY day, provider
            """)
            trend = [{"day": r[0], "provider": r[1], "calls": r[2]} for r in cur.fetchall()]
        except Exception as e:
            logger.warning("数据源用量趋势查询失败（显示零用量）: %s", e)   # 批27-21：不再静默——排障可辨"查询失败"与"真零用量"
            return {"today": [], "trend": []}
    return {"today": today, "trend": trend}

