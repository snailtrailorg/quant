"""批237 执行意图运行时：paper/live 窗口成交 / 幂等 / 重启恢复 / 对账 / 指标 / 回归。"""
from __future__ import annotations

from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import exec_intent as EI
from src.data_platform.specs import MarketSpec
from src.strategy_framework import execution_policy as EP
from src.strategy_framework.execution_gateway import ExecutionGateway, aware_iso
from src.strategy_framework.strategy import Action, Signal, StrategyConfig
from src.strategy_runner import exec_planner as PL
from tests.fixtures.fake_exec_intent import FakeEIStore

ASTOCK_SESSIONS = [
    {"phase": "auction", "start": "09:15", "end": "09:25", "cancel": False},
    {"phase": "open", "start": "09:30", "end": "11:30"},
    {"phase": "lunch", "start": "11:30", "end": "13:00"},
    {"phase": "open", "start": "13:00", "end": "14:57"},
]
SPEC = MarketSpec("astock", "+08:00", "none", "15:00", ASTOCK_SESSIONS, ["bar"],
                  deferred_exec_policy="next_vwap", default_vwap_minutes=5)


def _aware(s: str) -> datetime:
    return datetime.fromisoformat(s)




class FakeRepo(FakeEIStore):
    pass


def _rules(**kw):
    out = {"exec_timing": "", "exec_vwap_min": 5, "volume_type": "SHARES", "volume": 100,
           "volume_pct": 10, "price_type": "LIMIT", "order_validity": "DAY"}
    out.update(kw)
    return out


def _gateway(monkeypatch, *, rules=None):
    repo = FakeRepo(monkeypatch)
    gw = ExecutionGateway(task_id=7, strategy_id="s-237", symbol="600000.XSHG",
                          market="astock", execution_rules=rules or _rules(), spec=SPEC)
    return repo, gw


def _strategy(*, paper=True, rules=None):
    st = MagicMock()
    st.paper_mode = paper
    st.config = StrategyConfig(id="s-237", name="s", type="combo", symbol="600000.XSHG",
                               adapter="xtp", execution_rules=rules or _rules())
    st._execution_rules = rules or _rules()
    st._is_crypto.return_value = False
    st._held_volume.return_value = 1000
    st.portfolio_provider = lambda: (100_000.0, 1000)
    st.execute_order_now.side_effect = lambda sig: st.place_order(sig)
    st._resolve_volume.side_effect = lambda sig, px: 250.0 if (
        st._execution_rules["volume_type"] == "PERCENT") else 100.0
    return st


def _wire_paper(st, repo, *, reject=False):
    def _pl(sig, **kw):
        if reject:
            return None
        repo.paper_fills[sig.intent_id] = {"volume": float(sig.volume), "price": float(sig.price)}
        return 777
    st.place_order.side_effect = _pl
    return st


def _wire_live_ack(repo, start=900, status="submitted"):
    seq = {"n": start}
    def _pl(sig, **kw):
        seq["n"] += 1
        repo.add_order_row(intent_id=sig.intent_id, slice_index=sig.slice_index,
                           signal_id=seq["n"], status=status, price=sig.price, volume=sig.volume)
        return seq["n"]
    return _pl


def _sub_sids(repo, iid):
    return [s["signal_id"] for s in repo.list_slices(iid)
            if s["status"] == "submitted" and s.get("signal_id") is not None]


def _run_settled(ctx, t):
    PL.run_once(ctx, now=t)
    from datetime import timedelta as _td
    PL.run_once(ctx, now=t + _td(seconds=6))


def _intent(repo, *, policy="next_vwap", action="BUY", exec_after="2026-12-28T01:30:00+00:00",
            execute_by="2026-12-28T01:35:00+00:00", **kw):
    row = {
        "intent_key": "k-" + str(len(repo.rows) + 1), "task_id": 7,
        "strategy_id": "s-237", "symbol": "600000.XSHG", "market": "astock",
        "source": "bar_daily", "knowledge_ts": "2026-12-25T07:00:00+00:00",
        "event_ts": "2026-12-25T07:00:00+00:00", "signal_ts": "2026-12-25T07:00:00+00:00",
        "seq": len(repo.rows) + 1, "action": action, "volume_explicit": None,
        "volume_type": "SHARES", "volume": 100, "volume_pct": 10, "planned_volume": None,
        "price_type": "LIMIT", "order_validity": "DAY", "reason": "",
        "exec_policy": policy, "execute_after": exec_after, "execute_by": execute_by,
        "vwap_minutes": 5, "status": "pending",
    }
    row.update(kw)
    return repo.insert_intent(row)


