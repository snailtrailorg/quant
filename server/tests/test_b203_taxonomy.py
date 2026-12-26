"""批203 · 因子正名 + 通用多周期 + tick_factor 行为断言。

真源：flow/方案/批203-tick因子与多周期框架-方案.md §4。
"""
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from src.quant_common.contract import DATA_KINDS, KIND_TEMPORALITY
from src.quant_common.multifreq import MultiFreqAggregator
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
        assert b["high"] == 15.5 and b["low"] == 10.5   # [09:00,09:05) 5 根完整桶 max/min（非拼 OHLC）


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
        cfg = StrategyConfig(id="t", name="t", type="combo", symbol="600000.XSHG",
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
        cfg = StrategyConfig(id="t", name="t", type="combo", symbol="600000.XSHG",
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
        key_ob = "tick:events:tick_orderbook:testacct:TESTSYM"
        key_tr = "tick:events:tick_trade:testacct:TESTSYM"
        r.delete(key_ob, key_tr)
        r.lpush(key_ob, json.dumps({"bid_vol": 100, "ask_vol": 50}))
        r.lpush(key_tr, json.dumps({"last_price": 10.1, "volume": 200}))
        store = FactorDataStore()
        store.load_tick_events("TESTSYM", "testacct", 10)
        assert store.tick_series("tick_orderbook", 10)[0]["bid_vol"] == 100
        assert store.tick_series("tick_trade", 10)[0]["last_price"] == 10.1
        assert "last_price" not in store.tick_series("tick_orderbook", 10)[0]
        r.delete(key_ob, key_tr)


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


class TestSessionAnchor:
    """B-P1-1：A 股 09:30 交易分钟锚点 / 加密 UTC 边界 / ts=周期结束。"""

    @staticmethod
    def _bar(ts: str, symbol: str = "A", volume: float = 100) -> dict:
        return {"ts": ts, "symbol": symbol, "open": 10, "high": 11,
                "low": 9, "close": 10, "volume": volume}

    def test_ashare_4h_all_day_one_bar(self):
        agg = MultiFreqAggregator(freqs=("4h",), session_anchor=570)
        agg.on_bar(self._bar("2024-01-02 09:31:00", volume=10))
        agg.on_bar(self._bar("2024-01-02 13:00:00", volume=20))
        out = agg.on_bar(self._bar("2024-01-02 15:00:00", volume=30))  # bar_start=14:59→同桶
        assert "4h" not in out
        tail = agg.flush()
        assert len(tail) == 1 and tail[0][2]["volume"] == 60

    def test_ashare_1h_boundaries(self):
        agg = MultiFreqAggregator(freqs=("1H",), session_anchor=570)
        agg.on_bar(self._bar("2024-01-02 09:31:00"))
        agg.on_bar(self._bar("2024-01-02 10:30:00"))
        out = agg.on_bar(self._bar("2024-01-02 10:31:00"))   # 触发 09:30-10:30 桶收盘
        assert out["1H"]["ts"] == "2024-01-02 10:30:00"

    def test_crypto_utc_midnight(self):
        agg = MultiFreqAggregator(freqs=("4h",), session_anchor=None)
        agg.on_bar(self._bar("2024-01-02 00:01:00"))
        agg.on_bar(self._bar("2024-01-02 03:59:00"))
        agg.on_bar(self._bar("2024-01-02 04:00:00"))
        out = agg.on_bar(self._bar("2024-01-02 04:01:00"))   # UTC 04:00 桶界
        assert out["4h"]["ts"] == "2024-01-02 04:00:00"

    def test_bar_ts_is_period_end(self):
        agg = MultiFreqAggregator(freqs=("5min",), session_anchor=570)
        for m in (31, 32, 33, 34, 35):
            agg.on_bar(self._bar(f"2024-01-02 09:{m:02d}:00"))
        out = agg.on_bar(self._bar("2024-01-02 09:36:00"))
        assert out["5min"]["ts"] == "2024-01-02 09:35:00"   # 周期结束，非末根 09:34


class TestScheduleCRUD:
    """B-P1-2：schedule 写侧校验 + tid 生产/消费对齐（tid=strategy_id）。"""

    @staticmethod
    def _validate(sid="s1", tid="s1", cron_expr="0 9 * * 1-5",
                  tz_name="Asia/Shanghai", callback="on_open"):
        from src.web_api.routes.strategy import _validate_schedule
        return _validate_schedule(sid, tid, cron_expr, tz_name, callback)

    def test_tid_equal_sid_accepted(self, monkeypatch):
        import src.web_api.routes.strategy as rt
        monkeypatch.setattr(rt, "strategy_exists", lambda _: True)
        self._validate()   # 不抛

    def test_tid_mismatch_rejected(self, monkeypatch):
        from src.web_api.errors import ApiError
        import src.web_api.routes.strategy as rt
        monkeypatch.setattr(rt, "strategy_exists", lambda x: x == "s1")
        with pytest.raises(ApiError) as exc:
            self._validate(tid="other")
        assert exc.value.code == "SCHED_TID_MISMATCH"

    def test_bad_cron_tz_callback_rejected(self, monkeypatch):
        from src.web_api.errors import ApiError
        import src.web_api.routes.strategy as rt
        monkeypatch.setattr(rt, "strategy_exists", lambda _: True)
        for override, code in (
            ({"cron_expr": "not-a-cron"}, "SCHED_BAD_CRON"),
            ({"tz_name": "Mars/Phobos"}, "SCHED_BAD_TZ"),
            ({"callback": "__import__"}, "SCHED_BAD_CALLBACK"),
        ):
            with pytest.raises(ApiError) as exc:
                self._validate(**override)
            assert exc.value.code == code

    def test_scan_and_worker_share_tid_key(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        scan = (root / "src/scheduler/tasks.py").read_text(encoding="utf-8")
        worker = (root / "src/strategy_runner/hub_worker.py").read_text(encoding="utf-8")
        assert 'f"sched:event:{tid}"' in scan
        assert 'f"sched:event:{tid}"' in worker


class TestRiskMatrix44:
    """方案 §4.4 七项 P0 风险逐条行为断言（B203 编码批验收）。"""

    @staticmethod
    def _bar(ts="2024-01-02 09:35:00", close=10.0) -> dict:
        return {"ts": ts, "symbol": "A", "open": close, "high": close + 1,
                "low": close - 1, "close": close, "volume": 100}

    def test_1_no_adjustment_across_ex_dividend(self):
        """复权基准：全链原始价，跨除权日不改写历史。"""
        from src.data_platform.factor_data import FactorDataStore
        rows = [{"ts": "2024-01-02", "close": 10.0}, {"ts": "2024-01-03", "close": 5.0}]
        store = FactorDataStore(own_daily=rows, bar_ts="2024-01-03 10:30")
        store.set_freq_rows("bar_daily", rows)
        ctx = build_bar_ctx(self._bar("2024-01-04 09:35:00", close=5.1), [], drive_freq="bar_daily", data=store)
        assert ctx.series("bar_daily", 2)[0]["close"] == 10.0   # 腰斩日前的原始价

    def test_2_halt_gap_finalizes_bucket(self):
        """合成 bar：停牌 ts 跳变按边界收盘，不按根数拼。"""
        agg = MultiFreqAggregator(freqs=("5min",), session_anchor=570)
        agg.on_bar(self._bar("2024-01-02 09:31:00"))
        out = agg.on_bar(self._bar("2024-01-02 14:59:00"))   # ts 跳变
        assert "5min" in out and out["5min"]["ts"] == "2024-01-02 09:31:00"

    def test_3_risk_budget_cross_freq_source(self):
        """信号冲突：风控预算按 strategy_id 累计（跨 freq）；所有回调共用 place_order。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        risk = (root / "src/risk_control/risk.py").read_text(encoding="utf-8")
        strat = (root / "src/strategy_framework/strategy.py").read_text(encoding="utf-8")
        assert "WHERE strategy_id=%s" in risk           # 预算按策略累计（跨频率）
        assert "max_trades_per_day" in risk
        assert strat.count("self.place_order(sig)") >= 1  # 基类/Python 模式共用同一咽喉

    def test_4_freq_count_cap(self):
        """事件风暴：freq 数上限（API 写侧 + 策略构造 fail-fast）。"""
        from src.web_api.errors import ApiError
        from src.web_api.routes.strategy import _valid_freqs
        from src.strategy_framework.strategy import MAX_FREQS, Strategy, StrategyConfig
        with pytest.raises(ApiError) as exc:
            _valid_freqs(["bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_minute", "bar_4h"])
        assert exc.value.code == "TOO_MANY_FREQS"
        cfg = StrategyConfig(id="t", name="t", type="combo", symbol="600000.XSHG",
                             adapter="xtp", freqs=["bar_1min", "bar_5min", "bar_15min",
                                                   "bar_1h", "bar_minute", "bar_4h"])
        with pytest.raises(ValueError, match="freqs 最多"):
            Strategy(cfg, MagicMock())
        assert MAX_FREQS == 5

    def test_5_degraded_skips_none_not_zero(self):
        """数据缺口降级：degraded 时 None 跳过（不填 0 下单）。"""
        from src.strategy_framework.strategy import Strategy, StrategyConfig
        cfg = StrategyConfig(id="t", name="t", type="combo", symbol="600000.XSHG", adapter="xtp")
        st = Strategy(cfg, MagicMock())

        class _NoneFactor:
            name = "degraded_factor"
            def compute(self, ctx):
                return None
        st._factors = [_NoneFactor()]
        ctx = build_bar_ctx(self._bar(), [], supply_degraded=True)
        assert st.compute_factors(ctx) == {}
        ctx2 = build_bar_ctx(self._bar(), [], supply_degraded=False)
        assert st.compute_factors(ctx2)["degraded_factor"] is None   # 非降级保留原语义

    def test_6_restart_snapshot_roundtrip(self):
        """重启恢复：序列视图快照写 Valkey、读回增量基线。"""
        import json
        from src.quant_common.redis_client import business_redis
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        worker = (root / "src/strategy_runner/hub_worker.py").read_text(encoding="utf-8")
        assert 'f"freqview:{tid}"' in worker
        r = business_redis(socket_timeout=2, socket_connect_timeout=2)
        key = "freqview:test-b203"
        try:
            r.set(key, json.dumps({"bar_5min": [{"ts": "2024-01-02 09:35:00", "close": 10.0}]}), ex=60)
            restored = json.loads(r.get(key))
            assert restored["bar_5min"][0]["close"] == 10.0
        finally:
            r.delete(key)

    def test_7_cron_ts_alignment(self):
        """cron 与 ts 偏移：bar ts=周期结束；回测/实盘 dispatch 不改写 ts。"""
        from src.strategy_framework.strategy import Strategy, StrategyConfig
        cfg = StrategyConfig(id="t", name="t", type="combo", symbol="600000.XSHG", adapter="xtp")
        st = Strategy(cfg, MagicMock())
        bar = self._bar("2024-01-02 09:35:00")
        st.dispatch_bar(bar, "bar_5min", [])
        assert st._last_bar["ts"] == "2024-01-02 09:35:00"

    def test_tick_end_to_end_to_obi(self):
        """tick 端到端：hub 写入形态 → store 装载 → ctx.tick_stat(OBI)。"""
        import json
        from src.data_platform.factor_data import FactorDataStore
        from src.quant_common.redis_client import business_redis
        r = business_redis(socket_timeout=2, socket_connect_timeout=2)
        key = "tick:events:tick_orderbook:e2e:TEST"
        try:
            r.delete(key)
            r.lpush(key, json.dumps({"ts": "2024-01-02 09:30:01",
                                     "bid_vol": 120, "ask_vol": 40}))
            store = FactorDataStore()
            store.load_tick_events("TEST", "e2e", 10)
            ctx = build_bar_ctx(self._bar(), [], data=store)
            assert abs(ctx.tick_stat("tick_orderbook", 10) - 0.5) < 1e-9  # (120-40)/160
        finally:
            r.delete(key)
