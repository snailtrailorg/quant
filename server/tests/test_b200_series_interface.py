"""批200 · ctx.series 统一序列接口行为断言。

真源：flow/方案/批200-ctx-series统一序列接口-方案.md §4/§6。
"""
from datetime import datetime

import pytest

from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import (
    BarContext, DriveFreqToken, SeriesUnavailable, _series_needs,
    build_bar_ctx, register_custom_factor,
)


def _daily_rows():
    return [
        {"ts": datetime(2024, 1, 1), "close": 100.0, "volume": 1000.0},
        {"ts": datetime(2024, 1, 2, 0, 0), "close": 999.0, "volume": 2000.0},  # 当日未完成
    ]


class TestSeriesPIT:
    def test_daily_strict_day_boundary(self):
        store = FactorDataStore(own_daily=_daily_rows(), bar_ts=datetime(2024, 1, 2, 10, 30))
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_daily", data=store)
        assert ctx.series("bar_daily", 2) == [{"ts": datetime(2024, 1, 1), "close": 100.0, "volume": 1000.0}]

    def test_minute_intraday_visible(self):
        rows = [{"ts": "2024-01-02 09:31", "close": 100.0}]
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 09:32"}, rows,
                            drive_freq="bar_minute")
        assert ctx.series("bar_minute", 2)[0]["close"] == 100.0

    def test_insufficient_window_returns_available(self):
        rows = [{"ts": datetime(2024, 1, 1), "close": 100.0}]
        store = FactorDataStore(own_daily=rows, bar_ts=datetime(2024, 1, 3))
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-03"}, [],
                            drive_freq="bar_daily", data=store)
        assert len(ctx.series("bar_daily", 5)) == 1      # 不足窗返回可用行

    def test_no_supply_raises(self):
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02"}, [], drive_freq="bar_daily")
        with pytest.raises(SeriesUnavailable):
            ctx.series("bar_daily", 2)

    def test_field_projection(self):
        store = FactorDataStore(own_daily=_daily_rows(), bar_ts=datetime(2024, 1, 2, 10, 30))
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_daily", data=store)
        assert ctx.series("bar_daily", 2, field="close") == [{"close": 100.0}]


class TestDualSlot:
    def test_same_freq_string_two_slots_no_cross_talk(self):
        drive = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"},
                              [{"ts": "2024-01-02", "close": 100.0}], drive_freq="bar_daily")
        cross = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"}, [],
                              drive_freq="bar_daily",
                              data=FactorDataStore(own_daily=[{"ts": "2024-01-01", "close": 888.0}],
                                                   bar_ts="2024-01-02 15:00"))
        assert drive.series(drive.drive_freq, 2)[0]["close"] == 100.0    # 驱动槽
        assert cross.series("bar_daily", 2)[0]["close"] == 888.0         # 跨频槽

    def test_drive_token_value(self):
        ctx = build_bar_ctx({"close": 1.0, "ts": "t"}, [], drive_freq="bar_daily")
        assert isinstance(ctx.drive_freq, DriveFreqToken)
        assert ctx.drive_freq.value == "bar_daily"

    def test_same_config_backtest_live_equal(self):
        rows = [{"ts": "2024-01-02", "close": 100.0}]
        bt = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"}, rows, drive_freq="bar_daily")
        live = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 15:00"}, rows, drive_freq="bar_daily")
        assert bt.series(bt.drive_freq, 2) == live.series(live.drive_freq, 2)


