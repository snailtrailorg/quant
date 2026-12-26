"""执行意图持久化（层1，仅 SQL）——批237。

0232 已建 exec_intent 表；本模块提供幂等写入/状态机/查询/指标，供
strategy_framework.execution_gateway 与 strategy_runner.exec_planner 调用。
get_conn 必须函数内 import（测试打桩约定，见 paper_trade.py 头注）。
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from contextlib import contextmanager

from src.data_platform.order_states import ORDER_FINAL_STATES

logger = logging.getLogger("exec_intent")

STATUS_TERMINAL = frozenset({"done", "expired", "cancelled", "failed"})
STATUS_ALL = frozenset({"pending", "executing"}) | STATUS_TERMINAL
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"pending", "executing", "done", "expired", "cancelled", "failed"}),
    "executing": frozenset({"executing", "done", "expired", "cancelled", "failed"}),
}
EXPIRE_REASONS = frozenset({
    "window_missed", "suspended", "no_price", "no_volume_or_sellable",
    "risk_rejected", "limit_lock", "no_session",
})

_COLS = (
    "id, intent_key, task_id, strategy_id, symbol, market, source, knowledge_ts, "
    "event_ts, signal_ts, trigger_on, seq, action, volume_explicit, volume_type, "
    "volume, volume_pct, planned_volume, price_type, order_validity, reason, "
    "exec_policy, execute_after, execute_by, vwap_minutes, status, filled_volume, "
    "avg_fill_price, expire_reason, created_at, updated_at, place_attempted_at, stop_reason"
)
_INSERT_COLS = (
    "intent_key, task_id, strategy_id, symbol, market, source, knowledge_ts, "
    "event_ts, signal_ts, trigger_on, seq, action, volume_explicit, volume_type, "
    "volume, volume_pct, planned_volume, price_type, order_validity, reason, "
    "exec_policy, execute_after, execute_by, vwap_minutes, status"
)


def _iso_utc(dt: datetime | str | None) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def make_intent_key(task_id: int, source: str, event_ts: str, action: str, seq: int) -> str:
    """批235 §3.3 幂等键公式；seq 须为 DB 持久计数（重启不归零）。"""
    return hashlib.sha256(
        f"{task_id}|{source}|{event_ts}|{action}|{seq}".encode()
    ).hexdigest()


def next_seq(task_id: int, source: str, event_ts: str, action: str,
             *, fingerprint: str = "") -> int:
    """同事件重放得同 seq、同窗多笔不同信号各得唯一 seq（跨进程重启稳定）。

    fingerprint 由信号内容（reason/price/volume/kts/ets）构成：相同信号重放 → 同 seq
    → 同 intent_key 幂等去重；同一 event_ts 的第二笔不同信号 → 不同 seq，绝不被吞。
    无 fingerprint 时退回 DB 持久 MAX(seq)+1。
    """
    if fingerprint:
        # 0232 seq 列为 int4（max 2147483647）：31bit 哈希，零溢出风险
        return int.from_bytes(hashlib.sha256(fingerprint.encode()).digest()[:4], "big") & 0x7FFFFFFF
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq),0) FROM exec_intent "
            "WHERE task_id=%s AND source=%s AND event_ts=%s AND action=%s",
            (task_id, source, event_ts, action)).fetchone()
    return int(row[0] or 0) + 1


def insert_intent(row: dict) -> int | None:
    """幂等写意图；重复 intent_key 返回 None。"""
    cols = _INSERT_COLS.split(", ")
    vals = tuple(row.get(c) for c in cols)
    with_utc = tuple(_iso_utc(v) if c in (
        "knowledge_ts", "event_ts", "signal_ts", "execute_after", "execute_by") else v
        for c, v in zip(cols, vals))
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            f"INSERT INTO exec_intent ({_INSERT_COLS}) VALUES "
            f"({','.join(['%s'] * len(cols))}) "
            "ON CONFLICT (intent_key) DO NOTHING RETURNING id",
            with_utc)
        r = cur.fetchone()
        conn.commit()
    return int(r[0]) if r else None


def _row_to_dict(cur, row) -> dict:
    cols = [d[0] for d in (cur.description or [])]
    return dict(zip(cols, row))


def get_pending_intents(task_id: int, *, limit: int = 200) -> list[dict]:
    """取未终态意图（按 execute_after,id 排序；调用方用 aware datetime 比较到期）。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            f"SELECT {_COLS} FROM exec_intent "
            "WHERE task_id=%s AND status IN ('pending','executing') "
            "ORDER BY execute_after, id LIMIT %s",
            (task_id, min(max(int(limit), 1), 500)))
        return [_row_to_dict(cur, r) for r in cur.fetchall()]


