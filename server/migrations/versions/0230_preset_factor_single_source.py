"""预置因子/预置策略单源改造：input/window 规范化、pre-split 日线因子、double_low 退出。

- 预置因子行（read_only）重写 input/window/code；preset_cross_daily_ma_dev -> preset_daily_ma_dev；
- preset_double_low 删除（组合引用先扫描 fail-closed）；preset_py_cb_double_low 改为 Python 自算；
- preset_combo_trend_confirm / preset_combo_ma_dev 因子槽补 source；所有受影响 snapshot 同步。

Revision ID: 0230
Revises: 0229
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0230"
down_revision = "0229"
branch_labels = None
depends_on = None

_DAILY_CODE = '''def compute(ctx):
    hist = ctx.series(ctx.drive_freq, 20)
    if len(hist) < 20:
        return None
    avg = sum(h.get("close", 0) for h in hist[-20:]) / 20
    return ctx.close / avg - 1 if avg else None
'''

_PVC_CODE = '''def compute(ctx):
    hist = ctx.series(ctx.drive_freq, 19)
    if len(hist) < 19:
        return None
    closes = [h.get("close", 0) for h in hist] + [ctx.close]
    vols = [h.get("volume", 0) for h in hist] + [ctx.volume]
    n = len(closes)
    ma = sum(closes) / n
    mv = sum(vols) / n
    cov = 0.0
    for i in range(n):
        cov += (closes[i] - ma) * (vols[i] - mv)
    cov /= n
    va = sum((c - ma) ** 2 for c in closes) / n
    vb = sum((v - mv) ** 2 for v in vols) / n
    if va <= 0 or vb <= 0:
        return None
    return cov / ((va * vb) ** 0.5)
'''

_OLD_PVC_CODE = '''def compute(ctx):
    return ctx.calc.rolling_corr("close", "volume", 20)
'''

_OLD_CROSS_CODE = '''def compute(ctx):
    hist = ctx.series("bar_daily", 20)
    if len(hist) < 20:
        return 0.0
    avg = sum(h.get("close", 0) for h in hist[-20:]) / 20
    return ctx.close / avg - 1 if avg else 0.0
'''

_DOUBLE_LOW_OLD_CODE = '''def compute(ctx):
    static = ctx.data.get("static_list", scope="self", window=1)
    if not static:
        return None
    terms = static[0].get("terms") or {}
    conv_price = float(terms.get("conv_price") or 0)
    stk = terms.get("stk_code") or ""
    if not conv_price or not stk:
        return None
    rows = ctx.data.get("bar_daily", scope="underlying", window=1,
                        as_of=ctx.bar_ts)
    if not rows:
        return None
    prev = float(rows[-1].get("close") or 0)
    if prev <= 0:
        return None
    parity = 100.0 * prev / conv_price
    premium = (ctx.close / parity - 1) * 100 if parity > 0 else 0.0
    return ctx.close + premium
'''

_PY_CB_DOUBLE_LOW_NEW = '''def on_bar(ctx):
    buy_below = float(ctx.get_param("buy_below", 115.0))
    sell_above = float(ctx.get_param("sell_above", 135.0))
    if sell_above <= buy_below:
        return ctx.hold()
    if ctx.data is None:
        return ctx.hold()
    static = ctx.data.get("static_list", window=1)
    if not static:
        return ctx.hold()
    terms = static[0].get("terms") or {}
    conv_price = float(terms.get("conv_price") or 0)
    stk = terms.get("stk_code") or ""
    if not conv_price or not stk:
        return ctx.hold()
    rows = ctx.data.get("bar_daily", scope="underlying", window=1)
    if not rows:
        return ctx.hold()
    prev = float(rows[-1].get("close") or 0)
    if prev <= 0:
        return ctx.hold()
    parity = 100.0 * prev / conv_price
    close = ctx.get_bar("close")
    dl = close + (close / parity - 1) * 100 if parity > 0 else close
    if dl <= 0:
        return ctx.hold()
    if not ctx.get_state("in_pos", False) and dl <= buy_below:
        ctx.set_state("in_pos", True)
        return ctx.buy()
    if ctx.get_state("in_pos", False) and dl >= sell_above:
        ctx.set_state("in_pos", False)
        return ctx.sell()
    return ctx.hold()
'''

_PY_CB_DOUBLE_LOW_OLD = '''def on_bar(ctx):
    dl = ctx.get_factor("preset_double_low")
    if dl is None:
        return ctx.hold()
    buy_below = float(ctx.get_param("buy_below", 115.0))
    sell_above = float(ctx.get_param("sell_above", 135.0))
    if sell_above <= buy_below or dl <= 0:
        return ctx.hold()
    if not ctx.get_state("in_pos", False) and dl <= buy_below:
        ctx.set_state("in_pos", True)
        return ctx.buy()
    if ctx.get_state("in_pos", False) and dl >= sell_above:
        ctx.set_state("in_pos", False)
        return ctx.sell()
    return ctx.hold()
'''

_TICK_OBI_CODE = '''def compute(ctx):
    return ctx.tick_stat("tick_orderbook", 100, "obi")
'''

_TICK_MEAN_OBI_CODE = '''def compute(ctx):
    ticks = ctx.tick_series("tick_orderbook", 100)
    if not ticks:
        return None
    vals = []
    for t in ticks:
        bid = float(t.get("bid_vol") or 0)
        ask = float(t.get("ask_vol") or 0)
        if bid + ask > 0:
            vals.append((bid - ask) / (bid + ask))
    return sum(vals) / len(vals) if vals else None
'''

_TICK_OBI_VOL_CODE = '''def compute(ctx):
    ticks = ctx.tick_series("tick_orderbook", 100)
    if len(ticks) < 2:
        return None
    vals = []
    for t in ticks:
        bid = float(t.get("bid_vol") or 0)
        ask = float(t.get("ask_vol") or 0)
        if bid + ask > 0:
            vals.append((bid - ask) / (bid + ask))
    if len(vals) < 2:
        return None
    avg = sum(vals) / len(vals)
    var = sum((v - avg) ** 2 for v in vals) / len(vals)
    return var ** 0.5
'''

_TICK_OFI_CODE = '''def compute(ctx):
    ticks = ctx.tick_series("tick_orderbook", 100)
    if len(ticks) < 2:
        return None
    vals = []
    for i in range(1, len(ticks)):
        prev, cur = ticks[i - 1], ticks[i]
        db = float(cur.get("bid_vol") or 0) - float(prev.get("bid_vol") or 0)
        da = float(cur.get("ask_vol") or 0) - float(prev.get("ask_vol") or 0)
        denom = float(cur.get("bid_vol") or 0) + float(cur.get("ask_vol") or 0)
        if denom > 0:
            vals.append((db - da) / denom)
    return sum(vals) / len(vals) if vals else None
'''

_TICK_MOMENTUM_CODE = '''def compute(ctx):
    trades = ctx.tick_series("tick_trade", 100)
    if len(trades) < 2:
        return None
    prices = [float(t.get("last_price") or 0) for t in trades]
    prices = [p for p in prices if p > 0]
    if len(prices) < 2 or prices[0] == 0:
        return None
    return prices[-1] / prices[0] - 1
'''

_FACTOR_UPDATES = {
    "preset_ma_dev": {"input": "bar", "window": 20},
    "preset_rsi": {"input": "bar", "window": 14},
    "preset_volume_ratio": {"input": "bar", "window": 20},
    "preset_range_position": {"input": "bar", "window": 20},
    "preset_normalized_volatility": {"input": "bar", "window": 20},
    "preset_zscore_ma_dev": {"input": "bar", "window": 20},
    "preset_dynamic_rsi": {"input": "bar", "window": 15},
    "preset_price_volume_corr": {"input": "bar", "window": 20, "code": _PVC_CODE,
                                 "description": "源内滚动量价相关（绑定源最近20根含当前）"},
    "preset_order_book_imbalance": {"input": "tick_orderbook", "window": 100, "code": _TICK_OBI_CODE},
    "preset_mean_obi": {"input": "tick_orderbook", "window": 100, "code": _TICK_MEAN_OBI_CODE},
    "preset_obi_volatility": {"input": "tick_orderbook", "window": 100, "code": _TICK_OBI_VOL_CODE},
    "preset_order_flow_imbalance": {"input": "tick_orderbook", "window": 100, "code": _TICK_OFI_CODE},
    "preset_tick_price_momentum": {"input": "tick_trade", "window": 100, "code": _TICK_MOMENTUM_CODE},
}

_DAILY_NAME = {"zh": "日线均线偏离", "en": "Daily MA Deviation", "zh-tw": "日線均線偏離"}
_DAILY_DESC = "日线均线偏离：关闭/均线-1（单源日线因子，原跨频日线均线偏离拆分）"


def _decode(raw, default):
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return raw


def _col_type(conn, table: str, column: str) -> str:
    return conn.execute(sa.text(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name=:t AND column_name=:c"), {"t": table, "c": column}).scalar() or ""


def _json_expr(ctype: str, param: str) -> str:
    return f"CAST({param} AS jsonb)" if ctype == "jsonb" else param


def _has_factor(factors, name: str) -> bool:
    for f in factors or []:
        if isinstance(f, dict):
            if (f.get("name") or f.get("identifier")) == name:
                return True
        elif f == name:
            return True
    return False


def _map_factor_names(factors, old: str, new: str, source: str | None = None):
    changed = False
    out = []
    for f in factors or []:
        if isinstance(f, dict):
            g = dict(f)
            nm = g.get("name") if "name" in g else g.get("identifier")
            if nm == old:
                if "name" in g:
                    g["name"] = new
                else:
                    g["identifier"] = new
                if source and not g.get("source"):
                    g["source"] = source
                changed = True
            out.append(g)
        else:
            out.append(f)
    return out, changed


def _factor_ids(idents: list[str]) -> str:
    return ", ".join(idents)


def _preset_combo_trend_factors() -> list[dict]:
    return [
        {"name": "preset_ma_dev", "source": "bar_1min", "weight": 0.6, "params": {}},
        {"name": "preset_daily_ma_dev", "source": "bar_daily", "weight": 0.4, "params": {}},
    ]


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    s_cols = {c: _col_type(conn, "strategy_config", c) for c in ("factors", "params")}
    # 1. 扫描 combo 及 snapshot 中 preset_double_low 引用（fail-closed）
    bad: list[str] = []
    for sid, factors_raw, stype in conn.execute(sa.text(
            "SELECT id, factors, type FROM strategy_config")).fetchall():
        if _has_factor(_decode(factors_raw, []), "preset_double_low"):
            bad.append(f"strategy_config:{sid}")
    l_rows = conn.execute(sa.text("SELECT id, strategy_snapshot FROM live_task")).fetchall()
    for tid, snap_raw in l_rows:
        snap = _decode(snap_raw, {})
        if isinstance(snap, dict) and _has_factor(snap.get("factors") or [], "preset_double_low"):
            bad.append(f"live_task:{tid}")
    if bad:
        raise RuntimeError("FACTOR_NOT_READY_MIGRATION: 存量 combo 引用 preset_double_low: " + ", ".join(bad))

    # 2. 预置因子行改写
    for ident, upd in _FACTOR_UPDATES.items():
        sets = ["input=:i", '"window"=:w', "updated_at=now()"]
        params = {"i": upd["input"], "w": upd["window"], "id": ident}
        if "code" in upd:
            sets.append("code=:c")
            params["c"] = upd["code"]
        if "description" in upd:
            sets.append("description=:d")
            params["d"] = upd["description"]
        conn.execute(sa.text(
            f"UPDATE factor_def SET {', '.join(sets)} WHERE identifier=:id AND read_only=true"), params)

    # preset_cross_daily_ma_dev -> preset_daily_ma_dev（rename 行 + 策略/snapshot 引用）
    old_row = conn.execute(sa.text(
        "SELECT identifier FROM factor_def WHERE identifier='preset_cross_daily_ma_dev'")).fetchone()
    new_row = conn.execute(sa.text(
        "SELECT identifier FROM factor_def WHERE identifier='preset_daily_ma_dev'")).fetchone()
    if old_row and not new_row:
        conn.execute(sa.text(
            "UPDATE factor_def SET identifier='preset_daily_ma_dev', "
            "template_key='builtin.preset_daily_ma_dev', name=CAST(:nm AS jsonb), "
            "description=:d, code=:c, type='bar_factor', input='bar', \"window\"=20, "
            "params=CAST('{}' AS jsonb), updated_at=now() WHERE identifier='preset_cross_daily_ma_dev'"),
            {"nm": json.dumps(_DAILY_NAME, ensure_ascii=False), "d": _DAILY_DESC, "c": _DAILY_CODE})
    elif not new_row:
        conn.execute(sa.text(
            "INSERT INTO factor_def (identifier, description, code, params, type, input, \"window\", "
            "template_key, read_only, name) VALUES ('preset_daily_ma_dev', :d, :c, "
            "CAST('{}' AS jsonb), 'bar_factor', 'bar', 20, 'builtin.preset_daily_ma_dev', true, CAST(:nm AS jsonb))"),
            {"d": _DAILY_DESC, "c": _DAILY_CODE, "nm": json.dumps(_DAILY_NAME, ensure_ascii=False)})
    conn.execute(sa.text(
        "UPDATE factor_def SET derived_from='preset_daily_ma_dev' "
        "WHERE derived_from='preset_cross_daily_ma_dev'"))

    # 3. strategy_config 更新（预置策略 + 引用迁移）
    for sid, factors_raw, params_raw, stype, desc in conn.execute(sa.text(
            "SELECT id, factors, params, type, description FROM strategy_config")).fetchall():
        factors = _decode(factors_raw, [])
        params = _decode(params_raw, {})
        changed = False
        if sid == "preset_combo_trend_confirm":
            factors = _preset_combo_trend_factors()
            desc = "多源 combo：分钟均线偏离 + 日线均线偏离确认趋势（source=bar_1min/bar_daily，trigger_on=bar_1min）"
            changed = True
        else:
            factors, ch = _map_factor_names(factors, "preset_cross_daily_ma_dev", "preset_daily_ma_dev", "bar_daily")
            changed = changed or ch
        if sid == "preset_combo_ma_dev":
            for f in factors:
                if isinstance(f, dict) and (f.get("name") or f.get("identifier")) == "preset_ma_dev" and not f.get("source"):
                    f["source"] = "bar_1min"
                    changed = True
        if sid == "preset_py_cb_double_low" and isinstance(params, dict):
            params = dict(params)
            params["python_code"] = _PY_CB_DOUBLE_LOW_NEW
            params["needs"] = {"static_list": 1, "bar_daily": 20}
            params.pop("mode", None)
            desc = "Python 策略自算可转债双低（条款+正股日线，策略级 needs static_list/bar_daily）"
            changed = True
        if not changed:
            continue
        idents = []
        for f in factors:
            nm = (f.get("name") or f.get("identifier")) if isinstance(f, dict) else f
            if nm and nm not in idents:
                idents.append(nm)
        conn.execute(sa.text(
            f"UPDATE strategy_config SET factors={_json_expr(s_cols['factors'], ':f')}, "
            f"params={_json_expr(s_cols['params'], ':p')}, factor_ids=:ids, description=:d, updated_at=now() WHERE id=:id"),
            {"f": json.dumps(factors, ensure_ascii=False), "p": json.dumps(params, ensure_ascii=False),
             "ids": _factor_ids(idents), "d": desc, "id": sid})

    # 4. live_task snapshots 同步（预置策略关联）
    l_cols = {c: _col_type(conn, "live_task", c) for c in ("strategy_snapshot",)}
    if l_cols.get("strategy_snapshot"):
        for tid, sid, snap_raw in conn.execute(sa.text(
                "SELECT id, strategy_id, strategy_snapshot FROM live_task")).fetchall():
            snap = _decode(snap_raw, {})
            if not isinstance(snap, dict):
                continue
            changed = False
            factors = snap.get("factors") or []
            if _has_factor(factors, "preset_double_low"):
                raise RuntimeError(f"FACTOR_NOT_READY_MIGRATION: live_task:{tid} snapshot 引用 preset_double_low")
            if snap.get("id") == "preset_combo_trend_confirm" or sid == "preset_combo_trend_confirm":
                snap["factors"] = _preset_combo_trend_factors()
                changed = True
            else:
                factors, ch = _map_factor_names(factors, "preset_cross_daily_ma_dev", "preset_daily_ma_dev", "bar_daily")
                if ch:
                    snap["factors"] = factors
                    changed = True
            if snap.get("id") == "preset_combo_ma_dev" or sid == "preset_combo_ma_dev":
                for f in snap.get("factors") or []:
                    if isinstance(f, dict) and (f.get("name") or f.get("identifier")) == "preset_ma_dev" and not f.get("source"):
                        f["source"] = "bar_1min"
                        changed = True
            if snap.get("id") == "preset_py_cb_double_low" or sid == "preset_py_cb_double_low":
                p = snap.get("params") if isinstance(snap.get("params"), dict) else {}
                p = dict(p)
                p["python_code"] = _PY_CB_DOUBLE_LOW_NEW
                p["needs"] = {"static_list": 1, "bar_daily": 20}
                p.pop("mode", None)
                snap["params"] = p
                changed = True
            if changed:
                conn.execute(sa.text(
                    f"UPDATE live_task SET strategy_snapshot={_json_expr(l_cols['strategy_snapshot'], ':s')} WHERE id=:id"),
                    {"s": json.dumps(snap, ensure_ascii=False), "id": tid})

    # 5. 删除 preset_double_low（GUC 已在事务内）
    conn.execute(sa.text(
        "DELETE FROM factor_def WHERE identifier='preset_double_low' AND read_only=true"))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(sa.text(
        "UPDATE factor_def SET identifier='preset_cross_daily_ma_dev', "
        "template_key='builtin.preset_cross_daily_ma_dev', code=:c, description='旧跨频日线均线偏离（回滚）', "
        "input='bar', \"window\"=20 WHERE identifier='preset_daily_ma_dev'"),
        {"c": _OLD_CROSS_CODE})
    conn.execute(sa.text(
        "UPDATE factor_def SET code=:c, description='量价滚动相关因子（回滚）' WHERE identifier='preset_price_volume_corr'"),
        {"c": _OLD_PVC_CODE})
    conn.execute(sa.text(
        "UPDATE factor_def SET derived_from='preset_cross_daily_ma_dev' WHERE derived_from='preset_daily_ma_dev'"))
    exists = conn.execute(sa.text(
        "SELECT 1 FROM factor_def WHERE identifier='preset_double_low'")).fetchone()
    if not exists:
        conn.execute(sa.text(
            "INSERT INTO factor_def (identifier, description, code, params, type, input, \"window\", "
            "template_key, read_only, name) VALUES ('preset_double_low', :d, :c, CAST('{}' AS jsonb), "
            "'bar_factor', 'bar', 20, 'builtin.preset_double_low', true, CAST(:nm AS jsonb))"),
            {"d": "可转债双低（回滚）", "c": _DOUBLE_LOW_OLD_CODE,
             "nm": json.dumps({"zh": "可转债双低", "en": "Convertible Double-Low", "zh-tw": "可轉債雙低"}, ensure_ascii=False)})
    s_cols = {c: _col_type(conn, "strategy_config", c) for c in ("factors", "params")}
    row = conn.execute(sa.text(
        "SELECT params FROM strategy_config WHERE id='preset_py_cb_double_low'")).fetchone()
    if row:
        params = _decode(row[0], {})
        if isinstance(params, dict):
            params = dict(params)
            params["python_code"] = _PY_CB_DOUBLE_LOW_OLD
            params["needs"] = {"static_list": 1, "bar_daily": 20}
            conn.execute(sa.text(
                f"UPDATE strategy_config SET params={_json_expr(s_cols['params'], ':p')}, "
                "factor_ids='preset_double_low' WHERE id='preset_py_cb_double_low'"),
                {"p": json.dumps(params, ensure_ascii=False)})
    # 引用名回滚（preset_daily_ma_dev -> preset_cross_daily_ma_dev）
    for sid, factors_raw in conn.execute(sa.text(
            "SELECT id, factors FROM strategy_config")).fetchall():
        factors, ch = _map_factor_names(_decode(factors_raw, []), "preset_daily_ma_dev", "preset_cross_daily_ma_dev")
        if ch:
            conn.execute(sa.text(
                f"UPDATE strategy_config SET factors={_json_expr(s_cols['factors'], ':f')} WHERE id=:id"),
                {"f": json.dumps(factors, ensure_ascii=False), "id": sid})
