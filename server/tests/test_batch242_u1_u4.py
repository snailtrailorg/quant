"""批242 U-1~U-4 定点收口验收：按 intent_id 分派门、严格市场解析、声明消费、end-slot 单源。"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.quant_common import bar_ts
from src.quant_common.markets import (
    BAR_TS_CONVENTION, PROVIDER_MARKET, bar_slot_valid,
)
from src.strategy_framework import execution_kernel as EK
from src.strategy_framework.execution_rules import legacy_execution_rules
from src.strategy_framework.strategy import Strategy, StrategyConfig
from src.strategy_framework.backtest import BacktestEngine

SRC = Path(__file__).resolve().parents[1] / "src"
TZ8 = timezone(timedelta(hours=8))


# ——— U-1 按订单归属分派 BUY 门 ———

def test_u01_no_shared_stack_flag_and_intent_id_dispatch():
    hub = (SRC / "strategy_runner/hub_worker.py").read_text()
    main = (SRC / "strategy_runner/main.py").read_text()
    assert "exec_planner_active" not in hub
    assert "exec_planner_active" not in main
    tree = ast.parse(main)
    gated = next(n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == "_gated_send")
    seg = ast.get_source_segment(main, gated)
    assert 'getattr(order, "intent_id", None)' in seg
    assert "ctx.get(\"exec_buy_ok\")" in seg


@pytest.mark.parametrize("intent_id, buy_ok, exec_buy_ok, expected", [
    (None, False, True, False),       # planner 运行中的普通 BUY 仍被 S6 拒（不泄漏调用栈标志）
    ("iid-1", False, True, True),     # paper intent BUY 走窗口 bar 事实判定
    ("iid-2", False, False, False),   # 两者皆False → fail-closed 拒
    (None, True, False, True),
])
def test_u01_gated_send_dispatch_by_order_intent_id(intent_id, buy_ok, exec_buy_ok, expected):
    from types import SimpleNamespace
    from src.strategy_runner import main as M
    ctx = {"buy_ok": (lambda: buy_ok), "exec_buy_ok": (lambda: exec_buy_ok)}
    sent = []
    alerts = []
    gated = M._make_gated_send(ctx, {}, 1, "s1",
                               lambda *a, **kw: alerts.append(a), lambda o: sent.append(o))
    order = SimpleNamespace(symbol="600000.XSHG", action="BUY", intent_id=intent_id)
    gated(order)
    assert bool(sent) is expected
    assert bool(alerts) is (not expected)


# ——— U-2 三处构造严格市场解析 + 规则默认按市场派生 ———

@pytest.mark.parametrize("symbol", ["S", "UNKNOWN.XXX", ""])
def test_u02_constructors_fail_closed_on_unknown_symbol(symbol):
    cfg = StrategyConfig(id="x", name="x", type="combo", symbol=symbol, adapter="xtp")
    with pytest.raises(ValueError):
        Strategy(cfg, None)
    with pytest.raises(ValueError):
        BacktestEngine().run(cfg, [])


def test_u02_legacy_rules_derive_from_market():
    assert legacy_execution_rules(None, market="astock")["volume_type"] == "SHARES"
    assert legacy_execution_rules(None, market="astock")["order_validity"] == "DAY"
    assert legacy_execution_rules(None, market="crypto")["volume_type"] == "PERCENT"
    assert legacy_execution_rules(None, market="crypto")["order_validity"] == "GTC"


# ——— U-3 manifest.markets 校验与真实消费 ———

def test_u03_registry_validates_and_consumes_manifest_markets():
    from src import registry as R
    from src.providers import market_bridge
    from src.providers.xtp.manifest import Manifest as XtpManifest

    class _Plug:
        def __init__(self, m):
            self.manifest = m
        def build(self, counters, role, slot=None):
            return None

    saved_reg, saved_legacy = dict(R._REGISTRY), set(R._LEGACY)
    R.clear()
    try:
        with pytest.raises(ValueError):
            R.register(R.DOMAIN_TRADING, "bad", _Plug(XtpManifest(markets=("mars",))))
        R.register(R.DOMAIN_TRADING, "xtp", _Plug(XtpManifest()))
        assert R.manifest_markets("xtp") == ("astock",)
        assert R.providers_for_market(R.DOMAIN_TRADING, "astock") == ["xtp"]
        assert R.providers_for_market(R.DOMAIN_TRADING, "crypto") == []
        market_bridge.register_market_bridge()
        for domain, provider in R.registered():
            if provider in PROVIDER_MARKET:
                assert R.manifest_markets(provider) == (PROVIDER_MARKET[provider],)
    finally:
        R.clear()
        R._REGISTRY.update(saved_reg)
        R._LEGACY.update(saved_legacy)


# ——— U-4 end-slot 单源与窗口谓词 ———

def test_u04_bar_slot_valid_matches_databus_is_slot_all_day():
    from src.data_platform.databus import _is_slot
    day = datetime(2026, 12, 18, 0, 0, tzinfo=TZ8)
    for minute in range(1440):
        dt = day + timedelta(minutes=minute)
        assert bar_slot_valid("astock", dt) == _is_slot(dt), dt
    assert BAR_TS_CONVENTION == {"bar_1min": "end"}
    assert not bar_slot_valid("astock", datetime(2026, 12, 18, 9, 30, tzinfo=TZ8))
    assert bar_slot_valid("astock", datetime(2026, 12, 18, 9, 31, tzinfo=TZ8))
    assert bar_slot_valid("astock", datetime(2026, 12, 18, 15, 0, tzinfo=TZ8))
    assert not bar_slot_valid("astock", datetime(2026, 12, 18, 15, 1, tzinfo=TZ8))
    assert bar_slot_valid("crypto", datetime(2026, 12, 18, 3, 14, tzinfo=timezone.utc))


def test_u04_auction_bar_merged_into_first_end_slot_bar():
    def bar(hm, o, h, lo, c, v, a):
        return {"ts": datetime(2026, 12, 18, hm // 60, hm % 60, tzinfo=TZ8),
                "open": o, "high": h, "low": lo, "close": c, "volume": v, "amount": a}
    # 真库 600000.XSHG 2026-12-18 09:30/09:31 实测值（事实附录 F22）
    rows = [bar(9 * 60 + 30, 10.5, 10.5, 10.49, 10.49, 322300, 3383951),
            bar(9 * 60 + 31, 10.51, 10.57, 10.47, 10.55, 1269000, 13349702),
            bar(9 * 60 + 32, 10.54, 10.54, 10.46, 10.47, 879500, 9216771)]
    out, merged, orphan = bar_ts.normalize_minute_bars(rows, "astock")
    assert (merged, orphan) == (1, 0)
    assert len(out) == 2
    first = out[0]
    assert first["open"] == 10.5 and first["high"] == 10.57
    assert first["low"] == 10.47 and first["close"] == 10.55
    assert first["volume"] == 1591300 and first["amount"] == 16733653
    assert out[1]["ts"] == rows[2]["ts"] and out[1]["open"] == 10.54
    # 幂等：已 end-slot 的帧不再变化
    again, m2, o2 = bar_ts.normalize_minute_bars(out, "astock")
    assert (m2, o2) == (0, 0) and again == out
    # 真 dev PG UTC-aware 形态（09:30+08 = 01:30Z）必须同样合并，不得按裸壁钟判槽
    utc_rows = [dict(r, ts=r["ts"].astimezone(timezone.utc)) for r in rows]
    out_utc, m3, o3 = bar_ts.normalize_minute_bars(utc_rows, "astock")
    assert (m3, o3) == (1, 0) and out_utc == out


def test_u04_window_predicate_end_slot_five_bars_and_bar_close_ts():
    day = "2026-12-18"
    def bar(hm, px):
        return {"ts": datetime(2026, 12, 18, hm // 60, hm % 60, tzinfo=TZ8),
                "open": px, "high": px, "low": px, "close": px,
                "volume": 100.0, "amount": 100.0 * px}
    # 09:31..09:36 共 6 根收盘价 10..15；窗口 (09:30, 09:35] 应命中 5 根 09:31..09:35
    bars = [bar(9 * 60 + 31 + i, 10.0 + i) for i in range(6)]
    sessions = [(f"{day}T09:30:00+08:00", f"{day}T09:35:00+08:00")]
    agg = EK.build_window_basis_by_day(bars, sessions, TZ8)[day]
    assert abs(agg["vwap"] - 12.0) < 1e-9
    assert agg["open"] == 10.0
    assert EK.bar_close_ts(bars[0]["ts"], "bar_1min", TZ8) == bars[0]["ts"]
    assert bar_ts.to_canonical_bar_ts(datetime(2026, 12, 18, 9, 30, tzinfo=TZ8),
                                      "astock", "start") == bars[0]["ts"]
    # BAR_TS_CONVENTION 由声明驱动：bar_1min 恒等，bar_5min/bar_daily 保持周期平移/原样
    assert EK.bar_close_ts(bars[0]["ts"], "bar_5min", TZ8) == bars[0]["ts"] + timedelta(minutes=5)
    assert EK.bar_close_ts(bars[0]["ts"], "bar_daily", TZ8) == bars[0]["ts"]
    # 未知 symbol 在 DataBus 分钟归一出口 fail-closed（不得静默保留未归一帧）
    from src.data_platform import databus
    from src.quant_common.contract import ContractFrame
    frame = ContractFrame(rows=[(bars[0]["ts"],)], columns=("ts",),
                          source="local_pg", kind="bar_minute", freq="1min", fetched_at=None)
    with pytest.raises(ValueError):
        databus._normalize_frame_minutes(frame, ("UNKNOWN.XXX",))
    # _watermark 午休缺口回归：09:30 竞价并入 09:31 后，11:30→13:01 按槽衔接不断流
    from src.quant_common.contract import ContractFrame
    lunch = [bar(9 * 60 + 30, 10.0)] + [
        bar(hm, 10.0 + i * 0.001)
        for i, hm in enumerate(list(range(9 * 60 + 31, 11 * 60 + 31))
                               + list(range(13 * 60 + 1, 13 * 60 + 6)))]
    norm_lunch, ml, ol = bar_ts.normalize_minute_bars(lunch, "astock")
    assert (ml, ol) == (1, 0) and len(norm_lunch) == len(lunch) - 1
    f = ContractFrame(rows=[("600000.XSHG", "1min", r["ts"]) for r in norm_lunch],
                      columns=("symbol", "freq", "ts"), source="tushare",
                      kind="bar_minute", freq="1min", fetched_at=None)
    assert databus.DataBus._watermark(f, "1min") == lunch[-1]["ts"]