def get_intent(intent_id: int) -> dict | None:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(f"SELECT {_COLS} FROM exec_intent WHERE id=%s", (intent_id,))
        r = cur.fetchone()
        return _row_to_dict(cur, r) if r else None


def transition(intent_id: int, *, status: str,
               planned_volume: float | None = None, filled_volume: float | None = None,
               avg_fill_price: float | None = None, expire_reason: str | None = None,
               expected_states: tuple[str, ...] | None = None) -> bool:
    """严格 CAS 状态迁移：单条 UPDATE 以 status 为条件，终态不可变、迁移须在 ALLOWED_TRANSITIONS 内。"""
    if status not in STATUS_ALL:
        raise ValueError(f"非法 exec_intent.status: {status}")
    if expire_reason is not None and expire_reason not in EXPIRE_REASONS:
        raise ValueError(f"非法 exec_intent.expire_reason: {expire_reason}")
    sources = expected_states or tuple(ALLOWED_TRANSITIONS)
    allowed_from = [s for s in sources if status in ALLOWED_TRANSITIONS.get(s, frozenset())]
    if not allowed_from:
        return False
    sets = ["status=%s", "updated_at=now()"]
    args: list = [status]
    for key, val in (("planned_volume", planned_volume), ("filled_volume", filled_volume),
                     ("avg_fill_price", avg_fill_price), ("expire_reason", expire_reason)):
        if val is not None:
            sets.append(f"{key}=%s")
            args.append(val)
    args.extend([intent_id, allowed_from])
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE exec_intent SET {','.join(sets)} "
            "WHERE id=%s AND status = ANY(%s)", tuple(args))
        ok = (cur.rowcount or 0) > 0
        conn.commit()
    return ok


def list_intents(task_id: int, *, limit: int = 100) -> list[dict]:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            f"SELECT {_COLS} FROM exec_intent WHERE task_id=%s "
            "ORDER BY created_at DESC, id DESC LIMIT %s",
            (task_id, min(max(int(limit), 1), 200)))
        return [_row_to_dict(cur, r) for r in cur.fetchall()]


def intent_metrics(task_id: int, *, now: datetime | None = None) -> dict:
    """仅用 0232 可推导字段；滑点/延迟走日志与 paper_trade_log.reason。"""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT COUNT(*), MIN(execute_after) FROM exec_intent "
            "WHERE task_id=%s AND status='pending'", (task_id,))
        pend_cnt, oldest_start = cur.fetchone()
        cur = conn.execute(
            "SELECT status, filled_volume, planned_volume, COUNT(*) "
            "FROM exec_intent WHERE task_id=%s AND status IN ('done','expired','failed','cancelled') "
            "GROUP BY status, filled_volume, planned_volume",
            (task_id,))
        agg = cur.fetchall()
    pending_age = 0.0
    if oldest_start is not None:
        ts = oldest_start
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts)
            except ValueError:
                ts = None
        if isinstance(ts, datetime):
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            pending_age = round(max(0.0, (now - ts).total_seconds()), 1)
    expired = failed = done = partial = 0
    for st, filled, planned, cnt in agg:
        cnt = int(cnt or 0)
        if st == "expired":
            expired += cnt
        elif st == "failed":
            failed += cnt
        elif st == "done":
            done += cnt
            if (filled or 0) < (planned or 0):
                partial += cnt
    return {
        "pending_count": int(pend_cnt or 0),
        "oldest_pending_age_s": pending_age,
        "expired_count": expired,
        "done_count": done,
        "partial_count": partial,
        "failed_count": failed,
    }


def reason_tag(intent_id: int, *, exec_ts: str, basis: str,
               exec_fallback: str = "", signal_ts: str = "") -> str:
    """结构化审计串（写 paper_trade_log.reason 与 live order.reason，便于无 schema 变更排障）。"""
    return (f"intent_id={intent_id} exec_ts={exec_ts} basis={basis} "
            f"exec_fallback={exec_fallback} signal_ts={signal_ts}")


def signals_key(intent_id: int) -> str:
    return f"exec:intent:signals:{intent_id}"


