"""tick 策略边界判定（批233）：含 tick 因子/触发/订阅的策略仅支持 paper。"""
from __future__ import annotations

import json

from src.quant_common.event_sources import (
    EVENT_SOURCES, TICK_SOURCES, normalize_source,
)


def _get(config, key, default=None):
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def _decode(raw, default):
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return default
    return raw


def strategy_sources(config) -> set[str]:
    """从 factors[].source / trigger_on / Python needs / subscribes_tick 推导事件源集合。"""
    out: set[str] = set()
    factors = _decode(_get(config, "factors", []), [])
    for fc in factors or []:
        if not isinstance(fc, dict):
            continue
        src = fc.get("source")
        if src:
            try:
                tok = normalize_source(str(src))
            except ValueError:
                continue
            if tok in EVENT_SOURCES:
                out.add(tok)
    trigger = _get(config, "trigger_on", None)
    if isinstance(trigger, str) and trigger.strip() and trigger.strip() != "any":
        try:
            tok = normalize_source(trigger.strip())
            if tok in EVENT_SOURCES:
                out.add(tok)
        except ValueError:
            pass
    params = _decode(_get(config, "params", {}) or {}, {})
    needs = params.get("needs") if isinstance(params, dict) else None
    if isinstance(needs, dict):
        for k in needs:
            try:
                tok = normalize_source(str(k))
            except ValueError:
                continue
            if tok in EVENT_SOURCES:
                out.add(tok)
    if _get(config, "subscribes_tick", False):
        out.add("tick_orderbook")
    return out


def uses_tick(config) -> bool:
    return bool(strategy_sources(config) & set(TICK_SOURCES))


def assert_backtest_allowed(config) -> None:
    if uses_tick(config):
        raise ValueError("TICK_NOT_BACKTESTABLE: tick 策略禁止回测（无历史 tick 回放）")


def assert_live_allowed(config, task_mode: str) -> None:
    mode = str(task_mode or "").lower()
    if uses_tick(config) and mode == "live":
        raise ValueError(
            "TICK_LIVE_REQUIRES_HISTORICAL_REPLAY: tick 策略仅支持 paper，实盘需历史 tick 回放")
