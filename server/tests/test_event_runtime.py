"""批230：多事件源运行时内核单测（纯内存）。"""
import time
import pytest

from src.strategy_framework.event_runtime import (
    Aggregator, Event, EventRouter, FactorCache, FactorEvaluator, FactorState,
    GuardResult, ReadinessGuard, SlotSpec, TriggerPolicy, WarmupManager, Zone, slot_key,
)


def _ev(ts, source="bar_1min", sym="600000.XSHG", payload=None, recv=None):
    return Event(symbol=sym, market="astock", account_id="md-xtp", md_code="md-xtp",
                 source=source, event_ts=ts, recv_ts=recv if recv is not None else 1.0,
                 seq=None, gen=None, payload=payload or {"close": 10.0})


def test_router_route_dedup_and_invalid():
    router = EventRouter([SlotSpec("f", "bar_1min", 1.0),
                          SlotSpec("t", "tick_orderbook", 0.5)])
    assert router.sources() == {"bar_1min", "tick_orderbook"}
    ev = _ev("2026-01-02T09:31:00+08:00")
    assert router.accept(ev) is True
    assert [s.name for s in router.route(ev)] == ["f"]
    assert router.accept(ev) is False            # 同 ts 去重
    assert router.dropped_dup == 1
    assert router.accept(_ev("2026-01-02T09:32:00+08:00", source="bar_30min")) is False
    assert router.dropped_invalid == 1


def test_fixed_denominator_and_missing_returns_none():
    w = {"a": 1.0, "b": 1.0}
    assert Aggregator.score({"a": 1.0, "b": 1.0}, w) == 1.0
    assert Aggregator.score({"a": 1.0}, w) is None   # 缺失不按剩余权重归一化
    assert Aggregator.score({"a": float("nan"), "b": 1.0}, w) is None
    assert Aggregator.score({}, {}) is None


def test_readiness_guard_cases():
    k1, k2 = "k1", "k2"
    now = 100.0
    ok = ReadinessGuard.check(
        {k1: FactorState("READY", 1.0, "t1", 99.0), k2: FactorState("READY", 2.0, "t1", 99.0)},
        now, {k1: 5000, k2: 5000})
    assert ok.ok and ok.reason is None
    assert ReadinessGuard.check({k1: FactorState("READY", 1.0, "t1", 99.0)}, now,
                                {k1: 5000, k2: 5000}).reason == "NOT_READY"
    assert ReadinessGuard.check({k1: FactorState("ERROR", None, "t1", 99.0)}, now,
                                {k1: 5000}).reason == "ERROR"
    assert ReadinessGuard.check({k1: FactorState("INVALID", None, "t1", 99.0)}, now,
                                {k1: 5000}).reason == "INVALID"
    assert ReadinessGuard.check({k1: FactorState("READY", 1.0, "t1", 90.0)}, now,
                                {k1: 5000}).reason == "STALE"


def test_evaluator_single_slot_isolation_and_invalid():
    def provider(name):
        if name == "bad_none":
            return {"cls": lambda: type("F", (), {"compute": lambda self, ctx: None})(),
                    "window": 20, "params": {}}
        if name == "bad_raise":
            def compute(ctx):
                raise RuntimeError("boom")
            return {"cls": lambda: type("F", (), {"compute": compute})(),
                    "window": 20, "params": {}}
        if name == "good":
            return {"cls": lambda: type("F", (), {"compute": lambda self, ctx: ctx.close / 10.0})(),
                    "window": 20, "params": {}}
        return None
    ev = EventRouter([SlotSpec("good", "bar_1min", 1.0),
                      SlotSpec("bad_none", "bar_1min", 1.0),
                      SlotSpec("bad_raise", "bar_1min", 1.0)]).route(_ev("t1"))
    evaluator = FactorEvaluator(provider)
    st = {s.name: evaluator.evaluate(s, _ev("t1", payload={"close": 12.0}), []) for s in ev}
    assert st["good"].status == "READY" and st["good"].value == 1.2
    assert st["bad_none"].status == "INVALID"
    assert st["bad_raise"].status == "ERROR"
    assert EvaluatorUnknown(evaluator) == "ERROR"


def EvaluatorUnknown(evaluator):
    return evaluator.evaluate(SlotSpec("missing", "bar_1min", 1.0),
                              _ev("t1"), []).status


def test_trigger_on_gating_edge_and_zone_reset():
    tp = TriggerPolicy(0.3, -0.3, trigger_on="bar_1min")
    # non-trigger 事件不评估，zone 不变
    assert tp.on_score("k", "bar_daily", 0.9, 1.0) is None
    assert tp.zone("k") == Zone.UNKNOWN
    s1 = tp.on_score("k", "bar_1min", 0.5, 2.0)
    assert s1 is not None and s1.action.name == "BUY"
    assert tp.on_score("k", "bar_1min", 0.6, 3.0) is None    # 同区不重复
    assert tp.on_score("k", "bar_1min", 0.0, 4.0) is None    # 回 NEUTRAL
    assert tp.on_score("k", "bar_1min", 0.4, 5.0).action.name == "BUY"  # 重新武装
    assert tp.on_score("k", "bar_1min", None, 6.0) is None
    assert tp.zone("k") == Zone.UNKNOWN
    s2 = tp.on_score("k", "bar_1min", -0.5, 7.0)
    assert s2 is not None and s2.action.name == "SELL"


def test_tick_cooldown_and_sell_exempt():
    tp = TriggerPolicy(0.3, -0.3, tick_cooldown_s=5.0)
    b1 = tp.on_score("k", "tick_orderbook", 0.5, 10.0)
    assert b1.action.name == "BUY"
    tp.on_score("k", "tick_orderbook", 0.0, 10.1)
    assert tp.on_score("k", "tick_orderbook", 0.5, 12.0) is None   # 5s 冷却内 BUY 抑制
    tp.on_score("k", "tick_orderbook", 0.0, 16.0)
    assert tp.on_score("k", "tick_orderbook", 0.5, 16.1) is None   # 同方向抑制
    tp.on_score("k", "tick_orderbook", 0.0, 16.2)
    s_sell = tp.on_score("k", "tick_orderbook", -0.5, 16.3)  # SELL 免冷却
    assert s_sell is not None and s_sell.action.name == "SELL"
    tp.on_score("k", "tick_orderbook", 0.0, 16.4)
    assert tp.on_score("k", "tick_orderbook", 0.5, 16.5) is None   # SELL 后 5s 内 BUY 冷却
    tp.on_score("k", "tick_orderbook", 0.0, 22.0)
    assert tp.on_score("k", "tick_orderbook", 0.5, 22.1).action.name == "BUY"


def test_warmup_replay_emit_false_and_cache_reset():
    calls = []
    def provider(name):
        calls.append(name)
        return {"cls": lambda: type("F", (), {"compute": lambda self, ctx: 1.0})(),
                "window": 20, "params": {}}
    slots = [SlotSpec("f", "bar_1min", 1.0)]
    router = EventRouter(slots)
    evaluator = FactorEvaluator(provider)
    cache = FactorCache()
    WarmupManager.replay([_ev("t1"), _ev("t2")], evaluator, cache, router, emit=False)
    assert len(calls) == 2
    key = slot_key("f", "bar_1min", {})
    assert cache.get(key).status == "READY"
    cache.reset()
    assert cache.get(key) is None
