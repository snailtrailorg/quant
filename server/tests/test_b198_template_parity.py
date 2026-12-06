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
                      open=last["close"], volume=last["volume"], history=history,
                      symbol="600000.XSHG")


# ma_dev/rsi/volume_ratio 已按文档合并为 DSL 模板（0208），不再与旧 python 参考类 parity。
# 未变更的 funding_rate 仍与旧实现逐值对照。
@pytest.mark.parametrize("name,ref_cls", [
    ("funding_rate", FundingRateFactor),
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


def test_merged_templates_are_dsl():
    """0208 合并的 3 个同名因子：DSL 类型 + 表达式 + needs 一致。"""
    expected = {
        "ma_dev": "close / mean(close, 20) - 1",
        "rsi": "rsi(close, 14)",
        "volume_ratio": "volume / (avevol(volume, 20) + 0.0001)",
    }
    for name, expr in expected.items():
        entry = get_factor(name)
        assert entry["type"] == "dsl"
        assert entry["code"] == expr
        assert entry["params"] == {"expr": expr}
        assert entry["read_only"] is True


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
