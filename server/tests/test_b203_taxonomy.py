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
        from src.quant_common.multifreq import MultiFreqAggregator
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


class TestReviewFixes:
    def test_flush_returns_symbol_freq_bar(self):
        from src.quant_common.multifreq import MultiFreqAggregator
        agg = MultiFreqAggregator(freqs=("5min",))
        agg.on_bar({"ts": "2024-01-02 09:01:00", "symbol": "A", "open": 10, "high": 11,
                    "low": 9, "close": 10, "volume": 100})
        out = agg.flush()
        assert len(out) == 1
        sym, freq, bar = out[0]
        assert sym == "A" and freq == "5min" and bar["close"] == 10

    def test_multi_symbol_separate_buckets(self):
        from src.quant_common.multifreq import MultiFreqAggregator
        agg = MultiFreqAggregator(freqs=("5min",))
        agg.on_bar({"ts": "2024-01-02 09:01:00", "symbol": "A",
                    "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100})
        agg.on_bar({"ts": "2024-01-02 09:01:00", "symbol": "B",
                    "open": 20, "high": 21, "low": 19, "close": 20, "volume": 200})
        out = {(s, f): b for s, f, b in agg.flush()}
        assert out[("A", "5min")]["close"] == 10
        assert out[("B", "5min")]["close"] == 20

    def test_legacy_config_mapped(self):
        from src.strategy_framework.strategy import Strategy, StrategyConfig
        cfg = StrategyConfig(id="t", name="t", type="astock_analysis", symbol="S",
                             adapter="xtp", signal_freq="bar_daily", exec_freq="bar_minute")
        st = Strategy(cfg, MagicMock())
        assert set(st.freqs) == {"bar_minute", "bar_daily"}

    def test_cron_hit_window(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from croniter import croniter
        now = datetime(2026, 12, 3, 9, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
        prev = croniter("0 9 * * 1-5", now).get_prev(datetime)
        assert 0 <= (now - prev).total_seconds() < 120

    def test_tick_loader_reads_valkey(self):
        """tick 供给：hub 写入 → store.load_tick_events 读回。"""
        from src.data_platform.factor_data import FactorDataStore
        from src.quant_common.redis_client import business_redis
        import json
        r = business_redis(socket_timeout=2, socket_connect_timeout=2)
        key = "tick:events:testacct:TESTSYM"
        r.delete(key)
        r.lpush(key, json.dumps({"bid_vol": 100, "ask_vol": 50}))
        store = FactorDataStore()
        store.load_tick_events("TESTSYM", "testacct", 10)
        assert store.tick_series("tick_orderbook", 10)[0]["bid_vol"] == 100
        r.delete(key)


class TestDayEndBucket:
    def test_cross_day_flush_not_dropped(self):
        """跨日：上一日尾桶入队（不丢），且新日首根不被当收盘桶。"""
        from src.quant_common.multifreq import MultiFreqAggregator
        agg = MultiFreqAggregator(freqs=("5min",))
        agg.on_bar({"ts": "2024-01-02 14:58:00", "symbol": "A",
                    "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100})
        # 新日首根：触发跨日
        out = agg.on_bar({"ts": "2024-01-03 09:31:00", "symbol": "A",
                          "open": 20, "high": 21, "low": 19, "close": 20, "volume": 200})
        assert "5min" not in out                       # 新日首根不冒充收盘桶
        tail = agg.pop_day_end()
        assert len(tail) == 1 and tail[0][1] == "5min"  # 上一日尾桶不丢
        assert tail[0][2]["close"] == 10
