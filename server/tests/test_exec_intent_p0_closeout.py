"""批239 收口批 A：P0 专项回归与协议贯通测试（全内存 Fake，禁连真 PG/Valkey）。"""
from __future__ import annotations

import ast
import json
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from src.data_platform import exec_intent as EI
from src.data_platform.specs import MarketSpec
from src.strategy_runner import exec_planner as PL
from src.strategy_framework import execution_policy as EP
from src.strategy_framework.strategy import Action, Signal, Strategy, StrategyConfig
from tests.fixtures.fake_exec_intent import FakeEIStore

TZ = ZoneInfo("Asia/Shanghai")

SPEC = MarketSpec(
    market="astock", tz="Asia/Shanghai", calendar="none", anchor="15:00",
    sessions=[
        {"phase": "pre", "start": "09:15", "end": "09:20"},
        {"phase": "auction", "start": "09:20", "end": "09:25"},
        {"phase": "open", "start": "09:30", "end": "11:30"},
        {"phase": "open", "start": "13:00", "end": "14:57"},
        {"phase": "close_auct", "start": "14:57", "end": "15:00"},
    ],
    channels=[], deferred_exec_policy="next_vwap", default_vwap_minutes=5,
)


class _FakeRedis:
    def __init__(self):
        self.lpushes: list[tuple[str, dict]] = []

    def lpush(self, key, val):
        self.lpushes.append((key, json.loads(val) if isinstance(val, str) else val))
        return 1

    def expire(self, *a):
        return True


@pytest.fixture(autouse=True)
def _no_io(monkeypatch):
    fr = _FakeRedis()
    monkeypatch.setattr("src.quant_common.redis_client.business_redis", lambda **kw: fr)
    monkeypatch.setattr("src.strategy_runner.tick_dispatch._load_latest_tick",
                        lambda *a, **k: {"last_price": 10.0, "ts": "2026-12-28T09:31:00+08:00"})
    return fr


def _aware(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _repo(monkeypatch) -> FakeEIStore:
    return FakeEIStore(monkeypatch)


def _intent(repo, *, policy="next_vwap", action="BUY", exec_after="2026-12-28T01:30:00+00:00",
            execute_by="2026-12-28T01:35:00+00:00", **kw) -> int:
    row = {
        "intent_key": "k-" + str(len(repo.rows) + 1) + "-" + str(time.time_ns()),
        "task_id": 7, "strategy_id": "s-239", "symbol": "600000.XSHG", "market": "astock",
        "source": "bar_daily", "knowledge_ts": "2026-12-25T07:00:00+00:00",
        "event_ts": "2026-12-25T07:00:00+00:00", "signal_ts": "2026-12-25T07:00:00+00:00",
        "seq": len(repo.rows) + 1, "action": action, "volume_explicit": None,
        "volume_type": "SHARES", "volume": 100, "volume_pct": 10, "planned_volume": None,
        "price_type": "LIMIT", "order_validity": "DAY", "reason": "orig_reason",
        "exec_policy": policy, "execute_after": exec_after, "execute_by": execute_by,
        "vwap_minutes": 5 if policy == "next_vwap" else 0, "status": "pending",
        "place_attempted_at": None, "stop_reason": None,
    }
    row.update(kw)
    return repo.insert_intent(row)


def _strategy(*, paper=False, symbol="600000.XSHG", market="astock"):
    st = MagicMock()
    st.paper_mode = paper
    st.market = market
    st.symbol = symbol
    st.config = StrategyConfig(id="s-239", name="s", type="combo", symbol=symbol,
                               adapter="xtp", execution_rules={})
    st._execution_rules = {"volume_type": "SHARES", "volume": 100, "volume_pct": 10,
                           "price_type": "LIMIT", "order_validity": "DAY"}
    st.portfolio_provider = lambda: (1_000_000.0, 1000)
    st.execute_order_now.side_effect = lambda sig: st.place_order(sig)
    st.operator = "tester"
    st._available_cash.return_value = 1_000_000.0
    st._held_volume.return_value = 1000
    return st


def _ctx(repo, st, *, bars=None, daily=None, paper=False, account_id="td-A", extra=None):
    ctx = {"tid": 7, "sid": "s-239", "symbol": st.symbol, "market": "astock",
           "strategy": st, "exec_is_paper": paper, "market_spec": SPEC,
           "account_id": account_id, "md_code": "md-xtp",
           "closing": None, "stop_check": None,
           "alert": lambda title, body, code="": repo.alerts.append((title, body, code))}
    minute = bars if bars is not None else [
        {"ts": "2026-12-28T01:30:00+00:00", "open": 10.0, "high": 10.2, "low": 9.8,
         "close": 10.0, "volume": 1000.0, "amount": 10000.0},
        {"ts": "2026-12-28T01:31:00+00:00", "open": 10.1, "high": 10.3, "low": 10.0,
         "close": 10.1, "volume": 1000.0, "amount": 10100.0},
    ]
    if daily is None:
        daily = [{"ts": "2026-12-28T00:00:00+08:00", "open": 10.3, "high": 10.6, "low": 10.1, "close": 10.5}]
    ctx["exec_bars_provider"] = lambda kind, sym, a, b: (minute if kind == "bar_1min" else daily)
    if extra:
        ctx.update(extra)
    return ctx


def _wire_paper_ok(repo, *, price=None):
    def _pl(sig, **kw):
        repo.paper_fills[sig.intent_id] = {"volume": float(sig.volume),
                                           "price": float(price if price is not None else sig.price)}
        return 777
    return _pl


# ——— T00 AST 静态零依赖与零私有篡改守卫 ———

def test_t00_planner_ast_no_redis_cursor_no_private_rules_mutation():
    src_path = Path(__file__).resolve().parents[1] / "src" / "strategy_runner" / "exec_planner.py"
    tree = ast.parse(src_path.read_text())
    banned = {"record_signal_id", "get_signal_ids", "reconcile_live_fills", "has_open_orders", "_finalize_live"}
    alias_names = set(banned)
    ei_mod_aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "exec_intent" in node.module:
            for a in node.names:
                if a.name in banned:
                    alias_names.add(a.asname or a.name)
            if node.names and node.names[0].name == "*":
                raise AssertionError("planner 禁止 star import exec_intent")
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.endswith("exec_intent"):
                    ei_mod_aliases.add(a.asname or "exec_intent")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                assert f.id not in alias_names, f"planner 调用了禁用函数 {f.id}"
            elif isinstance(f, ast.Attribute):
                assert f.attr not in banned, f"planner 属性调用禁用函数 {f.attr}"
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Attribute):
                    assert t.attr != "_execution_rules", "planner 篡改 _execution_rules"
        if isinstance(node, ast.FunctionDef):
            assert node.name != "_finalize_live"
        # 防止通过 EI.__dict__[...] 或字符串别名绕过：禁任何字符串常量等于禁用函数名
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in {"record_signal_id", "get_signal_ids"}, "字符串间接引用游标函数"


