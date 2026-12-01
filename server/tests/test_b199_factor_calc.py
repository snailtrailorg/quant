"""批199 · ctx.calc 受控计算能力守门。"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform.factor_calc import CalcUnavailable
from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import (
    _check_ast_blacklist, build_bar_ctx, load_factors_from_db, register_custom_factor,
)
from src.strategy_framework.strategy import Strategy, StrategyContext

_BASE = datetime(2024, 1, 1)
_BAR_TS = datetime(2024, 3, 1)
_BAR = {"close": 110.0, "high": 112.0, "low": 108.0, "open": 109.0,
        "volume": 3000.0, "ts": "2024-03-01"}


def _rows(n=60):
    return [{"ts": (_BASE + timedelta(days=i)), "close": 100.0 + i,
             "high": 101.0 + i, "low": 99.0 + i, "open": 100.0 + i,
             "volume": 1000.0 + i * 10} for i in range(n)]


def _store(rows=None, bar_ts=_BAR_TS):
    return FactorDataStore(own_daily=_rows() if rows is None else rows, bar_ts=bar_ts)


def _ctx(store):
    return build_bar_ctx(_BAR, [], data=store)


class TestMath:
    def test_zscore(self):
        ctx = _ctx(_store())
        vals = [r["close"] for r in _rows()[-19:]] + [_BAR["close"]]
        mean = sum(vals) / len(vals)
        var = sum((x - mean) ** 2 for x in vals) / len(vals)
        assert ctx.calc.zscore("close", 20) == pytest.approx((vals[-1] - mean) / var ** 0.5, abs=1e-9)

    def test_rolling_corr(self):
        ctx = _ctx(_store())
        a = [r["close"] for r in _rows()[-19:]] + [_BAR["close"]]
        b = [r["volume"] for r in _rows()[-19:]] + [_BAR["volume"]]
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        cov = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / len(a)
        va = sum((x - ma) ** 2 for x in a) / len(a)
        vb = sum((y - mb) ** 2 for y in b) / len(b)
        assert ctx.calc.rolling_corr("close", "volume", 20) == pytest.approx(
            cov / ((va * vb) ** 0.5), abs=1e-9)

    def test_rank_pct_and_pct_change(self):
        ctx = _ctx(_store())
        vals = [r["close"] for r in _rows()[-19:]] + [_BAR["close"]]
        assert ctx.calc.rank_pct("close", 20) == pytest.approx(
            sum(1 for v in vals if v <= vals[-1]) / len(vals), abs=1e-9)
        assert ctx.calc.pct_change("close", 1) == pytest.approx(
            (vals[-1] - vals[-2]) / vals[-2], abs=1e-9)

    @pytest.mark.parametrize("call,msg", [
        (lambda c: c.zscore("close", 100), "序列不足"),
        (lambda c: c.zscore("close", 2), "方差为 0"),
        (lambda c: c.pct_change("close", 1), "前值为 0"),
    ])
    def test_degenerate_raises_never_zero(self, call, msg):
        rows = _rows(2)
        rows[0]["close"] = rows[1]["close"] = 100.0
        if msg == "前值为 0":
            rows[1]["close"] = 0.0
        bar = dict(_BAR)
        if msg == "方差为 0":
            bar["close"] = 100.0
        ctx = build_bar_ctx(bar, [], data=_store(rows))
        with pytest.raises(CalcUnavailable, match=msg):
            call(ctx.calc)


class TestGuards:
    @pytest.mark.parametrize("call", [
        lambda c: c.zscore("bad", 20),
        lambda c: c.zscore("close", 1),
        lambda c: c.zscore("close", True),
        lambda c: c.zscore("close", 5001),
        lambda c: c.zscore("close", 20, scope="bad"),
        lambda c: c.pct_change("close", 0),
        lambda c: c.pct_change("close", 5000),
        lambda c: c.zscore("_own", 20),
        lambda c: c.zscore(lambda x: x, 20),
    ])
    def test_whitelist_and_budget(self, call):
        with pytest.raises((CalcUnavailable, ValueError)):
            call(_ctx(_store()).calc)

    def test_point_in_time_strict_day(self):
        rows = _rows(60) + [{"ts": _BAR_TS, "close": 9999.0, "high": 9999.0,
                             "low": 9999.0, "open": 9999.0, "volume": 9999.0}]
        ctx = _ctx(_store(rows))
        vals = [r["close"] for r in _rows()[-19:]] + [_BAR["close"]]
        mean = sum(vals) / len(vals)
        var = sum((x - mean) ** 2 for x in vals) / len(vals)
        assert ctx.calc.zscore("close", 20) == pytest.approx(
            (vals[-1] - mean) / var ** 0.5, abs=1e-9)   # 当日 9999 未进窗

    def test_no_db_access(self):
        with patch("src.data_platform.db.get_conn", side_effect=AssertionError("no db")):
            assert isinstance(_ctx(_store()).calc.zscore("close", 20), float)

    def test_missing_supply_raises_and_warns(self, caplog):
        store = FactorDataStore(own_daily=[], bar_ts=_BAR_TS)
        with pytest.raises(CalcUnavailable, match="序列不足"):
            _ctx(store).calc.zscore("close", 20)
        assert any("序列不足" in r.message for r in caplog.records)

    def test_cache_memoized_and_bar_ts_none_disables(self, monkeypatch):
        store = _store()
        facade = store.calc
        calls = []
        orig = facade._series
        monkeypatch.setattr(facade, "_series", lambda *a, **k: (calls.append(1), orig(*a, **k))[1])
        ctx = build_bar_ctx(_BAR, [], data=store)
        ctx.calc.zscore("close", 20)
        ctx.calc.zscore("close", 20)
        assert len(calls) == 1
        store.bar_ts = None
        with pytest.raises(CalcUnavailable):
            ctx.calc.zscore("close", 20)

    def test_same_facade_in_both_contexts(self):
        store = _store()
        ctx = _ctx(store)
        sc = StrategyContext("t1", "600000.XSHG")
        sc.data = store
        sc._update(_BAR, [], {})
        assert ctx.calc is store.calc is sc.calc

    def test_sandbox_allows_call(self):
        code = "def compute(ctx):\n    return ctx.calc.zscore('close', 20)\n"
        assert _check_ast_blacklist(code) is None


class TestNeedsBinding:
    def test_write_side_rejects_bigger_window(self):
        with pytest.raises(ValueError, match="CALC_NEEDS_MISMATCH"):
            register_custom_factor(
                "__b199_bad", "trend",
                "def compute(ctx):\n    return ctx.calc.zscore('close', 100)\n",
                needs={"bar_minute": 20})

    def test_write_side_rejects_dynamic_window(self):
        with pytest.raises(ValueError, match="CALC_NEEDS_MISMATCH"):
            register_custom_factor(
                "__b199_dyn", "trend",
                "def compute(ctx, n=20):\n    return ctx.calc.zscore('close', n)\n",
                needs={"bar_daily": 50})

    def test_write_side_rejects_underlying_without_static(self):
        with pytest.raises(ValueError, match="CALC_NEEDS_MISMATCH"):
            register_custom_factor(
                "__b199_und", "trend",
                "def compute(ctx):\n    return ctx.calc.zscore('close', 20, scope='underlying')\n",
                needs={"bar_daily": 20})

    def test_load_side_skips_bad_row(self):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchall.return_value = [
            ("zbad", "trend", "d", "def compute(ctx):\n return ctx.calc.zscore('close',100)",
             "{}", 0, "python", {"bar_minute": 20}, None, False, None)]
        with patch("src.data_platform.db.get_conn", return_value=conn):
            assert load_factors_from_db() == []

    def test_alias_bypass_rejected(self):
        for code in (
            "def compute(ctx):\n    c = ctx.calc\n    return c.zscore('close', 100)\n",
            "def compute(ctx):\n    f = ctx.calc.zscore\n    return f('close', 100)\n",
        ):
            with pytest.raises(ValueError, match="CALC_NEEDS_MISMATCH"):
                register_custom_factor("__b199_alias", "trend", code, needs={"bar_daily": 20})

    def test_non_degraded_calc_unavailable_never_fills_zero(self):
        dummy = Strategy.__new__(Strategy)
        class F:
            name = "bad_calc"
            def compute(self, ctx):
                raise CalcUnavailable("方差为 0")
        dummy._factors = [F()]
        dummy._supply_degraded = False
        ctx = _ctx(_store())
        ctx.supply_degraded = False
        assert dummy.compute_factors(ctx) == {}       # 非 degraded 也不填 0.0

    def test_base_strategy_on_bar_smoke(self):
        from unittest.mock import MagicMock
        from src.strategy_framework.adapters import XTPAdapter
        from src.strategy_framework.strategy import StrategyConfig
        adapter = MagicMock(spec=XTPAdapter)
        cfg = StrategyConfig(id="b199", name="calc smoke", type="astock_analysis",
                             symbol="600000.XSHG", adapter="xtp", enabled=True,
                             factors=[], aggregator={}, params={})
        strategy = Strategy.from_config(cfg, adapter)
        strategy.on_bar(_BAR, [])                     # 不得 AttributeError

    def test_degraded_path_skips_calc_unavailable(self):
        dummy = Strategy.__new__(Strategy)
        class F:
            name = "bad_calc"
            def compute(self, ctx):
                raise CalcUnavailable("序列不足")
        dummy._factors = [F()]
        dummy._supply_degraded = True
        ctx = _ctx(_store())
        ctx.supply_degraded = True
        assert dummy.compute_factors(ctx) == {}      # 不填 0
