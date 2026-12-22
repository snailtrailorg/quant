"""多事件源策略运行时内核（批230）：事件路由/缓存/就绪门控/固定分母聚合/edge/预热。

纯内存、无 DB/Redis 依赖；不 import Web/runner；所有时间由调用方注入。
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from src.quant_common.event_sources import (
    EVENT_SOURCES, TICK_SOURCES, is_tick_source, normalize_source,
)


@dataclass(frozen=True)
class Event:
    symbol: str
    market: str
    account_id: str
    md_code: str
    source: str
    event_ts: str
    recv_ts: float
    seq: Any = None
    gen: Any = None
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SlotSpec:
    name: str
    source: str
    weight: float
    params: dict = field(default_factory=dict)
    max_age_ms: int | None = None


@dataclass(frozen=True)
class FactorState:
    status: str = "INIT"
    value: float | None = None
    as_of_event_ts: str | None = None
    updated_wall: float | None = None
    error: str | None = None


@dataclass
class GuardResult:
    ok: bool
    reason: str | None
    slots: dict[Any, FactorState] = field(default_factory=dict)


class Zone(str, Enum):
    NEUTRAL = "NEUTRAL"
    BUY = "BUY"
    SELL = "SELL"
    UNKNOWN = "UNKNOWN"


def slot_key(factor: str, source: str, params: dict | None = None) -> str:
    blob = json.dumps({"f": factor, "s": source, "p": params or {}},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


class EventRouter:
    """按 source 建索引 + 去重/水位/非法事件丢弃计数。"""

    def __init__(self, slots: list[SlotSpec]):
        self.slots = list(slots)
        self._by_source: dict[str, list[SlotSpec]] = {}
        for s in self.slots:
            self._by_source.setdefault(s.source, []).append(s)
        self._watermark: dict[tuple, str] = {}
        self.dropped_invalid = 0
        self.dropped_dup = 0

    def sources(self) -> set[str]:
        return set(self._by_source)

    def route(self, event: Event) -> list[SlotSpec]:
        return list(self._by_source.get(event.source, ()))

    def accept(self, event: Event) -> bool:
        try:
            src = normalize_source(event.source)
        except ValueError:
            self.dropped_invalid += 1
            return False
        if not event.symbol or not event.event_ts or src not in EVENT_SOURCES:
            self.dropped_invalid += 1
            return False
        if not isinstance(event.payload, dict):
            self.dropped_invalid += 1
            return False
        wkey = (src, event.symbol, str(event.md_code))
        prev = self._watermark.get(wkey)
        if prev is not None and str(event.event_ts) <= prev:
            self.dropped_dup += 1
            return False
        self._watermark[wkey] = str(event.event_ts)
        return True

    def reset(self) -> None:
        self._watermark.clear()
        self.dropped_invalid = 0
        self.dropped_dup = 0


class FactorCache:
    def __init__(self, default_max_age_ms: dict[str, int] | None = None):
        self.default_max_age_ms = dict(default_max_age_ms or {})
        self._states: dict[Any, FactorState] = {}

    def set(self, key: Any, value: FactorState) -> None:
        self._states[key] = value

    def get(self, key: Any, default: FactorState | None = None) -> FactorState | None:
        return self._states.get(key, default)

    def get_all(self, keys) -> dict[Any, FactorState]:
        return {k: self._states[k] for k in keys if k in self._states}

    def reset(self) -> None:
        self._states.clear()


class ReadinessGuard:
    @staticmethod
    def check(states: dict[Any, FactorState], now: float,
              max_age_ms_by_key: dict[Any, int]) -> GuardResult:
        for key, max_age_ms in max_age_ms_by_key.items():
            st = states.get(key)
            if st is None or st.status == "INIT":
                return GuardResult(False, "NOT_READY", dict(states))
            if st.status == "ERROR":
                return GuardResult(False, "ERROR", dict(states))
            if st.status == "INVALID":
                return GuardResult(False, "INVALID", dict(states))
            if st.status == "STALE":
                return GuardResult(False, "STALE", dict(states))
            if st.status != "READY" or st.value is None:
                return GuardResult(False, "NOT_READY", dict(states))
            if not math.isfinite(float(st.value)):
                return GuardResult(False, "INVALID", dict(states))
            if st.updated_wall is None:
                return GuardResult(False, "NOT_READY", dict(states))
            if max_age_ms is not None and max_age_ms > 0:
                if now - float(st.updated_wall) > float(max_age_ms) / 1000.0:
                    return GuardResult(False, "STALE", dict(states))
        return GuardResult(True, None, dict(states))


class FactorEvaluator:
    """单源因子求值：只用绑定源上下文窗口；失败隔离。"""

    def __init__(self, factor_provider: Callable[[str], dict | None],
                 context_builder: Callable | None = None):
        self._factor_provider = factor_provider
        self._context_builder = context_builder

    def _default_context(self, slot: SlotSpec, event: Event, history: list[dict], entry: dict):
        from .factor import BarContext, build_bar_ctx
        win = int(entry.get("window") or slot.max_age_ms or 0) or None
        payload = dict(event.payload or {})
        if is_tick_source(slot.source):
            from src.data_platform.factor_data import FactorDataStore
            store = FactorDataStore(bar_ts=event.event_ts)
            ev = dict(payload)
            ev.setdefault("ts", event.event_ts)
            store.set_tick_events(slot.source, [ev])
            return BarContext(close=float(payload.get("close") or payload.get("last_price") or 0),
                              high=float(payload.get("high") or 0),
                              low=float(payload.get("low") or 0),
                              open=float(payload.get("open") or 0),
                              volume=float(payload.get("volume") or 0),
                              symbol=event.symbol, bar_ts=event.event_ts,
                              data=store, bound_input=slot.source, bound_window=win)
        bar = dict(payload)
        bar.setdefault("ts", event.event_ts)
        bar.setdefault("symbol", event.symbol)
        return build_bar_ctx(bar, list(history), drive_freq=event.source, data=None,
                             bound_input=event.source, bound_window=win)

    def evaluate(self, slot: SlotSpec, event: Event, history: list[dict] | None = None,
                 *, error_hook=None, now: float | None = None) -> FactorState:
        now = time.time() if now is None else float(now)
        entry = self._factor_provider(slot.name)
        if not entry:
            return FactorState("ERROR", None, event.event_ts, now, f"未知因子: {slot.name}")
        try:
            factor = entry["cls"]()
            factor.name = slot.name
            factor.params = {**entry.get("params", {}), **(slot.params or {})}
            ctx = (self._context_builder(slot, event, history or [], entry)
                   if self._context_builder is not None
                   else self._default_context(slot, event, history or [], entry))
            v = factor.compute(ctx)
            if v is None or isinstance(v, bool):
                return FactorState("INVALID", None, event.event_ts, now, "因子返回空值")
            fv = float(v)
            if not math.isfinite(fv):
                return FactorState("INVALID", None, event.event_ts, now, f"非有限值: {v}")
            return FactorState("READY", fv, event.event_ts, now, None)
        except Exception as e:
            if error_hook is not None:
                try:
                    error_hook(slot, event, e)
                except Exception:
                    pass
            return FactorState("ERROR", None, event.event_ts, now, str(e))


class Aggregator:
    """固定权重分母聚合；任一槽缺失返回 None，不归一化、不填 0。"""

    @staticmethod
    def score(values: dict[str, float], weights: dict[str, float]) -> float | None:
        if not weights:
            return None
        if any(k not in values for k in weights):
            return None
        denom = sum(float(w) for w in weights.values())
        if denom <= 0:
            return None
        total = 0.0
        for k, w in weights.items():
            v = values[k]
            if v is None or not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)):
                return None
            total += float(v) * float(w)
        return total / denom


class TriggerPolicy:
    def __init__(self, threshold_buy: float, threshold_sell: float,
                 trigger_on: str | None = None, tick_cooldown_s: float = 5.0):
        self.threshold_buy = float(threshold_buy)
        self.threshold_sell = float(threshold_sell)
        self.trigger_on = trigger_on
        self.tick_cooldown_s = float(tick_cooldown_s)
        self._zone: dict[Any, Zone] = {}
        self._last_emit: dict[Any, tuple[float, str]] = {}

    def zone(self, key: Any) -> Zone:
        return self._zone.get(key, Zone.UNKNOWN)

    def on_score(self, key: Any, event_source: str, score: float | None,
                 now: float):
        if self.trigger_on and self.trigger_on != "any" and event_source != self.trigger_on:
            return None
        if score is None or not math.isfinite(float(score)):
            self._zone[key] = Zone.UNKNOWN
            return None
        sc = float(score)
        new_zone = (Zone.BUY if sc > self.threshold_buy else
                    Zone.SELL if sc < self.threshold_sell else Zone.NEUTRAL)
        old = self._zone.get(key, Zone.UNKNOWN)
        self._zone[key] = new_zone
        action = None
        if new_zone == Zone.BUY and old != Zone.BUY:
            action = "BUY"
        elif new_zone == Zone.SELL and old != Zone.SELL:
            action = "SELL"
        if action is None:
            return None
        if is_tick_source(event_source) or (self.trigger_on and is_tick_source(self.trigger_on)):
            last_ts, last_dir = self._last_emit.get(key, (0.0, ""))
            if action != "SELL":
                if now - last_ts < self.tick_cooldown_s or last_dir == action:
                    return None
        from .strategy import Action, Signal
        self._last_emit[key] = (float(now), action)
        act = Action.BUY if action == "BUY" else Action.SELL
        return Signal(action=act, score=sc,
                      reason=f"edge {old.value}->{new_zone.value} score={sc:.3f}")

    def reset(self, key: Any = None) -> None:
        if key is None:
            self._zone.clear()
            self._last_emit.clear()
        else:
            self._zone.pop(key, None)
            self._last_emit.pop(key, None)


class WarmupManager:
    @staticmethod
    def replay(events: list[Event], evaluator: FactorEvaluator, cache: FactorCache,
               router: EventRouter, *, emit: bool = False,
               histories: dict[str, list[dict]] | None = None) -> None:
        hist = histories if histories is not None else {}
        for ev in events:
            if not router.accept(ev):
                continue
            for slot in router.route(ev):
                h = hist.setdefault(ev.source, [])
                state = evaluator.evaluate(slot, ev, list(h), now=float(ev.recv_ts or 0))
                cache.set(slot_key(slot.name, slot.source, slot.params), state)
                if not is_tick_source(ev.source):
                    h.append(dict(ev.payload or {}))
            # emit=True 由上层策略 runtime 调 TriggerPolicy；本内核不直接发单


class StrategyRuntime:
    """组合策略事件运行时装配：路由/求值/缓存/门控/固定分母聚合/edge/预热。"""

    def __init__(self, slots: list[SlotSpec], factor_provider: Callable[[str], dict | None],
                 *, threshold_buy: float = 0.3, threshold_sell: float = -0.3,
                 trigger_on: str | None = None, tick_cooldown_s: float = 5.0,
                 default_max_age_ms: dict[str, int] | None = None,
                 identity: Any = None):
        self.slots = list(slots)
        self.factor_provider = factor_provider
        self.trigger_on = trigger_on
        self.identity = identity if identity is not None else ""
        self.router = EventRouter(self.slots)
        self.cache = FactorCache(default_max_age_ms=default_max_age_ms)
        self.evaluator = FactorEvaluator(factor_provider, context_builder=self._build_context)
        self.trigger = TriggerPolicy(threshold_buy, threshold_sell, trigger_on, tick_cooldown_s)
        self._histories: dict[str, list[dict]] = {}
        self._max_hist: dict[str, int] = {}
        self._weights: dict[str, float] = {}
        self._max_age_by_key: dict[str, int | None] = {}
        max_age_default = dict(default_max_age_ms or {})
        for slot in self.slots:
            entry = factor_provider(slot.name) or {}
            win = int(entry.get("window") or 0)
            self._max_hist[slot.source] = max(self._max_hist.get(slot.source, 0), max(win, 1))
            key = slot_key(slot.name, slot.source, slot.params)
            self._weights[key] = float(slot.weight)
            self._max_age_by_key[key] = slot.max_age_ms if slot.max_age_ms is not None \
                else max_age_default.get(slot.source)

    def sources(self) -> set[str]:
        return self.router.sources()

    def required_sources(self) -> set[str]:
        out = set(self.router.sources())
        if self.trigger_on and self.trigger_on != "any":
            out.add(self.trigger_on)
        return out

    def _build_context(self, slot: SlotSpec, event: Event, history: list[dict], entry: dict):
        from src.quant_common.event_sources import is_tick_source
        win = int(entry.get("window") or 0) or None
        payload = dict(event.payload or {})
        if is_tick_source(slot.source):
            from src.data_platform.factor_data import FactorDataStore
            ev = dict(payload)
            ev.setdefault("ts", event.event_ts)
            events = [dict(h) for h in history] + [ev]
            store = FactorDataStore(bar_ts=event.event_ts)
            store.set_tick_events(slot.source, events)
            px = float(ev.get("last_price") or ev.get("close") or 0.0)
            from .factor import BarContext
            return BarContext(close=px, high=px, low=px, open=px,
                              volume=float(ev.get("volume") or 0.0),
                              symbol=event.symbol, bar_ts=event.event_ts,
                              data=store, bound_input=slot.source, bound_window=win)
        from .factor import build_bar_ctx
        bar = dict(payload)
        bar.setdefault("ts", event.event_ts)
        bar.setdefault("symbol", event.symbol)
        for k in ("open", "high", "low", "close", "volume"):
            bar.setdefault(k, 0.0)
        return build_bar_ctx(bar, [dict(h) for h in history], drive_freq=slot.source,
                             data=None, bound_input=slot.source, bound_window=win)

    def apply(self, event: Event, *, emit: bool = True, now: float | None = None):
        if not self.router.accept(event):
            return None
        slots = self.router.route(event)
        hist = self._histories.setdefault(event.source, [])
        ts_now = time.time() if now is None else float(now)
        for slot in slots:
            state = self.evaluator.evaluate(slot, event, hist, now=ts_now)
            self.cache.set(slot_key(slot.name, slot.source, slot.params), state)
        if slots:
            payload = dict(event.payload or {})
            payload.setdefault("ts", event.event_ts)
            payload.setdefault("symbol", event.symbol)
            hist.append(payload)
            max_len = self._max_hist.get(event.source, 0)
            if max_len > 0 and len(hist) > max_len:
                del hist[:-max_len]
        if not emit:
            return None
        if self.trigger_on and self.trigger_on != "any" and event.source != self.trigger_on:
            return None
        states = self.cache.get_all(self._weights.keys())
        guard = ReadinessGuard.check(states, ts_now, self._max_age_by_key)
        if not guard.ok:
            self.trigger.on_score(self.identity, event.source, None, ts_now)
            return None
        values: dict[str, float] = {}
        for key in self._weights:
            st = states.get(key)
            if st is None or st.value is None:
                self.trigger.on_score(self.identity, event.source, None, ts_now)
                return None
            values[key] = float(st.value)
        score = Aggregator.score(values, self._weights)
        if score is None:
            self.trigger.on_score(self.identity, event.source, None, ts_now)
            return None
        return self.trigger.on_score(self.identity, event.source, score, ts_now)

    def warmup(self, events: list[Event]) -> None:
        self.router.reset()
        self.cache.reset()
        self.trigger.reset()
        self._histories.clear()
        for ev in events:
            self.apply(ev, emit=False)
        self.trigger.reset()

    def reset_zone(self) -> None:
        self.trigger.reset()