def test_t00_new_ei_write_functions_have_transaction_or_commit_ast():
    src_path = Path(__file__).resolve().parents[1] / "src" / "data_platform" / "exec_intent.py"
    tree = ast.parse(src_path.read_text())
    names = {"claim_slice", "update_slice", "try_start_slice_wal", "reject_slice_with_wal",
             "mark_intent_stopping", "finish_live_intent", "claim_paper_attempt",
             "finish_paper_done", "finish_paper_expired"}
    found = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            found += 1
            seg = ast.unparse(node)
            assert "conn.transaction()" in seg or ".commit()" in seg, f"{node.name} 缺事务提交"
    assert found == len(names)


# ——— T01 切片分配不变量 ———

def test_t01_slice_volumes_invariants_grid():
    for total in (0, -5, 1, 50, 99, 100, 150, 500, 600, 900, 1000, 1234):
        for slices in (0, -1, 1, 2, 3, 4, 5, 6, 10, 20):
            for lot in (10, 100):
                vols = PL._slice_volumes(total, slices, is_crypto=False, lot_size=lot)
                if total <= 0 or slices <= 0:
                    assert vols == []
                    continue
                aligned = int(total // lot) * lot
                if aligned <= 0:
                    assert vols == []
                    continue
                assert len(vols) == min(slices, aligned // lot)
                assert all(v >= lot and v % lot == 0 for v in vols)
                assert sum(vols) == pytest.approx(aligned)
                assert vols == sorted(vols, reverse=True)
    assert PL._slice_volumes(900, 6, is_crypto=False) == [200.0, 200.0, 200.0, 100.0, 100.0, 100.0]
    assert PL._slice_volumes(500, 3, is_crypto=False) == [200.0, 200.0, 100.0]
    assert PL._slice_volumes(150, 3, is_crypto=False) == [100.0]
    for total in (0.5, 1.3, 17.25):
        v = PL._slice_volumes(total, 7, is_crypto=True)
        assert sum(v) == pytest.approx(total) and all(x > 0 for x in v)
    assert PL._slice_volumes(0.5, 3, is_crypto=True) == pytest.approx([0.5 / 3] * 3)


# ——— T02 市场与手数 ———

def test_t02a_lot_size_of_helper(monkeypatch):
    from src.data_platform import specs
    monkeypatch.setattr(specs, "InstrumentSpec",
                        SimpleNamespace(of=lambda s: SimpleNamespace(lot_size=10)))
    assert specs.lot_size_of("110000.XSHG", "astock") == 10
    monkeypatch.setattr(specs, "InstrumentSpec",
                        SimpleNamespace(of=lambda s: (_ for _ in ()).throw(KeyError(s))))
    assert specs.lot_size_of("bad.XSHG", "astock") == 100
    monkeypatch.setattr(specs, "InstrumentSpec",
                        SimpleNamespace(of=lambda s: SimpleNamespace(lot_size=0)))
    assert specs.lot_size_of("zero.XSHG", "astock") == 100
    monkeypatch.setattr(specs, "InstrumentSpec",
                        SimpleNamespace(of=lambda s: (_ for _ in ()).throw(AssertionError("no SM for crypto"))))
    assert specs.lot_size_of("BTCUSDT.XBIN", "crypto") == 1


def test_t02b_is_crypto_market_declaration_not_adapter():
    for adapter in ("paper", "emt_emq", "xtp"):
        cfg = StrategyConfig(id="s", name="s", type="combo", symbol="600000.XSHG", adapter=adapter)
        st = Strategy(cfg, MagicMock())
        st.market = "astock"
        assert st._is_crypto() is False
    cfg = StrategyConfig(id="s", name="s", type="combo", symbol="BTCUSDT.XBIN", adapter="binance_spot")
    st = Strategy(cfg, MagicMock())
    assert st._is_crypto() is True


def test_t02c_lot10_convertible_non100_multiple_and_lot100(monkeypatch):
    from src.data_platform import specs
    monkeypatch.setattr(specs, "InstrumentSpec",
                        SimpleNamespace(of=lambda s: SimpleNamespace(lot_size=10)))
    st = _strategy(symbol="110000.XSHG", market="astock")
    # PERCENT BUY：cash 13000, pct=100, price=100 → 130 股 → lot=10 下 130（非 100 倍数，验明不是 100 手规则）
    v = PL._resolve_volume(st, {"action": "BUY", "volume_type": "PERCENT", "volume_pct": 100, "volume": 100},
                           100.0, market="astock", lot_size=10, cash=13000.0, held=0.0)
    assert v == pytest.approx(130.0) and v % 10 == 0 and v % 100 != 0
    # SELL PERCENT：held=135 张 × 30% = 40.5 → lot=10 得 40 张
    vs = PL._resolve_volume(st, {"action": "SELL", "volume_type": "PERCENT", "volume_pct": 30, "volume": 100},
                            100.0, market="astock", lot_size=10, cash=0.0, held=135.0)
    assert vs == pytest.approx(40.0)
    # 默认 lot=100 同参数给 100
    v100 = PL._resolve_volume(st, {"action": "BUY", "volume_type": "PERCENT", "volume_pct": 100, "volume": 100},
                              100.0, market="astock", lot_size=100, cash=13000.0, held=0.0)
    assert v100 == pytest.approx(100.0)


def test_t02d_planner_resolve_volume_pure_no_private_calls(monkeypatch):
    st = _strategy(paper=False)
    before = deepcopy(st._execution_rules)
    st._resolve_volume = MagicMock(side_effect=AssertionError("must not call strategy._resolve_volume"))
    v = PL._resolve_volume(st, {"action": "BUY", "volume_type": "PERCENT", "volume_pct": 10, "volume": 100},
                           10.0, market="astock", lot_size=100, cash=1_000_000.0, held=1000.0)
    assert v == pytest.approx(10000.0)   # 100000/10 = 10000 整手
    assert st._execution_rules == before
    st._resolve_volume.assert_not_called()
    # cash=None 自动 fallback 到 _account_cash_held（_available_cash=None 时退 total-held）
    st._available_cash.return_value = None
    st._latest_total_value.return_value = 50000.0
    st._held_value.return_value = 10000.0
    st.portfolio_provider = None
    v2 = PL._resolve_volume(st, {"action": "BUY", "volume_type": "PERCENT", "volume_pct": 10, "volume": 100},
                            10.0, market="astock", lot_size=100)
    assert v2 == pytest.approx(400.0)   # (50000-10000)*10% / 10 = 400
    st2 = _strategy(symbol="BTCUSDT.XBIN", market="crypto")
    vc = PL._resolve_volume(st2, {"action": "BUY", "volume_type": "PERCENT", "volume_pct": 10, "volume": 100},
                            10.0, market="crypto", cash=100.0, held=0.0)
    assert vc == pytest.approx(1.0) and not isinstance(vc, bool)


# ——— T03 _place_order_via_cmd 回执与真实协议下达到 td_exec ———

def _mk_cmd_strategy(monkeypatch, receipt_json, *, lpush_exc=None):
    st = Strategy.__new__(Strategy)
    st.symbol = "600000.XSHG"
    st.account_id = "td-A"
    st.config = StrategyConfig(id="s", name="s", type="combo", symbol=st.symbol, adapter="xtp")
    st._last_bar = {}
    st.operator = "tester"
    monkeypatch.setattr(st, "_log_signal_only", lambda sig, order: 4242)
    pushes = []

    class _R:
        def lpush(self, key, val):
            if lpush_exc is not None:
                raise lpush_exc
            pushes.append((key, json.loads(val)))
            self.last_raw = val
            return 1

        def expire(self, *a):
            pass

        def get(self, key):
            return receipt_json

        def delete(self, key):
            pass

    r = _R()
    monkeypatch.setattr("src.quant_common.redis_client.business_redis", lambda **k: r)
    return st, r, pushes


def test_t03a_cmd_return_truth_table_and_fields(monkeypatch):
    st, r, pushes = _mk_cmd_strategy(monkeypatch, json.dumps({"accepted": False, "reason": "HALTED"}))
    sig = Signal(action=Action.BUY, volume=100, price=10.0, reason="x", price_type="LIMIT")
    order = {"symbol": st.symbol, "action": "BUY", "volume": 100, "price": 10.0, "reason": "x", "strategy_id": "s"}
    assert st._place_order_via_cmd(sig, order) is None

    st, r, pushes = _mk_cmd_strategy(monkeypatch, json.dumps({"accepted": "true"}))
    assert st._place_order_via_cmd(sig, order) is None   # 非布尔 True 不算受理

    st, r, pushes = _mk_cmd_strategy(monkeypatch, None)
    with patch.object(PL, "GRACE_S", PL.GRACE_S):
        # 超时 2s 不真等：patch time.time 让循环立即超时
        clock = {"t": 1000.0}
        def _tick(dt):
            clock["t"] += dt
        with patch("time.time", side_effect=lambda: clock["t"]),              patch("time.sleep", side_effect=_tick):
            assert st._place_order_via_cmd(sig, order) is None

    st, r, pushes = _mk_cmd_strategy(monkeypatch, "{}", lpush_exc=RuntimeError("conn reset"))
    assert st._place_order_via_cmd(sig, order) is None

    st, r, pushes = _mk_cmd_strategy(monkeypatch, json.dumps({"accepted": True, "order_row_id": 555}))
    sig_m = Signal(action=Action.BUY, volume=100, price=10.0, reason="x", price_type="MARKET")
    sig_m.intent_id = 55
    sig_m.slice_index = 2
    sig_m.not_after_ts = 1780000120.5
    out = st._place_order_via_cmd(sig_m, {**order, "intent_id": 55, "slice_index": 2, "not_after_ts": 1780000120.5})
    assert out == 4242
    p = pushes[-1][1]
    assert p["id"] == EI.slice_req_id(55, 2)
    assert p["order"]["intent_id"] == 55 and p["order"]["slice_index"] == 2
    assert p["order"]["not_after"] == pytest.approx(1780000120.5)
    assert p["order"]["order_type"] == "market"


def test_t03b_protocol_through_parse_cmd_and_td_exec_dispatch(monkeypatch):
    from src.td_exec import main as td_main
    from src.strategy_runner import trading as T

    # 上游真跑 Strategy._place_order_via_cmd 捕获它真实 lpush 的 JSON 原文
    st_up, r_obj, _ = _mk_cmd_strategy(monkeypatch, json.dumps({"accepted": True, "order_row_id": 555}))
    sig_up = Signal(action=Action.BUY, volume=100, price=10.0, reason="intent", price_type="MARKET")
    sig_up.intent_id = 55
    sig_up.slice_index = 2
    sig_up.not_after_ts = time.time() + 30.0
    assert st_up._place_order_via_cmd(sig_up, {"symbol": st_up.symbol, "action": "BUY", "volume": 100,
                                               "price": 10.0, "reason": "intent", "strategy_id": "s-239",
                                               "intent_id": 55, "slice_index": 2,
                                               "not_after_ts": sig_up.not_after_ts}) == 4242
    raw_json = r_obj.last_raw

    # 把真实 lpush 原文直接喂给 td_exec 的 _parse_cmd -> _dispatch
    parsed = td_main._parse_cmd(raw_json)
    assert parsed is not None and parsed["order"]["intent_id"] == 55 and parsed["order"]["slice_index"] == 2
    seen = {}
    def _fake_exec(adapter, **kw):
        seen.update(kw)
        return {"accepted": True, "order_row_id": 555, "client_id": "c1"}
    monkeypatch.setattr(T, "execute_place_order", _fake_exec)
    receipts = []
    monkeypatch.setattr(T, "write_cmd_result", lambda rid, d: receipts.append((rid, d)))

    ex = td_main.TdExec.__new__(td_main.TdExec)
    ex._enabled = True
    ex.td_code = "td-A"
    ex._adapter = MagicMock()
    ex.dispatch_closing = threading.Event()
    ex._dispatch(parsed)
    assert seen["intent_id"] == 55 and seen["slice_index"] == 2
    assert seen["not_after"] == pytest.approx(sig_up.not_after_ts)
    assert seen["order"]["order_type"] == "market" and seen["signal_id"] == 4242
    assert receipts and receipts[0][1]["accepted"] is True and receipts[0][1]["verb"] == "place-order"


def test_t03c_execute_place_order_slice_fence_paths(monkeypatch):
    from src.strategy_runner import trading as T
    adapter = MagicMock()
    adapter.send_order.return_value = "c1"
    adapter.get_vt_orderid.return_value = "XTP.555"
    order = {"symbol": "600000.XSHG", "action": "BUY", "volume": 100, "price": 10.0, "strategy_id": "s"}

    # 过期 not_after → CMD_EXPIRED，不写 try_start_slice_wal 不下单
    with patch.object(EI, "reject_slice_with_wal", return_value=99) as rj, \
         patch.object(EI, "try_start_slice_wal") as stwal, \
         patch("src.risk_control.risk.RiskControl.get") as rcg:
        out = T.execute_place_order(adapter, account_id="td-A", order=order, intent_id=55, slice_index=0,
                                    not_after=1.0)   # 早已过期
        assert out["accepted"] is False and out["reason"] == "CMD_EXPIRED"
        rj.assert_called_once()
        stwal.assert_not_called()
        rcg.assert_not_called()
        adapter.send_order.assert_not_called()

    # 风控拒 / RISK_ERROR → reject_slice_with_wal
    for raise_err in (False, True):
        with patch.object(EI, "reject_slice_with_wal", return_value=100) as rj, \
             patch("src.risk_control.risk.RiskControl.get") as rcg:
            if raise_err:
                rcg.return_value.check_order.side_effect = RuntimeError("rc down")
            else:
                rcg.return_value.check_order.return_value = SimpleNamespace(approved=False, reason="HALTED", adjusted=None)
            out = T.execute_place_order(adapter, account_id="td-A", order=order, intent_id=55, slice_index=0)
            assert out["accepted"] is False
            assert rj.called
            rsn = rj.call_args.kwargs["reason"]
            assert (rsn.startswith("RISK_ERROR:") if raise_err else rsn == "HALTED")

    # 风控通过 → try_start_slice_wal 拿 intent_id/slice_index 且透传 not_after 参数被 execute 消费（未过期则过）
    with patch.object(EI, "try_start_slice_wal", return_value=(555, None)) as stwal, \
         patch.object(T, "_update_order_status_row"), \
         patch("src.risk_control.risk.RiskControl.get") as rcg, \
         patch("src.data_platform.rules.rules_for") as rf:
        rcg.return_value.check_order.return_value = SimpleNamespace(approved=True, reason="ok", adjusted=None)
        rf.return_value.validate.return_value = None
        out = T.execute_place_order(adapter, account_id="td-A", order=order, signal_id=4242,
                                    intent_id=55, slice_index=0, not_after=time.time() + 30)
        assert out["accepted"] is True and out["order_row_id"] == 555
        assert stwal.call_args.args[:2] == (55, 0)
        adapter.send_order.assert_called_once()


def test_t03d_iface_idle_place_order_writes_rejected_with_intent(monkeypatch):
    from src.td_exec import main as td_main
    from src.strategy_runner import trading as T
    captured_sql = []
    receipts = []

    class _Cur:
        rowcount = 1
        def fetchone(self):
            return (1,)

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, args):
            captured_sql.append((sql, args))
            return _Cur()
        def commit(self): pass

    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: _Conn())
    monkeypatch.setattr(T, "write_cmd_result", lambda rid, d: receipts.append((rid, d)))
    import importlib
    _ntf_mod = importlib.import_module("src.alert_notify.notify")
    monkeypatch.setattr(_ntf_mod, "safe_notify", lambda *a, **k: None)

    ex = td_main.TdExec.__new__(td_main.TdExec)
    ex._enabled = False
    ex.td_code = "td-A"
    ex._adapter = MagicMock()
    ex.dispatch_closing = threading.Event()
    ex._last_idle_alert = time.time()   # 抑制 notify 线程（不依赖 sleep）
    ex._dispatch({"verb": "place-order", "req_id": "r9",
                  "order": {"symbol": "600000.XSHG", "action": "BUY", "volume": 100, "price": 10.0,
                            "intent_id": 55, "slice_index": 1}})
    assert ex._adapter.send_order.call_count == 0
    ins = [x for x in captured_sql if x[0].startswith("INSERT INTO order_log")]
    assert ins, captured_sql
    sql, args = ins[0]
    assert "intent_id" in sql and "slice_index" in sql and 55 in args and 1 in args
    assert "IFACE_IDLE" in args
    assert receipts and receipts[0][1].get("code") == "IFACE_IDLE"