def record_signal_id(intent_id: int, signal_id) -> bool:
    """写切片游标；False=游标不可用，调用方须停止后续切片（防重启重复发单）。"""
    if signal_id is None:
        return False
    try:
        from src.quant_common.redis_client import business_redis
        r = business_redis(socket_timeout=2, socket_connect_timeout=2)
        r.rpush(signals_key(intent_id), str(signal_id))
        r.expire(signals_key(intent_id), 604800)
        return True
    except Exception as e:
        logger.warning("意图 signal_id 记录失败 intent=%s sig=%s: %s", intent_id, signal_id, e)
        return False


def get_signal_ids(intent_id: int) -> list[int] | None:
    """返回已投切片 signal_id 游标；None=Redis 不可用（与"零切片"严格区分，防重启重发）。"""
    try:
        from src.quant_common.redis_client import business_redis
        r = business_redis(socket_timeout=2, socket_connect_timeout=2, decode_responses=True)
        vals = r.lrange(signals_key(intent_id), 0, -1)
        out = []
        for x in (vals or []):
            s = x.decode() if isinstance(x, bytes) else str(x)
            if s.isdigit():
                out.append(int(s))
        return out
    except Exception as e:
        logger.warning("意图 signal_id 读取失败 intent=%s: %s", intent_id, e)
        return None


def reconcile_live_fills(signal_ids: list[int]) -> tuple[float, float]:
    """按 signal_log.id → order_log → trade_log 汇总实际成交量与量加权均价。"""
    if not signal_ids:
        return 0.0, 0.0
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT t.volume, t.price FROM trade_log t "
            "JOIN order_log o ON o.id=t.order_id "
            "WHERE o.signal_id = ANY(%s)",
            (list(signal_ids),)).fetchall()
    total = sum(float(r[0] or 0) for r in rows)
    avg = (sum(float(r[0] or 0) * float(r[1] or 0) for r in rows) / total) if total > 0 else 0.0
    return total, avg


def has_open_orders(signal_ids: list[int]) -> bool:
    """切片已投但成交回报未到（在场未决委托）→ 对账延后，防误报 expired。"""
    if not signal_ids:
        return False
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM order_log WHERE signal_id = ANY(%s) "
            "AND status IN ('submitting','submitted') LIMIT 1",
            (list(signal_ids),)).fetchone()
    return row is not None


# ————————————————————————————————————————————————————————————————
# 批239 收口批 A：PG 切片状态机、事务 WAL 闸与原子终态（本段只用 SQL/PG 锁，零 Redis）
# 固定锁序：① exec_intent 行 FOR UPDATE → ② exec_intent_slice 行 → ③ order_log 写入。
# 所有写函数均显式 commit（conn.transaction() 或 conn.commit()）后才返回。
# ————————————————————————————————————————————————————————————————

SLICE_STATUS = frozenset({"claiming", "submitted", "rejected", "aborted"})

_WAL_SQL_COLS = (
    "strategy_id,symbol,action,volume,price,signal_id,status,account_code,"
    "bar_fingerprint,intent_id,slice_index,error"
)


def _wal_vals(order: dict, signal_id: int | None, account_code: str, status: str,
              intent_id: int | None, slice_index: int | None,
              bar_fingerprint: dict | None, error: str | None) -> tuple:
    from src.data_platform.jsonb import jsonb
    return (
        order.get("strategy_id"), order.get("symbol"), order.get("action"),
        int(order.get("volume", 0) or 0), float(order.get("price", 0) or 0),
        signal_id, status, str(account_code), jsonb(bar_fingerprint) if bar_fingerprint else None,
        int(intent_id) if intent_id is not None else None,
        int(slice_index) if slice_index is not None else None,
        (str(error)[:500] if error is not None else None),
    )


def _insert_wal_row(conn, *, order: dict, signal_id: int | None, account_code: str,
                    status: str, intent_id: int | None, slice_index: int | None,
                    bar_fingerprint: dict | None, error: str | None = None) -> int:
    cur = conn.execute(
        f"INSERT INTO order_log ({_WAL_SQL_COLS}) VALUES "
        f"({','.join(['%s'] * 12)}) RETURNING id",
        _wal_vals(order, signal_id, account_code, status, intent_id, slice_index,
                  bar_fingerprint, error))
    return int(cur.fetchone()[0])


def slice_req_id(intent_id: int, slice_index: int) -> str:
    return hashlib.sha256(
        f"exec-slice:{int(intent_id)}:{int(slice_index)}".encode()).hexdigest()[:12]


