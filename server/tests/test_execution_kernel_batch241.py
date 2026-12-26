"""批241 T01–T05 验收：声明归位、日历注入、热循环去 IO 越位与三守门补盲。"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import specs as S
from src.quant_common.contract import BAR_COLUMNS
from src.quant_common.markets import (
    DEFAULT_MARKET, MARKET_EXECUTION_DEFAULTS, MARKETS,
    market_of_symbol, market_of_symbol_or_none,
)
from src.strategy_framework import execution_kernel as EK
from src.strategy_framework import execution_policy as EP
from src.strategy_framework import execution_rules as ER

SRC = Path(__file__).resolve().parents[1] / "src"
TZ8 = timezone(timedelta(hours=8))


def _spec(calendar="trade_cal", *, trading_days=None, exchange="SSE", market="astock"):
    return S.MarketSpec(market, "+08:00", calendar, "15:00", [], ["bar"],
                        calendar_exchange=exchange, trading_days=trading_days)


# ——— T01 日历纯数据与 stale 兜底 ———

def test_t01_market_declaration_and_pure_calendar():
    assert MARKETS["astock"]["session_id"] == "astock_main"
    assert MARKETS["astock"]["calendar_exchange"] == "SSE"
    assert MARKETS["crypto"]["calendar"] == "none"
    assert S._SESSION_OF_MARKET == {m: d["session_id"] for m, d in MARKETS.items()}

    days = frozenset({date(2026, 12, 28), date(2026, 12, 29)})
    spec = _spec(trading_days=days)
    with patch.object(S, "get_conn", side_effect=AssertionError("注入日历不应查库")):
        assert spec.is_trading_day("2026-12-28") is True
        assert spec.is_trading_day("2026-12-30") is False
        assert spec.with_calendar(days).is_trading_day(date(2026, 12, 28)) is True

    # 无注入快照且 DB 故障 → fail-closed，不静默 weekday
    with patch.object(S, "get_conn", side_effect=RuntimeError("db down")):
        assert _spec().is_trading_day("2026-12-28") is False
        assert _spec(calendar="unknown").is_trading_day("2026-12-28") is False
        assert _spec(calendar="none").is_trading_day("2026-12-28") is True

    from src.data_platform.calendar_days import load_trading_days
    real_days = load_trading_days("SSE", date(2026, 12, 21), date(2026, 12, 29))
    assert date(2026, 12, 28) in real_days
    assert date(2026, 12, 26) not in real_days
    with pytest.raises(ValueError, match="显式 exchange"):
        load_trading_days("", date(2026, 12, 28), date(2026, 12, 29))

    with pytest.raises(ValueError, match="未知市场声明"):
        S._load_market("unknown_market")

    # 无 stale 快照时 DB 故障直接向上抛（fail-closed，不伪造 spec）
    vkey = ("market", "no_stale_probe")
    old = S._LAST_GOOD.pop(vkey, None)
    try:
        with patch.object(S, "_cfg_version", return_value=99992), \
                patch.object(S, "_load_market", side_effect=RuntimeError("db down")):
            with pytest.raises(RuntimeError, match="db down"):
                S.MarketSpec.of("no_stale_probe")
    finally:
        if old is not None:
            S._LAST_GOOD[vkey] = old


def test_t01_stale_calendar_snapshot_and_retry():
    good = _spec(trading_days=frozenset({date(2026, 12, 28)}))
    key = ("market", "astock")
    old_last = S._LAST_GOOD.get(key)
    old_stale = S.is_stale(*key)
    old_stale_at = S._STALE_AT.get(key)
    try:
        S._LAST_GOOD[key] = good
        S._STALE.discard(key)
        S._STALE_AT.pop(key, None)
        with patch.object(S, "_cfg_version", return_value=99991), \
                patch.object(S, "get_conn", side_effect=RuntimeError("db down")):
            got = S.MarketSpec.of("astock")
            assert got is good
            assert S.is_stale("market", "astock") is True
            assert got.is_trading_day("2026-12-28") is True   # stale 自带日历快照
        # 30s 退避内 DB 仍故障不反复重试；DB 恢复即当场刷新并清 stale
        with patch.object(S, "_cfg_version", return_value=99991), \
                patch.object(S, "get_conn", side_effect=RuntimeError("db down")) as m:
            assert S.MarketSpec.of("astock") is good
            assert m.call_count == 0
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = ("+08:00", "trade_cal", "15:00", [])
        conn.execute.return_value.fetchall.return_value = [("2026-12-28",)]
        with patch.object(S, "_cfg_version", return_value=99991), \
                patch.object(S, "get_conn", return_value=conn), \
                patch("src.data_platform.calendar_days.get_conn", return_value=conn):
            S._STALE_AT[key] = 0.0   # 模拟退避窗到期
            fresh = S.MarketSpec.of("astock")
            assert fresh is not good
            assert S.is_stale("market", "astock") is False
    finally:
        for k in [x for x in S._CACHE if x[0] == "market" and x[2] >= 99990]:
            S._CACHE.pop(k, None)
        if old_last is None:
            S._LAST_GOOD.pop(key, None)
        else:
            S._LAST_GOOD[key] = old_last
        if old_stale:
            S._STALE.add(key)
        else:
            S._STALE.discard(key)
        if old_stale_at is None:
            S._STALE_AT.pop(key, None)
        else:
            S._STALE_AT[key] = old_stale_at


# ——— T02 默认 5 键与未知市场 fail-closed ———

def test_t02_defaults_five_keys_and_fail_closed():
    assert set(MARKET_EXECUTION_DEFAULTS["astock"]) == {
        "deferred_policy", "vwap_minutes", "t_plus", "volume_type", "order_validity"}
    assert set(MARKET_EXECUTION_DEFAULTS["crypto"]) == set(MARKET_EXECUTION_DEFAULTS["astock"])
    a = ER.default_execution_rules("600000.XSHG")
    c = ER.default_execution_rules("BTCUSDT.XBIN")
    assert a["volume_type"] == "SHARES" and a["order_validity"] == "DAY" and a["exec_vwap_min"] == 5
    assert c["volume_type"] == "PERCENT" and c["order_validity"] == "GTC" and c["exec_vwap_min"] == 5
    assert ER.default_execution_rules(None) == a
    with pytest.raises(ValueError, match="显式传 defaults"):
        ER.normalize_execution_rules({}, strict=False)
    with pytest.raises(ValueError, match="未知 symbol 市场后缀"):
        market_of_symbol("UNKNOWN.XXX")
    assert market_of_symbol_or_none("UNKNOWN.XXX") is None
    assert market_of_symbol("600000.XSHG") == DEFAULT_MARKET
    assert ER.resolve_volume_from_rules({"volume_type": "SHARES", "volume": 300},
                                        "BUY", 10.0, 10000, 0) == 300.0

    from src.web_api.errors import ApiError
    from src.web_api.routes.strategy import execution_rule_defaults_api
    with pytest.raises(ApiError) as exc:
        execution_rule_defaults_api(symbol="UNKNOWN.XXX", strategy_id="", payload={})
    assert exc.value.code == "EXEC_POLICY_INVALID"


# ——— T03 归位与 plan 会话展开 ———

def test_t03_relocation_and_minute_window_for_plan():
    bt = (SRC / "strategy_framework/backtest.py").read_text()
    st = (SRC / "strategy_framework/strategy.py").read_text()
    pl = (SRC / "strategy_runner/exec_planner.py").read_text()
    sc = (SRC / "scheduler/tasks.py").read_text()
    assert "def build_exec_basis_by_day" not in sc
    assert "_bar_ts_aware" not in bt
    assert "runtime_metrics" not in st
    assert "DataBus" not in pl and "_exec_intent_metrics" not in pl

    plan = EP.ExecutionPlan(
        "next_vwap", "", "2026-12-28T09:30:00+08:00", "2026-12-28T09:35:00+08:00",
        [("2026-12-28T09:30:00+08:00", "2026-12-28T09:35:00+08:00")], 5, "vwap", 5)
    start, end = EK.minute_window_for_plan(
        plan, TZ8, date(2026, 12, 28), date(2026, 12, 30))
    assert (start.hour, start.minute) == (9, 30) and start.date() == date(2026, 12, 28)
    assert (end.hour, end.minute) == (9, 36) and end.date() == date(2026, 12, 30)
    # 批242 U-4：canonical end-slot（原 09:30/09:31 起始标注整体 +1min 到 09:31/09:32）
    bars = [
        {"ts": "2026-12-28T09:32:00+08:00", "open": 10.5, "high": 10.7, "low": 10.4,
         "close": 10.6, "volume": 200, "amount": 2120},
        {"ts": "2026-12-28T09:31:00+08:00", "open": 10.4, "high": 10.6, "low": 10.3,
         "close": 10.5, "volume": 300, "amount": 3160},
    ]
    assert EK.build_window_basis_by_day(bars, plan.sessions, TZ8)["2026-12-28"]["vwap"] == pytest.approx(10.56)


# ——— T04 热循环直读与缓存 ———

def test_t04_load_window_bars_and_cache_invalidation():
    from src.data_platform.exec_bars import load_window_bars
    rows = load_window_bars("bar_1min", "600000.XSHG",
                            datetime(2026, 12, 21, 1, 25, tzinfo=timezone.utc),
                            datetime(2026, 12, 21, 1, 40, tzinfo=timezone.utc))
    assert rows and set(rows[0]) == set(BAR_COLUMNS)
    with patch("src.data_platform.exec_bars.get_conn", side_effect=RuntimeError("db down")):
        assert load_window_bars("bar_1min", "600000.XSHG",
                                datetime(2026, 12, 21, 1, 25, tzinfo=timezone.utc),
                                datetime(2026, 12, 21, 1, 40, tzinfo=timezone.utc)) == []

    from src.strategy_runner import exec_planner as PL
    spec = _spec()
    intent = {"symbol": "600000.XSHG", "exec_policy": "next_vwap",
              "execute_after": "2026-12-21T01:30:00+00:00",
              "execute_by": "2026-12-21T01:35:00+00:00"}
    plan = EP.ExecutionPlan("next_vwap", "", intent["execute_after"], intent["execute_by"],
                            [("2026-12-21T09:30:00+08:00", "2026-12-21T09:35:00+08:00")],
                            5, "vwap", 5)
    fake = [{"ts": "2026-12-21T09:30:00+08:00", "open": 10.4, "high": 10.6,
             "low": 10.3, "close": 10.5, "volume": 300, "amount": 3160.0}]
    ctx: dict = {}
    t0 = datetime(2026, 12, 21, 1, 31, tzinfo=timezone.utc)
    with patch("src.data_platform.exec_bars.load_window_bars", return_value=fake) as m:
        PL.window_basis(intent, plan, spec, ctx, now=t0)
        PL.window_basis(intent, plan, spec, ctx, now=t0 + timedelta(seconds=5))
        assert m.call_count == 2   # 两种 kind 各 1 次，第二次命中缓存
        PL.window_basis(intent, plan, spec, ctx, now=t0 + timedelta(seconds=16))
        assert m.call_count == 4   # 跨 15s 桶刷新
    with patch("src.data_platform.exec_bars.load_window_bars", return_value=[]) as m:
        PL._fetch_bars(ctx, "bar_1min", "600000.XSHG", t0, t0 + timedelta(seconds=1), now=t0)
        PL._fetch_bars(ctx, "bar_1min", "600000.XSHG", t0, t0 + timedelta(seconds=1), now=t0)
        assert m.call_count == 2   # 空结果不缓存


# ——— T05 守门补盲负向自证 ———

def test_t05_guards_catch_injected_violations():
    """负向自证：对完整守门（非仅 helper）注入违规，断言全部变红。"""
    from tests import test_layering as L
    from tests import test_no_sql_in_new_routes as N
    from tests import test_d32_s2_no_provider_branch as D

    e, na, dy = L._edges_from_source(
        "from data_platform.db import get_conn\n"
        "importlib.import_module('src.scheduler.tasks')\n", "quant_common/fake.py")
    assert ("quant_common", "data_platform") in e and na and dy
    assert N._sql_count('x = "SELECT 1 FROM t"\n') == 1
    assert D._hits_from_tree(ast.parse('x = m == "crypto"'), "fake/x.py", ['x = m == "crypto"']) == [
        ("fake/x.py", "crypto", 1, 'x = m == "crypto"')]

    # 完整守门注入失败：分层上行边
    old_edges = L._EDGES
    try:
        L._EDGES = old_edges | {("quant_common", "web_api")}
        with pytest.raises(AssertionError, match="层级违规"):
            L.TestLayering().test_no_upward_imports()
    finally:
        L._EDGES = old_edges

    # 完整守门注入失败：存量路由多加一句 SQL
    old_baseline = N.SQL_BASELINE["quality.py"]
    try:
        N.SQL_BASELINE["quality.py"] = old_baseline - 1
        with pytest.raises(AssertionError, match="超基线"):
            N.test_frozen_routes_sql_not_growing()
    finally:
        N.SQL_BASELINE["quality.py"] = old_baseline

    # 完整守门注入失败：分支白名单清空（含删旧增新同字面量的保护）
    old_legacy = D.LEGACY_BRANCHES
    try:
        D.LEGACY_BRANCHES = frozenset()
        with pytest.raises(AssertionError, match="新增 provider/category/市场分支"):
            D.test_no_new_provider_category_or_market_branch()
    finally:
        D.LEGACY_BRANCHES = old_legacy
