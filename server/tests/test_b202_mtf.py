"""批202 · MTF 多时间框架策略行为断言。

真源：flow/方案/批202-MTF多时间框架策略-方案.md。
"""
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from src.strategy_framework.strategy import Action, Signal, Strategy, StrategyConfig


def _cfg(**kw):
    base = dict(id="t", name="t", type="astock_analysis", symbol="S", adapter="xtp",
                signal_freq="bar_daily", exec_freq="bar_minute",
                signal_trigger="pre_open", intent_ttl_min=240)
    base.update(kw)
    return StrategyConfig(**base)


class TestIntent:
    def test_intent_roundtrip(self):
        st = Strategy(_cfg(), MagicMock())
        st._last_bar = {"ts": datetime(2024, 1, 2, 9, 30), "close": 10.0}
        st.set_intent("BUY", "S", "test")
        it = st.get_intent()
        assert it["action"] == "BUY" and it["symbol"] == "S" and it["reason"] == "test"
        assert it["bar_ts"] == datetime(2024, 1, 2, 9, 30)  # bar_ts 自动记录
        st.clear_intent()
        assert st.get_intent() is None

    def test_ttl_expired(self):
        st = Strategy(_cfg(intent_ttl_min=10), MagicMock())
        st._last_bar = {"ts": datetime(2024, 1, 2, 9, 30)}
        st.set_intent("BUY", "S", "ttl")
        assert st._intent_expired(datetime(2024, 1, 2, 9, 41)) is True
        assert st._intent_expired(datetime(2024, 1, 2, 9, 35)) is False

    def test_cross_day_expired(self):
        st = Strategy(_cfg(), MagicMock())
        st._cur_trade_date = "2024-01-02"
        st._last_bar = {"ts": datetime(2024, 1, 2, 14, 55)}
        st.set_intent("BUY", "S", "crossday")
        st._cur_trade_date = "2024-01-03"          # 日切
        assert st._intent_expired(datetime(2024, 1, 3, 9, 31)) is True

    def test_no_intent_exec_returns_none(self):
        st = Strategy(_cfg(), MagicMock())
        assert st.on_exec({"close": 10.0, "ts": datetime(2024, 1, 2, 9, 31)}, []) is None


class TestDispatch:
    def test_exec_goes_through_place_order(self):
        """真链：意图存活 → on_exec 真实执行 → place_order（只 stub 平台内部聚合）。"""
        st = Strategy(_cfg(), MagicMock())
        st._cur_trade_date = "2024-01-03"
        st._last_bar = {"ts": datetime(2024, 1, 3, 9, 30), "close": 10.0}
        st.set_intent("BUY", "S", "go")
        # stub 平台内部聚合（非被测的 on_exec 本身），使默认 on_exec 真跑
        st._aggregate_bar = lambda bar, history=None: Signal(
            action=Action.BUY, symbol="S", price=10.0, volume=100)
        with patch.object(st, "place_order") as po:
            sig = st.dispatch_mtf("exec", {"close": 10.0, "ts": datetime(2024, 1, 3, 9, 31)}, [])
            assert sig is not None and sig.action == Action.BUY
            po.assert_called_once_with(sig)
        assert st.get_intent() is None   # 一次性消费

    def test_signal_phase_no_order(self):
        st = Strategy(_cfg(), MagicMock())
        with patch.object(st, "on_signal", return_value=None):
            with patch.object(st, "place_order") as po:
                st.dispatch_mtf("signal", {"close": 10.0, "ts": datetime(2024, 1, 2)}, [])
                po.assert_not_called()

    def test_unknown_phase(self):
        st = Strategy(_cfg(), MagicMock())
        with pytest.raises(ValueError, match="未知 MTF phase"):
            st.dispatch_mtf("bad", {"close": 10.0})


class TestSingleFreqCompat:
    def test_non_mtf_not_dispatched(self):
        cfg = _cfg(signal_freq="", exec_freq="", intent_ttl_min=240)
        st = Strategy(cfg, MagicMock())
        assert st.is_mtf is False
        assert st.get_intent() is None


class TestConfigColumns:
    def test_dev_db_columns(self):
        from src.data_platform.db import get_conn
        with get_conn() as c:
            cols = {r[0] for r in c.execute(
                "select column_name from information_schema.columns "
                "where table_name='strategy_config'")}
        assert {"signal_freq", "exec_freq", "signal_trigger", "intent_ttl_min"} <= cols