def _ctx(repo, strategy, *, bars=None, paper=True, now=None, extra=None):
    ctx = {"tid": 7, "sid": "s-237", "symbol": "600000.XSHG", "market": "astock",
           "strategy": strategy, "exec_is_paper": paper, "market_spec": SPEC,
           "closing": None, "stop_check": None,
           "alert": lambda title, body, code="": repo.alerts.append((title, body, code))}
    minute = bars or []
    daily = [
        {"ts": f"2026-12-{d:02d}T16:00:00+00:00", "open": 10.3,
         "high": 10.6, "low": 10.1, "close": 10.5}
        for d in range(20, 31)
    ]
    ctx["exec_bars_provider"] = lambda kind, sym, a, b: (minute if kind == "bar_1min" else daily)
    if extra:
        ctx.update(extra)
    return ctx


def _min_bars(day="2026-12-28", *, vwap=10.2, vol=300.0, px=None):
    px = px if px is not None else vwap
    # 批242 U-4：canonical end-slot 首根 09:31+08 = 01:31Z
    return [{"ts": f"{day}T01:31:00+00:00", "open": px, "high": px + 0.1,
             "low": px - 0.1, "close": px, "volume": vol, "amount": px * vol}]


def test_daily_signal_only_creates_pending_intent(monkeypatch):
    repo, gw = _gateway(monkeypatch)
    st = _strategy()
    sig = Signal(action=Action.BUY, volume=100, price=10.0, reason="daily")
    iid = gw.submit(st, sig, price=10.0, source="bar_daily",
                    event_ts="2026-12-24T15:00:00+08:00",
                    knowledge_ts="2026-12-24T15:00:00+08:00")
    assert iid == 1
    st.place_order.assert_not_called()
    r = repo.rows[iid]
    assert r["status"] == "pending" and r["exec_policy"] == "next_vwap"
    assert _aware(r["execute_after"]) > _aware(r["knowledge_ts"])
    assert _aware(r["execute_by"]) == _aware("2026-12-25T09:35:00+08:00")


