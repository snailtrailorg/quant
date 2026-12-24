"""任务级执行规则：校验/默认/换算/策略覆盖/回测引擎同口径。"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest


class TestNormalizeAndDefaults:
    def test_market_defaults(self):
        from src.strategy_framework.execution_rules import default_execution_rules
        a = default_execution_rules("600000.XSHG")
        assert a == {"exec_timing": "", "exec_vwap_min": 5,
                     "volume_type": "SHARES", "volume": 100, "volume_pct": 10.0,
                     "price_type": "LIMIT", "order_validity": "DAY"}
        c = default_execution_rules("BTCUSDT.XBIN")
        assert c["volume_type"] == "PERCENT" and c["order_validity"] == "GTC"

    def test_normalize_rejects_bad_values(self):
        from src.strategy_framework.execution_rules import normalize_execution_rules
        with pytest.raises(ValueError):
            normalize_execution_rules({"volume_type": "BAD"})
        with pytest.raises(ValueError):
            normalize_execution_rules({"volume_pct": 0})
        with pytest.raises(ValueError):
            normalize_execution_rules({"volume_pct": 101})
        with pytest.raises(ValueError):
            normalize_execution_rules({"price_type": "STOP"})
        with pytest.raises(ValueError):
            normalize_execution_rules({"order_validity": "IOC"})

    def test_normalize_fills_defaults(self):
        from src.strategy_framework.execution_rules import normalize_execution_rules
        r = normalize_execution_rules({"volume_type": "ALL_IN"})
        assert r["volume_type"] == "ALL_IN"
        assert r["price_type"] == "LIMIT" and r["order_validity"] == "DAY"

    def test_legacy_params_fallback(self):
        from src.strategy_framework.execution_rules import legacy_execution_rules
        r = legacy_execution_rules({"volume_type": "PERCENT", "volume_pct": 30, "price_type": "MARKET"})
        assert r["volume_type"] == "PERCENT" and r["volume_pct"] == 30.0 and r["price_type"] == "MARKET"
        assert legacy_execution_rules({})["volume_type"] == "SHARES"


class TestResolveVolume:
    def test_astock_percent_buy_rounds_lot(self):
        from src.strategy_framework.execution_rules import resolve_volume_from_rules
        r = {"volume_type": "PERCENT", "volume": 100, "volume_pct": 10, "price_type": "LIMIT", "order_validity": "DAY"}
        # 10% * 1e6 = 100000 / 9 = 11111.11 -> 11100
        assert resolve_volume_from_rules(r, "BUY", 9.0, 1000000, 0, False) == 11100

    def test_crypto_percent_float(self):
        from src.strategy_framework.execution_rules import resolve_volume_from_rules
        r = {"volume_type": "PERCENT", "volume": 100, "volume_pct": 50, "price_type": "LIMIT", "order_validity": "GTC"}
        assert resolve_volume_from_rules(r, "SELL", 9.0, 0, 1, True) == pytest.approx(0.5)

    def test_shares_uses_rule_volume(self):
        from src.strategy_framework.execution_rules import resolve_volume_from_rules
        r = {"volume_type": "SHARES", "volume": 250, "volume_pct": 10, "price_type": "LIMIT", "order_validity": "DAY"}
        assert resolve_volume_from_rules(r, "BUY", 9.0, 0, 0, False) == 250.0


class TestStrategyRulesSource:
    def _cfg(self, **kw):
        from src.strategy_framework.strategy import StrategyConfig
        base = dict(id="t", name="t", type="python", symbol="600000.XSHG",
                    adapter="xtp", factors=[], aggregator={"threshold_buy": 0.5, "threshold_sell": -0.5},
                    params={"mode": "python", "python_code": "def on_bar(ctx):\n    return ctx.hold()"})
        base.update(kw)
        return StrategyConfig(**base)

    def test_task_rules_override_legacy_params(self):
        from src.strategy_framework.strategy import Strategy
        cfg = self._cfg(
            params={"mode": "python", "python_code": "def on_bar(ctx):\n    return ctx.hold()",
                    "volume_type": "SHARES", "volume": 999},
            execution_rules={"volume_type": "SHARES", "volume": 250, "volume_pct": 10,
                             "price_type": "MARKET", "order_validity": "GTC"})
        st = Strategy.from_config(cfg, MagicMock())
        assert st._resolve_volume(SimpleNamespace(action=SimpleNamespace(name="BUY")), 9.0) == 250.0

    def test_python_explicit_overrides_task_rules(self):
        from src.strategy_framework.strategy import Strategy
        captured = []
        code = ('def on_bar(ctx):\n'
                '    c = ctx.get_state("n", 0)\n'
                '    ctx.set_state("n", c + 1)\n'
                '    if c == 0:\n'
                '        return ctx.buy()\n'
                '    if c == 1:\n'
                '        return ctx.buy(77, price_type="MARKET")\n'
                '    return ctx.hold()')
        cfg = self._cfg(
            params={"mode": "python", "python_code": code},
            execution_rules={"volume_type": "SHARES", "volume": 300, "volume_pct": 10,
                             "price_type": "LIMIT", "order_validity": "GTC"})
        st = Strategy.from_config(cfg, MagicMock())
        bar = {"close": 10.0, "high": 11.0, "low": 9.0, "open": 10.0, "volume": 1000}
        with patch.object(Strategy, "place_order", lambda self, sig: captured.append(sig)):
            st.on_bar(bar, [])
            st.on_bar(bar, [])
        assert captured[0].volume == 300          # 未传 volume → 任务规则
        assert captured[0].price_type == "LIMIT"  # 未传 price_type → 任务规则
        assert captured[0].order_validity == "GTC"
        assert captured[1].volume == 77           # 显式传参优先
        assert captured[1].price_type == "MARKET"
        assert captured[1].order_validity == "GTC"


class TestBacktestEngineExecutionRules:
    def _run(self, rules):
        from src.strategy_framework.backtest import BacktestEngine
        from src.strategy_framework.strategy import StrategyConfig
        code = ('def on_bar(ctx):\n'
                '    c = ctx.get_state("n", 0)\n'
                '    ctx.set_state("n", c + 1)\n'
                '    if c == 0:\n'
                '        return ctx.buy()\n'
                '    if c == 2:\n'
                '        return ctx.sell()\n'
                '    return ctx.hold()')
        cfg = StrategyConfig(
            id="bt", name="bt", type="python", symbol="600000.XSHG", adapter="xtp",
            params={"mode": "python", "python_code": code},
            execution_rules=rules,
        )
        bars = [{"ts": datetime(2026, 1, i + 1), "open": 10.0, "high": 11.0, "low": 9.0,
                 "close": 10.0, "volume": 1000.0} for i in range(10)]
        engine = BacktestEngine(initial_capital=1_000_000)
        with patch("src.strategy_framework.backtest.precheck_backtest_data",
                   return_value={"valid": True, "issues": [], "checks": [], "bars_count": 10, "max_window": 5}), \
             patch("src.strategy_framework.backtest.validate_no_future_data",
                   return_value={"valid": True, "checks": [], "warnings": []}):
            return engine.run(cfg, bars)

    def test_shares_rule_volume_in_engine(self):
        r = self._run({"volume_type": "SHARES", "volume": 200, "volume_pct": 10,
                       "price_type": "LIMIT", "order_validity": "DAY"})
        assert r.trades and r.trades[0]["volume"] == 200

    def test_percent_rule_volume_in_engine(self):
        r = self._run({"volume_type": "PERCENT", "volume": 100, "volume_pct": 50,
                       "price_type": "LIMIT", "order_validity": "DAY"})
        # 50% * 1e6 = 500000 / 10 = 50000 股
        assert r.trades and r.trades[0]["volume"] == 50000