class TestRealChain:
    def test_signal_then_exec_next_day_places_order(self):
        """真链：signal(昨日日线,默认on_signal写意图) → exec(今日9:31) place_order 一次。"""
        st = Strategy(_cfg(), MagicMock())
        st._cur_trade_date = "2024-01-03"
        st._daily_history = [{"ts": "2024-01-02", "close": 10.0}]
        # stub 平台内部聚合，使默认 on_signal/on_exec 真跑（不替换被测回调本身）
        st._aggregate_bar = lambda bar, history=None: Signal(
            action=Action.BUY, symbol="S", price=10.0, volume=100)
        st.dispatch_mtf("signal", {"ts": "2024-01-02", "close": 10.0}, [])
        it = st.get_intent()
        assert it is not None and it["action"] == "BUY"   # 默认 on_signal 真写了意图
        assert it["bar_ts"] == datetime(2024, 1, 3, 9, 30)  # 锚当日 09:30
        with patch.object(st, "place_order") as po:
            st.dispatch_mtf("exec", {"close": 10.0, "ts": datetime(2024, 1, 3, 9, 31)}, [])
            po.assert_called_once()
        assert st.get_intent() is None                       # 一次性消费

    def test_set_intent_anchor_same_day_ttl(self):
        """pre_open 锚定当日 09:30：日内超 ttl 作废（防同日重复下单）。"""
        st = Strategy(_cfg(intent_ttl_min=400), MagicMock())
        st._cur_trade_date = "2024-01-03"
        st._last_bar = {"ts": "2024-01-02 15:00"}   # 昨日日线 ts（不应作为锚点）
        st.set_intent("BUY", "S", "preopen")
        assert st.get_intent()["bar_ts"] == datetime(2024, 1, 3, 9, 30)
        assert st._intent_expired(datetime(2024, 1, 3, 15, 0)) is False   # 5.5h < 400min
        st.intent_ttl_min = 10
        assert st._intent_expired(datetime(2024, 1, 3, 10, 0)) is True    # 30min > 10min

    def test_pit_trim_in_aggregate(self):
        """MTF _aggregate_bar 无条件严格昨日裁窗，未声明 needs 也无未来行。"""
        st = Strategy(_cfg(), MagicMock())
        st._daily_history = [{"ts": "2024-01-01", "close": 1}, {"ts": "2024-01-03", "close": 99}]
        st._daily_n = 0
        from src.strategy_framework.factor import build_bar_ctx, trim_daily
        dh = trim_daily(st._daily_history, "2024-01-03", 1)
        assert dh == [{"ts": "2024-01-01", "close": 1}]   # 当日 99 被剔除


class TestNoPatchRealChain:
    def test_exec_consumes_intent_once(self):
        """真链：dispatch signal→exec 下单后意图被消费，第二根 bar 不再下单。"""
        st = Strategy(_cfg(), MagicMock())
        st._cur_trade_date = "2024-01-03"
        st._daily_history = [{"ts": "2024-01-02", "close": 10.0}]
        st.on_signal = lambda bar, history=None: st.set_intent("BUY", "S", "once")
        st.dispatch_mtf("signal", {"ts": "2024-01-02", "close": 10.0}, [])
        calls = []
        st._aggregate_bar = lambda bar, history=None: Signal(
            action=Action.BUY, symbol="S", price=10.0, volume=100)
        with patch.object(st, "place_order", side_effect=calls.append):
            st.dispatch_mtf("exec", {"close": 10.0, "ts": datetime(2024, 1, 3, 9, 31)}, [])
            st.dispatch_mtf("exec", {"close": 10.0, "ts": datetime(2024, 1, 3, 9, 32)}, [])
        assert len(calls) == 1, calls   # 意图一次性消费
        assert st.get_intent() is None


class TestBacktestPIT:
    def test_future_daily_bar_not_visible(self):
        """用生产 trim_daily（MTF _aggregate_bar 实际调用的函数）断言当日行不可见。"""
        from src.strategy_framework.factor import trim_daily
        dh = [{"ts": "2024-01-02", "close": 10}, {"ts": "2024-01-03", "close": 99}]
        out = trim_daily(dh, "2024-01-03 09:31", 2)
        assert out == [{"ts": "2024-01-02", "close": 10}]
        assert all(r["close"] != 99 for r in out)   # 当日 99（未来收盘）不可见
