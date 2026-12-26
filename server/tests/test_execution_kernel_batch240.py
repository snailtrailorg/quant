"""批240 收口批 B：执行语义同核与信号-执行源分离验收（T01–T07，全 mock 不连外部服务）。"""
from __future__ import annotations

import ast
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import exec_intent as EI
from src.data_platform import specs as S
from src.strategy_framework import execution_kernel as EK
from src.strategy_framework import execution_policy as EP
from src.strategy_framework import tick_policy as TP
from src.strategy_framework.backtest import BacktestEngine
from src.strategy_framework.execution_gateway import ExecutionGateway
from src.strategy_framework.strategy import Action, Signal, Strategy, StrategyConfig
from src.web_api.errors import ApiError

SRC = Path(__file__).resolve().parents[1] / "src"
TZ8 = timezone(timedelta(hours=8))
ASTOCK_SESSIONS = [
    {"phase": "auction", "start": "09:15", "end": "09:25", "cancel": False},
    {"phase": "open", "start": "09:30", "end": "11:30"},
    {"phase": "lunch", "start": "11:30", "end": "13:00"},
    {"phase": "open", "start": "13:00", "end": "14:57"},
]


def _spec(calendar="none", deferred="next_vwap"):
    return S.MarketSpec("astock", "+08:00", calendar, "15:00", ASTOCK_SESSIONS, ["bar"],
                        deferred_exec_policy=deferred, default_vwap_minutes=5)


def _cal_conn(closed: set[str] | None = None):
    closed = closed or set()
    conn = MagicMock()
    conn.__enter__.return_value = conn

    def _execute(sql, params=None):
        c = MagicMock()
        if "market_hours" in sql:
            if params and params[0] != "astock_main":
                c.fetchone.return_value = None
            else:
                c.fetchone.return_value = (
                    "+08:00", "trade_cal", "15:00",
                    [{"phase": "auction", "start": "09:15", "end": "09:25"},
                     {"phase": "open", "start": "09:30", "end": "11:30"},
                     {"phase": "open", "start": "13:00", "end": "15:00"}])
            return c
        if "cal_date>=" in sql:
            d0, d1 = date.fromisoformat(params[0]), date.fromisoformat(params[1])
            days = []
            cur = d0
            while cur < d1 and len(days) < 20000:
                if cur.weekday() < 5 and cur.isoformat() not in closed:
                    days.append((cur.isoformat(),))
                cur += timedelta(days=1)
            c.fetchall.return_value = days
            c.fetchone.return_value = (0,)
            return c
        d = params[0] if params else ""
        if isinstance(d, datetime):
            d = d.date()
        s = str(d)
        is_open = 0 if s.startswith("2026-12-26") or s.startswith("2026-12-27") else (
            1 if datetime.fromisoformat(s[:10]).weekday() < 5 else 0)
        c.fetchone.return_value = (is_open,)
        return c
    conn.execute.side_effect = _execute
    return conn


TICK_COMBO = {
    "type": "combo",
    "factors": [{"name": "preset_order_book_imbalance", "source": "tick_orderbook"}],
    "params": {}, "trigger_on": "tick_orderbook", "subscribes_tick": False,
}
PY_TICK = {
    "type": "python", "factors": [], "trigger_on": None,
    "params": {"python_code": "def on_tick(ctx):\n    return ctx.hold()\n",
               "needs": {"tick_orderbook": 100}},
    "subscribes_tick": True,
}
DAILY_TICK_FACTOR = {
    "type": "combo",
    "factors": [{"name": "preset_order_book_imbalance", "source": "tick_orderbook"}],
    "params": {}, "trigger_on": "bar_daily", "subscribes_tick": False,
}
DAILY_SUB_TICK = {
    "type": "combo", "factors": [{"name": "preset_ma_dev", "source": "bar_1min"}],
    "params": {}, "trigger_on": "bar_daily", "subscribes_tick": True,
}
PY_SUB_BAR_ONLY = {
    "type": "python", "factors": [], "trigger_on": None,
    "params": {"python_code": "def on_bar(ctx):\n    return ctx.hold()\n"},
    "subscribes_tick": True,
}


