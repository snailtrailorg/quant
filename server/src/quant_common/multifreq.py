"""批203 · 多周期 bar 聚合器：1min → 5min/15min/30min/1h/4h。

正确性要点：高/低取 max/min（不是拼 5 根 1min 的 OHLC——那会丢高低价），
open=桶首 open、close=桶末 close、volume=桶内求和。与从 tick 直接聚合等价。
桶边界：A 股按交易分钟序号（09:30 开盘锚点，午休 13:00 续接），故 1h=09:30/10:30/13:00/14:00、
4h=全天一根；加密（session_anchor=None）按 UTC 自然分钟整除。ts 取桶内末根 1min bar 的 ts——
上游 1min bar 是分钟末标注（[10:00,10:01)→ts=10:01），因此该 ts 即周期结束时刻。
"""
from __future__ import annotations

from datetime import datetime, timedelta

# freq → 周期分钟数（与 bar 表 / _FREQ_BY_KIND 对齐）
PERIOD_MIN = {"5min": 5, "15min": 15, "30min": 30, "1H": 60, "4h": 240}
_BAR_FIELDS = ("open", "high", "low", "close", "volume")


def _ts_of(bar: dict) -> datetime:
    ts = bar.get("ts")
    if isinstance(ts, datetime):
        return ts
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


def _bucket_key(ts: datetime, period_min: int,
                session_anchor: int | None = None, pm_anchor: int = 780) -> int:
    """桶键 = 周期起点（分钟序号，整除 period）。

    session_anchor=None（加密 24×7）：当日 0 点起自然分钟整除。
    session_anchor=570（A 股 09:30）：交易分钟序号——早盘 09:30-11:30→0..119，
    午盘 13:00-15:00→120..239，午休无 bar。于是 1h 得 0/60/120/180 四根、
    4h(240) 得全天一根（早午盘同桶，不跨午休拼凑多余桶）。盘前/盘后/夜盘
    不在连续交易段，回退自然分钟整除（与加密同语义）。
    """
    m = ts.hour * 60 + ts.minute
    if session_anchor is None or m < session_anchor or m >= 1501:
        return m // period_min * period_min
    if m < 690:                     # 早盘 09:30-11:29
        seq = m - session_anchor
    elif m < pm_anchor:             # 午休 11:30-12:59（无 bar；防御性归 120）
        seq = 120
    else:                           # 午盘 13:00-15:00
        seq = 120 + m - pm_anchor
    return seq // period_min * period_min


class MultiFreqAggregator:
    """从 1min bar 聚合多周期 bar；每个 freq 独立维护当前桶。"""

    def __init__(self, freqs=("5min", "15min", "30min", "1H", "4h"),
                 session_anchor: int | None = None, pm_anchor: int = 780):
        self.freqs = tuple(freqs)
        self.session_anchor = session_anchor        # 570=A 股 09:30；None=加密 UTC
        self.pm_anchor = pm_anchor                  # 780=A 股 13:00 午盘续接
        self._buckets: dict[tuple, dict] = {}        # (symbol,freq) -> 当前桶
        self._cur_date = None
        self._day_end_bars: list[tuple[str, str, dict]] = []  # 跨日尾桶（待调用方取）

    def on_bar(self, bar: dict) -> dict[str, dict]:
        """喂一根 1min bar；返回 {freq: 已收盘 bar}（本根触发收盘的 freq）。"""
        ts = _ts_of(bar)
        # 1min bar 的 ts 是分钟末标注（[10:00,10:01)→ts=10:01）：分桶须按 bar
        # **开始分钟**（ts-1min），否则周期结束那根会被推到下一桶（每桶少一根）；
        # 桶内 ts 仍保留分钟末标注 = 该周期结束时刻。
        bar_start = ts - timedelta(minutes=1)
        d = bar_start.date()
        out: dict[str, dict] = {}
        if self._cur_date is None:
            self._cur_date = d
        elif d != self._cur_date:
            # 跨日：先把上一日所有未收盘尾桶收口入队（不丢弃），再 clear
            for (sym, freq), b in list(self._buckets.items()):
                self._day_end_bars.append((sym, freq, self._finalize(b, freq)))
            self._buckets.clear()
            self._cur_date = d
        for freq in self.freqs:
            period = PERIOD_MIN[freq]
            key = _bucket_key(bar_start, period, self.session_anchor, self.pm_anchor)
            sym = bar.get("symbol", "")
            bk = (sym, freq)
            b = self._buckets.get(bk)
            if b is None:
                self._buckets[bk] = self._new_bucket(bar, key, freq, sym)
                continue
            if b["key"] != key:
                out[freq] = self._finalize(b, freq)
                self._buckets[bk] = self._new_bucket(bar, key, freq, sym)
            else:
                self._update(b, bar)
        return out

    def pop_day_end(self) -> list[tuple[str, str, dict]]:
        """取走跨日尾桶（调用方每根 bar 后取一次并 dispatch）。"""
        out = self._day_end_bars
        self._day_end_bars = []
        return out

    def flush(self) -> list[tuple[str, str, dict]]:
        """强制收尾当前所有桶（收盘/停牌用）；返回 (symbol, freq, bar) 列表。"""
        out = [(sym, f, self._finalize(b, f)) for (sym, f), b in list(self._buckets.items())]
        self._buckets.clear()
        return out

    @staticmethod
    def _new_bucket(bar: dict, key: int, freq: str, symbol: str = "") -> dict:
        return {"key": key, "freq": freq, "symbol": symbol, "ts": bar.get("ts"),
                "open": float(bar.get("open") or 0), "high": float(bar.get("high") or 0),
                "low": float(bar.get("low") or 0), "close": float(bar.get("close") or 0),
                "volume": float(bar.get("volume") or 0), "n": 1}

    @staticmethod
    def _update(b: dict, bar: dict) -> None:
        b["high"] = max(b["high"], float(bar.get("high") or 0))
        b["low"] = min(b["low"], float(bar.get("low") or 0))
        b["close"] = float(bar.get("close") or 0)
        b["volume"] += float(bar.get("volume") or 0)
        b["ts"] = bar.get("ts")      # 上游 1min bar 分钟末标注 → 末根 ts = 周期结束时刻
        b["n"] += 1

    @staticmethod
    def _finalize(b: dict, freq: str) -> dict:
        return {"ts": b["ts"], "freq": freq, "symbol": b.get("symbol", ""),
                "open": b["open"], "high": b["high"], "low": b["low"],
                "close": b["close"], "volume": b["volume"]}
