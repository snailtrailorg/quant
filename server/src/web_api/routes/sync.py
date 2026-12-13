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

logger = logging.getLogger("web_api")

router = APIRouter(tags=["sync"])

# 健壮性测试（2026-10-11）立的入口闸：sid/日期是 DB 键与窗口下界，只收合法形态。
_SID_RE = _re.compile(r"^[a-z0-9_]{1,64}$")          # sync_config.id 全集形态（snake_case）
_DATE_RE = _re.compile(r"^\d{8}$")                    # YYYYMMDD（引擎契约）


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
        if data and data.get(b"status") == b"running":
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


def _validate_backfill_retention(sid: str, backfill_from: str | None) -> None:
    """批 171d-B（DEF-11）：回补段 ∩ 批 158 滚动裁剪窗 ⇒ 拒绝——防复活已裁数据与 GC 互搏。

    校验在 **trigger API 层**（engine 禁 ApiError 三死路：分层违例/异常吞没/celery 异步
    400 不可达）。cutoff 用 date.today()（GC 侧 PG now() 为 UTC——边角 1 天模糊，接受并注释）。
    retention_days NULL=无裁剪不拦（dev 实查非 NULL 仅 6 crypto 分钟档）。"""
    if backfill_from is None:
        return
    from datetime import date as _d, timedelta as _td
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        row = conn.execute("SELECT retention_days FROM sync_config WHERE id=%s", (sid,)).fetchone()
    rd = row[0] if row else None
    if not rd:
        return
    cutoff = _d.today() - _td(days=int(rd))
    if _dt.datetime.strptime(backfill_from, "%Y%m%d").date() < cutoff:
        raise ApiError(400, "SYNC_BACKFILL_RETENTION_CONFLICT",
                       f"回补起点 {backfill_from} 落在滚动裁剪窗内（retention_days={rd}，"
                       f"cutoff≈{cutoff}）——回补会复活已裁数据与 GC 互斥；"
                       f"如确需深史请调大 retention_days 或临时置 NULL")


@router.get("/api/sync/config")
def list_sync_config(payload: dict = Depends(require_perm("read"))):
    with get_conn() as conn:
        cur = conn.execute("SELECT id, name, tushare_api, pg_table, sync_mode, schedule, trade_day_filter, enabled, last_sync_date, last_sync_ts, last_sync_count, last_status, description, provider, supports_backfill, retention, retention_days FROM sync_config ORDER BY id")
        rows = cur.fetchall()
    # 批205：完整性聚合（freq→sync_id 显式映射，一次查询零 N+1；未登记=不显示）
    from src.data_platform.integrity_freq_map import SYNC_ID_TO_FREQ
    from src.data_platform.integrity_snapshot import aggregate_for_sync_ids
    from src.web_api.routes.risk import _is_stale
    freq_ids: dict[str, list[str]] = {}
    for sid0, f0 in SYNC_ID_TO_FREQ.items():
        if f0:
            freq_ids.setdefault(f0, []).append(sid0)
    agg = aggregate_for_sync_ids(freq_ids)   # {freq: integrity|None}
    def _integrity_of(sid0: str):
        f0 = SYNC_ID_TO_FREQ.get(sid0)
        a = agg.get(f0) if f0 else None
        if not a:
            return None
        return {**a, "stale": _is_stale(f0, a.get("scanned_at"))}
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