class TestSeriesNeeds:
    def test_drive_path_no_needs(self):
        assert _series_needs("def compute(ctx):\n return ctx.series(ctx.drive_freq, 20)[-1].get('close',0)\n") == {}

    def test_literal_path_binds_needs(self):
        assert _series_needs("def compute(ctx):\n return ctx.series('bar_daily', 100)[-1].get('close',0)\n")["bar_daily"] >= 100

    def test_keyword_form_binds_needs(self):
        assert _series_needs("def compute(ctx):\n return ctx.series(freq='bar_daily', n=30)[-1].get('close',0)\n")["bar_daily"] >= 30

    def test_underlying_binds_n_plus_1_and_static(self):
        needs = _series_needs("def compute(ctx):\n return ctx.series('bar_daily', 25, scope='underlying')[-1].get('close',0)\n")
        assert needs["bar_daily"] >= 26 and needs.get("static_list")

    def test_register_rejects_over_window(self):
        with pytest.raises(ValueError, match="SERIES_NEEDS_MISMATCH"):
            register_custom_factor("__b200_bad", "trend",
                "def compute(ctx):\n    return ctx.series(freq='bar_daily', n=100)[-1].get('close',0)\n",
                needs={"bar_daily": 20})

    def test_alias_rejected(self):
        with pytest.raises(ValueError, match="SERIES_NEEDS_MISMATCH"):
            register_custom_factor("__b200_alias", "trend",
                "def compute(ctx):\n    s = ctx.series\n    return s('bar_daily', 100)[-1].get('close',0)\n",
                needs={"bar_daily": 20})

    def test_positional_field_scope_rejected(self):
        with pytest.raises(ValueError, match="SERIES_NEEDS_MISMATCH"):
            _series_needs("def compute(ctx):\n return ctx.series('bar_daily', 20, 'close', 'self')\n")


class TestInternalConsumers:
    def test_sma_degraded_path(self):
        ctx = BarContext(close=10.0, high=11.0, low=9.0, open_=9.8, volume=1000,
                         history=[{"close": 9.0}])
        assert ctx.sma(20) == pytest.approx(9.5)   # 不足窗降级返回已有均值，不抛错

    def test_cache_no_cross_factor_value(self):
        store = FactorDataStore(own_daily=_daily_rows(), bar_ts=datetime(2024, 1, 2, 10, 30))
        ctx = build_bar_ctx({"close": 101.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_daily", data=store)
        a = ctx.series("bar_daily", 2)
        a[0]["close"] = -1.0                       # 调用方原地改
        b = ctx.series("bar_daily", 2)
        assert b[0]["close"] == 100.0              # 缓存返回副本，不串值


class TestPerSymbolDriveFreq:
    def test_config_drive_freq_default(self):
        from src.strategy_framework.strategy import StrategyConfig
        cfg = StrategyConfig(id="x", name="x", type="astock_analysis", symbol="S",
                             adapter="xtp", drive_freq="bar_daily")
        assert cfg.drive_freq == "bar_daily"

    def test_resolve_uses_config_not_hardcoded(self):
        from unittest.mock import MagicMock
        from src.strategy_framework.strategy import Strategy, StrategyConfig
        from src.strategy_framework.adapters import XTPAdapter
        cfg = StrategyConfig(id="x", name="x", type="astock_analysis", symbol="S",
                             adapter="xtp", drive_freq="bar_daily")
        st = Strategy.from_config(cfg, MagicMock(spec=XTPAdapter))
        # 无 symbol 覆盖时回退策略配置（bar_daily），非硬编码 bar_minute
        assert st._resolve_drive_freq("S", {}) == "bar_daily"
        # 有 symbol 覆盖时优先覆盖
        assert st._resolve_drive_freq("S", {"S": {"drive_freq": "bar_minute"}}) == "bar_minute"


class TestSchedulerDriveFreqSync:
    def test_resolver_per_symbol_overrides_config(self):
        """行为断言：逐标的覆盖优先于策略级，且数据层与 cfg 共用同一解析结果。"""
        from src.scheduler.tasks import _resolve_backtest_drive_freq
        assert _resolve_backtest_drive_freq("bar_daily", {"drive_freq": "bar_minute"}) == "bar_minute"
        assert _resolve_backtest_drive_freq("bar_daily", {}) == "bar_daily"
        assert _resolve_backtest_drive_freq(None, {}) == "bar_minute"

    def test_resolver_bad_value_falls_back(self):
        from src.scheduler.tasks import _resolve_backtest_drive_freq
        assert _resolve_backtest_drive_freq("bad", {"drive_freq": "bad"}) == "bar_minute"
