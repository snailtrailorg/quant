"""批207 · tick 钩子分发：hub 事件流 → Strategy.on_tick → 统一 place_order。

从 hub_worker 的 tick-feed 钩子抽出纯逻辑，便于行为断言（不依赖主循环/vnpy）。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("strategy_runner.tick_dispatch")


def _load_latest_tick(md_code: str, symbol: str) -> dict | None:
    """Python on_tick 统一快照：读 hub:latest_tick:{md_code}:{symbol}，缺时 pub 兜底。

    映射为既有 on_tick 字段契约（last_price/bid_vol/ask_vol/volume），不读分种 tick 事件流。
    """
    import json
    try:
        from src.quant_common.redis_client import business_redis
        r = business_redis(socket_timeout=2, socket_connect_timeout=2)
        raw = r.get(f"hub:latest_tick:{md_code}:{symbol}")
        if not raw:
            raw = r.get(f"hub:latest_tick:pub:{symbol}")
        if not raw:
            return None
        snap = json.loads(raw)
        if snap.get("account_id") not in (None, md_code):
            return None
        ts = snap.get("ts") or ""
        bid_v = snap.get("bid_v")
        ask_v = snap.get("ask_v")
        bid_vol = bid_v[0] if isinstance(bid_v, (list, tuple)) and bid_v else snap.get("bid_vol")
        ask_vol = ask_v[0] if isinstance(ask_v, (list, tuple)) and ask_v else snap.get("ask_vol")
        return {
            "ts": str(ts),
            "last_price": snap.get("last", snap.get("last_price")),
            "bid_vol": bid_vol,
            "ask_vol": ask_vol,
            "volume": snap.get("volume"),
        }
    except Exception as e:  # noqa: BLE001
        logger.debug("latest_tick 读取失败 %s/%s: %s", md_code, symbol, e)
        return None


def dispatch_tick(strategy, store, state: dict, md_code: str, symbol: str) -> None:
    """取最新 tick 快照调策略 on_tick；按 ts 去重，Signal 走 place_order 咽喉。

    state 由调用方持有（闭包/实例），记 _last_tick_ts 实现跨调用去重。
    store 参数保留签名兼容（Python on_tick 走 latest_tick 快照，不再读分种事件列表）。
    """
    if not getattr(strategy, "subscribes_tick", False):
        return
    tick = _load_latest_tick(md_code, symbol)
    if not tick:
        return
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
    from src.strategy_framework.strategy import Action, Signal
    if not isinstance(sig, Signal):
        logger.warning("on_tick 返回非 Signal（忽略）: %r", type(sig).__name__)
        return
    if getattr(sig, "action", None) == Action.HOLD:
        return   # HOLD 不占位冷却
    # 批208：tick 发单节流——5s 冷却 + 同方向不重发，降低主循环被回执占用概率
    import time
    now = time.time()
    _dir = getattr(sig.action, "name", str(sig.action))
    # SELL/减仓绕过节流：止损不能被冷却吞掉（双盲审 A-P0-1）
    if _dir != "SELL" and (now - state.get("_last_emit_ts", 0) < 5.0
                           or state.get("_last_emit_dir") == _dir):
        return
    # 统一补齐 + 过滤 HOLD（与 on_bar 同口径）
    strategy.emit_signal(sig, float(tick.get("last_price") or 0))
    # 只在确认发单后记状态：被风控拒的发单不占位冷却
    state["_last_emit_ts"] = now
    state["_last_emit_dir"] = _dir
    logger.debug("tick 分发 tid=%s symbol=%s ts=%s", getattr(strategy, "id", ""), symbol, ts)
