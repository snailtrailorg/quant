"""批207：on_tick 钩子真实分发（去重 + Signal 走统一 place_order）。"""
from unittest.mock import MagicMock

from src.strategy_runner.tick_dispatch import dispatch_tick


def _strategy(subscribes=True):
    from src.strategy_framework.strategy import Action, Signal
    st = MagicMock()
    st.subscribes_tick = subscribes
    st.on_tick.return_value = Signal(action=Action.BUY, symbol="600000.XSHG",
                                     volume=100, price=10.2)
    return st


def test_on_tick_called_and_signal_goes_place_order():
    st = _strategy()
    store = MagicMock()
    store.tick_series.side_effect = [
        [{"ts": "2024-01-02 09:30:01", "last_price": 10.1}],   # 重启残留（首拍）
        [{"ts": "2024-01-02 09:30:02", "last_price": 10.2}],   # 新 tick
    ]
    state = {}
    dispatch_tick(st, store, state, "md-xtp", "600000.XSHG")   # 首拍只记水位
    st.on_tick.assert_not_called()
    dispatch_tick(st, store, state, "md-xtp", "600000.XSHG")
    st.on_tick.assert_called_once()
    st.emit_signal.assert_called_once_with(st.on_tick.return_value, 10.2)
    assert state["_last_tick_ts"] == "2024-01-02 09:30:02"


def test_same_ts_not_dispatched_twice():
    st = _strategy()
    store = MagicMock()
    store.tick_series.side_effect = [
        [{"ts": "2024-01-02 09:30:01", "last_price": 10.2}],   # 首拍
        [{"ts": "2024-01-02 09:30:02", "last_price": 10.3}],   # 新
        [{"ts": "2024-01-02 09:30:02", "last_price": 10.3}],   # 同 ts 重复
    ]
    state = {}
    for _ in range(3):
        dispatch_tick(st, store, state, "md-xtp", "600000.XSHG")
    assert st.on_tick.call_count == 1


def test_no_subscription_no_dispatch():
    st = _strategy(subscribes=False)
    store = MagicMock()
    dispatch_tick(st, store, {}, "md-xtp", "600000.XSHG")
    st.on_tick.assert_not_called()


def test_none_and_invalid_signal_no_emit():
    from src.strategy_framework.strategy import Signal
    st = _strategy()
    store = MagicMock()
    store.tick_series.return_value = [{"ts": "2024-01-02 09:30:01", "last_price": 10.2}]
    state = {"_last_tick_ts": "2024-01-02 09:30:00"}
    st.on_tick.return_value = None
    dispatch_tick(st, store, state, "md-xtp", "600000.XSHG")
    st.emit_signal.assert_not_called()
    st.on_tick.return_value = Signal(action=__import__(
        "src.strategy_framework.strategy", fromlist=["Action"]).Action.HOLD,
        symbol="600000.XSHG", volume=100, price=10.2)
    dispatch_tick(st, store, {"_last_tick_ts": "2024-01-02 09:30:00"},
                  "md-xtp", "600000.XSHG")
    assert st.emit_signal.call_count == 0   # HOLD 在分发层过滤，不占位冷却


def test_empty_tick_no_dispatch():
    st = _strategy()
    store = MagicMock()
    store.tick_series.return_value = []
    dispatch_tick(st, store, {}, "md-xtp", "600000.XSHG")
    st.on_tick.assert_not_called()


def test_sell_bypasses_throttle():
    """止损 SELL 不能被 5s 冷却吞掉（双盲审 A-P0-1）。"""
    import time
    from src.strategy_framework.strategy import Action, Signal
    st = _strategy()
    st.on_tick.return_value = Signal(action=Action.SELL, symbol="600000.XSHG",
                                     volume=100, price=10.2)
    store = MagicMock()
    store.tick_series.side_effect = [
        [{"ts": "2024-01-02 09:30:01", "last_price": 10.2}],
        [{"ts": "2024-01-02 09:30:02", "last_price": 10.1}],
    ]
    state = {"_last_tick_ts": "2024-01-02 09:30:00", "_last_emit_ts": time.time(),
             "_last_emit_dir": "SELL"}
    for _ in range(2):
        dispatch_tick(st, store, state, "md-xtp", "600000.XSHG")
    assert st.emit_signal.call_count == 2


def test_buy_throttled_by_5s_and_same_direction():
    import time
    st = _strategy()
    store = MagicMock()
    store.tick_series.return_value = [{"ts": "2024-01-02 09:30:02", "last_price": 10.2}]
    # 5s 内 BUY
    dispatch_tick(st, store, {"_last_tick_ts": "2024-01-02 09:30:00",
                              "_last_emit_ts": time.time(), "_last_emit_dir": "SELL"},
                  "md-xtp", "600000.XSHG")
    assert st.emit_signal.call_count == 0
    # 同方向 BUY（已过 5s）
    dispatch_tick(st, store, {"_last_tick_ts": "2024-01-02 09:30:00",
                              "_last_emit_ts": 0, "_last_emit_dir": "BUY"},
                  "md-xtp", "600000.XSHG")
    assert st.emit_signal.call_count == 0