def test_paper_vwap_fills_only_at_window_end_with_audit(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    _wire_paper(st, repo)
    iid = _intent(repo)
    bars = _min_bars()
    ctx = _ctx(repo, st, bars=bars)
    # 窗口未到：不提前成交（防 VWAP 前视）
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:00+00:00"))
    assert repo.rows[iid]["status"] == "pending"
    st.place_order.assert_not_called()
    # 窗口末：按全窗 VWAP 成交，结构化审计落 sig.exec_meta
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:00+00:00"))
    assert repo.rows[iid]["status"] == "done"
    assert repo.rows[iid]["planned_volume"] == 100
    assert repo.rows[iid]["avg_fill_price"] == pytest.approx(10.2)
    sig = st.place_order.call_args.args[0]
    assert sig.exec_meta["intent_id"] == 1 and sig.exec_meta["basis"] == "vwap"
    assert sig.exec_meta["policy"] == "next_vwap"
    assert bool(sig.exec_meta["exec_ts"]) and bool(sig.exec_meta["signal_ts"])
    assert st.execute_order_now.call_args.kwargs == {}


def test_paper_missing_minute_bars_falls_back_to_daily_open(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    _wire_paper(st, repo)
    iid = _intent(repo)
    ctx = _ctx(repo, st, bars=[])
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:00+00:00"))
    assert repo.rows[iid]["status"] == "done"
    assert repo.rows[iid]["avg_fill_price"] == pytest.approx(10.3)
    meta = st.place_order.call_args.args[0].exec_meta
    assert meta["basis"] == "open" and meta["exec_fallback"] == "open"


def test_paper_suspended_and_one_word_limit_lock_expire(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    _wire_paper(st, repo)
    iid1 = _intent(repo)
    PL.run_once(_ctx(repo, st, bars=[]), now=_aware("2026-12-28T01:35:10+00:00"))
    assert repo.rows[iid1]["status"] == "done"  # 无分钟 bar 降级 open
    # 停牌：分钟 bar 全零价
    iid2 = _intent(repo, exec_after="2026-12-29T01:30:00+00:00",
                   execute_by="2026-12-29T01:35:00+00:00")
    zero = [{"ts": "2026-12-29T01:31:00+00:00", "open": 0, "high": 0,
             "low": 0, "close": 0, "volume": 0, "amount": 0}]
    PL.run_once(_ctx(repo, st, bars=zero), now=_aware("2026-12-29T01:35:00+00:00"))
    assert repo.rows[iid2]["status"] == "expired" and repo.rows[iid2]["expire_reason"] == "suspended"
    # 一字涨停 BUY 拒单（前一日 close=10.5，当日一字 11.0）
    iid3 = _intent(repo, exec_after="2026-12-30T01:30:00+00:00",
                   execute_by="2026-12-30T01:35:00+00:00")
    one_word = [{"ts": "2026-12-30T01:31:00+00:00", "open": 11.0, "high": 11.0,
                 "low": 11.0, "close": 11.0, "volume": 100.0, "amount": 1100.0}]
    PL.run_once(_ctx(repo, st, bars=one_word), now=_aware("2026-12-30T01:35:00+00:00"))
    assert repo.rows[iid3]["status"] == "expired" and repo.rows[iid3]["expire_reason"] == "limit_lock"


def test_paper_t_plus_freeze_and_percent_volume_recompute(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    st._execution_rules = _rules(volume_type="PERCENT", volume_pct=50)
    st.portfolio_provider = lambda: (100_000.0, 1000)
    _wire_paper(st, repo)
    iid = _intent(repo, volume_type="PERCENT", volume_pct=50)
    ctx = _ctx(repo, st, bars=_min_bars())
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:00+00:00"))
    # 真公式：cash 10万×50% / 10.2 向下整手 = 4900（不再用 stub 假数 250）
    assert repo.rows[iid]["planned_volume"] == 4900
    assert st.place_order.call_args.args[0].volume == 4900
    # T+1 冻结：SELL 截断到可卖仓 100
    repo2, gw2 = _gateway(monkeypatch)
    st2 = _strategy()
    _wire_paper(st2, repo2)
    st2.portfolio_provider = lambda: (100_000.0, 100)
    _intent(repo2, action="SELL", volume_explicit=500)
    PL.run_once(_ctx(repo2, st2, bars=_min_bars()), now=_aware("2026-12-28T01:35:00+00:00"))
    assert st2.place_order.call_args.args[0].volume == 100


def test_idempotency_and_restart_recovery(monkeypatch):
    repo, gw = _gateway(monkeypatch)
    st = _strategy()
    sig = Signal(action=Action.BUY, volume=100, price=10.0, reason="daily")
    kw = dict(source="bar_daily", event_ts="2026-12-25T15:00:00+08:00",
              knowledge_ts="2026-12-25T15:00:00+08:00")
    iid1 = gw.submit(st, sig, price=10.0, **kw)
    iid2 = gw.submit(st, sig, price=10.0, **kw)
    assert iid1 == 1 and iid2 is None   # 同事件重放幂等
    # 重启后新信号（新 event_ts）seq 继续增长，不被吞
    iid3 = gw.submit(st, sig, price=10.0, **{**kw, "event_ts": "2026-12-28T15:00:00+08:00",
                                             "knowledge_ts": "2026-12-28T15:00:00+08:00"})
    assert iid3 == 2
    # executing 状态重启续跑
    repo.rows[iid1]["status"] = "executing"
    st2 = _wire_paper(_strategy(), repo)
    PL.run_once(_ctx(repo, st2, bars=_min_bars("2026-12-26")),
                now=_aware("2026-12-26T01:35:00+00:00"))
    assert repo.rows[iid1]["status"] == "done"


def test_window_missed_expires_with_no_backfill(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    iid = _intent(repo)
    PL.run_once(_ctx(repo, st, bars=_min_bars()), now=_aware("2026-12-28T01:36:00+00:00"))
    assert repo.rows[iid]["status"] == "expired" and repo.rows[iid]["expire_reason"] == "window_missed"
    st.place_order.assert_not_called()
    assert any(c == "intent.expired" for _, _, c in repo.alerts)


def test_live_slices_and_trade_log_reconciliation(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = _wire_live_ack(repo, start=99)
    iid = _intent(repo, volume_explicit=500, vwap_minutes=3,
                  exec_after="2026-12-28T01:31:00+00:00",
                  execute_by="2026-12-28T01:34:00+00:00")
    ctx = _ctx(repo, st, bars=_min_bars(), paper=False)
    # 批242 U-4：canonical end-slot 首根 01:31Z，第 1 片在 01:31:10 投
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:10+00:00"))
    assert st.place_order.call_count == 1
    assert st.place_order.call_args.args[0].exec_meta["slice_index"] == 0
    assert st.place_order.call_args.args[0].exec_meta["basis"] == "elapsed"
    assert _sub_sids(repo, iid) == [100]
    # 重启恢复：同一时刻不重复投已发切片
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:20+00:00"))
    assert st.place_order.call_count == 1
    # 后续分钟继续投片
    PL.run_once(ctx, now=_aware("2026-12-28T01:33:10+00:00"))
    assert _sub_sids(repo, iid) == [100, 101, 102]
    # 全部 3 片终态且有 trade_log 成交（部分成交 planned=500 > filled=300 → partial_count 生效）
    for o in repo.orders:
        o["status"] = "all_traded"
    for oid, pr in zip([o["id"] for o in repo.orders], (10.0, 10.25, 10.5)):
        repo.trades.append({"order_id": oid, "volume": 100.0, "price": pr})
    _run_settled(ctx, _aware("2026-12-28T01:35:00+00:00"))
    assert repo.rows[iid]["status"] == "done"
    assert repo.rows[iid]["filled_volume"] == 300.0
    assert repo.rows[iid]["planned_volume"] == 500.0
    assert repo.rows[iid]["avg_fill_price"] == pytest.approx(10.25)
    m = repo.intent_metrics(7)
    assert m["partial_count"] == 1


def test_paper_portfolio_t_plus_freeze_and_next_day_release():
    from datetime import date
    rows = [
        ("2026-12-28T01:30:00+00:00", "BUY", 100, 10.0),
        ("2026-12-28T01:31:00+00:00", "BUY", 100, 10.0),
        ("2026-12-28T01:32:00+00:00", "SELL", 50, 10.5),
    ]
    cash, sellable = PL.paper_portfolio(7, 100_000, "600000.XSHG", "astock",
                                        rows=rows, today=date(2026, 12, 28))
    assert cash == pytest.approx(100_000 - 2000)   # T+1：当日冻结，SELL 50 被拒
    assert sellable == 0.0
    # 下一交易日冻结释放（不再锚定"最后一次买入日"）
    cash2, sellable2 = PL.paper_portfolio(7, 100_000, "600000.XSHG", "astock",
                                          rows=rows, today=date(2026, 12, 29))
    assert sellable2 == 200.0
    cash3, sellable3 = PL.paper_portfolio(7, 100_000, "600000.XSHG", "astock",
                                          t_plus=0, rows=rows, today=date(2026, 12, 28))
    assert cash3 == pytest.approx(100_000 - 2000 + 525)
    assert sellable3 == 150.0


def test_intents_api_permission_gate(monkeypatch):
    from fastapi.testclient import TestClient
    from src.web_api.main import app
    repo, _ = _gateway(monkeypatch)
    _intent(repo)
    import src.web_api.routes.trading as TR
    # 仅验证路由存在与权限装饰器依赖（不触碰真实 DB）
    assert "/api/live-task/{tid}/intents" in app.openapi()["paths"]
    with patch.object(TR, "assert_task_perm", return_value=None):
        client = TestClient(app)
        r = client.get("/api/live-task/7/intents")
        assert r.status_code in (401, 403, 422)   # 无 authorization header 必拒


def test_immediate_zero_regression_no_intent(monkeypatch):
    repo, gw = _gateway(monkeypatch, rules=_rules(exec_timing="immediate"))
    st = _strategy()
    sig = Signal(action=Action.BUY, volume=100, price=10.0, reason="intraday")
    gw.submit(st, sig, price=10.0, source="bar_1min",
              event_ts="2026-12-28T01:31:00+00:00",
              knowledge_ts="2026-12-28T01:31:00+00:00")
    assert repo.rows == {}
    st.place_order.assert_called_once()
    assert st.execute_order_now.call_args.kwargs == {}
    assert aware_iso("2026-12-28T09:31:00+08:00", SPEC.tzinfo()) == "2026-12-28T01:31:00+00:00"



def test_paper_rejected_order_never_marks_done(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    st.place_order.side_effect = lambda *a, **k: None   # 风控 / WAL 拒绝（明确未成交）
    iid = _intent(repo)
    PL.run_once(_ctx(repo, st, bars=_min_bars()), now=_aware("2026-12-28T01:35:00+00:00"))
    assert repo.rows[iid]["status"] == "expired"
    assert repo.rows[iid]["expire_reason"] == "risk_rejected"
    assert any(c == "intent.rejected" for _, _, c in repo.alerts)


def test_live_slice_price_uses_only_elapsed_bars(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    sid_seq = iter(range(200, 210))
    st.place_order.side_effect = lambda *a, **k: next(sid_seq)
    iid = _intent(repo, volume_explicit=500, vwap_minutes=3,
                  execute_by="2026-12-28T01:33:00+00:00")
    bars = [
        {"ts": "2026-12-28T01:30:00+00:00", "open": 10.0, "high": 10.0, "low": 10.0,
         "close": 10.0, "volume": 100.0, "amount": 1000.0},
        {"ts": "2026-12-28T01:32:00+00:00", "open": 20.0, "high": 20.0, "low": 20.0,
         "close": 20.0, "volume": 100.0, "amount": 2000.0},
        {"ts": "2026-12-28T01:33:00+00:00", "open": 99.0, "high": 99.0, "low": 99.0,
         "close": 99.0, "volume": 100.0, "amount": 9900.0},
    ]
    ctx = _ctx(repo, st, bars=bars, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    assert st.place_order.call_args.args[0].price == pytest.approx(10.0)
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:10+00:00"))
    assert st.place_order.call_args.args[0].price == pytest.approx(10.0)
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:10+00:00"))
    # 第 3 片只用已走过的 01:30+01:32（VWAP=15），绝不用未来 01:33 的 99
    assert st.place_order.call_args.args[0].price == pytest.approx(15.0)
    assert len(repo.list_slices(iid)) == 3


def test_live_slice_sessions_and_lot_alignment():
    plan = EP.ExecutionPlan(
        policy="next_vwap", knowledge_ts="2026-12-24T15:00:00+08:00",
        execute_after="2026-12-25T09:30:00+08:00", execute_by="2026-12-25T09:35:00+08:00",
        sessions=[("2026-12-25T09:30:00+08:00", "2026-12-25T09:32:00+08:00"),
                  ("2026-12-25T13:00:00+08:00", "2026-12-25T13:03:00+08:00")],
        vwap_minutes=5, price_basis="vwap", slices=5)
    due = PL._slice_due_times(plan, 5)
    assert [d.strftime("%H:%M") for d in due] == ["09:30", "09:31", "13:00", "13:01", "13:02"]
    assert PL._slice_volumes(500, 3, is_crypto=False) == [200.0, 200.0, 100.0]
    assert PL._slice_volumes(150, 3, is_crypto=False) == [100.0]   # 向下整手，绝不超量
    assert PL._slice_volumes(0.5, 3, is_crypto=True) == pytest.approx([0.5 / 3] * 3)


def test_vol_explicit_only_when_user_passes_volume():
    from src.strategy_framework.strategy import StrategyContext
    c = StrategyContext("s", "600000.XSHG")
    c._bar = {"close": 10.0}
    assert c.buy()._vol_explicit is False
    assert c.sell()._vol_explicit is False
    assert c.buy(volume=300)._vol_explicit is True
    assert c.sell(volume=200)._vol_explicit is True


def test_transition_strict_cas_and_terminal_immutable(monkeypatch):
    from src.data_platform.db import get_conn as _unused  # noqa: F401

    class _Cur:
        rowcount = 1

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, args):
            assert "status = ANY(%s)" in sql
            assert args[-1] == ["pending"], args[-1]   # 非法来源状态直接不入 SQL
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: _Conn())
    assert EI.transition(1, status="executing", expected_states=("pending",)) is True
    assert EI.transition(1, status="done", expected_states=("expired",)) is False
    assert EI.transition(1, status="done", expected_states=("done",)) is False


def test_planner_isolates_single_intent_exception(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy()
    iid1 = _intent(repo)
    iid2 = _intent(repo)
    orig = PL._execute_paper

    orig = PL._execute_paper
    # iid2 需真实落 paper_fills 才 done：在 orig 外包一层落账模拟
    def _wrapped(ctx, intent, *a, **k):
        if intent["id"] == iid1:
            raise RuntimeError("boom")
        repo.paper_fills[intent["id"]] = {"volume": 100.0, "price": 10.2}
        return orig(ctx, intent, *a, **k)
    monkeypatch.setattr(PL, "_execute_paper", _wrapped)
    PL.run_once(_ctx(repo, st, bars=_min_bars()), now=_aware("2026-12-28T01:35:00+00:00"))
    assert any(c == "intent.planner_error" for _, _, c in repo.alerts)
    assert repo.rows[iid1]["status"] == "pending"   # CAS 在 _execute_paper 内，异常前未到 executing
    assert repo.rows[iid2]["status"] == "done"


def test_place_order_via_cmd_returns_signal_id_and_appends_audit(monkeypatch):
    import json as _json
    from src.strategy_framework.strategy import Strategy

    st = Strategy.__new__(Strategy)
    st.symbol = "600000.XSHG"
    st.account_id = 1
    st.config = StrategyConfig(id="s", name="s", type="combo", symbol=st.symbol, adapter="xtp")
    st._last_bar = {}
    monkeypatch.setattr(st, "_log_signal_only", lambda sig, order: 4242)

    class _R:
        def __init__(self):
            self.pushed = None

        def lpush(self, key, val):
            self.pushed = _json.loads(val)

        def expire(self, key, ttl):
            pass

        def get(self, key):
            return _json.dumps({"accepted": True})

        def delete(self, key):
            pass

    r = _R()
    monkeypatch.setattr("src.quant_common.redis_client.business_redis", lambda **k: r)
    sig = Signal(action=Action.BUY, volume=100, price=10.0, reason="intent",
                 exec_meta={"intent_id": 9, "basis": "vwap"})
    out = st._place_order_via_cmd(sig, {"symbol": st.symbol, "action": "BUY",
                                        "volume": 100, "price": 10.0,
                                        "reason": "intent", "strategy_id": "s"})
    assert out == 4242
    assert r.pushed["order"]["reason"] == "intent"
    assert r.pushed["order"]["exec_meta"] == {"intent_id": 9, "basis": "vwap"}


def test_same_event_two_distinct_signals_not_swallowed(monkeypatch):
    repo, gw = _gateway(monkeypatch)
    kw = dict(source="bar_daily", event_ts="2026-12-25T15:00:00+08:00",
              knowledge_ts="2026-12-25T15:00:00+08:00")
    s1 = Signal(action=Action.BUY, volume=100, price=10.0, reason="first")
    s2 = Signal(action=Action.BUY, volume=200, price=10.1, reason="second")
    assert gw.submit(_strategy(), s1, price=10.0, **kw) == 1
    assert gw.submit(_strategy(), s1, price=10.0, **kw) is None   # 同信号重放幂等
    assert gw.submit(_strategy(), s2, price=10.1, **kw) == 2      # 同事件不同信号不被吞
    assert repo.rows[1]["seq"] != repo.rows[2]["seq"]


def test_live_redis_cursor_outage_never_fails_intent(monkeypatch):
    """映射旧 test_live_cursor_failure_fails_closed：不再把 Redis 游标故障当 failed 弃单。"""
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = _wire_live_ack(repo, start=899)
    monkeypatch.setattr(EI, "get_signal_ids", lambda *a: (_ for _ in ()).throw(AssertionError("no redis")))
    monkeypatch.setattr(EI, "record_signal_id", lambda *a: (_ for _ in ()).throw(AssertionError("no redis")))
    iid = _intent(repo, volume_explicit=200, vwap_minutes=2,
                  exec_after="2026-12-28T01:31:00+00:00",
                  execute_by="2026-12-28T01:33:00+00:00")
    ctx = _ctx(repo, st, bars=_min_bars(), paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:10+00:00"))
    assert st.place_order.call_count == 1
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:10+00:00"))
    assert st.place_order.call_count == 2
    # 推进过窗口末：在途委托仍在 order_log（submitted）→ 不终态、绝不 failed
    PL.run_once(ctx, now=_aware("2026-12-28T01:34:00+00:00"))
    assert repo.rows[iid]["status"] == "executing"
    assert repo.rows[iid]["status"] != "failed"
    # 委托终态且成交到齐 → 正常 done
    for o in repo.orders:
        o["status"] = "all_traded"
    repo.trades.append({"order_id": repo.orders[0]["id"], "volume": 200.0, "price": 10.2})
    _run_settled(ctx, _aware("2026-12-28T01:34:10+00:00"))
    assert repo.rows[iid]["status"] == "done"
    idxs = [c.args[0].slice_index for c in st.place_order.call_args_list]
    assert idxs == [0, 1]   # 两片各投一次、无重投（第 1 片成交 200 且 planned=200 → done）


def test_live_slice_ignores_future_high_low(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = lambda *a, **k: 901
    _intent(repo, volume_explicit=500, vwap_minutes=3,
            execute_by="2026-12-28T01:33:00+00:00")
    bars = [
        {"ts": "2026-12-28T01:30:00+00:00", "open": 10.0, "high": 10.2, "low": 9.8,
         "close": 10.0, "volume": 100.0, "amount": 1000.0},
        {"ts": "2026-12-28T01:31:00+00:00", "open": 50.0, "high": 99.0, "low": 1.0,
         "close": 50.0, "volume": 100.0, "amount": 5000.0},
    ]
    ctx = _ctx(repo, st, bars=bars, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    # 未来 01:31 的 99/1 不得进入保护带或价格
    assert 9.8 <= st.place_order.call_args.args[0].price <= 10.2


def test_live_next_open_fires_at_continuous_open(monkeypatch):
    """批240：next_open = 次日 09:30–09:31，单切片与 paper 同在窗口末 b(09:31) 就绪投片。"""
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = lambda *a, **k: 902
    iid = _intent(repo, policy="next_open", volume_explicit=500,
                  exec_after="2026-12-28T01:30:00+00:00",
                  execute_by="2026-12-28T01:31:00+00:00", vwap_minutes=0)
    first_bar = [{"ts": "2026-12-28T01:31:00+00:00", "open": 10.4,
                  "high": 10.5, "low": 10.3, "close": 10.4,
                  "volume": 100.0, "amount": 1040.0}]
    ctx = _ctx(repo, st, bars=first_bar, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:29:50+00:00"))
    assert st.place_order.call_count == 0     # 未到开窗
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    assert st.place_order.call_count == 0     # 首根分钟 bar 尚未收盘，不提前投
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:00+00:00"))
    assert st.place_order.call_count == 1
    assert st.place_order.call_args.args[0].price == pytest.approx(10.4)
    assert st.place_order.call_args.args[0].exec_meta["basis"] == "open"
    assert st.place_order.call_args.args[0].volume == 500
    assert st.execute_order_now.call_args.kwargs == {}
    assert _sub_sids(repo, iid) == [902]
    assert repo.list_slices(iid)[0]["slice_index"] == 0


def test_live_next_open_grace_waits_for_first_minute_bar(monkeypatch):
    """批240 双盲审B P1-2：09:30 首根 bar 未落表时不得错失，b+GRACE_S 内就绪即成交。"""
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = lambda *a, **k: 903
    iid = _intent(repo, policy="next_open", volume_explicit=500,
                  exec_after="2026-12-28T01:30:00+00:00",
                  execute_by="2026-12-28T01:31:00+00:00", vwap_minutes=0)
    ctx = _ctx(repo, st, bars=[], paper=False)   # 09:30:10 时 PG 尚无分钟 bar
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    assert st.place_order.call_count == 0
    assert repo.rows[iid]["status"] == "pending"
    ctx["exec_bars_provider"]("bar_1min", "", None, None).append(
        {"ts": "2026-12-28T01:31:00+00:00", "open": 10.4,
         "high": 10.5, "low": 10.3, "close": 10.4,
         "volume": 100.0, "amount": 1040.0})
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:10+00:00"))
    assert st.place_order.call_count == 1
    assert st.place_order.call_args.args[0].price == pytest.approx(10.4)
    assert st.place_order.call_args.args[0].exec_meta["basis"] == "open"


def test_paper_portfolio_first_row_sell_no_unbound_dk():
    rows = [("2026-12-28T01:32:00+00:00", "SELL", 50, 10.5)]
    cash, sellable = PL.paper_portfolio(7, 100_000, "600000.XSHG", "astock",
                                        rows=rows, today=date(2026, 12, 28))
    assert cash == 100_000 and sellable == 0.0


def test_real_get_signal_ids_decodes_bytes_cursor(monkeypatch):
    class _R:
        def lrange(self, key, a, b):
            return [b"1001", b"1002"]

    monkeypatch.setattr("src.quant_common.redis_client.business_redis",
                        lambda **kw: _R())
    assert EI.get_signal_ids(7) == [1001, 1002]


def test_seq_fits_int4_and_distinct_fingerprints():
    a = EI.next_seq(1, "bar_daily", "t", "BUY", fingerprint="s1")
    b = EI.next_seq(1, "bar_daily", "t", "BUY", fingerprint="s2")
    assert 0 <= a <= 2147483647 and 0 <= b <= 2147483647 and a != b
    assert EI.next_seq(1, "bar_daily", "t", "BUY", fingerprint="s1") == a


def test_live_reconciliation_defers_while_orders_open(monkeypatch):
    repo, _ = _gateway(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = _wire_live_ack(repo, start=902)
    iid = _intent(repo, volume_explicit=500, vwap_minutes=1,
                  exec_after="2026-12-28T01:31:00+00:00",
                  execute_by="2026-12-28T01:32:00+00:00")
    ctx = _ctx(repo, st, bars=_min_bars(), paper=False)
    # 在场单（submitted）在 order_log → 持续保持 executing 并触发定向撤单（不依赖 Redis has_open_orders）
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:10+00:00"))
    PL.run_once(ctx, now=_aware("2026-12-28T01:31:20+00:00"))
    assert repo.rows[iid]["status"] == "executing"   # 未决委托在场，不误报 expired
    for o in repo.orders:
        o["status"] = "all_traded"
    repo.trades.append({"order_id": repo.orders[0]["id"], "volume": 500.0, "price": 10.2})
    _run_settled(ctx, _aware("2026-12-28T01:32:40+00:00"))
    assert repo.rows[iid]["status"] == "done"


def test_insert_intent_placeholder_count_matches_columns(monkeypatch):
    """真 SQL 占位符数量守卫（FakeRepo 会掩盖 len(str) vs len(list) 类错误）。"""
    seen = {}

    class _Cur:
        def __init__(self, n):
            seen["placeholders"] = n

        def fetchone(self):
            return (1,)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, args):
            seen["args"] = len(args)
            return _Cur(sql.count("%s"))

        def commit(self):
            pass

    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: _Conn())
    assert EI.insert_intent({"intent_key": "k", "task_id": 1, "symbol": "X",
                             "market": "astock", "source": "bar_daily",
                             "action": "BUY", "exec_policy": "next_vwap",
                             "status": "pending"}) == 1
    assert seen["placeholders"] == seen["args"] == len(EI._INSERT_COLS.split(", "))