@router.post("/api/sync/trigger/{sid}")
def trigger_sync_api(sid: str, backfill_from: str | None = None, payload: dict = Depends(require_perm("data_sync"))):
    """异步触发类型级同步：提交 Celery 后台任务，立即返回 task_id（不阻塞 HTTP）。"""
    _validate_sid(sid)            # D-1 配套：入口 4xx 预检（此前任意 sid 200，校验延后 worker）
    _validate_backfill(backfill_from)   # D-2：非法日期此前静默成功（abc 落 start 列）
    _validate_backfill_retention(sid, backfill_from)   # 批 171d-B DEF-11：裁剪窗互斥
    _guard_sync_reentry(f"sync:lock:{sid}", sid)       # 防重入：类型级同步
    if sid == "bar_retention_sweep":
        # 批 158：清道夫手动通道（窗口收紧即清——Web 改小后即刻触发按新窗多删）
        from src.scheduler.tasks import bar_retention_sweep
        task = bar_retention_sweep.delay()
        audit_log(payload["username"], "trigger_sync", sid)
        return {"status": "submitted", "task_id": task.id}
    from src.scheduler.tasks import _CRYPTO_INTRADAY_SIDS, sync_via_celery, sync_via_celery_crypto
    # 批 157：crypto 盘中档走宽时限变体（时限注册级约束 ⇒ 变体任务承接；sid 集单源 tasks.py）
    if sid in _CRYPTO_INTRADAY_SIDS:
        task = sync_via_celery_crypto.delay(sid, backfill_from)
    else:
        task = sync_via_celery.delay(sid, backfill_from)
    audit_log(payload["username"], "trigger_sync", sid)
    return {"status": "submitted", "task_id": task.id}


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


@router.get("/api/sync/trigger/{sid}/progress")
def trigger_progress_api(sid: str, task_id: str | None = None,
                         payload: dict = Depends(require_perm("read"))):
    """查类型级同步进度（Valkey sync:type:{sid}，无则 Celery AsyncResult 兜底）。"""
    r = redis_client()
    data = r.hgetall(f"sync:type:{sid}")
    _INT_FIELDS = {"done", "total", "pct", "rows_pulled", "rows_saved",
                   "expected_days", "actual_days", "failed_dates_count"}
    if data:
        out = {}
        for k, v in data.items():
            ks = k.decode() if isinstance(k, bytes) else k
            vs = v.decode() if isinstance(v, bytes) else v
            out[ks] = int(vs) if ks in _INT_FIELDS and vs.lstrip("-").isdigit() else vs
        # 批 157：活性判活读 SyncLock 锁键（20s 心跳续期/60s TTL，与源速解耦）——
        # running 但锁已不存在 = 死残留（SIGKILL/撞锁/worker 亡后 Valkey 键 TTL 1h 内的假象）。
        if out.get("status") == "running" and not r.exists(f"sync:lock:{sid}"):
            out["status"] = "stale"
            out["stale_reason"] = "锁已释放但进度键未收尾（任务被杀/中断）——以 sync_log 与 journal 为准"
        return out
    # 兜底：查 Celery AsyncResult（hash 过期/worker 重启时）
    if task_id:
        from src.scheduler.app import app as celery_app
        res = celery_app.AsyncResult(task_id)
        if res.state == "SUCCESS":
            d = res.result or {}
            # 批 171d-A：截断反馈透传跳③（AsyncResult 兜底——hash 过期窗口 FE 走此分支）。
            _extra = {}
            if d.get("next_from"):
                _extra["next_from"] = d["next_from"]
            if d.get("clamped"):
                _extra["clamped"] = d["clamped"]
            return {"status": d.get("status", "success"),
                    "rows_pulled": d.get("rows_pulled", 0),
                    "rows_saved": d.get("rows_saved", 0),
                    "expected_days": d.get("expected_days") or 0,
                    "actual_days": d.get("actual_days") or 0,
                    "failed_dates_count": len(d.get("failed_dates") or []),
                    **_extra}
        if res.state in ("PENDING", "STARTED", "RETRY"):
            return {"status": "running"}
        if res.state == "FAILURE":
            return {"status": "error", "error": str(res.result)[:120]}
    return {"status": "idle"}


# --- per-symbol 同步端点（2026-08-04 端点误删恢复，基于 engine 现有函数重建） ---

@router.get("/api/sync/symbols/{sid}")
def list_symbols_api(sid: str, q: str = "", page: int = 1, size: int = 9999,
                     payload: dict = Depends(require_perm("read"))):
    from src.data_sync.engine import list_symbols
    # 批27-10：page/size 下限钳制——负值致负 OFFSET 直接 PG 500
    return list_symbols(sid, q=q, page=max(1, page), size=max(1, min(size, 9999)))


