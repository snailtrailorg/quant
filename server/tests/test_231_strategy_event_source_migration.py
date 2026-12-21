"""批229：迁移 0231 strategy trigger_on / factors[].source / snapshot / backtest_verified。"""
import importlib.util
from pathlib import Path

import pytest

from src.data_platform.db import get_conn
from src.strategy_framework.factor import load_factors_from_db


def _mod():
    p = Path(__file__).resolve().parents[1] / "migrations/versions/0231_strategy_trigger_on_and_sources.py"
    spec = importlib.util.spec_from_file_location("_m231", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_derive_slot_sources_and_errors():
    m = _mod()
    finput = {"f_bar": "bar", "f_ob": "tick_orderbook", "f_tr": "tick_trade"}
    factors, sources, errs = m._migrate_factors(
        [{"name": "f_bar", "weight": 1}, {"name": "f_ob", "weight": 1},
         {"name": "f_tr", "weight": 1}],
        [], "bar_minute", finput)
    assert not errs
    assert [f["source"] for f in factors] == ["bar_1min", "tick_orderbook", "tick_trade"]
    assert sources == {"bar_1min", "tick_orderbook", "tick_trade"}
    # 多频 + 缺 source => fail-closed
    _, _, errs2 = m._migrate_factors([{"name": "f_bar", "weight": 1}],
                                     ["bar_5min", "bar_15min"], "bar_minute", finput)
    assert any("ambiguous_multifreq" in e for e in errs2)
    # 未知因子 => unmapped
    _, _, errs3 = m._migrate_factors([{"name": "missing", "weight": 1}], [], "bar_minute", finput)
    assert any("unmapped" in e for e in errs3)
    # tick 因子异源显式 source => mismatch
    _, _, errs4 = m._migrate_factors([{"name": "f_ob", "source": "tick_trade", "weight": 1}],
                                     [], "bar_minute", finput)
    assert any("source_mismatch" in e for e in errs4)


def test_db_preset_combo_trend_confirm_trigger_and_sources():
    load_factors_from_db()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT factors, trigger_on, backtest_verified FROM strategy_config "
            "WHERE id='preset_combo_trend_confirm'").fetchone()
    import json
    factors = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    assert {f["source"] for f in factors} == {"bar_1min", "bar_daily"}
    assert row[1] == "bar_1min"
    assert row[2] is False


def test_db_single_source_combo_trigger_null_and_verified_reset():
    with get_conn() as conn:
        row = conn.execute(
            "SELECT factors, trigger_on, backtest_verified FROM strategy_config "
            "WHERE id='preset_combo_ma_dev'").fetchone()
    import json
    factors = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    assert factors[0]["source"] == "bar_1min"
    assert row[1] is None
    assert row[2] is False


def test_db_readonly_trigger_protects_trigger_on():
    with get_conn() as conn:
        with pytest.raises(Exception) as ei:
            conn.execute("UPDATE strategy_config SET trigger_on='bar_5min' "
                         "WHERE id='preset_combo_trend_confirm'")
        assert "read-only" in str(ei.value)
        conn.rollback()
    with get_conn() as conn:
        conn.execute("SET LOCAL quant.allow_template_write='on'")
        conn.execute("UPDATE strategy_config SET trigger_on=trigger_on "
                     "WHERE id='preset_combo_trend_confirm'")
        conn.commit()


def test_db_python_strategy_trigger_null():
    with get_conn() as conn:
        row = conn.execute(
            "SELECT trigger_on FROM strategy_config WHERE id='preset_py_cb_double_low'").fetchone()
    assert row[0] is None
