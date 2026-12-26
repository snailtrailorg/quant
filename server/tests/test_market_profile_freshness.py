"""批234：MarketProfile 扩展、FreshnessGuard 休市语义、多市场能力矩阵与可观测/性能基线。"""
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import specs as S
from src.strategy_framework.event_runtime import (
    Event, FactorState, ReadinessGuard, SlotSpec, StrategyRuntime,
)


def _only_ttl_row(val):
    c = MagicMock()
    c.fetchone.return_value = val
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.execute.return_value = c
    return conn


def test_market_spec_default_ttl_and_bar_periods():
    ast = S.build_default_max_age_ms("astock")
    crp = S.build_default_max_age_ms("crypto")
    assert ast["bar_1min"] == 60_000 + S.BAR_MAX_AGE_GRACE_MS
    assert ast["bar_5min"] == 300_000 + S.BAR_MAX_AGE_GRACE_MS
    assert ast["bar_1h"] == 3_600_000 + S.BAR_MAX_AGE_GRACE_MS
    assert ast["bar_daily"] == 86_400_000 + S.BAR_MAX_AGE_GRACE_MS
    assert ast["tick_orderbook"] == 5_000 and ast["tick_trade"] == 5_000
    assert crp["tick_orderbook"] == 10_000 and crp["tick_trade"] == 10_000
    assert S.get_default_max_age_ms("astock", "bar_1min") == ast["bar_1min"]
    assert S.get_default_max_age_ms("crypto", "tick_trade") == 10_000
    assert S.get_default_max_age_ms("astock", "unknown_source") == S.DEFAULT_MAX_AGE_FALLBACK_MS
    # 旧构造点兼容（新增字段有默认值）
    legacy = S.MarketSpec("astock", "+08:00", "trade_cal", "15:00", [], [])
    assert legacy.default_max_age_ms == {} and legacy.bar_period_ms == {}
    assert legacy.get_default_max_age_ms("bar_1min") == ast["bar_1min"]


def test_day_key_and_is_trading_day_by_market():
    ast = S.MarketSpec("astock", "+08:00", "trade_cal", "15:00", [], [])
    crp = S.MarketSpec("crypto", "UTC", "none", "00:00", [], [])
    # 23:00 UTC = 次日 07:00 上海 -> A股日 key 为次日；UTC 自然日同日
    ts = "2026-01-02T23:00:00+00:00"
    assert ast.day_key(ts) == "2026-01-03"
    assert crp.day_key(ts) == "2026-01-02"
    assert ast.day_key("bad-ts") is None
    # crypto calendar=none：周末也是交易日（自然日）
    assert crp.is_trading_day("2026-01-03") is True
    # trade_cal 查询注入：is_open=0 -> 节假日 False；is_open=1 -> True
    with patch.object(S, "get_conn", return_value=_only_ttl_row((0,))):
        assert ast.is_trading_day("2026-01-01") is False
    with patch.object(S, "get_conn", return_value=_only_ttl_row((1,))):
        assert ast.is_trading_day("2026-01-02") is True
    # 无 trade_cal 行 / DB 故障 -> fail-closed（批241 删静默 weekday 兜底）
    with patch.object(S, "get_conn", return_value=_only_ttl_row(None)):
        assert ast.is_trading_day("2026-01-03") is False   # 周六
        assert ast.is_trading_day("2026-01-02") is False   # 周五亦停市（未知日历不猜）


def test_is_open_at_sessions_and_market_timezone():
    sessions = [
        {"phase": "pre", "start": "09:15", "end": "09:20"},
        {"phase": "auction", "start": "09:20", "end": "09:25"},
        {"phase": "open", "start": "09:30", "end": "11:30"},
        {"phase": "lunch", "start": "11:30", "end": "13:00"},
        {"phase": "open", "start": "13:00", "end": "14:57"},
        {"phase": "post_fix", "start": "15:05", "end": "15:30"},
    ]
    ast = S.MarketSpec("astock", "+08:00", "none", "15:00", sessions, [])
    assert ast.is_open_at("2026-01-02T10:00:00+08:00") is True
    assert ast.is_open_at("2026-01-02T12:00:00+08:00") is False   # 午休
    assert ast.is_open_at("2026-01-02T15:10:00+08:00") is False   # 盘后
    assert ast.is_open_at("2026-01-02T09:18:00+08:00") is False   # 盘前 pre
    crp = S.MarketSpec("crypto", "UTC", "none", "00:00",
                       [{"phase": "open", "start": "00:00", "end": "24:00"}], [])
    assert crp.is_open_at("2026-01-03T23:59:00+00:00") is True   # 周末 24x7


