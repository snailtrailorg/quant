"""回测 run 状态对账与收口（层 1 数据访问）。

覆盖两类场景：
- 历史/异常遗留：子标的全已终态（done/failed/error），但 run 仍停在 pending/running；
- 用户终止回测：terminate 接口按 task_id 把运行中 run 收口为 failed 并留原因。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from .db import get_conn

logger = logging.getLogger(__name__)


def _summary_return_pct(sm_raw) -> float | None:
    try:
        sm = json.loads(sm_raw) if isinstance(sm_raw, str) else (sm_raw or {})
    except ValueError:
        sm = {}
    if not isinstance(sm, dict):
        return None
    v = sm.get("total_return_pct")
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def sync_strategy_last_backtest(conn, run_id: int) -> None:
    """回测 run 完成时更新策略列表的最近回测缓存（仅 done 且不覆盖更新的记录）。"""
    row = conn.execute(
        "SELECT strategy_config_id, summary_metrics, finished_at FROM backtest_runs "
        "WHERE id=%s AND status='done'", (run_id,)).fetchone()
    if not row or not row[0]:
        return
    sid, sm_raw, finished = row
    ret = _summary_return_pct(sm_raw)
    conn.execute(
        "UPDATE strategy_config SET last_backtest_run_id=%s, last_backtest_return_pct=%s, "
        "last_backtest_at=COALESCE(%s, now()) WHERE id=%s "
        "AND (last_backtest_at IS NULL OR last_backtest_at <= COALESCE(%s, now()))",
        (run_id, ret, finished, sid, finished))


def refresh_strategy_last_backtest(conn, strategy_id: str) -> None:
    """重算策略最近回测缓存（回测删除后调用；无 done run 则清空）。"""
    row = conn.execute(
        "SELECT id, summary_metrics, finished_at FROM backtest_runs "
        "WHERE strategy_config_id=%s AND status='done' "
        "ORDER BY finished_at DESC NULLS LAST, id DESC LIMIT 1",
        (strategy_id,)).fetchone()
    if not row:
        conn.execute(
            "UPDATE strategy_config SET last_backtest_run_id=NULL, "
            "last_backtest_return_pct=NULL, last_backtest_at=NULL WHERE id=%s",
            (strategy_id,))
        return
    run_id, sm_raw, finished = row
    conn.execute(
        "UPDATE strategy_config SET last_backtest_run_id=%s, last_backtest_return_pct=%s, "
        "last_backtest_at=%s WHERE id=%s",
        (run_id, _summary_return_pct(sm_raw), finished, strategy_id))


def _write_done_summary(conn, run_id: int) -> None:
    cur = conn.execute(
        "SELECT result FROM backtest_symbols WHERE run_id=%s AND status='done'", (run_id,))
    rows = []
    for (raw,) in cur.fetchall():
        if not raw:
            continue
        try:
            rows.append(json.loads(raw))
        except Exception:
            continue
    if not rows:
        return

    def _avg(key):
        vals = [float(r.get(key) or 0) for r in rows]
        return round(sum(vals) / len(vals), 4) if vals else None

    conn.execute(
        "UPDATE backtest_runs SET summary_metrics=%s WHERE id=%s",
        (json.dumps({
            "total_return_pct": _avg("total_return_pct"),
            "max_drawdown_pct": _avg("max_drawdown_pct"),
            "sharpe": _avg("sharpe_ratio"),
            "win_rate": _avg("win_rate"),
            "volatility": _avg("volatility"),
            "sortino": _avg("sortino_ratio"),
            "alpha": _avg("alpha"),
            "beta": _avg("beta"),
            "information_ratio": _avg("information_ratio"),
            "benchmark_return": _avg("benchmark_return"),
            "benchmark_volatility": _avg("benchmark_volatility"),
            "trade_count": int(sum(int(r.get("total_trades") or 0) for r in rows)),
        }), run_id))
    sync_strategy_last_backtest(conn, run_id)


def _write_failure_summary(conn, run_id: int) -> None:
    cur = conn.execute(
        "SELECT symbol, result FROM backtest_symbols WHERE run_id=%s AND status IN ('failed','error') ORDER BY symbol",
        (run_id,))
    msgs = []
    for sym, rj in cur.fetchall():
        try:
            r = json.loads(rj) if rj else {}
        except Exception:
            r = {}
        err = str(r.get("error") or "回测失败")
        issues = r.get("issues") or []
        if issues:
            err = f"{err}: {'; '.join(str(x) for x in issues)}"
        msgs.append(f"{sym}: {err}")
        if not r.get("logs"):
            r["logs"] = [{"ts": datetime.now().isoformat(timespec="seconds"),
                          "level": "error", "msg": err}]
            conn.execute(
                "UPDATE backtest_symbols SET result=%s WHERE run_id=%s AND symbol=%s",
                (json.dumps(r, ensure_ascii=False), run_id, sym))
    if msgs:
        conn.execute("UPDATE backtest_runs SET summary_metrics=%s WHERE id=%s",
                     (json.dumps({"error": " | ".join(msgs)}, ensure_ascii=False), run_id))


def _finalize_run(conn, run_id: int):
    cur = conn.execute(
        "SELECT count(*) FROM backtest_symbols WHERE run_id=%s AND status NOT IN ('done','failed','error')",
        (run_id,))
    if cur.fetchone()[0] != 0:
        return None
    cur2 = conn.execute(
        "SELECT count(*) FROM backtest_symbols WHERE run_id=%s AND status='done'", (run_id,))
    ok_cnt = cur2.fetchone()[0]
    run_status = "done" if ok_cnt > 0 else "failed"
    conn.execute(
        "UPDATE backtest_runs SET status=%s, finished_at=COALESCE(finished_at, now()) "
        "WHERE id=%s AND status IN ('pending','running')", (run_status, run_id))
    if run_status == "done":
        _write_done_summary(conn, run_id)
    else:
        _write_failure_summary(conn, run_id)
    return run_status


def reconcile_stale_backtest_runs(run_id: int | None = None) -> int:
    """把子标的全已终态但 run 仍 pending/running 的记录收口为 done/failed。"""
    fixed = 0
    with get_conn() as conn:
        sql = (
            "SELECT b.id FROM backtest_runs b "
            "WHERE b.status IN ('pending','running') "
            "AND EXISTS (SELECT 1 FROM backtest_symbols s WHERE s.run_id=b.id) "
            "AND NOT EXISTS (SELECT 1 FROM backtest_symbols s WHERE s.run_id=b.id "
            "AND s.status NOT IN ('done','failed','error'))"
        )
        params = []
        if run_id is not None:
            sql += " AND b.id=%s"
            params.append(run_id)
        cur = conn.execute(sql, tuple(params) if params else None)
        ids = [r[0] for r in cur.fetchall()]
        for rid in ids:
            if _finalize_run(conn, rid):
                fixed += 1
        # 已 failed 但成绩单缺 error 的旧记录补写失败原因/日志
        sql2 = "SELECT id, summary_metrics FROM backtest_runs WHERE status='failed'"
        params2 = []
        if run_id is not None:
            sql2 += " AND id=%s"
            params2.append(run_id)
        cur2 = conn.execute(sql2, tuple(params2) if params2 else None)
        for rid, sm in cur2.fetchall():
            try:
                summary = json.loads(sm) if isinstance(sm, str) else (sm or {})
            except Exception:
                summary = {}
            if not summary.get("error"):
                _write_failure_summary(conn, rid)
                fixed += 1
        if ids or fixed:
            conn.commit()
    if fixed:
        logger.info("回测 run 状态对账收口 %d 条（ids=%s）", fixed, ids)
    return fixed


def cancel_backtest_run_by_task(task_id: str, reason: str = "用户终止") -> int:
    """按 task_id 终止运行中的回测 run：未终态子标置 error，run 置 failed + 原因。"""
    count = 0
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id FROM backtest_runs WHERE task_id=%s AND status IN ('pending','running')",
            (task_id,))
        ids = [r[0] for r in cur.fetchall()]
        ts = datetime.now().isoformat(timespec="seconds")
        detail = json.dumps({"error": reason,
                             "logs": [{"ts": ts, "level": "warning", "msg": reason}]},
                            ensure_ascii=False)
        for rid in ids:
            conn.execute(
                "UPDATE backtest_symbols SET status='error', result=%s "
                "WHERE run_id=%s AND status NOT IN ('done','failed','error')",
                (detail, rid))
            conn.execute(
                "UPDATE backtest_runs SET status='failed', finished_at=COALESCE(finished_at, now()) WHERE id=%s",
                (rid,))
            _write_failure_summary(conn, rid)
            count += 1
        if ids:
            conn.commit()
    if count:
        logger.info("回测 run 终止收口 %d 条（task_id=%s）", count, task_id)
    return count
