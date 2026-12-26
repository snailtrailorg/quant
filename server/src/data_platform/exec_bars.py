"""执行窗分钟/日线直读（批241 §11.3 C）：层1 IO，替代 1s 热循环 DataBus fetch-on-miss。"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from src.quant_common.bar_ts import normalize_minute_bars
from src.quant_common.contract import BAR_COLUMNS
from src.quant_common.markets import market_of_symbol

from .db import _win_utc, get_conn
from .schema import BAR_TABLE_SELECT

logger = logging.getLogger(__name__)
_TABLE_OF_KIND = {"bar_1min": "1min", "bar_daily": "1d"}
_WARN_INTERVAL_S = 30.0
_last_warn_at = 0.0


def load_window_bars(kind: str, symbol: str, start: datetime, end: datetime) -> list[dict]:
    """按 BAR_COLUMNS 11 列直读 bar_1min/bar_1d；DB 异常 fail-closed 返空并限频告警。"""
    global _last_warn_at
    freq = _TABLE_OF_KIND.get(kind)
    if not freq or not symbol:
        return []
    try:
        s, e = _win_utc(start), _win_utc(end)
        with get_conn() as conn:
            rows = conn.execute(
                BAR_TABLE_SELECT.format(freq=freq), (symbol, s, e)).fetchall()
        out = [dict(zip(BAR_COLUMNS, r)) for r in rows]
        if kind == "bar_1min":
            # 批242 U-4：读边界归一到 canonical end-slot（09:30 竞价条并入 09:31）
            mkt = market_of_symbol(symbol)
            out, merged, orphan = normalize_minute_bars(out, mkt)
            if orphan:
                logger.warning("执行窗分钟归一：孤立/越界分钟条已剔除 %d 根 %s", orphan, symbol)
            if merged:
                logger.debug("执行窗分钟归一：%s 合并开盘竞价条 %d 根", symbol, merged)
        return out
    except Exception as e:  # noqa: BLE001 —— 热循环 IO 异常隔离，返空由执行窗 no_price 过期
        now = time.monotonic()
        if now - _last_warn_at >= _WARN_INTERVAL_S:
            _last_warn_at = now
            logger.warning("执行窗 bar 直读失败（fail-closed 返空）%s/%s: %s", kind, symbol, e)
        return []