# ——— T01 tick 双判据矩阵 ———

@pytest.mark.parametrize("cfg,trigger,factor", [
    (TICK_COMBO, True, True),
    (PY_TICK, True, True),
    (DAILY_TICK_FACTOR, False, True),
    (DAILY_SUB_TICK, False, False),
    (PY_SUB_BAR_ONLY, False, False),
    ({"type": "combo", "factors": [], "trigger_on": "bar_1min", "drive_freq": "tick_trade"}, False, True),
    ({"type": "python", "factors": [], "subscribes_tick": True,
      "params": {"python_code": "def on_tick(:"}}, True, True),
    # Python on_tick 仅读 tick 作执行参考（hold）→ 三闸全放
    ({"type": "python", "factors": [], "subscribes_tick": True,
      "params": {"python_code": "def on_tick(ctx):\n    p = ctx.get_tick('last_price')\n    return ctx.hold()\n"}}, False, False),
    # Python on_tick 产信号，即使声明 trigger_on=bar_daily 也按 tick 触发保守拦截
    ({"type": "python", "factors": [], "subscribes_tick": True, "trigger_on": "bar_daily",
      "params": {"python_code": "def on_tick(ctx):\n    return ctx.buy()\n"}}, True, True),
])
def test_t01_tick_dual_predicates(cfg, trigger, factor):
    assert TP.is_tick_triggered_signal(cfg) is trigger
    assert TP.uses_tick_factor_for_signal(cfg) is factor
    if factor:
        with pytest.raises(ValueError, match="TICK_NOT_BACKTESTABLE"):
            TP.assert_backtest_allowed(cfg)
    else:
        assert TP.assert_backtest_allowed(cfg) is None
    if trigger:
        with pytest.raises(ValueError, match="TICK_LIVE_REQUIRES_HISTORICAL_REPLAY"):
            TP.assert_live_allowed(cfg, "live")
    else:
        assert TP.assert_live_allowed(cfg, "live") is None
    assert TP.assert_live_allowed(cfg, "paper") is None


# ——— T02 resolve_execution_plan 领域闸 ———

def test_t02_resolve_plan_tick_gate_and_intraday_bar_source():
    spec = _spec("trade_cal")
    k = "2026-12-24T15:00:00+08:00"
    with pytest.raises(ValueError, match="EXEC_POLICY_UNSUPPORTED"):
        EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="next_open",
                                  spec=spec, tick_signal=True)
    with pytest.raises(ValueError, match="EXEC_POLICY_UNSUPPORTED"):
        EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="next_vwap",
                                  spec=spec, tick_signal=True)
    p = EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="next_open",
                                  spec=spec, tick_signal=False)
    assert (p.execute_after, p.execute_by) == ("2026-12-25T09:30:00+08:00", "2026-12-25T09:31:00+08:00")
    # 盘中 bar 源在非交易时刻也 immediate；显式延迟仍延迟
    for src in ("bar_1min", "bar_30min", "bar_minute"):
        pi = EP.resolve_execution_plan("astock", src, k, spec=spec)
        assert pi.policy == "immediate"
        pd = EP.resolve_execution_plan("astock", src, k, exec_timing="next_open", spec=spec)
        assert pd.policy == "next_open"
    assert EP.resolve_execution_plan("astock", "bar_1min", k, spec=spec,
                                     tick_signal=True).policy == "immediate"
    # 双盲审B P1-1：tick_signal=True + auto 在闭市归一为 next_vwap 同样禁止隔夜延迟
    with pytest.raises(ValueError, match="EXEC_POLICY_UNSUPPORTED"):
        EP.resolve_execution_plan("astock", "tick_trade", k, spec=spec, tick_signal=True)
    # EXEC_POLICY_NO_SESSION：无 session 声明的 spec 在延迟窗口 fail-closed
    empty_spec = S.MarketSpec("astock", "+08:00", "none", "15:00",
                              [{"phase": "auction", "start": "09:15", "end": "09:25"}], ["bar"],
                              deferred_exec_policy="next_vwap", default_vwap_minutes=5)
    with pytest.raises(ValueError, match="EXEC_POLICY_NO_SESSION"):
        EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="next_open",
                                  spec=empty_spec)