def list_slices(intent_id: int) -> list[dict]:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT slice_index,status,volume,req_id,not_after,signal_id,order_row_id,"
            "reject_reason,updated_at FROM exec_intent_slice WHERE intent_id=%s "
            "ORDER BY slice_index", (int(intent_id),))
        cols = [d[0] for d in (cur.description or [])]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def claim_slice(intent_id: int, slice_index: int, *, volume: float, req_id: str,
                not_after: datetime) -> bool:
    from src.data_platform.db import get_conn
    with get_conn() as conn, conn.transaction():
        cur = conn.execute(
            "INSERT INTO exec_intent_slice (intent_id, slice_index, volume, status, req_id, not_after) "
            "VALUES (%s,%s,%s,'claiming',%s,%s) ON CONFLICT (intent_id, slice_index) DO NOTHING "
            "RETURNING id",
            (int(intent_id), int(slice_index), float(volume), req_id, not_after))
        row = cur.fetchone()
    return row is not None


def update_slice(intent_id: int, slice_index: int, *, status: str,
                 signal_id: int | None = None, order_row_id: int | None = None,
                 reject_reason: str | None = None,
                 expected: tuple[str, ...] = ("claiming",)) -> bool:
    if status not in SLICE_STATUS:
        raise ValueError(f"非法 exec_intent_slice.status: {status}")
    sets = ["status=%s", "updated_at=now()"]
    args: list = [status]
    for k, v in (("signal_id", signal_id), ("order_row_id", order_row_id),
                 ("reject_reason", reject_reason)):
        if v is not None:
            sets.append(f"{k}=%s")
            args.append(v)
    args.extend([int(intent_id), int(slice_index), list(expected)])
    from src.data_platform.db import get_conn
    with get_conn() as conn, conn.transaction():
        cur = conn.execute(
            f"UPDATE exec_intent_slice SET {','.join(sets)} "
            "WHERE intent_id=%s AND slice_index=%s AND status = ANY(%s)", tuple(args))
        ok = (cur.rowcount or 0) > 0
    return ok


def get_order_for_slice(intent_id: int, slice_index: int) -> dict | None:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, signal_id, status, error FROM order_log "
            "WHERE intent_id=%s AND slice_index=%s ORDER BY id DESC LIMIT 1",
            (int(intent_id), int(slice_index)))
        r = cur.fetchone()
        if not r:
            return None
        return {"id": int(r[0]), "signal_id": r[1], "status": r[2], "error": r[3]}


def try_start_slice_wal(intent_id: int, slice_index: int, *, account_code: str,
                        order: dict, signal_id: int | None,
                        bar_fingerprint: dict | None) -> tuple[int | None, str | None]:
    from src.data_platform.db import get_conn
    iid, sidx = int(intent_id), int(slice_index)
    with get_conn() as conn, conn.transaction():
        r = conn.execute(
            "SELECT status, stop_reason FROM exec_intent WHERE id=%s FOR UPDATE", (iid,)).fetchone()
        reason = None
        if not r or r[0] != "executing" or r[1] is not None:
            reason = "INTENT_NOT_EXECUTABLE"
        if reason is None:
            srow = conn.execute(
                "UPDATE exec_intent_slice SET status='submitted', "
                "signal_id=COALESCE(%s, signal_id), updated_at=now() "
                "WHERE intent_id=%s AND slice_index=%s AND status='claiming' RETURNING id",
                (signal_id, iid, sidx)).fetchone()
            if not srow:
                reason = "SLICE_NOT_CLAIMING"
        if reason is None:
            oid = _insert_wal_row(
                conn, order=order, signal_id=signal_id, account_code=account_code,
                status="submitting", intent_id=iid, slice_index=sidx,
                bar_fingerprint=bar_fingerprint, error=None)
            conn.execute(
                "UPDATE exec_intent_slice SET order_row_id=%s, updated_at=now() "
                "WHERE intent_id=%s AND slice_index=%s", (oid, iid, sidx))
            out = (oid, None)
        else:
            conn.execute(
                "UPDATE exec_intent_slice SET status='rejected', reject_reason=%s, updated_at=now() "
                "WHERE intent_id=%s AND slice_index=%s AND status='claiming'",
                (reason, iid, sidx))
            _insert_wal_row(
                conn, order=order, signal_id=signal_id, account_code=account_code,
                status="rejected", intent_id=iid, slice_index=sidx,
                bar_fingerprint=bar_fingerprint, error=reason)
            out = (None, reason)
    return out


