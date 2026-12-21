"""预置因子库（单源 input/window）：存在性/类型/编译/数值 端到端验证。"""
import math

import pytest

from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import (
    DSLFactor, _make_factor_class, build_bar_ctx,
    get_factor, list_factors, load_factors_from_db,
)

# identifier → type
EXPECTED = {
    "preset_ma_dev": "dsl",
    "preset_rsi": "dsl",
    "preset_volume_ratio": "dsl",
    "preset_range_position": "dsl",
    "preset_normalized_volatility": "dsl",
    "preset_zscore_ma_dev": "bar_factor",
    "preset_dynamic_rsi": "bar_factor",
    "preset_price_volume_corr": "bar_factor",
    "preset_daily_ma_dev": "bar_factor",
    "preset_order_book_imbalance": "tick_factor",
    "preset_mean_obi": "tick_factor",
    "preset_obi_volatility": "tick_factor",
    "preset_order_flow_imbalance": "tick_factor",
    "preset_tick_price_momentum": "tick_factor",
}


@pytest.fixture(scope="module", autouse=True)
def _load():
    load_factors_from_db()


def test_list_factors_presets_first():
    items = list_factors()
    flags = [bool(x.get("read_only")) for x in items]
    assert flags == sorted(flags, reverse=True)
    assert items and items[0]["read_only"] is True


def _fake_ctx():
    bars = []
    for i in range(120):
        c = 100 + 8 * math.sin(i / 6) + i * 0.05
        bars.append(dict(ts=f"2026-01-{i // 24 + 1:02d}", close=c, high=c * 1.02,
                         low=c * 0.98, open=c, volume=1000 + 200 * math.sin(i / 4)))
    store = FactorDataStore(own_daily=bars, bar_ts=bars[-1]["ts"])
    store.set_tick_events("tick_orderbook", [
        dict(ts=str(i), last_price=100, bid_vol=100 + i % 50, ask_vol=90 + i % 30)
        for i in range(200)])
    store.set_tick_events("tick_trade", [
        dict(ts=str(i), last_price=100 + math.sin(i / 10) * 2, volume=10 + i % 7,
             side=("B" if i % 3 else "S")) for i in range(300)])
    return build_bar_ctx(bars[-1], bars[:-1], drive_freq="bar_minute", data=store)


@pytest.mark.parametrize("ident", list(EXPECTED))
def test_preset_factor_shape(ident):
    entry = get_factor(ident)
    assert entry is not None, f"预置因子 {ident} 未注册"
    ftype = EXPECTED[ident]
    assert entry["type"] == ftype
    assert "domain" not in entry
    assert entry["read_only"] is True
    assert entry["template_key"] == f"builtin.{ident}"
    assert isinstance(entry["name"], dict) and entry["name"].get("zh")
    assert entry.get("input") in ("bar", "tick_orderbook", "tick_trade")
    assert isinstance(entry.get("window"), int) and entry["window"] > 0
    assert "needs" not in entry
    if ftype == "dsl":
        assert entry["input"] == "bar"
        assert entry["params"] == {"expr": entry["code"]}
        DSLFactor(ident, entry["code"])
    else:
        _make_factor_class(ident, entry["code"], entry.get("params") or {})()
    if ftype == "tick_factor":
        expected_input = "tick_trade" if ident == "preset_tick_price_momentum" else "tick_orderbook"
        assert entry["input"] == expected_input
        assert entry["window"] == 100
    if ident == "preset_ma_dev":
        assert entry["window"] == 20
    if ident == "preset_price_volume_corr":
        assert entry["window"] == 20


@pytest.mark.parametrize("ident", list(EXPECTED))
def test_preset_factor_computes(ident):
    entry = get_factor(ident)
    if entry["type"] == "dsl":
        inst = DSLFactor(ident, entry["code"])
    else:
        inst = _make_factor_class(ident, entry["code"], entry.get("params") or {})()
    value = inst.compute(_fake_ctx())
    assert value is not None, f"{ident} 返回 None"
    assert math.isfinite(float(value)), f"{ident} 返回非有限值 {value}"
