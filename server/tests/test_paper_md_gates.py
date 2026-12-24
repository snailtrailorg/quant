"""批235 根因回归：paper 行情解析 / paper 免回测 / 沙箱异常类 / needs 归键单源。"""
from unittest.mock import MagicMock, patch

import pytest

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


# ── ① resolve_task_md_code：paper 按市场选 enabled MD，实盘沿用映射 ──

def test_resolve_md_virtual_uses_enabled_market_md():
    from src.data_platform import iface_store as S
    with patch.object(S, "get_td_identity", return_value={"is_virtual": True}), \
         patch.object(S, "list_interfaces", return_value=[{"code": "md-xtp"}]) as li, \
         patch.object(S, "list_mappings") as lm:
        assert S.resolve_task_md_code("td-paper", "600000.XSHG") == "md-xtp"
    li.assert_called_once_with("md", enabled=True, market="astock")
    lm.assert_not_called()


def test_resolve_md_virtual_missing_md_fail_closed():
    from src.data_platform import iface_store as S
    with patch.object(S, "get_td_identity", return_value={"is_virtual": True}), \
         patch.object(S, "list_interfaces", return_value=[]):
        with pytest.raises(S.IfaceError) as ei:
            S.resolve_task_md_code("td-paper", "600000.XSHG")
    assert ei.value.code == "MD_INTERFACE_MISSING"


def test_resolve_md_real_uses_mapping_first_else_fallback():
    from src.data_platform import iface_store as S
    with patch.object(S, "get_td_identity", return_value={"is_virtual": False}), \
         patch.object(S, "list_mappings", return_value=[{"md_code": "md-xtp", "priority": 1}]):
        assert S.resolve_task_md_code("td-xtp", "600000.XSHG") == "md-xtp"
    with patch.object(S, "get_td_identity", return_value=None), \
         patch.object(S, "list_mappings", return_value=[]):
        assert S.resolve_task_md_code("td-x", "600000.XSHG") == "td-x"


# ── ② paper 建任务不要求 backtest_verified；live 仍要求 ──

_STRAT_UNVERIFIED = ("s1", "s", "python", "600000.XSHG", "xtp", True,
                     [], {}, {}, {"python_code": "def on_bar(ctx):\n    return ctx.hold()"},
                     "bar_daily", "", "", "pre_open", 240, [], False, False, None)


def test_create_live_task_paper_allows_unverified_but_live_rejects():
    from src.web_api.routes import trading as Tr
    llm_perm = patch("src.web_api.auth.load_effective_permissions", return_value=({"paper_trade"}, {}))
    # paper + backtest_verified=False：放行
    conn = _conn([_cur(_STRAT_UNVERIFIED), _cur(("td-virt", True)), _cur((101,))])
    body_paper = {"name": "tp", "strategy_id": "s1", "symbol": "600000.XSHG",
                  "initial_capital": 100000, "mode": "paper"}
    with patch.object(Tr, "get_conn", MagicMock(return_value=conn)), llm_perm, \
         patch.object(Tr, "get_virtual_account_id", return_value="td-virt"), \
         patch.object(Tr, "audit_log"), \
         patch("src.data_platform.perms.account_allows", return_value=True), \
         patch("src.data_platform.iface_store.resolve_task_md_code", return_value="md-xtp"):
        res = Tr.create_live_task(body_paper, {"username": "u", "role": "admin"})
    assert res["id"] == 101 and res["mode"] == "paper"

    # live + backtest_verified=False：仍 403 STRATEGY_NOT_VERIFIED
    conn2 = _conn([_cur(_STRAT_UNVERIFIED)])
    body_live = {"name": "tl", "strategy_id": "s1", "symbol": "600000.XSHG",
                 "account_id": "td-xtp", "initial_capital": 100000, "mode": "live"}
    with patch.object(Tr, "get_conn", MagicMock(return_value=conn2)), \
         patch("src.web_api.auth.load_effective_permissions", return_value=({"live_control"}, {})), \
         patch.object(Tr, "audit_log"), \
         patch("src.data_platform.iface_store.resolve_task_md_code", return_value="md-xtp"):
        with pytest.raises(ApiError) as ei:
            Tr.create_live_task(body_live, {"username": "u", "role": "admin"})
    assert ei.value.status_code == 403 and ei.value.code == "STRATEGY_NOT_VERIFIED"


# ── ③ Python 沙箱可捕获标准异常 ──

def test_python_sandbox_can_catch_value_error():
    from src.strategy_framework.strategy import PythonStrategy, StrategyConfig
    code = (
        "def on_bar(ctx):\n"
        "    try:\n"
        "        raise ValueError('warmup')\n"
        "    except ValueError:\n"
        "        return ctx.hold()\n"
    )
    cfg = StrategyConfig(id="t", name="t", type="python", symbol="600000.XSHG",
                         adapter="xtp", params={"mode": "python", "python_code": code})
    st = PythonStrategy(cfg, adapter=None)
    sig = st.on_bar({"close": 10.0, "high": 11.0, "low": 9.0, "volume": 100})
    assert sig.action.name == "HOLD"


# ── ④ needs 归键单源：bar 因子按驱动频率归 bar_daily/bar_minute ──

def test_factor_input_need_key_single_source():
    from src.strategy_framework.factor import factor_input_need_key
    assert factor_input_need_key("bar", "bar_daily") == "bar_daily"
    assert factor_input_need_key("bar", "bar_minute") == "bar_minute"
    assert factor_input_need_key("bar", "") == "bar_minute"
    assert factor_input_need_key("tick_orderbook", "bar_daily") == "tick_orderbook"
    assert factor_input_need_key("unknown", "bar_daily") is None


def test_validate_python_strategy_daily_drive_requires_bar_daily():
    from src.strategy_framework import factor as F
    from src.web_api.routes import strategy as R
    code = 'def on_bar(ctx):\n    return ctx.get_factor("demo")\n'
    with patch.object(F, "get_factor", return_value={"input": "bar", "window": 20}), \
         patch("src.strategy_framework.strategy._check_ast_blacklist", return_value=None):
        R._validate_python_strategy(code, {"needs": {"bar_daily": 20}}, drive_freq="bar_daily")
        with pytest.raises(ApiError) as ei:
            R._validate_python_strategy(code, {"needs": {"bar_minute": 20}}, drive_freq="bar_daily")
    assert ei.value.code == "STRATEGY_NEEDS_MISMATCH"