def reject_slice_with_wal(intent_id: int | None, slice_index: int | None, *,
                          account_code: str, order: dict, signal_id: int | None,
                          bar_fingerprint: dict | None, reason: str) -> int:
    from src.data_platform.db import get_conn
    with get_conn() as conn, conn.transaction():
        if intent_id is not None and slice_index is not None:
            conn.execute(
                "UPDATE exec_intent_slice SET status='rejected', reject_reason=%s, updated_at=now() "
                "WHERE intent_id=%s AND slice_index=%s AND status='claiming'",
                (reason[:200], int(intent_id), int(slice_index)))
        oid = _insert_wal_row(
            conn, order=order, signal_id=signal_id, account_code=account_code,
            status="rejected", intent_id=intent_id, slice_index=slice_index,
            bar_fingerprint=bar_fingerprint, error=reason)
    return oid


def _bridge_cond(conn, intent_id: int, alias: str = "o") -> tuple[str, list]:
    iid = int(intent_id)
    sids = [int(r[0]) for r in conn.execute(
        "SELECT signal_id FROM exec_intent_slice WHERE intent_id=%s AND signal_id IS NOT NULL",
        (iid,)).fetchall()]
    if sids:
        return f"({alias}.intent_id = %s OR {alias}.signal_id = ANY(%s))", [iid, sids]
    return f"{alias}.intent_id = %s", [iid]


def list_unsettled_intent_orders(intent_id: int) -> list[dict]:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cond, cargs = _bridge_cond(conn, intent_id, "o")
        args = cargs + [list(ORDER_FINAL_STATES)]
        cur = conn.execute(
            f"SELECT o.id, o.status, o.vt_orderid, o.client_order_id, o.symbol FROM order_log o "
            f"WHERE {cond} AND o.status <> ALL(%s) ORDER BY o.id", tuple(args))
        return [{"id": int(r[0]), "status": r[1], "vt_orderid": r[2],
                 "client_order_id": r[3], "symbol": r[4]} for r in cur.fetchall()]


def reconcile_intent_fills(intent_id: int) -> tuple[float, float]:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        cond, cargs = _bridge_cond(conn, intent_id, "o")
        rows = conn.execute(
            f"SELECT t.volume, t.price FROM trade_log t JOIN order_log o ON o.id = t.order_id "
            f"WHERE {cond}", tuple(cargs)).fetchall()
    total = sum(float(r[0] or 0) for r in rows)
    avg = (sum(float(r[0] or 0) * float(r[1] or 0) for r in rows) / total) if total > 0 else 0.0
    return total, avg


def mark_intent_stopping(intent_id: int, reason: str, *,
                         planned_volume: float | None = None) -> bool:
    if not reason or reason not in EXPIRE_REASONS:
        raise ValueError(f"非法停机原因: {reason}")
    from src.data_platform.db import get_conn
    with get_conn() as conn, conn.transaction():
        cur = conn.execute(
            "UPDATE exec_intent SET status='executing', stop_reason=%s, "
            "planned_volume=COALESCE(planned_volume, %s), updated_at=now() "
            "WHERE id=%s AND status IN ('pending','executing')",
            (reason, planned_volume, int(intent_id)))
        ok = (cur.rowcount or 0) > 0
    return ok


def finish_live_intent(intent_id: int, *, expire_reason: str | None,
                       planned_volume: float | None = None) -> tuple[str, float, float]:
    from src.data_platform.db import get_conn
    iid = int(intent_id)
    with get_conn() as conn, conn.transaction():
        r = conn.execute("SELECT status FROM exec_intent WHERE id=%s FOR UPDATE", (iid,)).fetchone()
        if not r or r[0] not in ("pending", "executing"):
            out = ("", 0.0, 0.0)
        else:
            cl_cnt = int(conn.execute(
                "SELECT count(*) FROM exec_intent_slice WHERE intent_id=%s AND status='claiming'",
                (iid,)).fetchone()[0])
            if cl_cnt > 0:
                out = ("blocked", 0.0, 0.0)
            else:
                cond, cargs = _bridge_cond(conn, iid, "o")
                open_row = conn.execute(
                    f"SELECT 1 FROM order_log o WHERE {cond} AND o.status <> ALL(%s) LIMIT 1",
                    tuple(cargs + [list(ORDER_FINAL_STATES)])).fetchone()
                if open_row:
                    out = ("blocked", 0.0, 0.0)
                else:
                    frows = conn.execute(
                        f"SELECT t.volume, t.price FROM trade_log t JOIN order_log o "
                        f"ON o.id = t.order_id WHERE {cond}", tuple(cargs)).fetchall()
                    filled = sum(float(x[0] or 0) for x in frows)
                    avg = (sum(float(x[0] or 0) * float(x[1] or 0) for x in frows) / filled
                           if filled > 0 else 0.0)
                    if filled > 0:
                        cur = conn.execute(
                            "UPDATE exec_intent SET status='done', filled_volume=%s, avg_fill_price=%s, "
                            "expire_reason=NULL, stop_reason=NULL, "
                            "planned_volume=COALESCE(planned_volume, %s), updated_at=now() "
                            "WHERE id=%s AND status IN ('pending','executing')",
                            (filled, avg, planned_volume, iid))
                        out = ("done", filled, avg) if (cur.rowcount or 0) > 0 else ("", 0.0, 0.0)
                    else:
                        rsn = expire_reason if expire_reason in EXPIRE_REASONS else "window_missed"
                        cur = conn.execute(
                            "UPDATE exec_intent SET status='expired', expire_reason=%s, "
                            "stop_reason=NULL, planned_volume=COALESCE(planned_volume, %s), "
                            "updated_at=now() WHERE id=%s AND status IN ('pending','executing')",
                            (rsn, planned_volume, iid))
                        out = ("expired", 0.0, 0.0) if (cur.rowcount or 0) > 0 else ("", 0.0, 0.0)
    return out