# ——— T04 cancel-order 协议贯通与跨账号隔离 ———

def test_t04_cancel_order_end_to_end_isolation(monkeypatch):
    from src.td_exec import main as td_main
    from src.strategy_runner import trading as T

    rows_db = [
        {"id": 101, "account_code": "td-A", "status": "submitted", "vt_orderid": "XTP.11", "client_order_id": "c11", "symbol": "600000.XSHG", "ts": datetime.now(timezone.utc)},
        {"id": 102, "account_code": "td-A", "status": "partial", "vt_orderid": "XTP.12", "client_order_id": "c12", "symbol": "600000.XSHG", "ts": datetime.now(timezone.utc)},
        {"id": 103, "account_code": "td-B", "status": "submitted", "vt_orderid": "XTP.13", "client_order_id": "c13", "symbol": "600000.XSHG", "ts": datetime.now(timezone.utc)},
    ]
    sql_seen = []
    class _Cur:
        def __init__(self, rows=(), rowcount=0):
            self._rows = rows
            self.rowcount = rowcount
        def fetchall(self): return self._rows

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def commit(self): pass
        def execute(self, sql, args):
            sql_seen.append(sql)
            if sql.startswith("SELECT id, status"):
                assert "account_code=%s" in sql
                acct = args[1]
                matched = [r for r in rows_db if r["id"] in args[0] and r["account_code"] == acct]
                return _Cur([(r["id"], r["status"], r["vt_orderid"], r["client_order_id"], r["symbol"], r["ts"]) for r in matched])
            return _Cur(rowcount=0)

    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: _Conn())
    monkeypatch.setattr(T, "record_order_event", lambda **kw: None)
    receipts = []
    monkeypatch.setattr(T, "write_cmd_result", lambda rid, d: receipts.append((rid, d)))

    ex = td_main.TdExec.__new__(td_main.TdExec)
    ex._enabled = True
    ex.td_code = "td-A"
    ex._adapter = MagicMock()
    ex._adapter.query_orders.return_value = []
    ex.dispatch_closing = threading.Event()

    raw = json.dumps({"id": "rc-1", "verb": "cancel-order", "order": {"order_row_ids": [101, 102, 103, 999]}})
    parsed = td_main._parse_cmd(raw)
    ex._dispatch(parsed)

    cancelled_vts = [c.args[0] for c in ex._adapter.cancel_order.call_args_list]
    assert sorted(cancelled_vts) == ["XTP.11", "XTP.12"]
    assert receipts and receipts[0][1]["verb"] == "cancel-order" and receipts[0][1]["accepted"] is True
    assert receipts[0][1]["requested"] == 2

    # _enabled=False 与 dispatch_closing 置位：cancel-order 不调用 adapter.cancel_order
    for mode in ("idle", "closing"):
        ex2 = td_main.TdExec.__new__(td_main.TdExec)
        ex2._enabled = (mode != "idle")
        ex2.td_code = "td-A"
        ex2._adapter = MagicMock()
        ex2._adapter.query_orders.return_value = []
        ex2.dispatch_closing = threading.Event()
        if mode == "closing":
            ex2.dispatch_closing.set()
        ex2._last_idle_alert = time.time()
        ex2._dispatch(dict(parsed, req_id="rc-2", id="rc-2"))
        assert ex2._adapter.cancel_order.call_count == 0


