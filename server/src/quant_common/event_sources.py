"""事件源词表与归一（层 0 纯函数；批223/228 共用单源）。"""
from __future__ import annotations

from dataclasses import dataclass

STRATEGY_BAR_SOURCES: tuple[str, ...] = (
    "bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h", "bar_daily",
)
TICK_SOURCES: tuple[str, ...] = ("tick_orderbook", "tick_trade")
EVENT_SOURCES: tuple[str, ...] = STRATEGY_BAR_SOURCES + TICK_SOURCES

_ALIASES = {"bar_minute": "bar_1min", "bar_1d": "bar_daily"}


def normalize_source(token: str) -> str:
    """历史别名归一；仅接受 EVENT_SOURCES 内 token（bar_30min 不作为策略事件源）。"""
    if not isinstance(token, str) or not token:
        raise ValueError("SOURCE_UNSUPPORTED: 事件源必须是非空字符串")
    tok = _ALIASES.get(token, token)
    if tok not in EVENT_SOURCES:
        raise ValueError(f"SOURCE_UNSUPPORTED: 未知/不支持的事件源 {token!r}（可选 {EVENT_SOURCES}）")
    return tok


def is_bar_source(source: str) -> bool:
    try:
        return normalize_source(source) in STRATEGY_BAR_SOURCES
    except ValueError:
        return False


def is_tick_source(source: str) -> bool:
    try:
        return normalize_source(source) in TICK_SOURCES
    except ValueError:
        return False


@dataclass(frozen=True)
class EventSourceCapability:
    bar_sources: frozenset[str] = frozenset()
    tick_sources: frozenset[str] = frozenset()
    realtime_bar_daily: bool = False
