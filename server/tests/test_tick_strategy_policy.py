"""批233：tick 策略回测/实盘边界门禁（纯判定 + API/任务/引擎门禁）。"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.strategy_framework.tick_policy import (
    assert_backtest_allowed, assert_live_allowed, strategy_sources, uses_tick,
)
from src.web_api.errors import ApiError


def _cur(val):
    c = MagicMock()
    c.fetchone.return_value = val
    return c


def _conn(side_effect):
    c = MagicMock()
    c.__enter__.return_value = c
    c.__exit__.return_value = False
    c.execute.side_effect = side_effect
    return c


TICK_COMBO = {
    "type": "combo",
    "factors": [{"name": "preset_order_book_imbalance", "source": "tick_orderbook", "weight": 1.0}],
    "params": {}, "trigger_on": "tick_orderbook", "subscribes_tick": False,
}
BAR_COMBO = {
    "type": "combo",
    "factors": [{"name": "preset_ma_dev", "source": "bar_1min", "weight": 1.0}],
    "params": {}, "trigger_on": None, "subscribes_tick": False,
}
PY_TICK = {
    "type": "python", "factors": [], "trigger_on": None,
    "params": {"python_code": "def on_tick(ctx):\n    return ctx.hold()\n",
               "needs": {"tick_orderbook": 100}},
    "subscribes_tick": True,
}


def test_strategy_sources_and_uses_tick_variants():
    assert uses_tick(TICK_COMBO) is True
    assert "tick_orderbook" in strategy_sources(TICK_COMBO)
    # tick trigger_on 即使无 tick 槽也判 uses_tick
    trig_tick = {"type": "combo", "factors": [], "trigger_on": "tick_trade", "params": {}}
    assert uses_tick(trig_tick) is True and "tick_trade" in strategy_sources(trig_tick)
    # Python needs tick_* / subscribes_tick
    assert uses_tick(PY_TICK) is True
    assert "tick_orderbook" in strategy_sources(PY_TICK)
    py_sub = {"type": "python", "factors": [], "params": {}, "subscribes_tick": True}
    assert uses_tick(py_sub) is True
    py_daily = {"type": "python", "factors": [], "params": {"needs": {"bar_daily": 20}}}
    assert uses_tick(py_daily) is False
    assert uses_tick(BAR_COMBO) is False
    assert uses_tick(SimpleNamespace(**BAR_COMBO)) is False
    # dict/JSON 字符串配置兼容
    assert uses_tick({"type": "combo", "factors": json.dumps(TICK_COMBO["factors"])}) is True


def test_backtest_and_live_policy_decisions():
    with pytest.raises(ValueError, match="TICK_NOT_BACKTESTABLE"):
        assert_backtest_allowed(TICK_COMBO)
    with pytest.raises(ValueError, match="TICK_NOT_BACKTESTABLE"):
        assert_backtest_allowed(PY_TICK)
    assert_backtest_allowed(BAR_COMBO) is None
    with pytest.raises(ValueError, match="TICK_LIVE_REQUIRES_HISTORICAL_REPLAY"):
        assert_live_allowed(TICK_COMBO, "live")
    # backtest_verified=True 不能绕过（边界只看 tick 源）
    assert_live_allowed({**TICK_COMBO, "backtest_verified": True}, "paper") is None
    assert_live_allowed(PY_TICK, "paper") is None
    assert_live_allowed(BAR_COMBO, "live") is None
    with pytest.raises(ValueError, match="TICK_LIVE_REQUIRES_HISTORICAL_REPLAY"):
        assert_live_allowed({**PY_TICK, "backtest_verified": True}, "live")


def test_backtest_engine_rejects_python_tick_config():
    from src.strategy_framework.backtest import BacktestEngine
    from src.strategy_framework.strategy import StrategyConfig
    cfg = StrategyConfig(
        id="tick_py", name="tick_py", type="python", symbol="600000.XSHG", adapter="xtp",
        params={"python_code": PY_TICK["params"]["python_code"],
                "needs": PY_TICK["params"]["needs"]},
        subscribes_tick=True,
    )
    res = BacktestEngine().run(cfg, [{"ts": "2026-01-01 09:31:00", "open": 10, "high": 10,
                                      "low": 10, "close": 10, "volume": 1}])
    assert "TICK_NOT_BACKTESTABLE" in (res.metrics or {}).get("error", "")


def test_backtest_api_rejects_tick_strategy_submission():
    from src.web_api.routes import backtest as B
    row = ("{}", json.dumps(TICK_COMBO["factors"]), "combo",
           "tick_orderbook", False)
    conn = _conn([_cur(row)])
    body = {"strategy_config_id": "s1", "symbols": ["600000.XSHG"], "params": {}}
    with patch.object(B, "get_conn", MagicMock(return_value=conn)):
        with pytest.raises(ApiError) as ei:
            B.create_backtest_api(body, {"username": "u"})
    assert ei.value.status_code == 400 and ei.value.code == "TICK_NOT_BACKTESTABLE"


def test_backtest_task_execution_gate_rejects_tick_strategy():
    from src.scheduler import tasks as T
    rr = ("s1", "{}", None, None)
    sc = (json.dumps(TICK_COMBO["factors"]), "{}", "{}", "bar_minute", "", "", "pre_open",
          240, "combo", "xtp", "[]", False, "tick_orderbook")
    conn = _conn([_cur(rr), _cur(sc), MagicMock()])
    fake_r = MagicMock()
    with patch.object(T, "get_conn", MagicMock(return_value=conn)), \
         patch.object(T, "business_redis", return_value=fake_r), \
         patch.object(T, "_finalize_backtest_run_status") as fin:
        out = T.backtest_symbol_task.run(7, "600000.XSHG")
    assert out["status"] == "error" and "TICK_NOT_BACKTESTABLE" in out["error"]
    fake_r.set.assert_any_call("backtest:run:7:600000.XSHG:error", out["error"])
    fin.assert_called_once()


def test_live_task_create_rejects_tick_live_but_allows_paper():
    from src.web_api.routes import trading as Tr
    strat = ("s1", "s", "combo", "600000.XSHG", "xtp", True,
             TICK_COMBO["factors"], {"threshold_buy": 0.1, "threshold_sell": -0.1},
             {}, {}, "bar_minute", "", "", "pre_open", 240, [], False, True,
             "tick_orderbook")
    # live：即使 backtest_verified=True 也拒
    conn = _conn([_cur(strat)])
    body_live = {"name": "t", "strategy_id": "s1", "symbol": "600000.XSHG",
                 "account_id": "td-xtp", "initial_capital": 100000, "mode": "live"}
    with patch.object(Tr, "get_conn", MagicMock(return_value=conn)), \
         patch("src.web_api.auth.load_effective_permissions", return_value=({"live_control"}, {})), \
         patch.object(Tr, "audit_log"):
        with pytest.raises(ApiError) as ei:
            Tr.create_live_task(body_live, {"username": "u", "role": "admin"})
    assert ei.value.status_code == 400
    assert ei.value.code == "TICK_LIVE_REQUIRES_HISTORICAL_REPLAY"

    # paper：放行（建任务成功）
    conn2 = _conn([_cur(strat), _cur(("td-virt", False)), _cur((101,))])
    body_paper = {"name": "tp", "strategy_id": "s1", "symbol": "600000.XSHG",
                  "initial_capital": 100000, "mode": "paper"}
    with patch.object(Tr, "get_conn", MagicMock(return_value=conn2)), \
         patch("src.web_api.auth.load_effective_permissions", return_value=({"paper_trade"}, {})), \
         patch.object(Tr, "get_virtual_account_id", return_value="td-virt"), \
         patch.object(Tr, "audit_log"), \
         patch("src.data_platform.iface_store.resolve_task_md_code", return_value="md-xtp"), \
         patch("src.data_platform.perms.account_allows", return_value=True):
        res = Tr.create_live_task(body_paper, {"username": "u", "role": "admin"})
    assert res["id"] == 101 and res["mode"] == "paper"


def test_backtest_jsonb_decode_native_and_string():
    """回归：strategy_config jsonb 列经 psycopg3 解码为 dict/list，旧 json.loads 假设 str 会 TypeError。"""
    from src.scheduler.tasks import _jsonb

    native = [{"name": "preset_ma_dev", "source": "bar_1min"}]
    assert _jsonb(native, []) == native
    assert _jsonb(json.dumps(native), []) == native
    assert _jsonb({"a": 1}, {}) == {"a": 1}
    assert _jsonb(None, []) == []
    assert _jsonb("", {}) == {}