def test_freshness_guard_skips_stale_when_market_closed_and_recovers():
    def _ev(ts, src="bar_1min"):
        return Event("S", "astock", "a", "m", src, ts, 1.0, payload={"close": 1.0})

    class _F:
        def compute(self, ctx):
            return 1.0

    prov = lambda name: {"cls": lambda: _F(), "window": 5, "params": {}}
    slots = [SlotSpec("f", "bar_1min", 1.0, max_age_ms=1000),
             SlotSpec("g", "bar_5min", 1.0, max_age_ms=1000)]
    rt = StrategyRuntime(slots, prov, threshold_buy=0.5, threshold_sell=-0.5,
                         trigger_on="bar_1min", market="astock")
    with patch.object(S, "is_market_open", return_value=True):
        assert rt.apply(_ev("t0", "bar_5min"), now=10.0, emit=False) is None
        assert rt.apply(_ev("t0b"), now=10.0) is not None    # BUY
        assert rt.apply(_ev("t1"), now=10.2) is None         # 同区
    # 休市：g 久未更新也不判 STALE，不产生 HOLD STALE
    with patch.object(S, "is_market_open", return_value=False):
        rt.apply(_ev("t2"), now=20.0)
    assert "STALE" not in rt.metrics.hold_reason_count
    # 开市：g 已过期 -> STALE/HOLD 且 zone 复位 UNKNOWN
    with patch.object(S, "is_market_open", return_value=True):
        rt.apply(_ev("t3"), now=20.1)
        assert rt.metrics.hold_reason_count.get("STALE", 0) == 1
        # 刷新 g 后恢复 READY -> 重新触发 BUY 沿
        rt.apply(_ev("t3b", "bar_5min"), now=20.15, emit=False)
        assert rt.apply(_ev("t4"), now=20.2) is not None


def test_default_ttl_from_market_profile_and_slot_override():
    class _F:
        def compute(self, ctx):
            return 1.0

    prov = lambda name: {"cls": lambda: _F(), "window": 5, "params": {}}
    for market, tick_ttl in (("astock", 5000), ("crypto", 10000)):
        rt = StrategyRuntime([SlotSpec("f", "tick_orderbook", 1.0)], prov, market=market)
        assert list(rt._max_age_by_key.values()) == [tick_ttl]
    rt2 = StrategyRuntime([SlotSpec("f", "tick_orderbook", 1.0, max_age_ms=1234)],
                          prov, market="crypto")
    assert list(rt2._max_age_by_key.values()) == [1234]


def test_multi_market_capability_matrix():
    from src.data_platform.capabilities import provider_event_sources
    from src.quant_common.event_sources import EVENT_SOURCES
    from src.quant_common.markets import ASSET_CATEGORIES, market_of_symbol
    from src.providers.xtp.manifest import Manifest as XtpM
    from src.providers.emt.manifest import Manifest as EmtM
    from src.providers.binance_perp.manifest import Manifest as BinM
    from src.providers.okx_perp.manifest import Manifest as OkxM

    astock_providers = (("xtp", XtpM), ("emt_emq", EmtM))
    crypto_providers = (("binance_perp", BinM), ("okx_perp", OkxM))
    for provider, cls in astock_providers:
        assert "astock" in cls().markets
        assert provider_event_sources(provider) == set(EVENT_SOURCES)
    for provider, cls in crypto_providers:
        assert "crypto" in cls().markets
        assert provider_event_sources(provider) == set(EVENT_SOURCES)
    ast = S.MarketSpec.of("astock")
    crp = S.MarketSpec.of("crypto")
    assert ast.calendar == "trade_cal" and ast.anchor == "15:00"
    assert crp.calendar == "none" and crp.anchor == "00:00"
    for spec in (ast, crp):
        assert set(spec.default_max_age_ms) >= set(EVENT_SOURCES)
        assert set(spec.bar_period_ms) >= {s for s in EVENT_SOURCES if s.startswith("bar_")}
        for src in EVENT_SOURCES:
            assert spec.get_default_max_age_ms(src) > 0
    # 股票/可转债/场内基金共用 astock 市场（category 区分），加密永续走 crypto
    assert set(ASSET_CATEGORIES) >= {"stock", "convertible", "listed_fund", "perp"}
    assert market_of_symbol("600000.XSHG") == "astock"
    assert market_of_symbol("113000.XSHG") == "astock"
    assert market_of_symbol("512880.XSHG") == "astock"
    assert market_of_symbol("BTCUSDT.XBIN") == "crypto"
    assert market_of_symbol("ETHUSDT.XOKX") == "crypto"


