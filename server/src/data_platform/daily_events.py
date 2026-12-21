"""bar_daily 收盘事件供给（批227）：纯聚合/事件构造/历史派生/发布。

- paper/live：md_hub 用 DailyBarAccumulator 按市场交易日历日界在收盘后产出；
- 回测：daily_events_from_history 从历史 bar 序列派生同形事件；
- 事件语义：source=bar_daily，ts=市场收盘/日界时刻，不在盘中提前发出。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

_MARKET_TZ = {
    "astock": timezone(timedelta(hours=8)),
    "crypto": timezone.utc,
}
_MARKET_ANCHOR = {
    "astock": (15, 0),
    "crypto": (0, 0),
}
DAILY_STREAM_PREFIX = "hub:daily:"


def _parse_ts(ts):
    if isinstance(ts, datetime):
        dt = ts
    else:
        s = str(ts or "").strip()
        if not s:
            return None
        s = s.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    dt = None
            if dt is None:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _tz(market: str) -> timezone:
    return _MARKET_TZ.get(market, timezone.utc)


def day_key(ts, market: str) -> str | None:
    dt = _parse_ts(ts)
    if dt is None:
        return None
    return dt.astimezone(_tz(market)).strftime("%Y-%m-%d")


def _close_ts(market: str, day: str) -> str:
    hh, mm = _MARKET_ANCHOR.get(market, (0, 0))
    tz = _tz(market)
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
    return d.replace(hour=hh, minute=mm, second=0, microsecond=0).isoformat()


def _acc_bar(acc: dict, bar: dict) -> dict:
    if not acc:
        return {"open": float(bar.get("open") or 0), "high": float(bar.get("high") or 0),
                "low": float(bar.get("low") or 0), "close": float(bar.get("close") or 0),
                "volume": float(bar.get("volume") or 0), "amount": float(bar.get("amount") or 0)}
    acc["high"] = max(acc["high"], float(bar.get("high") or 0))
    acc["low"] = min(acc["low"], float(bar.get("low") or 0))
    acc["close"] = float(bar.get("close") or 0)
    acc["volume"] += float(bar.get("volume") or 0)
    acc["amount"] += float(bar.get("amount") or 0)
    return acc


def build_daily_close_event(symbol: str, market: str, account_id: str, md_code: str,
                            day_bar: dict, day: str, *, ts: str | None = None,
                            seq=None, gen=None) -> dict:
    """构造标准 bar_daily 事件（ts 缺省取市场收盘锚点）。"""
    ts_val = ts or _close_ts(market, day)
    return {
        "symbol": symbol,
        "market": market,
        "account_id": str(account_id),
        "md_code": str(md_code),
        "source": "bar_daily",
        "ts": ts_val,
        "event_ts": ts_val,
        "day": day,
        "open": float(day_bar.get("open") or 0),
        "high": float(day_bar.get("high") or 0),
        "low": float(day_bar.get("low") or 0),
        "close": float(day_bar.get("close") or 0),
        "volume": float(day_bar.get("volume") or 0),
        "amount": float(day_bar.get("amount") or 0),
        "seq": seq,
        "gen": gen,
        "recv_ts": time.time(),
    }


class DailyBarAccumulator:
    """按 symbol 累加日内 1min bar，在交易日切换时输出上一日 bar_daily 事件。"""

    def __init__(self, market: str, account_id: str, md_code: str):
        self.market = market
        self.account_id = str(account_id)
        self.md_code = str(md_code)
        self._cur: dict[str, dict] = {}

    def on_bar(self, bar: dict) -> list[dict]:
        symbol = str(bar.get("symbol") or "")
        day = day_key(bar.get("ts"), self.market)
        if not symbol or not day:
            return []
        out: list[dict] = []
        cur = self._cur.get(symbol)
        if cur is not None and cur["day"] != day:
            out.append(build_daily_close_event(
                symbol, self.market, self.account_id, self.md_code,
                cur["bar"], cur["day"]))
            cur = None
        if cur is None:
            self._cur[symbol] = {"day": day, "bar": _acc_bar({}, bar)}
        else:
            _acc_bar(cur["bar"], bar)
        return out

    def flush(self) -> list[dict]:
        out = [build_daily_close_event(
            sym, self.market, self.account_id, self.md_code, st["bar"], st["day"])
            for sym, st in self._cur.items()]
        self._cur.clear()
        return out


def daily_events_from_history(bars: list[dict], *, symbol: str, market: str,
                              account_id: str = "backtest", md_code: str = "backtest",
                              freq: str = "1min") -> list[dict]:
    """历史 bar 序列 → bar_daily 事件（1D 输入逐行；日内按交易日收口）。"""
    if not bars:
        return []
    f = str(freq or "").lower()
    events: list[dict] = []
    if f in ("1d", "bar_daily", "daily", "day"):
        for row in bars:
            day = day_key(row.get("ts"), market)
            if not day:
                continue
            events.append(build_daily_close_event(
                symbol, market, account_id, md_code, row, day))
        return events
    cur_day = None
    acc: dict = {}
    for row in bars:
        day = day_key(row.get("ts"), market)
        if not day:
            continue
        if cur_day is not None and day != cur_day:
            events.append(build_daily_close_event(
                symbol, market, account_id, md_code, acc, cur_day))
            acc = {}
        if cur_day != day:
            cur_day = day
            acc = _acc_bar({}, row)
        else:
            _acc_bar(acc, row)
    if cur_day is not None and acc:
        events.append(build_daily_close_event(
            symbol, market, account_id, md_code, acc, cur_day))
    return events


def publish_daily_event(r, md_code: str, event: dict) -> str:
    """把 bar_daily 标准事件写入 hub:daily:{md_code}:{symbol} 流。"""
    import json
    stream = f"{DAILY_STREAM_PREFIX}{md_code}:{event['symbol']}"
    return r.xadd(stream, {"event": json.dumps(event, ensure_ascii=False, default=str)},
                  maxlen=5000, approximate=True)
