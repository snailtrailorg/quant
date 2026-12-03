"""批203 · 因子正名 + 通用多周期 + tick_factor 行为断言。

真源：flow/方案/批203-tick因子与多周期框架-方案.md §4。
"""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from src.quant_common.contract import DATA_KINDS, KIND_TEMPORALITY
from src.strategy_framework.factor import (
    SERIES_FREQS, SUPPLIED_NEEDS, BarContext, build_bar_ctx,
)


class TestTaxonomy:
    def test_freq_family_in_vocab(self):
        for k in ("bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h"):
            assert k in DATA_KINDS and k in SERIES_FREQS and k in SUPPLIED_NEEDS
            assert "historical" in KIND_TEMPORALITY[k]

    def test_type_renamed_in_db(self):
        from src.data_platform.db import get_conn
        with get_conn() as c:
            types = {r[0] for r in c.execute("select distinct type from factor_def")}
        assert "bar_factor" in types
        assert "python" not in types

    def test_stream_tick_not_placeholder(self):
        from src.strategy_framework.factor import L2_PLACEHOLDER_KINDS
        assert "stream_tick" not in L2_PLACEHOLDER_KINDS


class TestFreqSeriesView:
    def test_arbitrary_freq_series(self):
        from src.data_platform.factor_data import FactorDataStore
        store = FactorDataStore(bar_ts="2024-01-02 10:30")
        store.set_freq_rows("bar_5min", [{"ts": "2024-01-02 09:35", "close": 100.0}])
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_5min", data=store)
        assert ctx.series("bar_5min", 2)[0]["close"] == 100.0

    def test_daily_alias_same_pit(self):
        """bar_1d 与 bar_daily 共用严格日界沿。"""
        from src.data_platform.factor_data import FactorDataStore
        rows = [{"ts": "2024-01-01", "close": 100.0}, {"ts": "2024-01-02", "close": 999.0}]
        store = FactorDataStore(own_daily=rows, bar_ts="2024-01-02 10:30")
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_daily", data=store)
        assert ctx.series("bar_1d", 2)[0]["close"] == 100.0   # 当日 999 被裁


class TestMultiFreqAggregator:
    def test_ohlc_correct(self):
        """5min 由 1min 正确聚合：high=max, low=min（非拼 OHLC）。"""
        from src.md_hub.multifreq import MultiFreqAggregator
        agg = MultiFreqAggregator(freqs=("5min",))
        bars = []
        for m in (1, 2, 3, 4, 5, 6):
            bar = {"ts": f"2024-01-02 09:{m:02d}:00", "open": 10 + m, "high": 10 + m + 0.5,
                   "low": 10 + m - 0.5, "close": 10 + m, "volume": 100}
            out = agg.on_bar(bar)
            if "5min" in out:
                bars.append(out["5min"])
        assert len(bars) == 1
        b = bars[0]
        assert b["high"] == 14.5 and b["low"] == 10.5   # [09:00,09:05) 桶内 max/min（非拼 OHLC）


class TestTickFactor:
    def test_obi(self):
        from src.strategy_framework.factor import build_bar_ctx
        ctx = build_bar_ctx({"close": 10.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_1min")
        ctx.data.set_tick_events("tick_orderbook", [
            {"bid_vol": 100, "ask_vol": 50}, {"bid_vol": 80, "ask_vol": 120},
        ])
        obi = ctx.tick_stat("tick_orderbook", 10, "obi")
        assert obi == pytest.approx((180 - 170) / 350)

    def test_tick_stat_unknown(self):
        from src.strategy_framework.factor import SeriesUnavailable, build_bar_ctx
        ctx = build_bar_ctx({"close": 10.0, "ts": "t"}, [], drive_freq="bar_1min")
        with pytest.raises(SeriesUnavailable):
            ctx.tick_stat("tick_trade", 10, "bogus")


class TestOnBarFreq:
    def test_dispatch_bar_keeps_positional_history(self):
        from src.strategy_framework.strategy import Strategy, StrategyConfig
        cfg = StrategyConfig(id="t", name="t", type="astock_analysis", symbol="S",
                             adapter="xtp")
        st = Strategy(cfg, MagicMock())
        with MagicMock() as m:
            st.on_bar = m
            st.dispatch_bar({"close": 10.0}, "bar_5min", [{"close": 9.0}])
            m.assert_called_once_with({"close": 10.0}, [{"close": 9.0}], freq="bar_5min")
