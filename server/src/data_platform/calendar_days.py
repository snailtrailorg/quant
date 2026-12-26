"""交易日历批量加载（批241 §11.3 A）：纯数据日期集合，禁写死 exchange。"""
from __future__ import annotations

import logging
from datetime import date

from .db import get_conn

logger = logging.getLogger("data_platform")


def _no_row_warning(exchange: str, day: date) -> None:
    logger.warning("trade_cal 无 %s %s 日历行（fail-closed 停市）", exchange, day)


def _as_date(v) -> date:
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def load_trading_days(exchange: str, start: date, end: date, *, conn_factory=None) -> frozenset[date]:
    """按声明 exchange 批量读 trade_cal 开市日集合 `[start, end)`。"""
    if not exchange:
        raise ValueError("load_trading_days 需要显式 exchange（禁写死 SSE）")
    with (conn_factory or get_conn)() as conn:
        rows = conn.execute(
            "SELECT cal_date FROM trade_cal WHERE is_open=1 "
            "AND cal_date>=%s AND cal_date<%s AND exchange=%s ORDER BY cal_date",
            (start.isoformat(), end.isoformat(), exchange),
        ).fetchall()
    return frozenset(_as_date(r[0]) for r in rows)


def load_trading_day(exchange: str, day: date, *, conn_factory=None) -> bool:
    """单日判定（无注入日历快照时的声明化点查）；DB 故障由调用方 fail-closed。"""
    if not exchange:
        raise ValueError("load_trading_day 需要显式 exchange（禁写死 SSE）")
    with (conn_factory or get_conn)() as conn:
        row = conn.execute(
            "SELECT is_open FROM trade_cal WHERE cal_date=%s AND exchange=%s",
            (day.isoformat(), exchange),
        ).fetchone()
    if row is None:
        _no_row_warning(exchange, day)
        return False
    return bool(row[0])
