"""预置因子库 15 因子（文档 06-a）：存在性/类型/编译/数值/needs 端到端验证。"""
import math

import pytest

from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import (
    DSLFactor, _make_factor_class, _series_needs, build_bar_ctx,
    get_factor, load_factors_from_db,
)

# identifier → (type, domain)
EXPECTED = {
    "preset_ma_dev": ("dsl", "trend"),
    "preset_rsi": ("dsl", "meanrev"),
    "preset_volume_ratio": ("dsl", "volume"),
    "preset_range_position": ("dsl", "meanrev"),
    "preset_normalized_volatility": ("dsl", "volatility"),
    "preset_zscore_ma_dev": ("bar_factor", "trend"),
    "preset_dynamic_rsi": ("bar_factor", "meanrev"),
    "preset_price_volume_corr": ("bar_factor", "volume"),
    "preset_cross_daily_ma_dev": ("bar_factor", "trend"),
    "preset_order_book_imbalance": ("tick_factor", "microstructure"),
    "preset_mean_obi": ("tick_factor", "microstructure"),
    "preset_obi_volatility": ("tick_factor", "microstructure"),
    "preset_order_flow_imbalance": ("tick_factor", "microstructure"),
    "preset_tick_price_momentum": ("tick_factor", "microstructure"),
}


@pytest.fixture(scope="module", autouse=True)
def _load():
    load_factors_from_db()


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
    ftype, domain = EXPECTED[ident]
    assert entry["type"] == ftype
    assert entry["domain"] == domain
    assert entry["read_only"] is True
    assert entry["template_key"] == f"builtin.{ident}"
    assert isinstance(entry["name"], dict) and entry["name"].get("zh")
    if ftype == "dsl":
        assert entry["params"] == {"expr": entry["code"]}
        DSLFactor(ident, entry["code"])
    else:
        _make_factor_class(ident, entry["code"], entry.get("params") or {})()
    # series/calc 窗口须写进 needs
    declared = entry.get("needs") or {}
    for kind, window in _series_needs(entry["code"]).items():
        assert declared.get(kind, 0) >= window, f"{ident} needs 缺 {kind}:{window}"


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