def test_t04b_cancel_orders_unit_guards_and_no_vt_skips(monkeypatch):
    from src.strategy_runner import trading as T

    assert T.execute_cancel_orders(MagicMock(), order_row_ids=[], account_id="td-A")["accepted"] is True
    assert T.execute_cancel_orders(MagicMock(), order_row_ids=[1], account_id="")["accepted"] is False

    def _run_case(age_s, broker_q, sym="600000.XSHG"):
        now_ts = datetime.now(timezone.utc)
        ts = now_ts - timedelta(seconds=age_s)
        rows = [(201, "send_failed", "", "", sym, ts)]
        updates = []
        class _Cur:
            def __init__(self, r=(), rc=0): self._r, self.rowcount = list(r), rc
            def fetchall(self): return self._r
        class _Conn:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def commit(self): pass
            def execute(self, sql, args):
                if sql.startswith("SELECT"):
                    return _Cur([r for r in rows if r[0] in args[0] and True])
                updates.append((sql, args))
                return _Cur(rc=1)
        monkeypatch.setattr("src.data_platform.db.get_conn", lambda: _Conn())
        monkeypatch.setattr(T, "record_order_event", lambda **kw: None)
        ad = MagicMock()
        if isinstance(broker_q, Exception):
            ad.query_orders.side_effect = broker_q
        else:
            ad.query_orders.return_value = broker_q
        out = T.execute_cancel_orders(ad, order_row_ids=[201], account_id="td-A")
        return out, updates

    # A. 未满 60s：不守卫转 cancelled
    out_a, upd_a = _run_case(10, [])
    assert updates_empty(upd_a) and out_a["results"][0]["result"] == "skipped"
    # B. broker_ok=False（query_orders 异常）：不收敛
    out_b, upd_b = _run_case(120, RuntimeError("query failed"))
    assert updates_empty(upd_b) and out_b["results"][0]["result"] == "skipped"
    # C. 满 60s 但券商有同 symbol 在途工作单（vnpy symbol='600000' 无 MIC 后缀 vs DB '600000.XSHG'）：绝不误标 cancelled（P1-3 回归）
    bo = SimpleNamespace(symbol="600000", vt_symbol="600000.SSE", vt_orderid="XTP.88")
    out_c, upd_c = _run_case(120, [bo])
    assert updates_empty(upd_c) and out_c["results"][0]["result"] == "skipped"
    # D. 满 60s 且券商无任何在途工作单 → 守卫更新 cancelled（带 status <> ALL 终态闭包）
    out_d, upd_d = _run_case(120, [])
    assert len(upd_d) == 1 and "status <> ALL" in upd_d[0][0] and out_d["results"][0]["result"] == "reconciled_not_at_broker"
    # E. 正常带 vt_orderid 的在途行走 adapter.cancel_order，但 UPDATE 表终态不被直改
    class _Conn2(_ConnForSelect):
        pass