@router.post("/api/sync/batch-repair/{sid}")
def batch_repair_api(sid: str, body: dict = Body(...),
                     payload: dict = Depends(require_perm("data_sync"))):
    """批量逐标的回补（Celery 后台+流控，替代前端 50 个同步串行）。返回 task_id 供轮询。"""
    _validate_sid(sid)
    symbols = body.get("symbols") or []
    if not isinstance(symbols, list) or not symbols:
        raise ApiError(400, "SYNC_BATCH_EMPTY", "symbols 须为非空标的列表")
    # 单元素去空/去 NUL/限长（防超长串撑爆 Celery 消息），上限 10000 防滥用
    symbols = [str(x).replace("\x00", "").strip()[:128] for x in symbols][:10000]
    symbols = [x for x in symbols if x]
    if not symbols:
        raise ApiError(400, "SYNC_BATCH_EMPTY", "symbols 无有效标的")
    _guard_sync_reentry(f"sync:lock:{sid}", sid)
    from src.scheduler.tasks import batch_repair_symbols
    task = batch_repair_symbols.delay(sid, symbols)
    audit_log(payload["username"], "batch_repair", f"{sid}:{len(symbols)} symbols")
    return {"status": "submitted", "task_id": task.id, "n_symbols": len(symbols)}


@router.post("/api/sync/symbol/{sid}/{ts_code}")
def sync_symbol_api(sid: str, ts_code: str, body: dict = Body(default={}),
                    payload: dict = Depends(require_perm("data_sync"))):
    _validate_sid(sid)
    ts_code = ts_code.replace("\x00", "")   # 引擎键无 NUL 形态；防下游/审计炸
    from src.data_sync.engine import sync_symbol
    mode = body.get("mode", "auto") if body else "auto"
    _guard_sync_reentry(f"sync:lock:symbol:{sid}:{ts_code}", f"{sid}:{ts_code}")
    result = sync_symbol(sid, ts_code, mode=mode)
    audit_log(payload["username"], "sync_symbol", f"{sid}:{ts_code}")
    return result


@router.post("/api/sync/symbol/{sid}/{ts_code}/backfill")
def backfill_symbol_api(sid: str, ts_code: str, body: dict = Body(...),
                        payload: dict = Depends(require_perm("data_sync"))):
    _validate_sid(sid)
    for d in (body.get("start", ""), body.get("end", "")):
        if d:
            _validate_backfill(d if len(d) == 8 else d.replace("-", ""))
    # 批 171d-B DEF-11：per-symbol 回补旁路同险（crypto 分钟档 retention_days 实存）——起点同校验。
    _validate_backfill_retention(sid, body.get("start", "").replace("-", "") or None)
    from src.data_sync.engine import backfill_symbol
    result = backfill_symbol(sid, ts_code, body.get("start", ""), body.get("end", ""))
    audit_log(payload["username"], "backfill_symbol", f"{sid}:{ts_code}:{body.get('start')}~{body.get('end')}")
    return result


@router.delete("/api/sync/symbol/{sid}/{ts_code}")
def delete_symbol_api(sid: str, ts_code: str,
                      payload: dict = Depends(require_perm("data_sync"))):
    _validate_sid(sid)
    from src.data_sync.engine import delete_symbol
    result = delete_symbol(sid, ts_code)
    audit_log(payload["username"], "delete_symbol", f"{sid}:{ts_code}")
    return result


@router.post("/api/sync/all/{sid}")
def sync_all_api(sid: str, payload: dict = Depends(require_perm("data_sync"))):
    """提交全市场全量重建（Celery 后台，返回 task_id）。"""
    _guard_sync_reentry(f"sync:lock:{sid}", sid)       # 防重入：与类型级/批量互斥
    from src.scheduler.tasks import sync_all_symbols
    task = sync_all_symbols.delay(sid)
    audit_log(payload["username"], "sync_all", sid)
    return {"task_id": task.id}


