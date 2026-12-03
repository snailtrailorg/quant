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
        st = Strategy(_cfg(), MagicMock())
        st._last_bar = {"ts": datetime(2024, 1, 2, 9, 30), "close": 10.0}
        st.set_intent("BUY", "S", "go")
        with patch.object(st, "on_exec", return_value=Signal(
                action=Action.BUY, symbol="S", price=10.0, volume=100)):
            with patch.object(st, "place_order") as po:
                sig = st.dispatch_mtf("exec", {"close": 10.0, "ts": datetime(2024, 1, 2, 9, 31)}, [])
                po.assert_called_once_with(sig)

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