# ——— T03 PUT / POST / Gateway 三闸一致 ———

def test_t03_put_and_post_and_gateway_gates():
    from src.web_api.routes import trading as Tr
    store = {}

    def _update_task_fields(tid, fields):
        store.update(fields)
        return True

    # ① tick 触发任务 PUT next_vwap → 400 EXEC_POLICY_UNSUPPORTED
    snap = {"trigger_on": "tick_orderbook", "factors": [], "params": {}}
    with patch.object(Tr, "assert_task_perm"), \
         patch.object(Tr, "get_task_rule_context", return_value=(
             {"exec_timing": "", "exec_vwap_min": 5}, "600000.XSHG", snap)), \
         patch.object(Tr, "update_task_fields", side_effect=_update_task_fields), \
         patch.object(Tr, "audit_log"):
        with pytest.raises(ApiError) as e1:
            Tr.update_live_task(7, {"execution_rules": {"exec_timing": "next_vwap"}},
                                {"username": "u"})
        assert e1.value.code == "EXEC_POLICY_UNSUPPORTED"
        # ② PUT 部分键保留原有 exec_timing
        store.clear()
        Tr.update_live_task(7, {"execution_rules": {"exec_vwap_min": 10}}, {"username": "u"})
        assert json.loads(store["execution_rules"])["exec_timing"] == ""
        assert json.loads(store["execution_rules"])["exec_vwap_min"] == 10
        # ③ PUT 非法规则 → EXEC_POLICY_INVALID
        with pytest.raises(ApiError) as e3:
            Tr.update_live_task(7, {"execution_rules": {"exec_timing": "bogus"}}, {"username": "u"})
        assert e3.value.code == "EXEC_POLICY_INVALID"
        # ④ bar 触发 + subscribes_tick=True 任务 PUT next_open 通过并固化
        snap2 = {"trigger_on": "bar_daily", "subscribes_tick": True, "factors": []}
        with patch.object(Tr, "get_task_rule_context", return_value=(
            {"exec_timing": "", "exec_vwap_min": 5}, "600000.XSHG", snap2)):
            store.clear()
            Tr.update_live_task(7, {"execution_rules": {"exec_timing": "next_open"}},
                                {"username": "u"})
            assert json.loads(store["execution_rules"])["exec_timing"] == "next_open"

    # ⑤ Gateway submit：tick 触发 + 显式延迟 → resolve_plan 抛错返回 None、不写 EI.insert_intent
    gw = ExecutionGateway(task_id=7, strategy_id="s", symbol="600000.XSHG",
                          execution_rules={"exec_timing": "next_vwap"}, spec=_spec("trade_cal"))
    st = MagicMock()
    st.config = {"type": "combo", "trigger_on": "tick_orderbook", "factors": []}
    with patch.object(EI, "insert_intent") as ins:
        out = gw.submit(st, Signal(Action.BUY, volume=100, price=10.0), price=10.0,
                        source="tick_orderbook",
                        knowledge_ts="2026-12-24T15:00:00+08:00",
                        event_ts="2026-12-24T15:00:00+08:00")
    assert out is None
    ins.assert_not_called()

    # POST 对称闸：tick 触发 + 显式延迟 → 400 EXEC_POLICY_UNSUPPORTED；
    # bar 触发 + subscribes_tick=True + 显式 next_open → 放行
    def _strat_row(trigger, sub_tick):
        return ("s1", "s", "combo", "600000.XSHG", "xtp", True,
                "[]", {}, {}, {}, "bar_minute", "", "", "", 5,
                [], sub_tick, True, trigger)

    body_post = {"name": "t", "strategy_id": "s1", "symbol": "600000.XSHG",
                 "initial_capital": 100000, "mode": "paper",
                 "execution_rules": {"exec_timing": "next_vwap"}}
    c1 = MagicMock()
    c1.fetchone.return_value = _strat_row("tick_orderbook", False)
    conn1 = MagicMock()
    conn1.__enter__.return_value = conn1
    conn1.execute.return_value = c1
    with patch.object(Tr, "get_conn", return_value=conn1), \
         patch("src.web_api.auth.load_effective_permissions", return_value=({"paper_trade"}, {})), \
         patch("src.data_platform.iface_store.resolve_task_md_code", return_value="md-xtp"), \
         patch("src.data_platform.perms.account_allows", return_value=True), \
         patch.object(Tr, "get_virtual_account_id", return_value="td-virt"), \
         patch.object(Tr, "audit_log"):
        with pytest.raises(ApiError) as ep:
            Tr.create_live_task(body_post, {"username": "u", "role": "admin"})
    assert ep.value.code == "EXEC_POLICY_UNSUPPORTED"

    c2 = MagicMock()
    c2.fetchone.return_value = _strat_row("bar_daily", True)
    conn2 = MagicMock()
    conn2.__enter__.return_value = conn2
    conn2.execute.return_value = c2
    with patch.object(Tr, "get_conn", return_value=conn2), \
         patch("src.web_api.auth.load_effective_permissions", return_value=({"paper_trade"}, {})), \
         patch.object(Tr, "get_virtual_account_id", return_value="td-virt"), \
         patch.object(Tr, "audit_log"), \
         patch("src.data_platform.iface_store.resolve_task_md_code", return_value="md-xtp"), \
         patch("src.data_platform.perms.account_allows", return_value=True):
        res = Tr.create_live_task({**body_post, "execution_rules": {"exec_timing": "next_open"}},
                                  {"username": "u", "role": "admin"})
    assert res["mode"] == "paper"


