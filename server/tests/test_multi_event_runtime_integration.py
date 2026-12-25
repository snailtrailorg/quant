"""批231：多事件源运行时接入（combo 事件路径 / 回测 / warmup / tick 边界 / worker helper）。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.strategy_framework.event_runtime import (
    Event, FactorState, SlotSpec, StrategyRuntime, Zone,
)
from src.strategy_framework.strategy import Action, Strategy, StrategyConfig


@pytest.fixture(scope="module", autouse=True)
def _load_factors():
    from src.strategy_framework.factor import load_factors_from_db
    load_factors_from_db()


def _cfg(factors, *, trigger_on=None, drive_freq="bar_minute", freqs=None,
         symbol="600000.XSHG", threshold_buy=0.0, threshold_sell=0.0):
    return StrategyConfig(
        id="it-231", name="it", type="combo", symbol=symbol, adapter="xtp",
        factors=factors,
        aggregator={"method": "weighted_sum", "threshold_buy": threshold_buy,
                    "threshold_sell": threshold_sell},
        drive_freq=drive_freq, freqs=freqs or [], trigger_on=trigger_on,
        execution_rules={"volume_type": "SHARES", "volume": 100, "volume_pct": 10,
                         "price_type": "LIMIT", "order_validity": "DAY"},
    )


def _bar(ts, close, symbol="600000.XSHG"):
    return {"ts": ts, "symbol": symbol, "open": close, "high": close * 1.01,
            "low": close * 0.99, "close": close, "volume": 1000.0}


def test_multi_source_trigger_gating_and_edge_dedup():
    cfg = _cfg([
        {"name": "preset_ma_dev", "source": "bar_1min", "weight": 1.0},
        {"name": "preset_ma_dev", "source": "bar_5min", "weight": 1.0},
    ], trigger_on="bar_1min")
    st = Strategy.from_config(cfg, MagicMock())
    captured = []
    with patch.object(Strategy, "place_order", lambda self, sig: captured.append(sig)):
        # 仅 bar_5min 事件 -> 非 trigger 只刷缓存，不发单/不评估
        st.process_event(st._make_event("bar_5min", "2026-01-02T09:30:00+08:00",
                                        _bar("2026-01-02T09:30:00+08:00", 10.0)))
        assert st._runtime.cache.get_all(st._runtime._weights.keys())
        assert captured == []
        # 首根 trigger 事件：bar_1min 首值=0（NEUTRAL），bar_5min 已就绪
        assert st.process_event(st._make_event("bar_1min", "2026-01-02T09:31:00+08:00",
                                               _bar("2026-01-02T09:31:00+08:00", 10.0))) is None
        # 越过阈值 -> 越线 BUY
        sig1 = st.process_event(st._make_event("bar_1min", "2026-01-02T09:32:00+08:00",
                                               _bar("2026-01-02T09:32:00+08:00", 11.0)))
        assert sig1 is not None and sig1.action == Action.BUY
        assert len(captured) == 1
        # 同区继续上涨不重复发单（edge 去重）
        sig2 = st.process_event(st._make_event("bar_1min", "2026-01-02T09:33:00+08:00",
                                               _bar("2026-01-02T09:33:00+08:00", 12.0)))
        assert sig2 is None and len(captured) == 1
        # 回落到阈值下重新武装后触发 SELL 沿
        sig3 = st.process_event(st._make_event("bar_1min", "2026-01-02T09:34:00+08:00",
                                               _bar("2026-01-02T09:34:00+08:00", 5.0)))
        assert sig3 is not None and sig3.action == Action.SELL
        assert len(captured) == 2


def test_hybrid_bar_and_daily_trigger_on_gating():
    cfg = _cfg([
        {"name": "preset_ma_dev", "source": "bar_1min", "weight": 0.5},
        {"name": "preset_ma_dev", "source": "bar_daily", "weight": 0.5},
    ], trigger_on="bar_1min")
    st = Strategy.from_config(cfg, MagicMock())
    with patch.object(Strategy, "place_order", lambda self, sig: None):
        # 只有分钟事件，日线槽未就绪 -> HOLD（不乘权重重归一化）
        assert st.process_event(st._make_event("bar_1min", "2026-01-02T09:31:00+08:00",
                                               _bar("2026-01-02T09:31:00+08:00", 11.0))) is None
        # 日线事件只刷缓存不触发
        assert st.process_event(st._make_event("bar_daily", "2026-01-01T15:00:00+08:00",
                                               _bar("2026-01-01T15:00:00+08:00", 11.0))) is None
        sig = st.process_event(st._make_event("bar_1min", "2026-01-02T09:32:00+08:00",
                                              _bar("2026-01-02T09:32:00+08:00", 12.0)))
        assert sig is not None and sig.action == Action.BUY


def test_missing_slot_and_trigger_on_required_validation():
    cfg = _cfg([
        {"name": "preset_ma_dev", "source": "bar_1min", "weight": 1.0},
        {"name": "preset_ma_dev", "source": "bar_5min", "weight": 1.0},
    ], trigger_on="bar_1min")
    st = Strategy.from_config(cfg, MagicMock())
    with patch.object(Strategy, "place_order", lambda self, sig: None):
        assert st.process_event(st._make_event("bar_1min", "t1", _bar("t1", 11.0))) is None
    with pytest.raises(ValueError, match="STRATEGY_TRIGGER_REQUIRED"):
        Strategy.from_config(_cfg([
            {"name": "preset_ma_dev", "source": "bar_1min", "weight": 1.0},
            {"name": "preset_ma_dev", "source": "bar_5min", "weight": 1.0},
        ], trigger_on=None), MagicMock())
    with pytest.raises(ValueError, match="FACTOR_SOURCE_INVALID"):
        Strategy.from_config(_cfg([
            {"name": "preset_tick_price_momentum", "source": "tick_orderbook", "weight": 1.0},
        ]), MagicMock())


def test_runtime_stale_and_error_hold_with_explicit_now():
    class _F:
        def __init__(self, val=1.0, boom=False):
            self.val, self.boom = val, boom
        def compute(self, ctx):
            if self.boom:
                raise RuntimeError("boom")
            return self.val

    state = {"boom": False}
    def provider(name):
        return {"cls": lambda: _F(1.0, state["boom"]), "window": 5, "params": {}}

    slots = [SlotSpec("f", "bar_1min", 1.0, max_age_ms=1000),
             SlotSpec("g", "bar_5min", 1.0, max_age_ms=1000)]
    rt = StrategyRuntime(slots, provider, threshold_buy=0.5, threshold_sell=-0.5,
                         trigger_on="bar_1min")
    def _ev(ts, src="bar_1min"):
        # 用 crypto 24/7 市场测 STALE（避免 A股休市时段跳过过期判定）
        return Event("S", "crypto", "a", "m", src, ts, 1.0, payload={"close": 1.0})
    assert rt.apply(_ev("t0", "bar_5min"), now=10.0, emit=False) is None
    assert rt.apply(_ev("t0b", "bar_1min"), now=10.0) is not None   # BUY（两槽就绪）
    assert rt.apply(_ev("t2"), now=10.2) is None                    # 同区不重复
    # 非 trigger 槽 g 久未更新 -> 过期 STALE -> HOLD 且 zone 复位 UNKNOWN
    assert rt.apply(_ev("t3"), now=12.0) is None
    assert rt.trigger.zone(rt.identity) == Zone.UNKNOWN
    state["boom"] = True
    rt.apply(_ev("t4"), now=12.1)
    st = rt.cache.get_all(rt._weights.keys())
    assert any(v.status == "ERROR" for v in st.values())
    state["boom"] = False
    rt.apply(_ev("t4b", "bar_5min"), now=12.15, emit=False)        # 刷新非 trigger 槽
    assert rt.apply(_ev("t5"), now=12.2) is not None              # 恢复后越线重新触发 BUY


def test_warmup_replays_without_orders_then_triggers_and_restart_rebuild():
    cfg = _cfg([{"name": "preset_ma_dev", "source": "bar_5min", "weight": 1.0}], trigger_on="bar_5min")
    st = Strategy.from_config(cfg, MagicMock())
    def _ts(n):
        return (datetime(2026, 1, 2, 9, 30) + timedelta(minutes=n)).strftime("%Y-%m-%d %H:%M:%S")
    warm = [st._make_event("bar_5min", _ts(i), _bar(_ts(i), 10.0 + i)) for i in range(5)]
    st.warmup_events(warm)
    assert st._runtime.cache.get_all(st._runtime._weights.keys())
    captured = []
    with patch.object(Strategy, "place_order", lambda self, sig: captured.append(sig)):
        st.process_event(st._make_event("bar_5min", _ts(60), _bar(_ts(60), 20.0)))
    assert len(captured) == 1 and captured[0].action == Action.BUY
    # 重启重建：新实例 warmup 后同样 READY，首个越线事件触发一次
    st2 = Strategy.from_config(cfg, MagicMock())
    st2.warmup_events([st2._make_event("bar_5min", _ts(0), _bar(_ts(0), 10.0))])
    captured2 = []
    with patch.object(Strategy, "place_order", lambda self, sig: captured2.append(sig)):
        st2.process_event(st2._make_event("bar_5min", _ts(120), _bar(_ts(120), 20.0)))
    assert len(captured2) == 1


def test_backtest_matches_simulated_events_and_edge_semantics():
    from src.strategy_framework.backtest import BacktestEngine
    base = datetime(2026, 1, 1)
    bars = []
    price = 10.0
    for i in range(80):
        price = price * 1.01 if i < 50 else price * 0.97
        # 跨 2 个业务日（各 40 根）：验证 T+1 当日冻结、次日解冻
        ts = (base + timedelta(days=i // 40, minutes=i % 40)).strftime("%Y-%m-%d %H:%M:%S")
        bars.append(_bar(ts, round(price, 4)))
    cfg = _cfg([{"name": "preset_ma_dev", "source": "bar_1min", "weight": 1.0}],
               trigger_on="bar_1min")
    engine = BacktestEngine(initial_capital=1_000_000)
    result = engine.run(cfg, bars, shares_per_trade=100)
    assert (result.metrics or {}).get("error") is None
    assert result.trades, "应产生至少一笔交易"
    # 手工同事件序列回放，action/price 与回测 trade 一致（确定性同源）
    # 批236：A股 T+1 业务日冻结——当日买入不可卖，次日释放；只过滤 SELL，保留 BUY
    manual = Strategy.from_config(cfg, MagicMock())
    manual._bt_portfolio_provider = lambda: (1_000_000.0, 0)
    orders = []
    frozen = []  # [(buy_day, qty)]
    with patch.object(Strategy, "place_order",
                      lambda self, sig: orders.append([sig.action.name, sig.price])):
        for i, b in enumerate(bars):
            day = (base + timedelta(days=i // 40, minutes=i % 40)).date()
            before = len(orders)
            manual.process_event(manual._make_event("bar_1min", str(b["ts"]), b))
            kept = []
            for act, px in orders[before:]:
                if act == "SELL" and any((day - d).days < 1 for d, _ in frozen):
                    continue
                if act == "BUY":
                    frozen.append((day, 100))
                kept.append([act, px])
            orders[before:] = kept
            frozen = [(d, q) for d, q in frozen if (day - d).days < 1]
    bt_orders = [(t["action"], round(t["price"], 4)) for t in result.trades]
    assert [(a, round(p, 4)) for a, p in orders] == bt_orders
    assert any(a == "SELL" for a, _ in orders), "次日解冻后应有卖出成交"


def test_tick_strategy_backtest_rejected():
    from src.strategy_framework.backtest import BacktestEngine
    cfg = _cfg([{"name": "preset_order_book_imbalance", "source": "tick_orderbook", "weight": 1.0}],
               trigger_on="tick_orderbook")
    res = BacktestEngine().run(cfg, [_bar("2026-01-01 09:31:00", 10.0)])
    assert "TICK_NOT_BACKTESTABLE" in (res.metrics or {}).get("error", "")


def test_warmup_from_history_multi_freq_and_daily():
    cfg = _cfg([
        {"name": "preset_ma_dev", "source": "bar_1min", "weight": 0.5},
        {"name": "preset_ma_dev", "source": "bar_daily", "weight": 0.5},
    ], trigger_on="bar_1min")
    st = Strategy.from_config(cfg, MagicMock())
    base = datetime(2026, 1, 1, 9, 30)
    hist = [_bar((base + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"), 10.0 + i * 0.1)
            for i in range(30)]
    daily = [_bar((datetime(2025, 12, 20) + timedelta(days=i)).strftime("%Y-%m-%d"), 9.0 + i * 0.1)
             for i in range(10)]
    st.warmup_from_history(history=hist, daily_rows=daily, account_id="acct",
                           md_code="md-xtp", market="astock")
    states = st._runtime.cache.get_all(st._runtime._weights.keys())
    assert len(states) == 2 and all(s.status == "READY" for s in states.values())


def test_py_daily_wants_and_daily_feed_dispatch():
    from src.strategy_runner.hub_worker import _py_wants_daily_only
    py_daily = StrategyConfig(id="pd", name="pd", type="python", symbol="600000.XSHG",
                              adapter="xtp", drive_freq="bar_daily",
                              params={"python_code": "def on_bar(ctx):\n    return ctx.hold()\n"})
    assert _py_wants_daily_only(Strategy.from_config(py_daily, MagicMock())) is True
    py_min = StrategyConfig(id="pm", name="pm", type="python", symbol="600000.XSHG",
                            adapter="xtp", drive_freq="bar_minute",
                            params={"python_code": "def on_bar(ctx):\n    return ctx.hold()\n"})
    assert _py_wants_daily_only(Strategy.from_config(py_min, MagicMock())) is False
    # Python 日线策略 on_bar(freq=bar_daily) 吃日线事件
    st = Strategy.from_config(py_daily, MagicMock())
    sig = st.on_bar(_bar("2026-01-02", 10.0), [], freq="bar_daily")
    assert sig is not None and sig.action == Action.HOLD
