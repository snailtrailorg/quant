"""批224：因子单源上下文（BarContext / FactorCalcFacade 绑定源窗）。"""
import pytest

from src.data_platform.factor_calc import CalcUnavailable, FactorCalcFacade
from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import BarContext, SeriesUnavailable, build_bar_ctx


def _bar():
    return {"close": 10.0, "high": 10.2, "low": 9.8, "open": 10.0, "volume": 100.0,
            "ts": "2026-01-02 09:31:00"}


def _hist(n=25):
    return [{"close": 9.0 + i * 0.1, "high": 9.2 + i * 0.1, "low": 8.8 + i * 0.1,
             "volume": 100.0 + i, "ts": f"t{i}"} for i in range(n)]


def test_bound_bar_context_allows_drive_source_only_within_window():
    ctx = build_bar_ctx(_bar(), _hist(25), drive_freq="bar_1min",
                        bound_input="bar_1min", bound_window=20)
    rows = ctx.series(ctx.drive_freq, 20)
    assert len(rows) == 20
    with pytest.raises(SeriesUnavailable, match="FACTOR_SOURCE_VIOLATION"):
        ctx.series("bar_daily", 20)
    with pytest.raises(SeriesUnavailable, match="FACTOR_WINDOW_INVALID"):
        ctx.series(ctx.drive_freq, 21)
    with pytest.raises(SeriesUnavailable, match="FACTOR_SOURCE_VIOLATION"):
        ctx.series(ctx.drive_freq, 5, scope="underlying")


def test_bound_tick_context_rejects_other_tick_kind():
    store = FactorDataStore()
    store.set_tick_events("tick_orderbook", [{"ts": "t1", "bid_vol": 100, "ask_vol": 40}])
    store.set_tick_events("tick_trade", [{"ts": "t1", "last_price": 10.0}])
    ctx = BarContext(close=10, high=10, low=10, open=10, volume=1,
                     bound_input="tick_orderbook", bound_window=100, data=store)
    assert ctx.tick_series("tick_orderbook", 10)[0]["bid_vol"] == 100
    with pytest.raises(SeriesUnavailable, match="FACTOR_SOURCE_VIOLATION"):
        ctx.tick_series("tick_trade", 10)
    with pytest.raises(SeriesUnavailable, match="FACTOR_SOURCE_VIOLATION"):
        ctx.tick_stat("tick_trade", 10)


def test_bound_calc_uses_bound_rows_only():
    ctx = build_bar_ctx(_bar(), _hist(25), drive_freq="bar_1min",
                        bound_input="bar_1min", bound_window=20)
    assert isinstance(ctx.calc, FactorCalcFacade)
    assert isinstance(ctx.calc.zscore("close", 20), float)
    with pytest.raises(CalcUnavailable, match="FACTOR_SOURCE_VIOLATION"):
        ctx.calc.zscore("close", 20, scope="underlying")
    with pytest.raises(CalcUnavailable, match="FACTOR_WINDOW_INVALID"):
        ctx.calc.zscore("close", 21)


def test_unbound_python_context_keeps_legacy_cross_source():
    from datetime import datetime
    store = FactorDataStore(own_daily=[{"ts": datetime(2026, 1, 1), "close": 9.0},
                                        {"ts": datetime(2026, 1, 1), "close": 9.5}],
                            bar_ts=datetime(2026, 1, 2))
    ctx = build_bar_ctx(_bar(), _hist(5), drive_freq="bar_minute", data=store)
    assert ctx.bound_input is None
    assert len(ctx.series("bar_daily", 2)) == 2
    assert ctx.calc.zscore("close", 2) >= 0  # legacy daily store path
