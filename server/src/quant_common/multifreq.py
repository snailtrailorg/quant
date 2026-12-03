"""批203 · 多周期 bar 聚合器：1min → 5min/15min/30min/1h/4h。

正确性要点：高/低取 max/min（不是拼 5 根 1min 的 OHLC——那会丢高低价），
open=桶首 open、close=桶末 close、volume=桶内求和。与从 tick 直接聚合等价。
周期边界按 bar ts 自然分钟整除，午休/夜盘 ts 跳变自然 finalize（不跨时段拼桶）。
"""
from __future__ import annotations

from datetime import datetime

# freq → 周期分钟数（与 bar 表 / _FREQ_BY_KIND 对齐）
PERIOD_MIN = {"5min": 5, "15min": 15, "30min": 30, "1H": 60, "4h": 240}
_BAR_FIELDS = ("open", "high", "low", "close", "volume")


def _ts_of(bar: dict) -> datetime:
    ts = bar.get("ts")
    if isinstance(ts, datetime):
        return ts
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


def _bucket_key(ts: datetime, period_min: int) -> int:
    """桶起点分钟（当日 0 点起算，整除 period）。"""
    return (ts.hour * 60 + ts.minute) // period_min * period_min


class MultiFreqAggregator:
    """从 1min bar 聚合多周期 bar；每个 freq 独立维护当前桶。"""

    def __init__(self, freqs=("5min", "15min", "30min", "1H", "4h")):
        self.freqs = tuple(freqs)
        self._buckets: dict[tuple, dict] = {}        # (symbol,freq) -> 当前桶
        self._cur_date = None
        self._day_end_bars: list[tuple[str, str, dict]] = []  # 跨日尾桶（待调用方取）

    def on_bar(self, bar: dict) -> dict[str, dict]:
        """喂一根 1min bar；返回 {freq: 已收盘 bar}（本根触发收盘的 freq）。"""
        ts = _ts_of(bar)
        d = ts.date()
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
            key = _bucket_key(ts, period)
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
        b["ts"] = bar.get("ts")      # ts=周期结束时刻
        b["n"] += 1

    @staticmethod
    def _finalize(b: dict, freq: str) -> dict:
        return {"ts": b["ts"], "freq": freq, "symbol": b.get("symbol", ""),
                "open": b["open"], "high": b["high"], "low": b["low"],
                "close": b["close"], "volume": b["volume"]}