def test_runtime_observability_metrics_contract():
    from src.strategy_framework.event_runtime import RuntimeMetrics
    calls = {"n": 0}

    class _F:
        def compute(self, ctx):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return 1.0

    prov = lambda name: {"cls": lambda: _F(), "window": 5, "params": {}}
    rt = StrategyRuntime([SlotSpec("f", "bar_1min", 1.0, max_age_ms=5000)],
                         prov, threshold_buy=0.5, threshold_sell=-0.5, market="crypto")
    evs = [Event("S", "crypto", "a", "m", "bar_1min", "2026-01-02T00:00:0%dZ" % i,
                 1.0, payload={"close": 1.0}) for i in range(2)]
    rt.warmup(evs)                                     # 全部 emit=False，但计数/耗时/槽状态有值
    snap = rt.metrics_snapshot()
    for key in ("event_count", "event_count_by_symbol", "factor_eval_count",
                "factor_eval_ms", "factor_eval_error_count", "factor_eval_error_rate",
                "slot_status_count", "hold_reason_count", "consecutive_hold_count",
                "last_hold_reason", "long_hold_alert", "warmup_duration_ms",
                "tick_feed_last_ts", "signal_count"):
        assert key in snap, key
    rm = RuntimeMetrics()
    rm.long_hold_threshold = 2
    rm.incr_hold("STALE")
    assert rm.long_hold_alert is False
    rm.incr_hold("STALE")
    assert rm.long_hold_alert is True and rm.last_hold_reason == "STALE"
    rm.reset_hold()
    assert rm.long_hold_alert is False and rm.consecutive_hold_count == 0
    assert snap["event_count"].get("bar_1min") == 2
    assert snap["event_count_by_symbol"].get("S") == 2
    assert snap["factor_eval_count"] == 2
    assert snap["factor_eval_error_count"] == 1
    assert snap["slot_status_count"]["ERROR"] == 1
    assert snap["warmup_duration_ms"] >= 0.0
    # tick 最后时间
    rt2 = StrategyRuntime([SlotSpec("t", "tick_orderbook", 1.0)], prov, market="crypto")
    tev = Event("BTCUSDT.XBIN", "crypto", "a", "m", "tick_orderbook",
                "2026-01-02T00:01:00Z", 1.0, payload={"bid_vol": 1, "ask_vol": 1})
    rt2.apply(tev, emit=False)
    assert rt2.metrics_snapshot()["tick_feed_last_ts"]["tick_orderbook"] == "2026-01-02T00:01:00Z"
    # HOLD 原因计数
    rt3 = StrategyRuntime([SlotSpec("f", "bar_1min", 1.0, max_age_ms=1000)],
                          prov, market="crypto")
    rt3.apply(Event("S", "crypto", "a", "m", "bar_1min", "t1", 1.0, payload={"close": 1.0}), now=1.0)
    assert isinstance(rt3.metrics.hold_reason_count, dict)


def test_runtime_performance_baseline_throughput_and_memory_bound():
    class _F:
        def compute(self, ctx):
            return float(ctx.close)

    prov = lambda name: {"cls": lambda: _F(), "window": 20, "params": {}}
    rt = StrategyRuntime([SlotSpec("f", "bar_1min", 1.0)], prov, market="crypto")
    n = 3000
    t0 = time.perf_counter()
    for i in range(n):
        ev = Event("S", "crypto", "a", "m", "bar_1min",
                   f"2026-01-02T00:{(i // 60) % 60:02d}:{i % 60:02d}Z", 1.0,
                   payload={"ts": i, "close": 10.0 + (i % 7)})
        rt.apply(ev, emit=False)
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0, f"3000 事件耗时 {elapsed:.2f}s 超性能基线"
    # 内存有界：每源历史窗受 max window 约束，缓存槽位数恒定
    assert len(rt._histories["bar_1min"]) <= 20
    assert len(rt.cache._states) == 1
    snap = rt.metrics_snapshot()
    assert snap["event_count"]["bar_1min"] == n
    assert snap["factor_eval_count"] == n
