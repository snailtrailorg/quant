"""策略级 needs 声明通道：Python 代码直接使用数据时的依赖声明。

覆盖：
- normalize_strategy_needs 写侧校验（词表+供给）;
- aggregate_needs 合并策略 params.needs 与因子 needs（同 kind 取 max）;
- Python StrategyContext 暴露 drive_freq / get_full_history / series。
"""
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest


def test_normalize_strategy_needs_ok():
    from src.strategy_framework.factor import normalize_strategy_needs
    assert normalize_strategy_needs({"bar_daily": 20, "bar_minute": 120}) == {
        "bar_daily": 20, "bar_minute": 120}
    assert normalize_strategy_needs(None) == {}
    assert normalize_strategy_needs({}) == {}


def test_normalize_strategy_needs_rejects_invalid():
    from src.strategy_framework.factor import normalize_strategy_needs
    with pytest.raises(ValueError):
        normalize_strategy_needs({"not_a_kind": 5})
    with pytest.raises(ValueError):
        normalize_strategy_needs({"bar_daily": 0})
    with pytest.raises(ValueError):
        normalize_strategy_needs({"fundamental_daily": 5})   # 词表合法但无供给
    with pytest.raises(ValueError):
        normalize_strategy_needs([("bar_daily", 5)])


def test_aggregate_needs_merges_strategy_and_factors():
    from src.strategy_framework import factor as F
    F._FACTOR_REGISTRY["__test_need_factor"] = {"needs": {"bar_minute": 20}}
    try:
        st = SimpleNamespace(config=SimpleNamespace(
            factors=[{"name": "__test_need_factor", "weight": 1, "params": {}}],
            params={"mode": "python", "needs": {"bar_daily": 5, "bar_minute": 10}},
        ))
        needs = F.aggregate_needs(st)
        assert needs == {"bar_daily": 5, "bar_minute": 20}
    finally:
        F._FACTOR_REGISTRY.pop("__test_need_factor", None)


def test_aggregate_needs_python_without_factors():
    from src.strategy_framework.factor import aggregate_needs
    from src.strategy_framework.strategy import Strategy, StrategyConfig
    cfg = StrategyConfig(
        id="py", name="py", type="astock_analysis", symbol="600000.XSHG", adapter="xtp",
        params={"mode": "python", "python_code": "def on_bar(ctx):\n    return ctx.hold()",
                "needs": {"bar_daily": 20}},
    )
    st = Strategy.from_config(cfg, MagicMock())
    assert aggregate_needs(st) == {"bar_daily": 20}


def test_python_ctx_series_and_full_history():
    from src.strategy_framework.strategy import StrategyContext
    ctx = StrategyContext("py", "600000.XSHG")
    hist = [{"close": 9.0}, {"close": 9.5}, {"close": 10.0}]
    ctx._update({"close": 10.5, "high": 11, "low": 9, "open": 10, "volume": 100}, hist, {})
    assert ctx.drive_freq == "bar_minute"
    assert ctx.get_full_history(2) == [{"close": 9.5}, {"close": 10.0}]
    rows = ctx.series("bar_minute", 2)
    assert len(rows) == 2
    assert [r["close"] for r in rows] == [9.5, 10.0]


def test_python_strategy_ctx_series_public():
    from src.strategy_framework.strategy import Strategy, StrategyConfig
    code = ('def on_bar(ctx):\n'
            '    rows = ctx.series(ctx.drive_freq, 2)\n'
            '    if len(rows) >= 2 and ctx.get_bar("close") > rows[-1]["close"]:\n'
            '        return ctx.buy(100)\n'
            '    return ctx.hold()')
    cfg = StrategyConfig(
        id="py2", name="py2", type="astock_analysis", symbol="600000.XSHG", adapter="xtp",
        params={"mode": "python", "python_code": code},
    )
    st = Strategy.from_config(cfg, MagicMock())
    with patch.object(Strategy, "place_order", lambda self, sig: None):
        hist = [{"close": 9.0}, {"close": 9.5}]
        sig = st.on_bar({"close": 10.0, "high": 10.5, "low": 9.5, "open": 9.8, "volume": 100}, hist)
    assert sig.action.name == "BUY"
