"""批198 · 四个预置因子迁移 parity 与守门。

真源：迁移 0198 的 seed code；源码参考类不注册，仅在此对照。
"""
import pytest

from src.strategy_framework.factor import (
    BarContext, FundingRateFactor, MADevFactor, RSIFactor, VolumeRatioFactor,
    _check_ast_blacklist, get_factor, load_factors_from_db, verify_factor_templates,
)


@pytest.fixture(scope="module", autouse=True)
def _load_templates():
    load_factors_from_db()


def _ctx():
    history = [{"close": 100.0 + i * 0.5, "volume": 1000 + i * 10} for i in range(60)]
    last = history[-1]
    return BarContext(close=last["close"], high=last["close"], low=last["close"],
                      open_=last["close"], volume=last["volume"], history=history,
                      symbol="600000.XSHG")


@pytest.mark.parametrize("name,ref_cls", [
    ("ma_dev", MADevFactor), ("rsi", RSIFactor),
    ("volume_ratio", VolumeRatioFactor), ("funding_rate", FundingRateFactor),
])
def test_template_matches_legacy_reference(name, ref_cls):
    entry = get_factor(name)
    assert entry is not None and entry["read_only"] is True
    assert entry["template_key"] == f"builtin.{name}"
    assert _check_ast_blacklist(entry["code"]) is None
    ref = ref_cls()
    ref.params = entry["params"]
    templated = entry["cls"]()
    templated.params = entry["params"]
    assert templated.compute(_ctx()) == pytest.approx(ref.compute(_ctx()), abs=1e-9)


def test_funding_rate_template_is_honest_placeholder():
    entry = get_factor("funding_rate")
    f = entry["cls"]()
    f.params = entry["params"]
    assert f.compute(_ctx()) == 0.0
    assert "占位" in entry["description"]


def test_gate_all_five_templates_present():
    assert verify_factor_templates(strict=False) == []


def test_dsl_not_selectable():
    assert get_factor("dsl").get("selectable") is False
