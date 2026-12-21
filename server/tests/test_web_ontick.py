"""Web Python 代码策略 on_tick 支持：ctx tick 上下文 + 分发 + 显式执行参数优先。"""
from unittest.mock import MagicMock, patch

import pytest


def _cfg(code, subscribes_tick=True, execution_rules=None):
    from src.strategy_framework.strategy import StrategyConfig
    return StrategyConfig(
        id="py-tick", name="py-tick", type="python", symbol="600000.XSHG",
        adapter="xtp", subscribes_tick=subscribes_tick,
        params={"mode": "python", "python_code": code},
        execution_rules=execution_rules or {
            "volume_type": "SHARES", "volume": 300, "volume_pct": 10,
            "price_type": "LIMIT", "order_validity": "DAY"},
    )


def test_ctx_update_tick_fields():
    from src.strategy_framework.strategy import StrategyContext
    ctx = StrategyContext("py", "600000.XSHG")
    ctx._update_tick({"ts": "2026-01-02 09:30:02", "last_price": 10.2, "bid_vol": 120, "ask_vol": 40}, {})
    assert ctx.get_tick("last_price") == 10.2
    assert ctx.get_tick("bid_vol") == 120
    assert ctx.tick["ask_vol"] == 40
    assert ctx.get_bar("close") == 10.2


def test_python_on_tick_returns_signal_with_explicit_override():
    from src.strategy_framework.strategy import Strategy
    code = ('def on_tick(ctx):\n'
            '    if ctx.get_tick("last_price") > 10:\n'
            '        return ctx.buy(77, price_type="MARKET")\n'
            '    return ctx.hold()\n')
    st = Strategy.from_config(_cfg(code), MagicMock())
    sig = st.on_tick({"ts": "t1", "last_price": 10.2, "bid_vol": 1, "ask_vol": 1})
    assert sig is not None and sig.action.name == "BUY"
    assert sig.volume == 77              # 代码显式 volume 优先
    assert sig.price_type == "MARKET"    # 显式 price_type 优先
    assert sig.price == 10.2


def test_dispatch_tick_with_python_strategy():
    from src.strategy_framework.strategy import Strategy
    from src.strategy_runner.tick_dispatch import dispatch_tick
    code = ('def on_tick(ctx):\n'
            '    if ctx.get_tick("last_price") > 10:\n'
            '        return ctx.buy(77, price_type="MARKET")\n'
            '    return ctx.hold()\n')
    st = Strategy.from_config(_cfg(code), MagicMock())
    captured = []
    state = {}
    with patch.object(Strategy, "place_order", lambda self, s: captured.append(s)), \
         patch("src.strategy_runner.tick_dispatch._load_latest_tick",
               side_effect=[{"ts": "2026-01-02 09:30:01", "last_price": 10.1},
                            {"ts": "2026-01-02 09:30:02", "last_price": 10.2}]):
        dispatch_tick(st, None, state, "md-xtp", "600000.XSHG")   # 首拍只记水位
        assert captured == []
        dispatch_tick(st, None, state, "md-xtp", "600000.XSHG")
    assert len(captured) == 1
    sig = captured[0]
    assert sig.volume == 77 and sig.price_type == "MARKET"
    assert sig.order_validity == "DAY"   # 有效期用任务规则
    assert sig.price == 10.2


def test_python_only_on_bar_tick_returns_none():
    from src.strategy_framework.strategy import Strategy
    code = 'def on_bar(ctx):\n    return ctx.hold()\n'
    st = Strategy.from_config(_cfg(code), MagicMock())
    assert st.on_tick({"ts": "t1", "last_price": 10.0}) is None