@router.get("/api/sync/all/{sid}/progress")
def sync_all_progress_api(sid: str, task_id: str | None = None,
                           payload: dict = Depends(require_perm("read"))):
    """查全量重建进度（Valkey sync:progress:{sid}，无则 Celery AsyncResult 兜底）。"""
    r = redis_client()
    data = r.hgetall(f"sync:progress:{sid}")
    _INT_FIELDS = {"done", "total", "pct", "ok", "saved", "failed_count"}
    if data:
        out = {}
        for k, v in data.items():
            ks = k.decode() if isinstance(k, bytes) else k
            vs = v.decode() if isinstance(v, bytes) else v
            out[ks] = int(vs) if ks in _INT_FIELDS and vs.lstrip("-").isdigit() else vs
        return out
    if task_id:
        from src.scheduler.app import app as celery_app
        res = celery_app.AsyncResult(task_id)
        if res.state == "SUCCESS":
            d = res.result or {}
            return {"status": d.get("status", "success"),
                    "ok": d.get("ok", 0), "total": d.get("total", 0),
                    "saved": d.get("saved", 0), "failed_count": d.get("failed_count", 0)}
        if res.state in ("PENDING", "STARTED", "RETRY"):
            return {"status": "running"}
        if res.state == "FAILURE":
            return {"status": "error", "error": str(res.result)[:120]}
    return {"status": "idle"}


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


@router.get("/api/sync/repair-advice/{sid}")
def repair_advice_api(sid: str,
                      payload: dict = Depends(require_perm("data_sync"))):
    """数据集级策略建议（方案§5.1，层4编排）：从真源现算画像→同一选择器→建议。

    画像构造器不读 sync_gap（派生视图禁读闸）；缺口段由完整性计算链 first/last/expected
    + engine 日历函数现算。返回 {strategy, reason, api_calls, rows, affected_symbols, profile}。
    """
    _validate_sid(sid)
    from src.data_platform.integrity_freq_map import freq_of
    from src.data_platform.gap_profile import (RawGap, profile_gaps,
                                                select_repair_strategy, budget_exceeded)
    freq = freq_of(sid)
    if freq is None:
        return {"strategy": "不补", "reason": "该数据类别不纳入完整性缺口计算",
                "affected_symbols": []}
    from src.web_api.routes.risk import _compute_integrity
    result = _compute_integrity(freq)
    if result.get("error"):
        return {"strategy": "不补", "reason": f"完整性计算失败：{result['error']}",
                "affected_symbols": []}
    # 从 _compute_integrity 已算结果构造粗粒度缺口（pct<100 标的，first~last 一段，
    # 缺口行数=expected−local_count）——不在 HTTP 请求里再跑批量缺口 SQL（prod 必超时）。
    # 精确日期段在用户点"修复"时由 gaps 端点单标的现算；选择器只需画像规模/跨度。
    gaps: list[RawGap] = []
    for it in result["items"]:
        if float(it.get("pct") or 0) >= 100 or not it.get("first") or not it.get("last"):
            continue
        gaps.append(RawGap(
            symbol=it["symbol"],
            start=str(it["first"])[:10].replace("-", ""),
            end=str(it["last"])[:10].replace("-", ""),
            trading_days=max(1, int(it["expected"]) - int(it["local_count"])),
            in_source_range=True, policy_discard=False, early_gap=False))
    profile = profile_gaps(gaps)
    if profile is None:
        return {"strategy": "不补", "reason": "无 open 缺口（真源现算）", "affected_symbols": []}
    from dataclasses import asdict
    from src.data_sync.lazy_repair import read_threshold
    th = read_threshold()
    plan = select_repair_strategy(profile, th)
    all_starts = sorted(g.start for g in gaps)
    return {"strategy": plan.strategy, "reason": plan.reason,
            "api_calls": plan.api_calls, "rows": plan.rows,
            "affected_symbols": sorted({g.symbol for g in gaps}),
            "backfill_from": all_starts[0] if all_starts else None,  # 真实缺口起点（非推算）
            "profile": asdict(profile), "budget_exceeded": budget_exceeded(plan, th)}