# ——— T04 next_open 窗口与 planner 去特判 ———

def test_t04_next_open_window_and_planner_ast():
    spec = _spec("trade_cal")
    with patch.object(S, "get_conn", return_value=_cal_conn()):
        win = spec.next_open_window("2026-12-25T15:00:00+08:00")
        plan = EP.resolve_execution_plan("astock", "bar_daily", "2026-12-25T15:00:00+08:00",
                                         exec_timing="next_open", spec=spec)
    assert win == ("2026-12-28T09:30:00+08:00", "2026-12-28T09:31:00+08:00")
    assert (plan.execute_after, plan.execute_by) == win
    src = (SRC / "strategy_runner/exec_planner.py").read_text()
    tree = ast.parse(src)
    ids = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "OPEN_DELAY" not in ids and "OPEN_GRACE_S" not in ids
    assert "reason_tag" not in src and "_exec_gateway_bypass" not in src


# ——— T05 内核纯函数不变量与分层守门 ———

def test_t05_kernel_pure_invariants_and_layering():
    # ① 显式量恒冻，PERCENT 随价重算，SELL 截断，整手/crypto 浮点
    rules = {"volume_type": "SHARES", "volume": 100}
    assert EK.resolve_intent_volume(volume_explicit=300, rules=rules, action="BUY",
                                    price=10, cash=100_000, sellable=0, is_crypto=False,
                                    lot_size=100) == 300.0
    v1 = EK.resolve_intent_volume(volume_explicit=None,
                                  rules={"volume_type": "PERCENT", "volume_pct": 50},
                                  action="BUY", price=10, cash=100_000, sellable=0,
                                  is_crypto=False, lot_size=100)
    v2 = EK.resolve_intent_volume(volume_explicit=None,
                                  rules={"volume_type": "PERCENT", "volume_pct": 50},
                                  action="BUY", price=20, cash=100_000, sellable=0,
                                  is_crypto=False, lot_size=100)
    assert v1 == 5000.0 and v2 == 2500.0
    assert EK.resolve_intent_volume(volume_explicit=500, rules=rules, action="SELL",
                                    price=10, cash=0, sellable=100, is_crypto=False,
                                    lot_size=100) == 100.0
    assert EK.resolve_intent_volume(volume_explicit=1.234, rules=rules, action="BUY",
                                    price=10, cash=100, sellable=0, is_crypto=True,
                                    lot_size=1) == 1.234
    # ② 切片网格不变量
    vols = EK.slice_volumes(1050, 4, is_crypto=False, lot_size=100)
    assert sum(vols) == 1000 and all(v >= 100 and v % 100 == 0 for v in vols)
    cvols = EK.slice_volumes(10.0, 3, is_crypto=True, lot_size=1)
    assert sum(cvols) == pytest.approx(10.0)
    # ③ planner 与回测同核：等价聚合输入 → basis 完全一致
    from src.strategy_framework.execution_kernel import build_window_basis_by_day
    plan = EP.ExecutionPlan("next_vwap", "", "2026-12-28T09:30:00+08:00",
                            "2026-12-28T09:35:00+08:00",
                            [("2026-12-28T09:30:00+08:00", "2026-12-28T09:35:00+08:00")],
                            5, "vwap", 5)
    # 批242 U-4：canonical end-slot，首根 09:31（=(09:30,09:35] 窗口内首根）
    bars = [{"ts": "2026-12-28T09:31:00+08:00", "open": 10.4, "high": 10.8,
             "low": 10.2, "close": 10.6, "volume": 100, "amount": 1060.0}]
    from_bt = build_window_basis_by_day(bars, plan.sessions, TZ8)["2026-12-28"]
    from_planner = EK.build_window_basis_by_day(bars, plan.sessions, TZ8)["2026-12-28"]
    assert from_bt == from_planner
    assert EK.basis_from_aggregates(policy="next_open", agg=None, anchor_open=None,
                                    daily_open=10.3, prev_close=10.0)["exec_price"] == 10.3
    none_info = EK.basis_from_aggregates(policy="next_open", agg=None, anchor_open=None,
                                         daily_open=None, prev_close=None)
    assert none_info["exec_price"] is None and none_info["suspended"] is False
    # 双盲审B P2-1：开盘锚只认 09:31 首根 end-slot bar，09:32 第二分钟不得污染
    sessions = [{"phase": "open", "start": "09:30", "end": "11:30"}]
    second_min = [{"ts": "2026-12-28T09:32:00+08:00", "open": 99.0, "high": 99.5,
                   "low": 98.5, "close": 99.0, "volume": 100, "amount": 9900.0}]
    daily = [{"ts": "2026-12-28T15:00:00+08:00", "open": 10.3, "close": 10.4}]
    got = EK.compute_window_basis(
        policy="next_open", minute_bars=second_min, day="2026-12-28",
        daily_bars=daily, execute_by="2026-12-28T09:31:00+08:00",
        sessions=[("2026-12-28T09:30:00+08:00", "2026-12-28T09:31:00+08:00")],
        vwap_minutes=0, tzinfo=TZ8, now=datetime(2026, 12, 28, 9, 32, tzinfo=TZ8),
        open_sessions=sessions, market="astock")
    assert got["exec_price"] == pytest.approx(10.3)
    # ④ 时间边界：canonical end-slot，bar_close_ts 恒等
    assert EK.bar_close_ts("2026-12-28T09:31:00+08:00", "bar_1min", TZ8) == (
        datetime(2026, 12, 28, 9, 31, tzinfo=TZ8))
    assert EK.to_aware_dt(datetime(2026, 12, 28, 9, 30), TZ8) == datetime(2026, 12, 28, 9, 30, tzinfo=TZ8)
    # ⑤ Intent 状态机终态不可变
    it = EK.Intent(intent_key="k", plan=plan, action="BUY")
    it.transition("executing")
    it.transition("done")
    assert it.status == "done"
    with pytest.raises(ValueError, match="非法 Intent 状态迁移"):
        it.transition("expired", expire_reason="window_missed")
    from src.data_platform import exec_intent as EI
    assert EK.EXPIRE_REASONS == EI.EXPIRE_REASONS
    assert EK.INTENT_STATUSES == EI.STATUS_ALL
    assert EK.INTENT_TERMINAL_STATES == EI.STATUS_TERMINAL
    assert set(EK.make_intent_metrics()) == {
        "pending_count", "oldest_pending_age_s", "expired_count",
        "done_count", "partial_count", "failed_count"}
    # ⑥ AST 分层/去拼串守门
    ker_src = (SRC / "strategy_framework/execution_kernel.py").read_text()
    ker_tree = ast.parse(ker_src)
    imports = {n.module.split(".")[0] for n in ast.walk(ker_tree)
               if isinstance(n, ast.ImportFrom) and n.module} | {
        a.name.split(".")[0] for n in ast.walk(ker_tree)
        if isinstance(n, ast.Import) for a in n.names}
    assert not (imports & {"asyncio", "redis", "celery", "psycopg", "sqlalchemy",
                           "flask", "fastapi", "scheduler", "strategy_runner", "backtest"})
    assert not any(isinstance(n, ast.Constant) and n.value in ("astock", "crypto")
                   for n in ast.walk(ker_tree))
    assert "Strategy.place_order =" not in (SRC / "strategy_framework/backtest.py").read_text()
    for fn in ("strategy.py", "backtest.py", "execution_gateway.py", "exec_planner.py"):
        txt = (SRC / ("strategy_runner/" if fn == "exec_planner.py"
                      else "strategy_framework/") / fn).read_text()
        assert "_exec_gateway_bypass" not in txt and "_exec_audit" not in txt
    assert "exec_audit" not in (SRC / "strategy_framework/adapters.py").read_text()