@contextmanager
def paper_intent_lock(intent_id: int):
    import psycopg
    from src.data_platform.db import get_conn_url
    key = int(intent_id) & 0x7FFFFFFF
    conn = psycopg.connect(
        get_conn_url(), autocommit=True, connect_timeout=5,
        options="-c statement_timeout=15000 -c lock_timeout=10000")
    try:
        conn.execute("SELECT pg_advisory_lock(239002, %s)", (key,))
        try:
            yield
        finally:
            try:
                conn.execute("SELECT pg_advisory_unlock(239002, %s)", (key,))
            except Exception as e:
                logger.warning("paper advisory unlock 异常（将由关连释放）iid=%s: %s", intent_id, e)
    finally:
        conn.close()


def get_paper_fill(intent_id: int) -> dict | None:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        r = conn.execute(
            "SELECT volume, price FROM paper_trade_log WHERE intent_id=%s ORDER BY id LIMIT 1",
            (int(intent_id),)).fetchone()
        return {"volume": float(r[0]), "price": float(r[1])} if r else None


def claim_paper_attempt(intent_id: int) -> bool:
    from src.data_platform.db import get_conn
    with get_conn() as conn, conn.transaction():
        cur = conn.execute(
            "UPDATE exec_intent SET place_attempted_at=now(), updated_at=now() "
            "WHERE id=%s AND place_attempted_at IS NULL AND status='executing' RETURNING id",
            (int(intent_id),))
        row = cur.fetchone()
    return row is not None


def finish_paper_done(intent_id: int, planned_volume: float | None = None) -> bool:
    from src.data_platform.db import get_conn
    iid = int(intent_id)
    with get_conn() as conn, conn.transaction():
        cur = conn.execute(
            "WITH f AS (SELECT volume, price FROM paper_trade_log WHERE intent_id=%s ORDER BY id LIMIT 1) "
            "UPDATE exec_intent e SET status='done', filled_volume=f.volume, avg_fill_price=f.price, "
            "expire_reason=NULL, stop_reason=NULL, "
            "planned_volume=COALESCE(e.planned_volume, %s), updated_at=now() FROM f "
            "WHERE e.id=%s AND e.status = ANY(%s)",
            (iid, planned_volume, iid, ["pending", "executing"]))
        ok = (cur.rowcount or 0) > 0
    return ok


def finish_paper_expired(intent_id: int, reason: str, *,
                         planned_volume: float | None = None) -> str:
    if reason not in EXPIRE_REASONS:
        raise ValueError(f"非法 expire_reason: {reason}")
    from src.data_platform.db import get_conn
    iid = int(intent_id)
    with get_conn() as conn, conn.transaction():
        cur = conn.execute(
            "UPDATE exec_intent e SET status='expired', expire_reason=%s, stop_reason=NULL, "
            "planned_volume=COALESCE(e.planned_volume, %s), updated_at=now() "
            "WHERE e.id=%s AND e.status=ANY(%s) "
            "AND NOT EXISTS (SELECT 1 FROM paper_trade_log WHERE intent_id=e.id)",
            (reason, planned_volume, iid, ["pending", "executing"]))
        ok = (cur.rowcount or 0) > 0
    if ok:
        return "expired"
    return "done" if finish_paper_done(iid, planned_volume=planned_volume) else ""
