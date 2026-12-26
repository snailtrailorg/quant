#!/usr/bin/env python3
"""批238 端到端验收证据：paper 日线跨 T 收盘→T+1 窗口、回测对齐、加密 24×7 回归。

运行（dev 真库/真 Valkey 就绪，仓库根）：python3 scripts/verify-exec-intent-e2e.py
- 所有规划、意图持久化、planner 状态机、paper 成交落表、回测引擎均为真实组件；
- dev 无 account_snapshot（风控 fail-closed），Strategy.place_order 用 paper 落表桩替代真实
  风控链，避免注入/污染共享 dev 账户快照；风控链由 prod paper 任务承担；
- 可控时钟通过 run_once(now=...) 与 exec_bars_provider 注入，不修改系统时钟；
- 隔离 task_id=999238 / strategy_id=e2e238_*，结束时删除自身数据并断言残留为 0；
- 绝不触碰生产数据。paper_trade_log.ts / exec_intent.created_at 走 DB now()，
  审计时间以 paper_trade_log.exec_meta 中的 exec_ts 为准。
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_VENV_PY = REPO / "server" / "venv" / "bin" / "python"
if _VENV_PY.exists() and sys.executable != str(_VENV_PY):
    os.execv(str(_VENV_PY), [str(_VENV_PY), str(Path(__file__).resolve())])
os.chdir(REPO / "server")
sys.path.insert(0, str(REPO / "server"))

TID_A = 999238
STRAT_A = "e2e238_daily_paper"
TID_B = 999240
STRAT_B = "e2e240_open_paper"
SYMBOL_A = "600000.XSHG"
T_KNOWLEDGE = "2026-12-18T15:00:00+08:00"   # T 日收盘（UTC 2026-12-18T07:00:00）
NOW_T1 = datetime(2026, 12, 21, 1, 35, tzinfo=UTC)  # T+1 09:35+08:00
NOW_OPEN_EARLY = datetime(2026, 12, 21, 1, 30, 10, tzinfo=UTC)  # T+1 09:30:10+08:00
NOW_OPEN = datetime(2026, 12, 21, 1, 31, tzinfo=UTC)            # T+1 09:31:00+08:00


def _iso(v) -> str:
    if isinstance(v, datetime):
        return v.astimezone(UTC).isoformat(timespec="microseconds")
    return str(v)


def _bars(kind: str, symbol: str, start, end) -> list[dict]:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT ts, open, high, low, close, volume, amount FROM {kind} "
            "WHERE symbol=%s AND ts>=%s AND ts<=%s ORDER BY ts",
            (symbol, start, end)).fetchall()
    out = [{"ts": _iso(r[0]), "open": float(r[1]), "high": float(r[2]),
            "low": float(r[3]), "close": float(r[4]),
            "volume": float(r[5]), "amount": float(r[6])} for r in rows]
    if kind == "bar_1min":
        # 批242 U-4：E2E 走与生产同一读边界归一（09:30 竞价并入 09:31，end-slot）
        from src.quant_common.bar_ts import normalize_minute_bars
        from src.quant_common.markets import market_of_symbol
        out, _merged, _orphan = normalize_minute_bars(out, market_of_symbol(symbol))
    return out


def _cleanup():
    from src.data_platform.db import get_conn, get_conn_url
    from src.quant_common.redis_client import business_redis
    url = get_conn_url()
    assert any(h in url for h in ("127.0.0.1", "localhost")), (
        f"E2E 只允许连本地 dev 库，拒绝执行删除: {url.split('@')[-1]}")
    with get_conn() as conn:
        ids = [x[0] for tid in (TID_A, TID_B) for x in conn.execute(
            "SELECT id FROM exec_intent WHERE task_id=%s", (tid,)).fetchall()]
        conn.execute("DELETE FROM order_log WHERE signal_id IN "
                     "(SELECT id FROM signal_log WHERE strategy_id LIKE 'e2e238\\_%' "
                     "OR strategy_id LIKE 'e2e240\\_%')")
        conn.execute("DELETE FROM signal_log WHERE strategy_id LIKE 'e2e238\\_%' "
                     "OR strategy_id LIKE 'e2e240\\_%'")
        conn.execute("DELETE FROM paper_trade_log WHERE live_task_id IN (%s,%s)", (TID_A, TID_B))
        conn.execute("DELETE FROM exec_intent WHERE task_id IN (%s,%s)", (TID_A, TID_B))
        conn.commit()
    try:
        r = business_redis(socket_timeout=2, socket_connect_timeout=2)
        for iid in ids:
            r.delete(f"exec:intent:signals:{iid}")
    except Exception as e:  # noqa: BLE001 —— 游标清理为尽力而为，异常不阻断证据输出
        logging.getLogger("e2e238").warning("Valkey 游标清理跳过: %s", e)


def _paper_strategy(*, tid: int = TID_A, strat_id: str = STRAT_A):
    from src.strategy_framework.adapters import ExecutionAdapter, Order
    from src.strategy_framework.strategy import Strategy, StrategyConfig

    class E2EPaperAdapter(ExecutionAdapter):
        """最小真实 paper 落表适配器（复用 ExecutionAdapter._log_paper_fill）。"""

        def __init__(self, tid: int):
            self.paper_task_id = tid
            self.paper_mode = True
            self.n = 0

        def send_order(self, order):
            self._log_paper_fill(order)
            self.n += 1
            return f"e2e-paper-{tid}-{self.n}"

        def cancel_order(self, order_id):
            return False

        def query_position(self):
            return {}

    cfg = StrategyConfig(id=strat_id, name="E2E", type="combo",
                         symbol=SYMBOL_A, adapter="xtp", drive_freq="bar_daily")
    adapter = E2EPaperAdapter(tid)
    st = Strategy(cfg, adapter)
    st.paper_mode = True

    def _paper_place(sig):
        """paper 落表桩：绕过 dev 无 account_snapshot 的风控，保留真实 paper_trade_log 写路径。"""
        adapter.send_order(Order(
            symbol=sig.symbol, action=sig.action.name,
            volume=float(sig.volume), price=float(sig.price),
            reason=str(getattr(sig, "reason", "") or ""),
            exec_meta=dict(getattr(sig, "exec_meta", None) or {}),
            intent_id=getattr(sig, "intent_id", None)))
        return adapter.n

    st.execute_order_now = _paper_place
    return st


def _row(conn, sql, args=(), cols=()):
    r = conn.execute(sql, args).fetchone()
    return dict(zip(cols, r)) if r is not None else None


def main() -> int:
    from src.data_platform import exec_intent as EI
    from src.data_platform.db import get_conn
    from src.data_platform.specs import MarketSpec
    from src.strategy_framework import backtest as BT
    from src.strategy_framework.execution_gateway import ExecutionGateway
    from src.strategy_framework.execution_kernel import build_window_basis_by_day
    from src.strategy_framework.execution_policy import resolve_execution_plan
    from src.strategy_framework.strategy import Action, Signal, StrategyConfig
    from src.strategy_runner import exec_planner as PL

    # 进程级 finally：任何断言失败/异常退出都执行清理，杜绝测试数据残留（幂等）
    atexit.register(_cleanup)
    _cleanup()
    spec = MarketSpec.of("astock")
    evidence: dict = {}

    # ── 段① paper 日线策略：T 15:00 收盘信号 → exec_intent → T+1 窗口成交 ──
    gw = ExecutionGateway(task_id=TID_A, strategy_id=STRAT_A, symbol=SYMBOL_A,
                          execution_rules={"volume_type": "SHARES", "volume": 100,
                                           "price_type": "LIMIT", "order_validity": "DAY",
                                           "exec_timing": "", "exec_vwap_min": 5})
    st = _paper_strategy()
    sig = Signal(action=Action.BUY, symbol=SYMBOL_A, volume=100,
                 price=10.41, reason="e2e238-daily-close")
    iid = gw.submit(st, sig, price=10.41, source="bar_daily",
                    event_ts=T_KNOWLEDGE, knowledge_ts=T_KNOWLEDGE,
                    trigger_on="bar_daily")
    assert iid is not None, "Gateway 未生成延迟意图"
    with get_conn() as conn:
        intent = _row(conn, f"SELECT {EI._COLS} FROM exec_intent WHERE id=%s",
                      (iid,), EI._COLS.split(", "))
    assert intent["status"] == "pending"
    assert _iso(intent["knowledge_ts"]).startswith("2026-12-18T07:00:00")
    assert _iso(intent["signal_ts"]).startswith("2026-12-18T07:00:00")
    assert _iso(intent["execute_after"]).startswith("2026-12-21T01:30:00")
    assert _iso(intent["execute_by"]).startswith("2026-12-21T01:35:00")
    assert intent["exec_policy"] == "next_vwap"

    _plan = resolve_execution_plan("astock", "bar_daily", T_KNOWLEDGE, spec=spec)
    min_bars = _bars("bar_1min", SYMBOL_A, "2026-12-21T01:25:00+00:00", "2026-12-21T01:40:00+00:00")
    basis_map = build_window_basis_by_day(min_bars, _plan.sessions, spec.tzinfo())
    expected_vwap = basis_map["2026-12-21"]["vwap"]
    assert expected_vwap is not None and basis_map["2026-12-21"]["basis"] == "vwap"
    # 注入真实分钟 bar 与窗口末 bar 时间戳，规避窗口_basis 用真实系统时钟截断
    ctx = {
        "tid": TID_A, "strategy": st, "symbol": SYMBOL_A, "market": "astock",
        "market_spec": spec, "exec_is_paper": True,
        "exec_bars_provider": lambda kind, sym, a, b: (
            min_bars if kind == "bar_1min" else
            _bars("bar_1d", sym, a - timedelta(days=10), b + timedelta(days=1))),
        "exec_last_bar_ts": NOW_T1.timestamp(),
        "alert": lambda title, body, code="": evidence.setdefault("alerts", []).append(code),
    }
    stats = PL.run_once(ctx, now=NOW_T1)
    with get_conn() as conn:
        intent_after = _row(conn, f"SELECT {EI._COLS} FROM exec_intent WHERE id=%s",
                            (iid,), EI._COLS.split(", "))
        _fcols = ("symbol", "action", "volume", "price", "reason", "intent_id", "exec_meta")
        fills = [dict(zip(_fcols, r)) for r in conn.execute(
            "SELECT symbol, action, volume, price, reason, intent_id, exec_meta FROM paper_trade_log "
            "WHERE live_task_id=%s ORDER BY id", (TID_A,)).fetchall()]
    assert intent_after["status"] == "done", intent_after
    assert abs(float(intent_after["avg_fill_price"]) - expected_vwap) < 1e-6
    assert len(fills) == 1
    f = fills[0]
    assert abs(float(f["price"]) - expected_vwap) < 1e-6
    meta = f["exec_meta"] if isinstance(f["exec_meta"], dict) else json.loads(f["exec_meta"] or "{}")
    assert meta["intent_id"] == iid and meta["basis"] == "vwap"
    assert meta["policy"] == "next_vwap" and bool(meta["exec_ts"])
    assert "intent_id=" not in f["reason"]
    evidence["paper"] = {
        "intent_id": iid, "knowledge_ts": _iso(intent["knowledge_ts"]),
        "signal_ts": _iso(intent["signal_ts"]),
        "execute_after": _iso(intent["execute_after"]),
        "execute_by": _iso(intent["execute_by"]), "status": intent_after["status"],
        "exec_price": float(f["price"]), "window_vwap": expected_vwap,
        "paper_trade_log_ts_is_db_now": True, "audit_reason": f["reason"],
        "exec_meta": meta, "planner_stats": stats,
    }

    # ── 段② 同策略回测：trade ts 对齐 T+1 窗口 ──
    # bar_1d.ts=前一自然日 16:00Z = 交易日 D 00:00+08:00；首根 12-17T16Z 即 T=12-18
    daily = _bars("bar_1d", SYMBOL_A, "2026-12-17T16:00:00+00:00", "2026-12-23T00:00:00+00:00")
    assert len(daily) >= 3
    _code = ("def on_bar(ctx):\n"
             "    if not ctx.get_state('bought', False):\n"
             "        ctx.set_state('bought', True)\n"
             "        return ctx.buy(volume=100)\n"
             "    return ctx.hold()\n")
    cfg_bt = StrategyConfig(id=STRAT_A, name="E2E238", type="python",
                            symbol=SYMBOL_A, adapter="xtp", drive_freq="bar_daily",
                            params={"python_code": _code},
                            execution_rules={"volume_type": "SHARES", "volume": 100,
                                             "price_type": "LIMIT", "order_validity": "DAY",
                                             "exec_timing": "", "exec_vwap_min": 5})
    engine = BT.BacktestEngine(initial_capital=100_000.0)
    all_minute = _bars("bar_1min", SYMBOL_A, "2026-12-14T00:00:00+00:00", "2026-12-23T00:00:00+00:00")
    bt_basis = build_window_basis_by_day(all_minute, _plan.sessions, spec.tzinfo())
    res = engine.run(cfg_bt, daily, exec_basis_by_day=bt_basis,
                     market_spec=spec, t_plus_days=1)
    trades = [t for t in res.trades if t.get("symbol") == SYMBOL_A and t.get("action") == "BUY"]
    assert trades, "回测未产生 BUY 成交"
    t0 = trades[0]
    assert str(t0.get("signal_ts", "")).startswith("2026-12-18T15:00:00"), t0
    assert str(t0.get("ts", "")).startswith("2026-12-21T09:35:00"), t0
    assert abs(float(t0["price"]) - expected_vwap) < 1e-6, (t0["price"], expected_vwap)
    evidence["backtest"] = {
        "trade_ts": t0["ts"], "signal_ts": t0.get("signal_ts"),
        "price": float(t0["price"]), "basis": t0.get("basis"),
        "execution_intents": res.metrics.get("execution_intents"),
    }

    # ── 段③ 加密 24×7 immediate 零回归 ──
    with get_conn() as conn:
        row = conn.execute(
            "SELECT symbol FROM bar_1d WHERE symbol LIKE '%.XBIN' "
            "GROUP BY symbol ORDER BY count(*) DESC LIMIT 1").fetchone()
    assert row is not None, "dev 无加密日线数据"
    csym = row[0]
    with get_conn() as conn:
        _before_total = conn.execute(
            "SELECT count(*) FROM exec_intent WHERE task_id=%s", (TID_A,)).fetchone()[0]
    gw_c = ExecutionGateway(task_id=TID_A, strategy_id="e2e238_crypto", symbol=csym,
                            execution_rules={"volume_type": "PERCENT", "volume_pct": 10,
                                             "price_type": "LIMIT", "order_validity": "GTC",
                                             "exec_timing": "", "exec_vwap_min": 5})
    immediate_calls = []

    class _ImmStrategy:
        def execute_order_now(self, s):
            immediate_calls.append((s.action.name, getattr(s, "exec_meta", None)))
            return 1

    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    csig = Signal(action=Action.BUY, symbol=csym, volume=1, price=1.0, reason="e2e238-crypto")
    assert gw_c.submit(_ImmStrategy(), csig, price=1.0, source="bar_daily",
                       event_ts=now_iso, knowledge_ts=now_iso) is None
    assert len(immediate_calls) == 1 and immediate_calls[0][0] == "BUY"
    with get_conn() as conn:
        _after_total = conn.execute(
            "SELECT count(*) FROM exec_intent WHERE task_id=%s", (TID_A,)).fetchone()[0]
    assert _after_total == _before_total, (_before_total, _after_total)
    evidence["crypto_immediate"] = {"symbol": csym, "calls": immediate_calls,
                                    "new_intents": _after_total - _before_total}

    # ── 段④ 批240 next_open 三端同核：T 15:00 信号 → T+1 09:31 end-slot open 基准（注入时钟，无需等周一） ──
    gw_o = ExecutionGateway(task_id=TID_B, strategy_id=STRAT_B, symbol=SYMBOL_A,
                            execution_rules={"volume_type": "SHARES", "volume": 100,
                                             "price_type": "LIMIT", "order_validity": "DAY",
                                             "exec_timing": "next_open", "exec_vwap_min": 5})
    st_o = _paper_strategy(tid=TID_B, strat_id=STRAT_B)
    sig_o = Signal(action=Action.BUY, symbol=SYMBOL_A, volume=100,
                   price=10.41, reason="e2e240-daily-close-next-open")
    iid_o = gw_o.submit(st_o, sig_o, price=10.41, source="bar_daily",
                        event_ts=T_KNOWLEDGE, knowledge_ts=T_KNOWLEDGE,
                        trigger_on="bar_daily")
    assert iid_o is not None, "next_open Gateway 未生成延迟意图"
    with get_conn() as conn:
        intent_o = _row(conn, f"SELECT {EI._COLS} FROM exec_intent WHERE id=%s",
                        (iid_o,), EI._COLS.split(", "))
    assert intent_o["exec_policy"] == "next_open"
    assert _iso(intent_o["execute_after"]).startswith("2026-12-21T01:30:00")
    assert _iso(intent_o["execute_by"]).startswith("2026-12-21T01:31:00")
    plan_o = resolve_execution_plan("astock", "bar_daily", T_KNOWLEDGE,
                                    exec_timing="next_open", spec=spec)
    basis_o = build_window_basis_by_day(min_bars, plan_o.sessions, spec.tzinfo())["2026-12-21"]
    open_bar = next(b for b in min_bars if b["ts"].startswith("2026-12-21T01:31:00"))
    from src.strategy_framework.execution_kernel import basis_from_aggregates
    info_o = basis_from_aggregates(policy="next_open", agg=basis_o,
                                   anchor_open=float(open_bar["open"]),
                                   daily_open=None, prev_close=None)
    assert info_o["basis"] == "open" and info_o["exec_fallback"] == ""
    assert abs(float(info_o["exec_price"]) - float(open_bar["open"])) < 1e-6
    ctx_o = {
        "tid": TID_B, "strategy": st_o, "symbol": SYMBOL_A, "market": "astock",
        "market_spec": spec, "exec_is_paper": True,
        "exec_bars_provider": lambda kind, sym, a, b: (
            min_bars if kind == "bar_1min" else
            _bars("bar_1d", sym, a - timedelta(days=10), b + timedelta(days=1))),
        "exec_last_bar_ts": NOW_OPEN_EARLY.timestamp(),
        "alert": lambda title, body, code="": evidence.setdefault("alerts", []).append(code),
    }
    stats_early = PL.run_once(ctx_o, now=NOW_OPEN_EARLY)
    with get_conn() as conn:
        _cnt_early = conn.execute("SELECT count(*) FROM paper_trade_log WHERE live_task_id=%s",
                                  (TID_B,)).fetchone()[0]
    assert _cnt_early == 0, "09:30:10 首根 bar 未收盘不应提前成交"
    ctx_o["exec_last_bar_ts"] = NOW_OPEN.timestamp()
    stats_open = PL.run_once(ctx_o, now=NOW_OPEN)
    with get_conn() as conn:
        intent_o_after = _row(conn, f"SELECT {EI._COLS} FROM exec_intent WHERE id=%s",
                              (iid_o,), EI._COLS.split(", "))
        _fcols = ("symbol", "action", "volume", "price", "reason", "intent_id", "exec_meta")
        fills_o = [dict(zip(_fcols, r)) for r in conn.execute(
            "SELECT symbol, action, volume, price, reason, intent_id, exec_meta FROM paper_trade_log "
            "WHERE live_task_id=%s ORDER BY id", (TID_B,)).fetchall()]
    assert intent_o_after["status"] == "done", intent_o_after
    assert len(fills_o) == 1
    fo = fills_o[0]
    assert abs(float(fo["price"]) - float(open_bar["open"])) < 1e-6
    mo = fo["exec_meta"] if isinstance(fo["exec_meta"], dict) else json.loads(fo["exec_meta"] or "{}")
    assert mo["intent_id"] == iid_o and mo["basis"] == "open" and mo["policy"] == "next_open"
    assert bool(mo["exec_ts"]) and "intent_id=" not in fo["reason"]
    # 同策略回测侧 next_open 同价对齐
    cfg_bt_o = StrategyConfig(id=STRAT_B, name="E2E240", type="python",
                              symbol=SYMBOL_A, adapter="xtp", drive_freq="bar_daily",
                              params={"python_code": _code},
                              execution_rules={"volume_type": "SHARES", "volume": 100,
                                               "price_type": "LIMIT", "order_validity": "DAY",
                                               "exec_timing": "next_open", "exec_vwap_min": 5})
    bt_basis_o = build_window_basis_by_day(all_minute, plan_o.sessions, spec.tzinfo())
    res_o = BT.BacktestEngine(initial_capital=100_000.0).run(
        cfg_bt_o, daily, exec_basis_by_day=bt_basis_o, market_spec=spec, t_plus_days=1)
    trades_o = [t for t in res_o.trades if t.get("symbol") == SYMBOL_A and t.get("action") == "BUY"]
    assert trades_o and abs(float(trades_o[0]["price"]) - float(open_bar["open"])) < 1e-6
    evidence["paper_next_open"] = {
        "intent_id": iid_o, "execute_after": _iso(intent_o["execute_after"]),
        "execute_by": _iso(intent_o["execute_by"]), "status": intent_o_after["status"],
        "open_bar_ts": open_bar["ts"], "open_price": float(open_bar["open"]),
        "paper_price": float(fo["price"]), "backtest_price": float(trades_o[0]["price"]),
        "early_no_fill": stats_early, "window_stats": stats_open,
        "audit_reason": fo["reason"], "exec_meta": mo,
    }

    # ── 清理并断言残留为 0 ──
    _cleanup()
    with get_conn() as conn:
        left = {
            "exec_intent": conn.execute("SELECT count(*) FROM exec_intent WHERE task_id IN (%s,%s)", (TID_A, TID_B)).fetchone()[0],
            "paper_trade_log": conn.execute("SELECT count(*) FROM paper_trade_log WHERE live_task_id IN (%s,%s)", (TID_A, TID_B)).fetchone()[0],
            "signal_log": conn.execute("SELECT count(*) FROM signal_log WHERE strategy_id LIKE 'e2e238\\_%' OR strategy_id LIKE 'e2e240\\_%'").fetchone()[0],
            "order_log": conn.execute("SELECT count(*) FROM order_log WHERE signal_id IN "
                                      "(SELECT id FROM signal_log WHERE strategy_id LIKE 'e2e238\\_%' "
                                      "OR strategy_id LIKE 'e2e240\\_%')").fetchone()[0],
        }
    assert all(v == 0 for v in left.values()), left
    evidence["cleanup_residual"] = left
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