# ——— T06 回测同核行为实证 ———

def _py_cfg(**kw):
    rules = {"exec_timing": "next_vwap", "exec_vwap_min": 5, "volume_type": "SHARES",
             "volume": 100, "volume_pct": 10, "price_type": "LIMIT", "order_validity": "DAY"}
    rules.update(kw.pop("rules", {}))
    return StrategyConfig(id="s240", name="s", type="python", symbol="600000.XSHG",
                          adapter="xtp", execution_rules=rules, **kw)


def test_t06_backtest_no_class_patch_and_explicit_volume():
    orig = Strategy.place_order
    imports = ["def on_bar(ctx):\n",
               "    if ctx.get_state('n', 0) == 0:\n",
               "        ctx.set_state('n', 1)\n        return ctx.buy(volume=300)\n",
               "    return ctx.hold()\n"]
    cfg = _py_cfg(drive_freq="bar_daily", params={"python_code": "".join(imports)})
    bars = [{"symbol": "600000.XSHG", "freq": "1D", "ts": f"{d}T00:00:00+08:00",
             "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0,
             "volume": 1000.0, "amount": 10000.0} for d in ("2026-12-24", "2026-12-25")]
    basis = {"2026-12-25": {"basis": "vwap", "vwap": 10.0, "open": 10.0,
                            "high": 10.5, "low": 9.5, "suspended": False}}
    with patch.object(S, "get_conn", return_value=_cal_conn()):
        res = BacktestEngine(initial_capital=100_000).run(
            cfg, bars, market_spec=_spec("trade_cal"),
            t_plus_days=1, exec_basis_by_day=basis)
    assert Strategy.place_order is orig
    assert len(res.trades) == 1
    assert res.trades[0]["volume"] == 300
    assert res.trades[0]["ts"] == "2026-12-25T09:35:00+08:00"
    assert res.trades[0]["exec_meta"]["policy"] == "next_vwap"


