"""批226：tick 双源拆分（tick_orderbook / tick_trade）——写入键、装载、Python on_tick 快照。"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest


class _FakeRedis:
    def __init__(self):
        self.lists: dict[str, list[str]] = {}
        self.kv: dict[str, str] = {}

    def lpush(self, key, val):
        self.lists.setdefault(key, []).insert(0, val)

    def ltrim(self, key, start, end):
        if key in self.lists:
            self.lists[key] = self.lists[key][start:end + 1]

    def lrange(self, key, start, end):
        return list(self.lists.get(key, [])[start:end + 1])

    def get(self, key):
        return self.kv.get(key)


def test_tick_event_payloads_split_fields():
    from src.md_hub.main import tick_event_payloads
    tick = SimpleNamespace(
        datetime="2026-01-02 09:30:01",
        last_price=10.2, volume=500,
        bid_volume_1=120, ask_volume_1=40,
        bid_price_1=10.19, ask_price_1=10.21,
    )
    ev = tick_event_payloads(tick)
    assert set(ev) == {"tick_orderbook", "tick_trade"}
    assert ev["tick_orderbook"]["bid_vol"] == 120
    assert ev["tick_orderbook"]["ask_vol"] == 40
    assert "last_price" not in ev["tick_orderbook"]
    assert ev["tick_trade"]["last_price"] == 10.2
    assert "bid_vol" not in ev["tick_trade"]


def test_write_tick_events_two_keys_bounded():
    from src.md_hub.main import write_tick_events
    r = _FakeRedis()
    tick = SimpleNamespace(datetime="2026-01-02 09:30:01", last_price=10.2,
                           volume=1, bid_volume_1=3, ask_volume_1=4,
                           bid_price_1=10.1, ask_price_1=10.3)
    write_tick_events(r, "md-xtp", "600000.XSHG", tick)
    assert set(r.lists) == {
        "tick:events:tick_orderbook:md-xtp:600000.XSHG",
        "tick:events:tick_trade:md-xtp:600000.XSHG",
    }
    assert json.loads(r.lists["tick:events:tick_trade:md-xtp:600000.XSHG"][0])["last_price"] == 10.2


def test_factor_store_loads_two_kinds_independently():
    from src.data_platform.factor_data import FactorDataStore
    r = _FakeRedis()
    r.lpush("tick:events:tick_orderbook:acct:SYM", json.dumps({"ts": "t1", "bid_vol": 100, "ask_vol": 50}))
    r.lpush("tick:events:tick_trade:acct:SYM", json.dumps({"ts": "t2", "last_price": 10.1, "volume": 20}))
    store = FactorDataStore()
    with patch("src.quant_common.redis_client.business_redis", return_value=r):
        store.load_tick_events("SYM", "acct", 10)
    assert store.tick_series("tick_orderbook", 10)[0]["bid_vol"] == 100
    assert "last_price" not in store.tick_series("tick_orderbook", 10)[0]
    assert store.tick_series("tick_trade", 10)[0]["last_price"] == 10.1
    assert "bid_vol" not in store.tick_series("tick_trade", 10)[0]


def test_factor_store_kinds_filter_and_unknown_source():
    from src.data_platform.factor_data import FactorDataStore
    r = _FakeRedis()
    r.lpush("tick:events:tick_orderbook:acct:SYM", json.dumps({"ts": "t1", "bid_vol": 100, "ask_vol": 50}))
    r.lpush("tick:events:tick_trade:acct:SYM", json.dumps({"ts": "t2", "last_price": 10.1, "volume": 20}))
    store = FactorDataStore()
    with patch("src.quant_common.redis_client.business_redis", return_value=r):
        store.load_tick_events("SYM", "acct", 10, kinds=("tick_orderbook",))
    assert store.tick_series("tick_orderbook", 10)
    assert store.tick_series("tick_trade", 10) == []
    with pytest.raises(ValueError):
        store.set_tick_events("tick_other", [])
    with pytest.raises(ValueError):
        store.tick_series("tick_other", 1)
    with pytest.raises(ValueError):
        store.load_tick_events("SYM", "acct", 10, kinds=("tick_other",))


def test_latest_tick_snapshot_maps_on_tick_fields():
    from src.strategy_runner.tick_dispatch import _load_latest_tick
    r = _FakeRedis()
    r.kv["hub:latest_tick:md-xtp:600000.XSHG"] = json.dumps({
        "ts": "2026-01-02 09:30:02", "last": 10.2, "volume": 300,
        "bid_v": [120, 1, 2, 3, 4], "ask_v": [40, 1, 2, 3, 4],
    })
    with patch("src.quant_common.redis_client.business_redis", return_value=r):
        tick = _load_latest_tick("md-xtp", "600000.XSHG")
    assert tick["last_price"] == 10.2
    assert tick["bid_vol"] == 120
    assert tick["ask_vol"] == 40
    assert tick["ts"] == "2026-01-02 09:30:02"


def test_latest_tick_pub_fallback_checks_account():
    from src.strategy_runner.tick_dispatch import _load_latest_tick
    r = _FakeRedis()
    r.kv["hub:latest_tick:pub:600000.XSHG"] = json.dumps({
        "ts": "2026-01-02 09:30:02", "last": 10.2, "bid_v": [1], "ask_v": [2],
        "account_id": "md-other",
    })
    with patch("src.quant_common.redis_client.business_redis", return_value=r):
        assert _load_latest_tick("md-xtp", "600000.XSHG") is None
    r.kv["hub:latest_tick:pub:600000.XSHG"] = json.dumps({
        "ts": "2026-01-02 09:30:02", "last": 10.2, "bid_v": [1], "ask_v": [2],
        "account_id": "md-xtp",
    })
    with patch("src.quant_common.redis_client.business_redis", return_value=r):
        assert _load_latest_tick("md-xtp", "600000.XSHG")["last_price"] == 10.2
