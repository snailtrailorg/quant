"""批223：FactorDef 严格单源契约 input/window 校验。"""
import pytest

from src.strategy_framework.factor import (
    FACTOR_INPUTS, list_factors, load_factors_from_db, register_custom_factor,
    resolve_factor_contract,
)


def test_contract_bar_factor_window_derived_and_checked():
    inp, win = resolve_factor_contract(
        "bar_factor",
        "def compute(ctx):\n    return ctx.series(ctx.drive_freq, 20)[-1].get('close', 0)\n",
    )
    assert (inp, win) == ("bar", 20)
    with pytest.raises(ValueError, match="FACTOR_WINDOW_INVALID"):
        resolve_factor_contract(
            "bar_factor",
            "def compute(ctx):\n    return ctx.series(ctx.drive_freq, 20)[-1].get('close', 0)\n",
            window=10,
        )
    with pytest.raises(ValueError, match="FACTOR_WINDOW_INVALID"):
        resolve_factor_contract("bar_factor", "def compute(ctx):\n    return ctx.close\n")


def test_contract_rejects_cross_source_and_data_facade():
    code_cross = "def compute(ctx):\n    return ctx.series('bar_daily', 20)[-1].get('close', 0)\n"
    with pytest.raises(ValueError, match="FACTOR_SOURCE_VIOLATION"):
        resolve_factor_contract("bar_factor", code_cross, window=20)
    code_data = "def compute(ctx):\n    return ctx.data.get('bar_daily', window=1)\n"
    with pytest.raises(ValueError, match="FACTOR_SOURCE_VIOLATION"):
        resolve_factor_contract("bar_factor", code_data, window=20)
    code_calc_under = "def compute(ctx):\n    return ctx.calc.zscore('close', 20, scope='underlying')\n"
    with pytest.raises(ValueError, match="FACTOR_SOURCE_VIOLATION"):
        resolve_factor_contract("bar_factor", code_calc_under, window=20)


def test_contract_tick_source_fixed_and_checked():
    inp, win = resolve_factor_contract(
        "tick_factor",
        "def compute(ctx):\n    return ctx.tick_stat('tick_orderbook', 10, 'obi')\n",
    )
    assert (inp, win) == ("tick_orderbook", 10)
    with pytest.raises(ValueError, match="FACTOR_SOURCE_VIOLATION"):
        resolve_factor_contract(
            "tick_factor",
            "def compute(ctx):\n    return ctx.tick_series('tick_trade', 10)[0]\n",
            input="tick_orderbook", window=10,
        )
    with pytest.raises(ValueError, match="FACTOR_SOURCE_REQUIRED"):
        resolve_factor_contract("tick_factor", "def compute(ctx):\n    return ctx.close\n", window=10)


def test_contract_dsl_input_and_window():
    assert resolve_factor_contract("dsl", "close / mean(close, 20) - 1") == ("bar", 20)
    with pytest.raises(ValueError, match="FACTOR_SOURCE_INVALID"):
        resolve_factor_contract("dsl", "close / mean(close, 20) - 1", input="tick_orderbook")


def test_preset_rows_use_input_window_only():
    load_factors_from_db()
    entries = [f for f in list_factors() if f.get("read_only")]
    assert entries
    for f in entries:
        assert f["input"] in FACTOR_INPUTS
        assert isinstance(f["window"], int) and f["window"] > 0
        assert "needs" not in f


def test_register_rejects_unknown_input_before_db():
    with pytest.raises(ValueError, match="FACTOR_SOURCE_INVALID"):
        register_custom_factor("__b223_bad", "def compute(ctx):\n    return ctx.close\n",
                               input="tick_orderbook", window=20)
    with pytest.raises(ValueError, match="FACTOR_WINDOW_INVALID"):
        register_custom_factor("__b223_bad2", "def compute(ctx):\n    return ctx.close\n",
                               input="bar", window=0)