def test_t06_intraday_bar_source_knowledge_ts_is_bar_close():
    code = ("def on_bar(ctx):\n"
            "    if ctx.get_state('n', 0) == 0:\n"
            "        ctx.set_state('n', 1)\n        return ctx.buy()\n"
            "    return ctx.hold()\n")
    cfg = _py_cfg(rules={"exec_timing": "immediate"}, drive_freq="bar_1min",
                  params={"python_code": code})
    bars = [{"symbol": "600000.XSHG", "freq": "1min", "ts": "2026-12-24T09:31:00+08:00",
             "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
             "volume": 1000.0, "amount": 10000.0}]
    with patch.object(S, "get_conn", return_value=_cal_conn()):
        res = BacktestEngine(initial_capital=100_000).run(
            cfg, bars, market_spec=_spec("trade_cal"), t_plus_days=1)
    assert len(res.trades) == 1
    assert res.trades[0]["ts"] == "2026-12-24T09:31:00+08:00"  # canonical end-slot：bar_close_ts 恒等
    assert res.trades[0]["price"] == pytest.approx(10.0)


def test_t06_mixed_freq_uses_current_bar_freq_for_window_close():
    """双盲审B P2-2：混合频率输入时按当前 bar 的 freq 判窗口收盘，不得用首根 bar 的频率。"""
    code = "def on_bar(ctx):\n    if ctx.get_state('n', 0) == 0:\n        ctx.set_state('n', 1)\n        return ctx.buy(volume=100)\n    return ctx.hold()\n"
    cfg = _py_cfg(rules={"exec_timing": "next_vwap", "exec_vwap_min": 2},
                  drive_freq="bar_1min", params={"python_code": code})
    bars = [
        {"symbol": "600000.XSHG", "freq": "1D", "ts": "2026-12-23T15:00:00+08:00",
         "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0,
         "volume": 1000.0, "amount": 10000.0},
        {"symbol": "600000.XSHG", "freq": "1min", "ts": "2026-12-24T09:30:00+08:00",
         "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
         "volume": 500.0, "amount": 5050.0},
        {"symbol": "600000.XSHG", "freq": "1min", "ts": "2026-12-24T09:31:00+08:00",
         "open": 10.1, "high": 10.2, "low": 10.0, "close": 10.1,
         "volume": 500.0, "amount": 5050.0},
    ]
    basis = {"2026-12-24": {"basis": "vwap", "vwap": 10.1, "open": 10.0,
                            "high": 10.2, "low": 9.9, "suspended": False}}
    with patch.object(S, "get_conn", return_value=_cal_conn()):
        res = BacktestEngine(initial_capital=100_000).run(
            cfg, bars, market_spec=_spec("trade_cal"), t_plus_days=1,
            exec_basis_by_day=basis)
    assert len(res.trades) == 1
    assert res.trades[0]["ts"] == "2026-12-24T09:32:00+08:00"
    assert res.trades[0]["price"] == pytest.approx(10.1)


