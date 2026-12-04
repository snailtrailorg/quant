"""批207 · tick 钩子分发：hub 事件流 → Strategy.on_tick → 统一 place_order。

从 hub_worker 的 tick-feed 钩子抽出纯逻辑，便于行为断言（不依赖主循环/vnpy）。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("strategy_runner.tick_dispatch")


def dispatch_tick(strategy, store, state: dict, md_code: str, symbol: str) -> None:
    """取最新 tick 调策略 on_tick；按 ts 去重，Signal 走 place_order 咽喉。

    state 由调用方持有（闭包/实例），记 _last_tick_ts 实现跨调用去重。
    """
    if not getattr(strategy, "subscribes_tick", False):
        return
    if store is None or not hasattr(store, "tick_series"):
        return
    events = store.tick_series("tick_orderbook", 1)
    if not events:
        return
    tick = events[-1]
    ts = str(tick.get("ts") or "")
    if not ts or ts <= state.get("_last_tick_ts", ""):
        return
    if not state.get("_last_tick_ts"):
        # 首拍只记水位：任务重启后事件流里残留的旧 tick 不得当新 tick 发单
        state["_last_tick_ts"] = ts
        return
    state["_last_tick_ts"] = ts
    sig = strategy.on_tick(tick)
    if sig is None:
        return
    from src.strategy_framework.strategy import Signal
    if not isinstance(sig, Signal):
        logger.warning("on_tick 返回非 Signal（忽略）: %r", type(sig).__name__)
        return
    # 统一补齐 + 过滤 HOLD（与 on_bar 同口径）
    strategy.emit_signal(sig, float(tick.get("last_price") or 0))
    logger.debug("tick 分发 tid=%s symbol=%s ts=%s", getattr(strategy, "id", ""), symbol, ts)
