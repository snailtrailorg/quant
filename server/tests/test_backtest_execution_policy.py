"""批236 回测执行语义与数据供给：T+1 窗口成交 / 基准降级 / T+1 冻结 / 数量延迟解析 / 回归。"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import specs as S
from src.strategy_framework.execution_kernel import build_window_basis_by_day
from src.strategy_framework import execution_policy as EP
from src.strategy_framework.backtest import BacktestAdapter, BacktestEngine
from src.strategy_framework.adapters import Order
from src.strategy_framework.strategy import StrategyConfig

ASTOCK_SESSIONS = [
    {"phase": "pre", "start": "09:15", "end": "09:20", "cancel": True},
    {"phase": "auction", "start": "09:20", "end": "09:25", "cancel": False},
    {"phase": "open", "start": "09:30", "end": "11:30"},
    {"phase": "lunch", "start": "11:30", "end": "13:00"},
    {"phase": "open", "start": "13:00", "end": "14:57"},
    {"phase": "close_auct", "start": "14:57", "end": "15:00", "scope": "XSHE|BJSE|XSHG:STAR"},
]
CRYPTO_SESSIONS = [{"phase": "open", "start": "00:00", "end": "24:00"}]


def _astock_spec(calendar="trade_cal"):
    return S.MarketSpec("astock", "+08:00", calendar, "15:00", ASTOCK_SESSIONS, ["bar"],
                        deferred_exec_policy="next_vwap", default_vwap_minutes=5)


def _crypto_spec():
    return S.MarketSpec("crypto", "UTC", "none", "00:00", CRYPTO_SESSIONS, ["bar"],
                        deferred_exec_policy="immediate", default_vwap_minutes=0)


def _cal_conn(closed: set[str] | None = None):
    closed = closed or set()
    conn = MagicMock()
    conn.__enter__.return_value = conn

    def _execute(sql, params=None):
        c = MagicMock()
        if "market_hours" in sql:
            if params and params[0] != "astock_main":
                c.fetchone.return_value = None
            else:
                c.fetchone.return_value = (
                    "+08:00", "trade_cal", "15:00",
                    [{"phase": "auction", "start": "09:15", "end": "09:25"},
                     {"phase": "open", "start": "09:30", "end": "11:30"},
                     {"phase": "open", "start": "13:00", "end": "15:00"}])
            return c
        if "cal_date>=" in sql:
            d0, d1 = date.fromisoformat(params[0]), date.fromisoformat(params[1])
            days = []
            cur = d0
            while cur < d1 and len(days) < 20000:
                if cur.weekday() < 5 and cur.isoformat() not in closed:
                    days.append((cur.isoformat(),))
                cur += timedelta(days=1)
            c.fetchall.return_value = days
            c.fetchone.return_value = (0,)
            return c
        d = params[0] if params else ""
        if isinstance(d, datetime):
            d = d.date()
        s = str(d)
        is_open = 0 if s in closed else (1 if date.fromisoformat(s).weekday() < 5 else 0)
        c.fetchone.return_value = (is_open,)
        return c
    conn.execute.side_effect = _execute
    return conn


def _daily_bars(days, price=10.0):
    return [{"symbol": "600000.XSHG", "freq": "1D", "ts": f"{d}T00:00:00+08:00",
             "open": price, "high": price + 0.5, "low": price - 0.5, "close": price,
             "volume": 1000.0, "amount": price * 1000.0} for d in days]


def _rules(**overrides):
    out = {"exec_timing": "", "exec_vwap_min": 5, "volume_type": "SHARES", "volume": 100,
           "volume_pct": 10, "price_type": "LIMIT", "order_validity": "DAY"}
    out.update(overrides)
    return out


def _py_cfg(rules=None, drive_freq="bar_daily", code=None):
    code = code or (
        "def on_bar(ctx):\n"
        "    c = ctx.get_state('n', 0)\n"
        "    ctx.set_state('n', c + 1)\n"
        "    if c == 0:\n        return ctx.buy()\n"
        "    if c == 2:\n        return ctx.sell()\n"
        "    return ctx.hold()\n")
    return StrategyConfig(
        id="bt236", name="bt236", type="python", symbol="600000.XSHG", adapter="xtp",
        drive_freq=drive_freq, params={"mode": "python", "python_code": code},
        execution_rules=rules or _rules())


_BUY_ONLY_CODE = ("def on_bar(ctx):\n"
                  "    if ctx.get_state('n', 0) == 0:\n"
                  "        ctx.set_state('n', 1)\n        return ctx.buy()\n"
                  "    return ctx.hold()\n")


def _basis(day, *, vwap=10.2, open_px=10.0, high=10.4, low=10.1,
           basis="vwap", fallback_reason="", suspended=False):
    return {day: {"open": open_px, "vwap": vwap, "basis": basis,
                  "fallback_reason": fallback_reason, "high": high, "low": low,
                  "suspended": suspended}}


def test_daily_auto_signal_executes_next_vwap_window():
    spec = _astock_spec()
    days = ["2026-12-24", "2026-12-28", "2026-12-29"]
    bars = _daily_bars(days)
    with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
        res = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(code=_BUY_ONLY_CODE), bars, market_spec=spec, t_plus_days=1,
            exec_basis_by_day=_basis("2026-12-28"))
    assert len(res.trades) == 1
    tr = res.trades[0]
    assert tr["ts"] == "2026-12-28T09:35:00+08:00"     # T+1 窗口末，非 T 日收盘
    assert tr["price"] == pytest.approx(10.2)
    assert tr["signal_ts"] == "2026-12-24T15:00:00+08:00"
    assert tr["basis"] == "vwap" and tr["exec_fallback"] == ""
    assert len(res.daily_values) == 3
    assert res.daily_values[0]["position"] == 0         # 信号日不成交
    assert res.daily_values[1]["position"] == 100       # 执行日收盘已持仓
    st = res.metrics["execution_intents"]
    assert st["created"] == 1 and st["done"] == 1 and st["vwap_basis"] == 1


def test_missing_minute_basis_falls_back_to_daily_open():
    spec = _astock_spec()
    bars = _daily_bars(["2026-12-24", "2026-12-28"])
    with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
        res = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(), bars, market_spec=spec, t_plus_days=1, exec_basis_by_day={})
    assert len(res.trades) == 1
    assert res.trades[0]["price"] == pytest.approx(10.0)
    assert res.trades[0]["basis"] == "open" and res.trades[0]["exec_fallback"] == "open"
    assert res.metrics["execution_intents"]["open_fallback"] == 1
    assert any("EXEC_INTENT FILL" in lg["msg"] and "fallback_reason=no_minute_bars" in lg["msg"]
               for lg in res.logs)


def test_no_volume_uses_minute_open():
    spec = _astock_spec()
    bars = _daily_bars(["2026-12-24", "2026-12-28"])
    basis = _basis("2026-12-28", vwap=None, open_px=10.1, basis="open",
                   fallback_reason="no_volume", high=None, low=None)
    with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
        res = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(), bars, market_spec=spec, t_plus_days=1, exec_basis_by_day=basis)
    assert len(res.trades) == 1
    assert res.trades[0]["price"] == pytest.approx(10.1)
    assert res.trades[0]["exec_fallback"] == "open"


def test_suspended_window_expires_without_trade():
    spec = _astock_spec()
    bars = _daily_bars(["2026-12-24", "2026-12-28"])
    basis = _basis("2026-12-28", suspended=True)
    with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
        res = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(), bars, market_spec=spec, t_plus_days=1, exec_basis_by_day=basis)
    assert res.trades == []
    assert res.metrics["execution_intents"]["expired"] == 1
    assert any("reason=suspended" in lg["msg"] for lg in res.logs)


def test_one_word_limit_lock_directional():
    # 延迟意图方向敏感一字板：一字涨停 BUY 拒、SELL 放行
    adapter = BacktestAdapter()
    buy = Order(symbol="600000.XSHG", action="BUY", volume=100, price=11.0)
    sell = Order(symbol="600000.XSHG", action="SELL", volume=100, price=11.0)
    assert adapter.send_order(buy, exec_price=11.0, exec_high=11.0, exec_low=11.0,
                              exec_ref_close=10.0) is None
    assert adapter.send_order(sell, exec_price=11.0, exec_high=11.0, exec_low=11.0,
                              exec_ref_close=10.0) is not None
    assert [r["reason"] for r in adapter.rejected_limit] == ["limit_lock"]
    # 回测路径：一字涨停 BUY 意图拒单并写日志
    spec = _astock_spec()
    bars = _daily_bars(["2026-12-24", "2026-12-28"])
    bars[1].update({"open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0})
    one_word = _basis("2026-12-28", vwap=11.0, open_px=11.0, high=11.0, low=11.0)
    with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
        rb = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(code=_BUY_ONLY_CODE), bars, market_spec=spec, t_plus_days=1,
            exec_basis_by_day=one_word)
    assert rb.trades == []
    assert any("reason=limit_lock" in lg["msg"] for lg in rb.logs)


def test_t_plus_business_day_freeze_blocks_same_day_sell():
    spec = _astock_spec()
    bars = [
        {"symbol": "600000.XSHG", "freq": "1min", "ts": ts,
         "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
         "volume": 1000.0, "amount": 10000.0}
        for ts in ("2026-12-24T09:31:00+08:00", "2026-12-24T09:32:00+08:00",
                   "2026-12-25T09:31:00+08:00")
    ]
    code = ("def on_bar(ctx):\n"
            "    c = ctx.get_state('n', 0)\n"
            "    ctx.set_state('n', c + 1)\n"
            "    if c == 0:\n        return ctx.buy()\n"
            "    if c in (1, 2):\n        return ctx.sell()\n"
            "    return ctx.hold()\n")
    with patch.object(S, "get_conn", return_value=_cal_conn()):
        res = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(_rules(exec_timing="immediate"), drive_freq="bar_1min", code=code),
            bars, market_spec=spec, t_plus_days=1)
    assert [t["action"] for t in res.trades] == ["BUY", "SELL"]  # 当日 SELL 被 T+1 拦；次日放行
    # 批242 U-4：canonical end-slot，bar_close_ts 恒等（09:31 bar 知识时刻=09:31）
    assert res.trades[0]["ts"] == "2026-12-24T09:31:00+08:00"
    assert res.trades[1]["ts"] == "2026-12-25T09:31:00+08:00"
    assert "EXEC_INTENT SELL 截断到可卖仓" in " | ".join(lg["msg"] for lg in res.logs)


def test_percent_volume_recomputed_at_execution_window():
    spec = _astock_spec()
    bars = _daily_bars(["2026-12-24", "2026-12-28"])
    # T 日价 10 → T 日算死为 5000 股；执行窗 VWAP=20 → 应重算为 2500 股
    basis = _basis("2026-12-28", vwap=20.0, open_px=20.0, high=20.4, low=19.9)
    with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
        res = BacktestEngine(initial_capital=100_000).run(
            _py_cfg(_rules(volume_type="PERCENT", volume_pct=50)),
            bars, market_spec=spec, t_plus_days=1, exec_basis_by_day=basis)
    assert len(res.trades) == 1
    assert res.trades[0]["volume"] == 2500
    assert res.trades[0]["price"] == pytest.approx(20.0)


def test_immediate_regression_legacy_bars_and_crypto():
    # legacy naive 00:00 bars + bar_minute 驱动 → 即时同 bar 收盘成交
    legacy_bars = [{"ts": datetime(2026, 1, i + 1), "open": 10.0, "high": 11.0,
                    "low": 9.0, "close": 10.0 + i * 0.1, "volume": 100.0} for i in range(3)]
    code = ("def on_bar(ctx):\n"
            "    if ctx.get_state('n', 0) == 0:\n"
            "        ctx.set_state('n', 1)\n        return ctx.buy()\n"
            "    return ctx.hold()\n")
    with patch.object(S, "get_conn", return_value=_cal_conn()):
        r1 = BacktestEngine().run(
            _py_cfg(_rules(), drive_freq="bar_minute", code=code), legacy_bars, t_plus_days=1)
    assert len(r1.trades) == 1
    assert r1.trades[0]["price"] == pytest.approx(10.0)
    # 批242 U-4：canonical end-slot，bar_minute 收盘=ts 本身（naive 00:00 按 market tz 补时区）
    assert r1.trades[0]["ts"] == "2026-01-01T00:00:00+08:00"
    # crypto 24x7 日线 auto → immediate，不延迟
    c_bars = [{"symbol": "BTCUSDT.XBIN", "freq": "1D", "ts": f"2026-12-2{d}T00:00:00+00:00",
               "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
               "volume": 10.0, "amount": 1000.0} for d in (4, 5)]
    c_cfg = _py_cfg(_rules(), drive_freq="bar_daily", code=code)
    c_cfg.symbol = "BTCUSDT.XBIN"
    c_cfg.adapter = "binance_perp"
    r2 = BacktestEngine().run(c_cfg, c_bars, market_spec=_crypto_spec(), t_plus_days=0)
    assert len(r2.trades) == 1
    assert r2.trades[0]["ts"] == c_bars[0]["ts"]
    assert r2.metrics["execution_intents"]["created"] == 0


def test_build_exec_basis_by_day_window_vwap_cross_lunch():
    spec = _astock_spec("none")
    plan = EP.ExecutionPlan(
        policy="next_vwap", knowledge_ts="2026-12-24T15:00:00+08:00",
        execute_after="2026-12-28T09:30:00+08:00", execute_by="2026-12-28T13:30:00+08:00",
        sessions=[("2026-12-28T09:30:00+08:00", "2026-12-28T11:30:00+08:00"),
                  ("2026-12-28T13:00:00+08:00", "2026-12-28T13:30:00+08:00")],
        vwap_minutes=150, price_basis="vwap", slices=150)
    # 批242 U-4：canonical end-slot（起始标注样本整体 +1min）
    minute_bars = [
        {"ts": "2026-12-28T09:31:00+08:00", "open": 10.0, "high": 10.2, "low": 9.9,
         "close": 10.1, "volume": 100.0, "amount": 1010.0},
        {"ts": "2026-12-28T09:32:00+08:00", "open": 10.1, "high": 10.3, "low": 10.0,
         "close": 10.2, "volume": 200.0, "amount": 2040.0},
        {"ts": "2026-12-28T14:01:00+08:00", "open": 99.0, "high": 99.0, "low": 99.0,
         "close": 99.0, "volume": 100.0, "amount": 9900.0},   # 窗外，须排除
        {"ts": "2026-12-29T09:31:00+08:00", "open": 20.0, "high": 20.0, "low": 20.0,
         "close": 20.0, "volume": 0.0, "amount": 0.0},         # 零成交→分钟 open 降级（非停牌）
        {"ts": "2026-12-30T09:31:00+08:00", "open": 0.0, "high": 0.0, "low": 0.0,
         "close": 0.0, "volume": 0.0, "amount": 0.0},          # 无正价→停牌
    ]
    out = build_window_basis_by_day(minute_bars, plan.sessions, spec.tzinfo())
    d28 = out["2026-12-28"]
    assert d28["basis"] == "vwap"
    assert d28["vwap"] == pytest.approx((1010.0 + 2040.0) / 300.0)
    assert d28["high"] == pytest.approx(10.3) and d28["low"] == pytest.approx(9.9)
    assert d28["open"] == pytest.approx(10.0)
    assert out["2026-12-29"]["suspended"] is False
    assert out["2026-12-29"]["basis"] == "open"
    assert out["2026-12-29"]["open"] == pytest.approx(20.0)
    assert out["2026-12-29"]["fallback_reason"] == "no_volume"
    assert out["2026-12-30"]["suspended"] is True


def test_new_exec_path_has_no_market_name_branch():
    src = (Path(__file__).resolve().parents[1] / "src/strategy_framework/backtest.py").read_text()
    tree = ast.parse(src)
    targets = {"_bar_source_default", "_close_anchor_ts",
               "_bt_dispatch_order", "_execute_due_intents"}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in targets:
            found.add(node.name)
            strs = [n.value for n in ast.walk(node)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            assert not any(s in ("astock", "crypto") for s in strs), node.name
    assert found == targets
    assert "resolve_execution_plan(" in src
    # 批240：禁止类级 Strategy.place_order monkey-patch
    assert "Strategy.place_order =" not in src
    assert "strategy.order_dispatcher = _bt_dispatch_order" in src