# ——— T07 exec_meta 全链写入点 ———

def test_t07_exec_meta_all_write_paths():
    from src.strategy_framework import adapters as AD
    from src.strategy_runner import trading as T
    meta = {"intent_id": 42, "policy": "next_vwap", "basis": "vwap", "exec_ts": "2026-12-28T01:35:00+00:00"}

    def _unpack(v):
        return json.loads(v.dumps(v.obj)) if hasattr(v, "dumps") and hasattr(v, "obj") else v

    # 1. strategy._log_signal_order
    st = Strategy.__new__(Strategy)
    st.symbol = "600000.XSHG"
    st.account_id = 1
    st._last_bar = {}
    st.config = StrategyConfig(id="s", name="s", type="combo", symbol="600000.XSHG", adapter="xtp")
    st._log_signal_only = lambda sig, order: 1001
    st._log_signal_order_write = None
    calls = []

    def _fake_exec(sql, params=None):
        calls.append((sql, params))
        c = MagicMock()
        c.fetchone.return_value = (11, 22)
        return c

    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.execute.side_effect = _fake_exec
    sig = Signal(Action.BUY, volume=100, price=10.0, reason="原策略原因", exec_meta=meta)
    with patch("src.data_platform.db.get_conn", return_value=conn):
        st._log_signal_order(sig, {"symbol": "600000.XSHG", "action": "BUY",
                                   "volume": 100, "price": 10.0, "strategy_id": "s"}, status="submitting")
    order_sql, order_params = next((s, p) for s, p in calls if "INSERT INTO order_log" in s)
    assert "exec_meta" in order_sql and _unpack(order_params[-1]) == meta

    # 2. trading._wal_insert_order
    calls.clear()
    with patch("src.data_platform.db.get_conn", return_value=conn):
        oid = T._wal_insert_order("td-A", {"symbol": "600000.XSHG", "action": "BUY",
                                           "volume": 100, "price": 10.0, "strategy_id": "s",
                                           "exec_meta": meta}, 1001, None)
    assert oid == 11 and "exec_meta" in calls[-1][0] and _unpack(calls[-1][1][-1]) == meta

    # 3. exec_intent._insert_wal_row（try_start_slice_wal / reject_slice_with_wal 共用）
    calls.clear()
    cur = MagicMock()
    cur.fetchone.return_value = (33,)
    conn.execute.side_effect = lambda sql, params=None: (calls.append((sql, params)), cur)[1]
    with patch("src.data_platform.db.get_conn", return_value=conn):
        oid = EI.reject_slice_with_wal(42, 0, account_code="td-A",
                                       order={"symbol": "600000.XSHG", "action": "BUY",
                                              "volume": 100, "price": 10.0, "exec_meta": meta},
                                       signal_id=1001, bar_fingerprint=None, reason="CMD_EXPIRED")
    wal_sql, wal_params = next((s, p) for s, p in calls if "INSERT INTO order_log" in s)
    assert oid == 33 and "exec_meta" in wal_sql and _unpack(wal_params[-1]) == meta

    # 4. adapters._log_paper_fill：reason 为策略原原因，审计在 exec_meta
    calls.clear()
    conn.execute.side_effect = _fake_exec
    adapter = MagicMock(paper_task_id=7)
    with patch("src.data_platform.db.get_conn", return_value=conn):
        AD.ExecutionAdapter._log_paper_fill(adapter, AD.Order(symbol="600000.XSHG", action="BUY", volume=100,
                                         price=10.0, reason="原策略原因",
                                         intent_id=42, exec_meta=meta))
    fill_sql, fill_params = calls[-1]
    assert "exec_meta" in fill_sql
    assert fill_params[5] == "原策略原因"
    assert "intent_id=" not in fill_params[5]
    assert _unpack(fill_params[7]) == meta

    # 5. td_exec._reject（IFACE_IDLE/收盘处置拒单）同样带 exec_meta
    from src.td_exec.main import TdExec
    calls.clear()
    conn.execute.side_effect = _fake_exec
    _self = MagicMock(td_code="td-A")
    with patch("src.data_platform.db.get_conn", return_value=conn), \
         patch("src.strategy_runner.trading.write_cmd_result"):
        TdExec._reject(_self, {"verb": "place-order", "req_id": "r1",
                               "order": {"symbol": "600000.XSHG", "action": "BUY",
                                         "volume": 100, "price": 10.0, "exec_meta": meta}},
                       reason="IFACE_IDLE", code="IFACE_IDLE")
    rej_sql, rej_params = next((s, p) for s, p in calls if "INSERT INTO order_log" in s)
    assert "exec_meta" in rej_sql and _unpack(rej_params[-1]) == meta

    # 6. 迁移 0234 纯 expand + JSONB 类型守卫 + downgrade 对称
    mig = (SRC.parent / "migrations/versions/0234_exec_meta_audit.py").read_text()
    up, down = mig.split("def downgrade", 1)
    assert up.count('sa.Column("exec_meta"') == 2 and "op.drop_column" not in up
    assert up.count("jsonb_typeof(exec_meta) = 'object'") == 2
    assert down.count("op.drop_column") == 2 and down.count("op.drop_constraint") == 2
