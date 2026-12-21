"""批227：bar_daily 收盘事件供给（聚合/事件/历史派生/发布/md_hub 钩子）。"""
from datetime import datetime, timezone, timedelta
import json

from src.data_platform import daily_events as de


def _bar(ts, o, h, l, c, v=100.0, sym="600000.XSHG", amt=1000.0):
    return {"symbol": sym, "ts": ts, "open": o, "high": h, "low": l, "close": c,
            "volume": v, "amount": amt}


def test_day_key_market_timezone_and_anchor():
    # 2026-01-02 15:00 上海 = 07:00 UTC
    ts_utc = datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc).isoformat()
    assert de.day_key(ts_utc, "astock") == "2026-01-02"
    assert de.day_key("2026-01-02T16:30:00+08:00", "astock") == "2026-01-02"
    assert de.day_key("2026-01-02T23:59:00+00:00", "crypto") == "2026-01-02"
    assert de.day_key("2026-01-03T00:01:00+00:00", "crypto") == "2026-01-03"
    assert de.day_key("bad-ts", "astock") is None


def test_accumulator_aggregates_and_emits_on_day_flip():
    acc = de.DailyBarAccumulator("astock", "md-xtp", "md-xtp")
    assert acc.on_bar(_bar("2026-01-02T09:31:00+08:00", 10, 11, 9, 10.5, 100)) == []
    assert acc.on_bar(_bar("2026-01-02T14:59:00+08:00", 10.5, 12, 10, 11.5, 200)) == []
    evs = acc.on_bar(_bar("2026-01-05T09:31:00+08:00", 11.8, 12, 11.5, 12, 50))
    assert len(evs) == 1
    e = evs[0]
    assert e["source"] == "bar_daily" and e["symbol"] == "600000.XSHG"
    assert e["day"] == "2026-01-02"
    assert e["ts"] == "2026-01-02T15:00:00+08:00"
    assert (e["open"], e["high"], e["low"], e["close"], e["volume"], e["amount"]) == (
        10.0, 12.0, 9.0, 11.5, 300.0, 2000.0)
    assert e["account_id"] == "md-xtp" and e["md_code"] == "md-xtp"


def test_flush_emits_current_day_once():
    acc = de.DailyBarAccumulator("crypto", "md-binance", "md-binance")
    acc.on_bar(_bar("2026-01-02T23:00:00+00:00", 100, 110, 90, 105, 1, sym="BTCUSDT.BINANCE"))
    evs = acc.flush()
    assert len(evs) == 1 and evs[0]["day"] == "2026-01-02"
    assert evs[0]["ts"] == "2026-01-02T00:00:00+00:00"
    assert acc.flush() == []


def test_history_derives_daily_without_intraday_lookahead():
    bars = [
        _bar("2026-01-02T09:31:00+08:00", 10, 11, 9, 10.5, 100),
        _bar("2026-01-02T14:59:00+08:00", 10.5, 12, 10, 11.5, 200),
        _bar("2026-01-05T09:31:00+08:00", 11.8, 12, 11.5, 12, 50),
        _bar("2026-01-05T14:59:00+08:00", 12, 13, 11, 12.5, 60),
    ]
    evs = de.daily_events_from_history(bars, symbol="600000.XSHG", market="astock")
    assert [e["day"] for e in evs] == ["2026-01-02", "2026-01-05"]
    assert evs[0]["ts"].endswith("15:00:00+08:00")
    assert evs[0]["close"] == 11.5 and evs[1]["close"] == 12.5
    assert all(e["source"] == "bar_daily" for e in evs)


def test_history_daily_bar_rows_passthrough():
    rows = [{"ts": "2026-01-02T00:00:00+00:00", "open": 1, "high": 2, "low": 0.5, "close": 1.5,
             "volume": 10, "amount": 20}]
    evs = de.daily_events_from_history(rows, symbol="BTCUSDT.BINANCE", market="crypto", freq="1D")
    assert len(evs) == 1 and evs[0]["source"] == "bar_daily" and evs[0]["close"] == 1.5


class _FakeRedis:
    def __init__(self): self.calls = []
    def xadd(self, key, fields, **kw):
        self.calls.append((key, fields, kw))
        return "1-0"


def test_publish_daily_event_stream_contract():
    r = _FakeRedis()
    ev = de.build_daily_close_event("600000.XSHG", "astock", "md-xtp", "md-xtp",
                                    {"open": 1, "high": 2, "low": 1, "close": 2, "volume": 3},
                                    "2026-01-02")
    sid = de.publish_daily_event(r, "md-xtp", ev)
    assert sid == "1-0"
    key, fields, kw = r.calls[0]
    assert key == "hub:daily:md-xtp:600000.XSHG"
    parsed = json.loads(fields["event"])
    assert parsed["source"] == "bar_daily" and parsed["day"] == "2026-01-02"