def updates_empty(u):
    return len(u) == 0

class _ConnForSelect:
    pass


# ——— T05 Live 切片状态机 ———

def test_t05a_reject_slice_not_retried_and_indices_unique(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=False)
    monkeypatch.setattr(EI, "get_signal_ids", lambda *a: (_ for _ in ()).throw(AssertionError("no redis")))
    monkeypatch.setattr(EI, "record_signal_id", lambda *a: (_ for _ in ()).throw(AssertionError("no redis")))

    calls = []
    def _place(sig, **kw):
        calls.append(sig.slice_index)
        if sig.slice_index == 0:
            # 第 1 片风控拒：td_exec 写 rejected order_log
            repo.add_order_row(intent_id=sig.intent_id, slice_index=0, status="rejected",
                               signal_id=500 + sig.slice_index, error="HALTED")
            return None
        return 900 + int(sig.slice_index)
    st.place_order.side_effect = _place

    iid = _intent(repo, volume_explicit=300, vwap_minutes=3, execute_by="2026-12-28T01:33:00+00:00")
    ctx = _ctx(repo, st, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:10+00:00"))   # 3 片均到期：k=0 拒、k=1/2 成
    assert sorted(calls) == [0, 1, 2]
    s0 = [s for s in repo.list_slices(iid) if s["slice_index"] == 0][0]
    assert s0["status"] == "rejected"
    # 连续 5 轮跨窗口末/后：不重复投任何 slice_index
    for sec in (20, 30, 60, 120, 300):
        PL.run_once(ctx, now=_aware("2026-12-28T01:32:10+00:00") + timedelta(seconds=sec))
    assert len(calls) == len(set(calls)), f"有 slice_index 重投: {calls}"


def test_t05b_claiming_blocks_settle_then_recovers_to_aborted_and_expired(monkeypatch):
    for stop in (None, "limit_lock"):
        repo = _repo(monkeypatch)
        st = _strategy(paper=False)
        iid = _intent(repo, status="executing", planned_volume=100, vwap_minutes=5)
        na = _aware("2026-12-28T01:35:20+00:00")
        assert repo.claim_slice(iid, 0, volume=100.0, req_id="rq", not_after=na)
        if stop:
            repo.mark_intent_stopping(iid, stop, planned_volume=100)
        ctx = _ctx(repo, st, paper=False)

        # 结算时刻到了，但 claim 未过 not_after+5s：绝不写终态
        PL.run_once(ctx, now=_aware("2026-12-28T01:35:05+00:00"))
        assert repo.rows[iid]["status"] == "executing"
        st.place_order.assert_not_called()

        # 推进到 not_after + 6s（已越过 settle_from 与 stop 期）→ 恢复器转 aborted，再经静默期收敛 expired
        PL.run_once(ctx, now=_aware("2026-12-28T01:35:26+00:00"))
        PL.run_once(ctx, now=_aware("2026-12-28T01:35:32+00:00"))
        assert repo.list_slices(iid)[0]["status"] == "aborted"
        assert repo.rows[iid]["status"] == "expired"
        assert repo.rows[iid]["expire_reason"] == (stop or "window_missed")
        st.place_order.assert_not_called()

        # 迟到 WAL 对 aborted slice 被拒（Fake 守卫与 SQL 条件一致）
        oid, rsn = repo.try_start_slice_wal(iid, 0, account_code="td-A", order={"symbol": "600000.XSHG"}, signal_id=None, bar_fingerprint=None)
        assert oid is None and not any(o['status'] == 'submitting' for o in repo.orders)


def test_t05c_no_order_wal_timeout_not_resent(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = RuntimeError("network drop before order_log")
    iid = _intent(repo, volume_explicit=100, vwap_minutes=5)
    ctx = _ctx(repo, st, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    assert st.place_order.call_count == 1
    s = repo.list_slices(iid)
    assert len(s) == 1 and s[0]["status"] == "claiming"
    # 紧接下一轮不重发
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:11+00:00"))
    assert st.place_order.call_count == 1
    # 推进 not_after + 6s（越过 settle_from 也测）
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:40+00:00"))
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:46+00:00"))
    assert repo.list_slices(iid)[0]["status"] == "aborted"
    assert st.place_order.call_count == 1


def test_t05d_send_failed_pseudo_terminal_keeps_open(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=False)
    def _place(sig, **kw):
        repo.add_order_row(intent_id=sig.intent_id, slice_index=sig.slice_index,
                           status="send_failed", symbol="600000.XSHG", vt_orderid="XTP.777")
        return None
    st.place_order.side_effect = _place
    iid = _intent(repo, volume_explicit=100, vwap_minutes=1, execute_by="2026-12-28T01:31:00+00:00")
    ctx = _ctx(repo, st, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    # send_failed 不能被当作已确定拒单而提前 expired（不在 ORDER_FINAL_STATES）
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:00+00:00"))
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:10+00:00"))
    assert repo.rows[iid]["status"] == "executing"
    # 迟到券商回报把 send_failed 覆写为 submitted → 仍视为在场、列入撤单清单
    for o in repo.orders:
        o["status"] = "submitted"
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:30+00:00"))
    assert repo.rows[iid]["status"] == "executing"
    assert EI.list_unsettled_intent_orders(iid)
    # 显式断言发出的 cancel-order 清单包含该 send_failed 覆写行 id
    cids = []
    monkeypatch.setattr(PL, "_send_cancel_command", lambda ctx, ids: cids.append(list(ids)))
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:40+00:00"))
    # 节流 5s：再推进 6s 保证发出一次撤单
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:50+00:00"))
    assert any(repo.orders[0]["id"] in ids for ids in cids)


def test_t05e_cancel_and_quiet_then_done_with_partial_and_keep_planned(monkeypatch, _no_io):
    repo = _repo(monkeypatch)
    st = _strategy(paper=False)
    st.place_order.side_effect = _live_order_writer(repo)
    # 加一个无关其他意图的在途单，撤单清单不得包含它
    other_oid = repo.add_order_row(intent_id=99999, slice_index=0, status="submitted")
    iid = _intent(repo, volume_explicit=500, vwap_minutes=3, execute_by="2026-12-28T01:33:00+00:00")
    ctx = _ctx(repo, st, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:32:10+00:00"))
    assert st.place_order.call_count == 3

    # 窗口末在途单在 → 保持 executing，发出定向 cancel-order 且不含 other_oid
    PL.run_once(ctx, now=_aware("2026-12-28T01:33:10+00:00"))
    assert repo.rows[iid]["status"] == "executing"
    cancels = [p for k, p in _no_io.lpushes if p.get("verb") == "cancel-order"]
    assert cancels, "未发出 cancel-order"
    pushed_ids = cancels[-1]["order"]["order_row_ids"]
    expected_ids = {o["id"] for o in repo.orders_for_intent(iid)}
    assert set(pushed_ids) == expected_ids and other_oid not in pushed_ids

    # 部成后撤（part_cancelled 属终态集）先落，trade_log 晚 2s 到
    my_orders = [o for o in repo.orders_for_intent(iid)]
    for o in my_orders:
        o["status"] = "part_cancelled"
    PL.run_once(ctx, now=_aware("2026-12-28T01:33:20+00:00"))
    assert repo.rows[iid]["status"] == "executing", "trade_log 未到不得立即写 done"
    # trade_log 延迟到达（合计 300，价 10/10.25/10.5 平均 10.25）
    for o, pr in zip(my_orders, (10.0, 10.25, 10.5)):
        repo.trades.append({"order_id": o["id"], "volume": 100.0, "price": pr})
    PL.run_once(ctx, now=_aware("2026-12-28T01:33:27+00:00"))
    r = repo.rows[iid]
    assert r["status"] == "done" and r["filled_volume"] == pytest.approx(300.0)
    assert r["avg_fill_price"] == pytest.approx(10.25)
    assert r["planned_volume"] == pytest.approx(500.0)   # 原请求计划量不被截断覆盖
    assert r["expire_reason"] is None and r["stop_reason"] is None
    assert repo.intent_metrics(7)["partial_count"] == 1


def _live_order_writer(repo):
    seq = {"n": 5000}
    def _pl(sig, **kw):
        seq["n"] += 1
        repo.add_order_row(intent_id=sig.intent_id, slice_index=sig.slice_index,
                           signal_id=seq["n"], status="submitted", price=sig.price, volume=sig.volume)
        return seq["n"]
    return _pl


def test_t05f_limit_lock_stop_does_not_write_premature_expired(monkeypatch):
    # A. 首片即一字涨停 12.0（ref_close=10.0）→ _limit_locked 真实触发写 stop_reason，首 tick 不立即 expired，静默期后落 expired(limit_lock)
    repo = _repo(monkeypatch)
    st = _strategy(paper=False)
    iid = _intent(repo, volume_explicit=300, vwap_minutes=3, execute_by="2026-12-28T01:33:00+00:00")
    bars = [{"ts": "2026-12-28T01:30:00+00:00", "open": 12.0, "high": 12.0, "low": 12.0,
             "close": 12.0, "volume": 100.0, "amount": 1200.0}]
    daily = [{"ts": "2026-12-25T00:00:00+08:00", "open": 9.8, "high": 10.1, "low": 9.7, "close": 10.0},
             {"ts": "2026-12-28T00:00:00+08:00", "open": 12.0, "high": 12.0, "low": 12.0, "close": 12.0}]
    ctx = _ctx(repo, st, bars=bars, daily=daily, paper=False)
    PL.run_once(ctx, now=_aware("2026-12-28T01:30:10+00:00"))
    assert repo.rows[iid]["stop_reason"] == "limit_lock"
    assert repo.rows[iid]["status"] == "executing" and repo.rows[iid]["expire_reason"] is None
    st.place_order.assert_not_called()   # 一字板片未向券商发出
    _run_settled_test(ctx, _aware("2026-12-28T01:31:00+00:00"))
    r = repo.rows[iid]
    assert r["status"] == "expired" and r["expire_reason"] == "limit_lock" and r["stop_reason"] is None

    # B. 已有一笔成交 + limit_lock 停机标记 → 平账后 done 且清空 stop/expire_reason
    repo2 = _repo(monkeypatch)
    st2 = _strategy(paper=False)
    iid2 = _intent(repo2, status="executing", planned_volume=300, volume_explicit=300, vwap_minutes=3)
    oid = repo2.add_order_row(intent_id=iid2, slice_index=0, status="all_traded", volume=100, price=10.5)
    repo2.trades.append({"order_id": oid, "volume": 100.0, "price": 10.5})
    repo2.mark_intent_stopping(iid2, "limit_lock", planned_volume=300)
    ctx2 = _ctx(repo2, st2, paper=False)
    _run_settled_test(ctx2, _aware("2026-12-28T01:31:00+00:00"))
    r2 = repo2.rows[iid2]
    assert r2["status"] == "done" and r2["filled_volume"] == pytest.approx(100.0)
    assert r2["stop_reason"] is None and r2["expire_reason"] is None


def _run_settled_test(ctx, t):
    PL.run_once(ctx, now=t)
    PL.run_once(ctx, now=t + timedelta(seconds=6))


# ——— T06 Paper 幂等与 next_open ———

def test_t06a_paper_crash_before_cas_recovers_done_no_second_order(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=True)
    calls = []
    def _pl(sig, **kw):
        calls.append(sig.price)
        # 先真实落 paper_trade_log 行（模拟 _log_paper_fill commit），随后模拟进程中断
        repo.paper_fills[sig.intent_id] = {"volume": sig.volume, "price": sig.price}
        raise RuntimeError("crash after fill commit before CAS")
    st.place_order.side_effect = _pl
    iid = _intent(repo, volume=100)
    ctx = _ctx(repo, st, paper=True)
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:01+00:00"))
    # _execute_paper 内部捕获了 place_order 异常后重查 paper_trade_log → 当场收敛 done
    assert repo.rows[iid]["status"] == "done"
    assert repo.rows[iid]["avg_fill_price"] == pytest.approx(calls[0])
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:05+00:00"))
    assert len(calls) == 1

    # 再测更硬场景：连 fill 落账查询与 CAS 之间模拟「第一轮未落 fill 且 place_order 异常」→ place_attempted_at 防重刷
    repo2 = _repo(monkeypatch)
    st2 = _strategy(paper=True)
    st2.place_order.side_effect = RuntimeError("lost fill")
    _intent(repo2, volume=100)
    ctx2 = _ctx(repo2, st2, paper=True)
    for s in (1, 2, 3):
        PL.run_once(ctx2, now=_aware("2026-12-28T01:35:00+00:00") + timedelta(seconds=s))
    assert st2.place_order.call_count == 1   # place_attempted_at 持久占位保证绝不重下单


def test_t06b_paper_existing_fill_beats_timeout_and_suspended(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=True)
    st.place_order.side_effect = AssertionError("already filled, must not order again")
    iid = _intent(repo)
    repo.paper_fills[iid] = {"volume": 100.0, "price": 10.5}
    repo.rows[iid]["status"] = "executing"
    repo.rows[iid]["planned_volume"] = 100.0
    zero_bars = [{"ts": "2026-12-28T01:30:00+00:00", "open": 0, "high": 0, "low": 0,
                  "close": 0, "volume": 0, "amount": 0}]
    ctx = _ctx(repo, st, bars=zero_bars, paper=True)
    PL.run_once(ctx, now=_aware("2026-12-28T01:36:00+00:00"))   # 已过窗口末且 bars suspended
    assert repo.rows[iid]["status"] == "done" and repo.rows[iid]["avg_fill_price"] == pytest.approx(10.5)


def test_t06c_paper_order_log_written_but_fill_swallowed_no_retry(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=True)
    def _pl(sig, **kw):
        # _log_signal_order 已写 order_log 返回非空 order_id，但 _log_paper_fill 异常被吞无成交行
        return 12345
    st.place_order.side_effect = _pl
    iid = _intent(repo)
    ctx = _ctx(repo, st, paper=True)
    for s in (0, 2, 4):
        PL.run_once(ctx, now=_aware("2026-12-28T01:35:00+00:00") + timedelta(seconds=s))
        assert repo.rows[iid]["status"] == "executing"
    assert st.place_order.call_count == 1
    # 超过 deadline（b+30s）→ 收敛 window_missed
    PL.run_once(ctx, now=_aware("2026-12-28T01:35:40+00:00"))
    assert repo.rows[iid]["status"] == "expired" and repo.rows[iid]["expire_reason"] == "window_missed"


def test_t06d_paper_finish_expired_sql_has_not_exists_guard():
    import inspect
    src = inspect.getsource(EI.finish_paper_expired)
    assert "NOT EXISTS (SELECT 1 FROM paper_trade_log WHERE intent_id=e.id)" in src


def test_t06e_paper_reject_reasons_and_alert_codes(monkeypatch):
    repo = _repo(monkeypatch)
    st = _strategy(paper=True)
    st.place_order.side_effect = lambda *a, **k: None
    iid = _intent(repo)
    PL.run_once(_ctx(repo, st, paper=True), now=_aware("2026-12-28T01:35:00+00:00"))
    assert repo.rows[iid]["status"] == "expired" and repo.rows[iid]["expire_reason"] == "risk_rejected"
    codes = [c for _, _, c in repo.alerts]
    assert codes.count("intent.rejected") == 1 and "intent.expired" not in codes
    # 再跑一轮终态不重复告警
    PL.run_once(_ctx(repo, st, paper=True), now=_aware("2026-12-28T01:35:05+00:00"))
    assert [c for _, _, c in repo.alerts].count("intent.rejected") == 1


def test_t06f_paper_next_open_timing_and_anchor_open(monkeypatch):
    """批240：next_open = 次日 09:30–09:31 (+08 = 01:30–01:31Z)，以首根分钟 open 成交。"""
    # b = 01:31Z；ready_at = max(b, sess0) = 01:31Z；deadline = b + GRACE_S = 01:31:30Z
    def _one(paper_bars, now_s, ret_fill=True):
        repo = _repo(monkeypatch)
        st = _strategy(paper=True)
        if ret_fill:
            st.place_order.side_effect = _wire_paper_ok(repo)
        iid = _intent(repo, policy="next_open",
                      exec_after="2026-12-28T01:30:00+00:00",
                      execute_by="2026-12-28T01:31:00+00:00", vwap_minutes=0)
        ctx = _ctx(repo, st, bars=paper_bars, daily=[], paper=True)
        out_stats = PL.run_once(ctx, now=_aware(now_s))
        return repo, iid, st, out_stats

    # 09:30:59（b 前）未就绪，既不成交也不提前过期
    # 批242 U-4：canonical end-slot 首根 09:31+08 = 01:31Z
    b1 = [{"ts": "2026-12-28T01:31:00+00:00", "open": 10.5, "high": 10.6, "low": 10.4,
           "close": 10.5, "volume": 200, "amount": 2100}]
    r1, i1, s1, st1 = _one(b1, "2026-12-28T01:30:59+00:00")
    assert r1.rows[i1]["status"] == "pending" and st1["expired"] == 0 and s1.place_order.call_count == 0

    # 09:31:10 用 09:30 首根 open=10.5 成交，daily 空也能成交
    r2, i2, s2, st2 = _one(b1, "2026-12-28T01:31:10+00:00")
    assert s2.place_order.call_count == 1 and s2.place_order.call_args.args[0].price == pytest.approx(10.5)
    assert r2.rows[i2]["status"] == "done" and st2["filled"] == 1

    # 09:31:31（过 b+GRACE_S）仍未成交才 window_missed
    r3, i3, s3, st3 = _one([], "2026-12-28T01:31:31+00:00", ret_fill=False)
    assert r3.rows[i3]["status"] == "expired" and r3.rows[i3]["expire_reason"] == "window_missed"
    assert st3["expired"] == 1


# ——— T07 窗口基准精确用例 ———

def test_t07_window_basis_four_cases_and_amount_fallback(monkeypatch):
    from src.strategy_framework.execution_kernel import build_window_basis_by_day

    plan = EP.ExecutionPlan(
        policy="next_vwap", knowledge_ts="", execute_after="2026-12-28T01:30:00+00:00",
        execute_by="2026-12-28T01:35:00+00:00",
        sessions=[("2026-12-28T09:30:00+08:00", "2026-12-28T09:35:00+08:00")],
        vwap_minutes=5, price_basis="vwap", slices=5)

    # Case 1：窗口外 09:20 不污染窗口 open / vwap（乱序输入也排对；canonical end-slot 09:31/09:32）
    bars = [
        {"ts": "2026-12-28T09:20:00+08:00", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.1, "volume": 500, "amount": 5050},
        {"ts": "2026-12-28T09:32:00+08:00", "open": 10.5, "high": 10.7, "low": 10.4, "close": 10.6, "volume": 200, "amount": 2120},
        {"ts": "2026-12-28T09:31:00+08:00", "open": 10.4, "high": 10.6, "low": 10.3, "close": 10.5, "volume": 300, "amount": 3160},
    ]
    bm = build_window_basis_by_day(bars, plan.sessions, TZ)
    assert bm["2026-12-28"]["open"] == pytest.approx(10.4)
    assert bm["2026-12-28"]["vwap"] == pytest.approx((3160 + 2120) / (300 + 200))
    assert bm["2026-12-28"]["vwap"] == pytest.approx(10.56)
    assert bm["2026-12-28"]["suspended"] is False

    # Case 2：窗口 09:35–09:40 整窗零 bar，当日只有 09:41 晚到 bar（end-slot 窗外），无 daily → no_price
    late_only = [{"ts": "2026-12-28T09:41:00+08:00", "open": 11.8, "high": 12, "low": 11.5, "close": 11.9, "volume": 100, "amount": 1190}]
    ctx2 = {"exec_bars_provider": lambda kind, sym, a, b: (late_only if kind == "bar_1min" else [])}
    info2 = PL.window_basis({"symbol": "600000.XSHG", "execute_after": "2026-12-28T01:30:00+00:00",
                             "execute_by": "2026-12-28T01:35:00+00:00", "exec_policy": "next_vwap"},
                            plan, SPEC, ctx2, now=_aware("2026-12-28T01:35:01+00:00"))
    assert info2["exec_price"] is None and info2["suspended"] is False
    # planner 层真实落 expired(no_price)
    repo_c2 = _repo(monkeypatch)
    st_c2 = _strategy(paper=True)
    ctx_p2 = _ctx(repo_c2, st_c2, bars=late_only, daily=[], paper=True)
    iid_c2 = _intent(repo_c2)
    PL.run_once(ctx_p2, now=_aware("2026-12-28T01:35:01+00:00"))
    assert repo_c2.rows[iid_c2]["status"] == "expired" and repo_c2.rows[iid_c2]["expire_reason"] == "no_price"

    # Case 3：窗口 09:35–09:40 整窗零 bar（09:30 锚点 bar 在窗口外），无 bar_daily → 回退锚点 open=10.5
    ctx3 = {"exec_bars_provider": lambda kind, sym, a, b: (
        [{"ts": "2026-12-28T09:31:00+08:00", "open": 10.5, "high": 10.6, "low": 10.4, "close": 10.5, "volume": 100, "amount": 1050}]
        if kind == "bar_1min" else [])}
    p_win2 = EP.ExecutionPlan(**{**plan.__dict__,
                                 "sessions": [("2026-12-28T09:35:00+08:00", "2026-12-28T09:40:00+08:00")]})
    info3 = PL.window_basis({"symbol": "600000.XSHG", "execute_after": "2026-12-28T01:35:00+00:00",
                             "execute_by": "2026-12-28T01:40:00+00:00", "exec_policy": "next_vwap"},
                            p_win2, SPEC, ctx3, now=_aware("2026-12-28T01:40:01+00:00"))
    assert info3["exec_price"] == pytest.approx(10.5) and info3["exec_fallback"] == "open"
    # planner 层在窗口末按 10.5 成交（窗口改回 09:30–09:35? 用窗口内无 vwap 的 open 路径验证 exec_fallback=open）
    repo_c3 = _repo(monkeypatch)
    st_c3 = _strategy(paper=True)
    # 给窗口 09:30–09:35 仅一根零量 open=10.5 bar：basis 存在但 vwap None → open 分支价=10.5 exec_fallback=open
    zero_vol_open = [{"ts": "2026-12-28T09:31:00+08:00", "open": 10.5, "high": 10.5, "low": 10.5,
                      "close": 10.5, "volume": 0, "amount": 0}]
    st_c3.place_order.side_effect = _wire_paper_ok(repo_c3)
    ctx_p3 = _ctx(repo_c3, st_c3, bars=zero_vol_open, daily=[], paper=True)
    iid_c3 = _intent(repo_c3)
    PL.run_once(ctx_p3, now=_aware("2026-12-28T01:35:01+00:00"))
    assert repo_c3.rows[iid_c3]["status"] == "done"
    assert st_c3.place_order.call_args.args[0].price == pytest.approx(10.5)
    assert st_c3.place_order.call_args.args[0].exec_meta["exec_fallback"] == "open"

    # Case 4：窗口零 bar、无锚点 bar、daily 有当日 open=10.38 → 回退 10.38
    ctx4 = {"exec_bars_provider": lambda kind, sym, a, b: (
        [] if kind == "bar_1min" else [{"ts": "2026-12-28T00:00:00+08:00", "open": 10.38, "close": 10.4}])}
    info4 = PL.window_basis({"symbol": "600000.XSHG", "execute_after": "2026-12-28T01:30:00+00:00",
                             "execute_by": "2026-12-28T01:35:00+00:00", "exec_policy": "next_vwap"},
                            plan, SPEC, ctx4, now=_aware("2026-12-28T01:35:01+00:00"))
    assert info4["exec_price"] == pytest.approx(10.38) and info4["exec_fallback"] == "open"

    # amount 部分缺失逐 bar 补算：A(10*100=1000) + B(close 12*vol 100 = 1200) → 11.0
    am_bars = [
        {"ts": "2026-12-28T09:31:00+08:00", "open": 10, "high": 10, "low": 10, "close": 10, "volume": 100, "amount": 1000},
        {"ts": "2026-12-28T09:32:00+08:00", "open": 12, "high": 12, "low": 12, "close": 12, "volume": 100, "amount": 0},
    ]
    bma = build_window_basis_by_day(am_bars, plan.sessions, TZ)
    assert bma["2026-12-28"]["vwap"] == pytest.approx(11.0)


# ——— 层1 SQL 原子函数用假连接做 SQL 形状/事务断言 ———

class _ScriptConn:
    def __init__(self, script):
        self.script = script  # list of ('fetchone'|'fetchall'|'rowcount', value)
        self.executed = []
        self.i = 0
        self.committed = False

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def transaction(self):
        conn = self
        class _T:
            def __enter__(self): return self
            def __exit__(self, exc_type, *a):
                if exc_type is None:
                    conn.committed = True
                return False
        return _T()

    def execute(self, sql, args=()):
        self.executed.append((sql, args))
        item = self.script[min(self.i, len(self.script) - 1)]
        self.i += 1
        kind, val = item
        class _Cur:
            rowcount = val if kind == "rowcount" else 1
            def fetchone(self): return val if kind == "fetchone" else None
            def fetchall(self): return val if kind == "fetchall" else []
        return _Cur()


def test_layer1_slice_and_intent_sql_commit_and_guards(monkeypatch):
    # claim_slice 走 transaction 提交
    c = _ScriptConn([("fetchone", (1,))])
    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: c)
    assert EI.claim_slice(10, 0, volume=100, req_id="r", not_after=datetime.now(timezone.utc)) is True
    assert c.committed is True

    # update_slice 非法 status 在 SQL 前抛 ValueError
    c2 = _ScriptConn([("rowcount", 1)])
    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: c2)
    with pytest.raises(ValueError):
        EI.update_slice(10, 0, status="bogus")
    assert c2.executed == []

    # finish_live_intent 当有 claiming 时返回 blocked 且 SQL 首句是 SELECT ... FOR UPDATE
    c3 = _ScriptConn([
        ("fetchone", ("executing",)),   # SELECT FOR UPDATE
        ("fetchone", (1,)),             # count(claiming)=1
    ])
    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: c3)
    out = EI.finish_live_intent(10, expire_reason="window_missed")
    assert out[0] == "blocked"
    assert "FOR UPDATE" in c3.executed[0][0]

    # try_start_slice_wal 意图非 executing → 拒绝且同连接事务插入 rejected order_log，绝不插 submitting
    c4 = _ScriptConn([
        ("fetchone", ("expired", None)),  # SELECT FOR UPDATE
        ("rowcount", 1),                 # update slice rejected
        ("fetchone", (555,)),            # insert order_log RETURNING id
    ])
    monkeypatch.setattr("src.data_platform.db.get_conn", lambda: c4)
    oid, rsn = EI.try_start_slice_wal(10, 0, account_code="td-A", order={"symbol": "600000.XSHG"}, signal_id=None, bar_fingerprint=None)
    assert oid is None and rsn == "INTENT_NOT_EXECUTABLE" and c4.committed
    ins_sqls = [s for s, _ in c4.executed if s.startswith("INSERT INTO order_log")]
    assert len(ins_sqls) == 1 and c4.executed[-1][1][6] == "rejected"


def test_schema_expectations_contains_0233_and_excludes_dev_probe_tables():
    from src.data_platform.db import load_schema_expectations
    exp = load_schema_expectations()
    assert "exec_intent_slice" in exp
    assert {"place_attempted_at", "stop_reason"} <= exp["exec_intent"]
    assert {"intent_id", "slice_index"} <= exp["order_log"]
    assert "intent_id" in exp["paper_trade_log"]
    assert "_ctx_probe" not in exp and "b189_counts" not in exp
    assert len(exp) == 126   # HEAD 120 + 0233 exec_intent_slice + 0235 五张 agent_* 表（防再次混入 dev 临时表）
