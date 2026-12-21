"""预置策略库（批221）：seed 形状/校验/运行冒烟/只读 API 与 DB trigger。"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform.db import get_conn
from src.strategy_framework.factor import (
    _enforce_calc_needs, _enforce_series_needs, get_factor, load_factors_from_db,
    validate_supplied_needs,
)
from src.strategy_framework.strategy import (
    _check_ast_blacklist, validate_parameter_defs,
)

PRESET_IDS = {
    "preset_combo_ma_dev",
    "preset_combo_trend_confirm",
    "preset_py_dual_ma",
    "preset_py_breakout_trail",
    "preset_py_daily_filter",
    "preset_py_mtf_resonance",
    "preset_py_factor_signal",
    "preset_py_tick_obi",
    "preset_py_cb_double_low",
    "preset_py_crypto_dual_ma",
}


@pytest.fixture(scope="module", autouse=True)
def _load_factors():
    load_factors_from_db()


def _preset_rows():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name, description, type, adapter, factors, aggregator, params, "
            "drive_freq, freqs, subscribes_tick, factor_ids, template_key, read_only, derived_from "
            "FROM strategy_config WHERE template_key LIKE 'builtin.strategy.%' ORDER BY id"
        ).fetchall()
    return rows


def _decode(v, default):
    if v is None:
        return default
    return json.loads(v) if isinstance(v, str) else v


def test_preset_rows_shape():
    rows = _preset_rows()
    assert {r[0] for r in rows} == PRESET_IDS
    for r in rows:
        sid, name, desc, typ, adapter, factors, agg, params, df, freqs, tick, fnames, tkey, ro, derived = r
        assert ro is True, sid
        assert tkey.startswith("builtin.strategy."), tkey
        assert sid.startswith("preset_"), sid
        assert name and desc, sid
        assert derived is None, sid
        p = _decode(params, {})
        assert typ in ("combo", "python"), (sid, typ)
        assert "mode" not in p, (sid, set(p))
        if typ == "python":
            code = p.get("python_code", "")
            assert _check_ast_blacklist(code) is None, sid
            compile(code, "<preset>", "exec")
            assert validate_parameter_defs(p.get("parameter_defs") or []) is None, sid
            needs = p.get("needs") or {}
            validate_supplied_needs(needs)
            _enforce_series_needs(code, needs)
            _enforce_calc_needs(code, needs)
            # 预置 params 只放固定键，不放运行参数值与写法模式（参数值由 parameter_defs 默认值驱动）
            assert set(p) <= {"python_code", "parameter_defs", "needs"}, (sid, set(p))
            assert _decode(factors, []) == []
            called = [nm for nm in ("preset_zscore_ma_dev",)
                      if f"ctx.get_factor(\"{nm}\")" in code]
            assert (fnames or "") == ", ".join(called), (sid, fnames)
        else:
            fl = _decode(factors, [])
            assert fl, sid
            for fc in fl:
                ent = get_factor(fc["name"])
                assert ent is not None and ent.get("read_only") is True, (sid, fc)
                assert ent.get("input") in ("bar", "tick_orderbook", "tick_trade")
                assert isinstance(ent.get("window"), int) and ent["window"] > 0
            expected = ", ".join(fc["name"] for fc in fl)
            assert fnames == expected, (sid, fnames, expected)
    by_id = {r[0]: r for r in rows}
    assert by_id["preset_py_tick_obi"][10] is True
    assert "tick_orderbook" in _decode(by_id["preset_py_tick_obi"][7], {}).get("needs", {})
    assert _decode(by_id["preset_py_mtf_resonance"][9], []) == ["bar_5min", "bar_15min"]
    assert by_id["preset_py_cb_double_low"][3] == "python"
    assert by_id["preset_combo_ma_dev"][3] == "combo"
    assert by_id["preset_py_crypto_dual_ma"][4] == "binance_perp"


def test_preset_trigger_guards_and_runtime_updates_allowed():
    with get_conn() as conn:
        with pytest.raises(Exception) as ei:
            conn.execute("UPDATE strategy_config SET name='hacked' WHERE id='preset_combo_ma_dev'")
        assert "read-only" in str(ei.value)
        conn.rollback()
    with get_conn() as conn:
        with pytest.raises(Exception):
            conn.execute("UPDATE strategy_config SET id='hacked_id' WHERE id='preset_combo_ma_dev'")
        conn.rollback()
    with get_conn() as conn:
        with pytest.raises(Exception):
            conn.execute("UPDATE strategy_config SET template_key='builtin.other' WHERE id='preset_combo_ma_dev'")
        conn.rollback()
    with get_conn() as conn:
        with pytest.raises(Exception) as ed:
            conn.execute("DELETE FROM strategy_config WHERE id='preset_combo_ma_dev'")
        assert "read-only" in str(ed.value)
        conn.rollback()
    with get_conn() as conn:
        # 运行态字段（回测缓存/验证/启停）必须放行
        conn.execute("UPDATE strategy_config SET enabled=enabled, backtest_verified=backtest_verified, "
                     "last_backtest_at=last_backtest_at, updated_at=now() WHERE id='preset_combo_ma_dev'")
        conn.commit()


def test_list_and_readonly_api():
    from src.web_api.errors import ApiError
    from src.web_api.models import StrategyConfig
    from src.web_api.routes import strategy as S

    arr = S.list_strategies({"username": "test"})
    row = next(x for x in arr if x["id"] == "preset_combo_ma_dev")
    assert row["read_only"] is True
    assert row["template_key"] == "builtin.strategy.combo_ma_dev"
    assert row["derived_from"] == ""

    def _req(sid, derived=""):
        return StrategyConfig(
            id=sid, name="t", description="", type="python", symbol="", adapter="xtp",
            enabled=True, factors=[], aggregator={}, risk={},
            params={"python_code": "def on_bar(ctx):\n    return ctx.hold()",
                    "parameter_defs": []},
            drive_freq="bar_minute", freqs=[], subscribes_tick=False, derived_from=derived)

    bad = _req("preset_combo_ma_dev")
    bad.params = {"python_code": "import os\ndef on_bar(ctx):\n    return ctx.hold()",
                  "parameter_defs": []}
    with patch.object(S, "audit_log"):
        with pytest.raises(ApiError) as ei:
            S.create_strategy(bad, {"username": "test"})
        assert ei.value.status_code == 409 and ei.value.code == "STRATEGY_READONLY"

        with pytest.raises(ApiError) as ei2:
            S.update_strategy("preset_combo_ma_dev", bad, {"username": "test"})
        assert ei2.value.status_code == 403 and ei2.value.code == "STRATEGY_READONLY"

        with pytest.raises(ApiError) as ei3:
            S.delete_strategy_api("preset_combo_ma_dev", {"username": "test"})
        assert ei3.value.status_code == 403 and ei3.value.code == "STRATEGY_READONLY"

    # 复制为普通策略（derived_from 记录来源），再清理
    tid = "test_preset_copy_tmp"
    with get_conn() as conn:
        conn.execute("DELETE FROM strategy_config WHERE id=%s", (tid,))
        conn.commit()
    try:
        with patch.object(S, "audit_log"):
            S.create_strategy(_req(tid, derived="builtin.strategy.combo_ma_dev"), {"username": "test"})
        with get_conn() as conn:
            r = conn.execute("SELECT read_only, template_key, derived_from FROM strategy_config WHERE id=%s",
                             (tid,)).fetchone()
        assert r == (False, None, "builtin.strategy.combo_ma_dev")
        with patch.object(S, "audit_log"):
            with pytest.raises(ApiError) as ei4:
                S.create_strategy(_req(tid), {"username": "test"})
            assert ei4.value.status_code == 409 and ei4.value.code == "STRATEGY_ID_EXISTS"
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM strategy_config WHERE id=%s", (tid,))
            conn.commit()


def test_list_presets_first_and_strategy_id_type_validation():
    from src.web_api.errors import ApiError
    from src.web_api.models import StrategyConfig
    from src.web_api.routes import strategy as S

    arr = S.list_strategies({"username": "test"})
    flags = [bool(x["read_only"]) for x in arr]
    assert flags == sorted(flags, reverse=True)

    base = dict(name="t", description="", symbol="", adapter="xtp", factors=[], aggregator={}, params={})
    with pytest.raises(ApiError) as e1:
        S.create_strategy(StrategyConfig(id="in valid!", type="combo", **base), {"username": "test"})
    assert e1.value.code == "STRATEGY_ID_INVALID"
    with pytest.raises(ApiError) as e2:
        S.create_strategy(StrategyConfig(id="valid_id_1", type="astock_analysis", **base), {"username": "test"})
    assert e2.value.code == "STRATEGY_TYPE_INVALID"


def test_python_series_needs_validation():
    from src.web_api.errors import ApiError
    from src.web_api.routes.strategy import _validate_python_strategy
    code = "def on_bar(ctx):\n    rows = ctx.series('bar_daily', 20)\n    return ctx.hold()\n"
    with pytest.raises(ApiError) as ei:
        _validate_python_strategy(code, {"needs": {}})
    assert ei.value.status_code == 400 and ei.value.code == "STRATEGY_NEEDS_MISMATCH"
    _validate_python_strategy(code, {"needs": {"bar_daily": 20}})

    fcode = "def on_bar(ctx):\n    v = ctx.get_factor('preset_zscore_ma_dev')\n    return ctx.hold()\n"
    with pytest.raises(ApiError) as eif:
        _validate_python_strategy(fcode, {"needs": {}})
    assert eif.value.status_code == 400 and eif.value.code == "STRATEGY_NEEDS_MISMATCH"
    assert "FACTOR_NEEDS_MISMATCH" in str(eif.value.detail)
    _validate_python_strategy(fcode, {"needs": {"bar_minute": 20}})


def test_python_factor_ids_auto_generated_on_save():
    from src.web_api.models import StrategyConfig
    from src.web_api.routes import strategy as S
    from src.web_api.routes.strategy import _build_factor_ids, _extract_python_factor_ids
    code = ("def on_bar(ctx):\n"
            "    a = ctx.get_factor('preset_zscore_ma_dev')\n"
            "    b = ctx.get_factor('preset_ma_dev', n=20)\n"
            "    return ctx.hold()\n")
    assert _extract_python_factor_ids(code) == ["preset_zscore_ma_dev", "preset_ma_dev"]
    assert _build_factor_ids([], code) == "preset_zscore_ma_dev, preset_ma_dev"

    tid = "test_py_factor_names_tmp"
    with get_conn() as conn:
        conn.execute("DELETE FROM strategy_config WHERE id=%s", (tid,))
        conn.commit()
    try:
        req = StrategyConfig(
            id=tid, name="py factor names", type="python", symbol="",
            adapter="xtp", factors=[], aggregator={},
            params={"python_code": code,
                    "needs": {"bar_minute": 20}},
        )
        with patch.object(S, "audit_log"):
            S.create_strategy(req, {"username": "test"})
        with get_conn() as conn:
            raw = conn.execute("SELECT factor_ids FROM strategy_config WHERE id=%s", (tid,)).fetchone()[0]
        assert raw == "preset_zscore_ma_dev, preset_ma_dev"
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM strategy_config WHERE id=%s", (tid,))
            conn.commit()


def test_migration_seed_never_overwrites_user_rows():
    import pathlib
    src = pathlib.Path("migrations/versions/0224_preset_strategies.py").read_text()
    assert "refusing to overwrite" in src
    assert 'row[0] == vals["template_key"]' in src
    assert "template_key NOT NULL" in src or "WHERE template_key IS NOT NULL" in src


def _cfg_from_preset(sid, symbol="600000.XSHG"):
    rows = {r[0]: r for r in _preset_rows()}
    r = rows[sid]
    from src.strategy_framework.strategy import StrategyConfig
    return StrategyConfig(
        id=r[0], name=r[1], type=r[3], symbol=symbol, adapter=r[4],
        factors=_decode(r[5], []), aggregator=_decode(r[6], {}), params=_decode(r[7], {}),
        drive_freq=r[8], freqs=_decode(r[9], []), subscribes_tick=bool(r[10]),
        execution_rules={"volume_type": "SHARES", "volume": 100, "volume_pct": 10,
                         "price_type": "LIMIT", "order_validity": "DAY"})


def _bars(n=40, base=10.0, rising=True):
    out = []
    for i in range(n):
        c = base + i * 0.1 if rising else base - i * 0.1
        out.append({"ts": f"2026-01-{i // 24 + 1:02d}", "open": c, "high": c * 1.02,
                    "low": c * 0.98, "close": c, "volume": 1000.0})
    return out


def test_python_presets_execute_smoke():
    from src.strategy_framework.strategy import Strategy
    captured = []
    bars = _bars(40)
    hist = bars[:-1]
    cur = bars[-1]

    cases = ["preset_py_dual_ma", "preset_py_breakout_trail",
             "preset_py_mtf_resonance", "preset_py_factor_signal",
             "preset_py_crypto_dual_ma", "preset_py_cb_double_low",
             "preset_py_daily_filter"]
    with patch.object(Strategy, "place_order", lambda self, sig: captured.append(sig)):
        for sid in cases:
            sym = "113000.XSHG" if sid == "preset_py_cb_double_low" else "600000.XSHG"
            st = Strategy.from_config(_cfg_from_preset(sid, sym), MagicMock())
            if sid == "preset_py_cb_double_low":
                from src.data_platform.factor_data import FactorDataStore
                from datetime import datetime
                st._factor_data = FactorDataStore(
                    symbol=sym,
                    static_rows=[{"vt_symbol": sym, "terms": {"conv_price": 100.0, "stk_code": "600000"}}],
                    underlying_daily=[{"ts": datetime(2025, 12, 31), "close": 12.0}],
                    bar_ts=datetime(2026, 1, 2),
                )
            if sid == "preset_py_mtf_resonance":
                for f in ("bar_5min", "bar_15min"):
                    for i in range(25):
                        b = {"ts": str(i), "open": 10, "high": 10.5, "low": 9.5, "close": 10 + i * 0.05,
                             "volume": 100}
                        st.dispatch_bar(b, f, [])
            else:
                if sid in ("preset_py_daily_filter",):
                    daily = _bars(30)
                    st._daily_history = daily
                    st._daily_n = 20
                    st._factor_data = None
                sig = st.on_bar(cur, hist)
                assert sig is None or sig.action.name in ("BUY", "SELL", "HOLD")
    # tick OBI 直接验证信号方向
    st = Strategy.from_config(_cfg_from_preset("preset_py_tick_obi"), MagicMock())
    sig = st.on_tick({"ts": "t1", "last_price": 10.0, "bid_vol": 100, "ask_vol": 10})
    assert sig is not None and sig.action.name == "BUY"
