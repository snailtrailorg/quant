"""策略事件源模型：strategy_config.trigger_on + factors[].source + live_task.snapshot 回填。

- strategy_config 新增 trigger_on TEXT NULL；重建只读 guard 把 trigger_on 纳入保护列；
- 存量 strategy_config 与 live_task.strategy_snapshot：combo factors[].source 回填
  （tick 因子=input；bar 因子=drive_freq/freqs 规范化 token；多频歧义/unmapped fail-closed）；
  trigger_on 单源留空、多源取 drive_freq 规范化（不在事件源集合则 fail-closed）；
- combo 策略 backtest_verified 置 false；python 策略 trigger_on=NULL。

Revision ID: 0231
Revises: 0230
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0231"
down_revision = "0230"
branch_labels = None
depends_on = None

from src.quant_common.event_sources import EVENT_SOURCES, normalize_source  # noqa: E402


def _guard_sql(include_trigger_on: bool) -> str:
    trig = "               OR NEW.trigger_on IS DISTINCT FROM OLD.trigger_on\n" if include_trigger_on else ""
    return f"""CREATE OR REPLACE FUNCTION strategy_config_readonly_guard() RETURNS trigger AS $$
    BEGIN
        IF OLD.read_only AND coalesce(current_setting('quant.allow_template_write', true), '') <> 'on' THEN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'strategy_config row % is read-only (template)', OLD.id;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.name IS DISTINCT FROM OLD.name
               OR NEW.description IS DISTINCT FROM OLD.description
               OR NEW.type IS DISTINCT FROM OLD.type
               OR NEW.symbol IS DISTINCT FROM OLD.symbol
               OR NEW.adapter IS DISTINCT FROM OLD.adapter
               OR NEW.factors IS DISTINCT FROM OLD.factors
               OR NEW.aggregator IS DISTINCT FROM OLD.aggregator
               OR NEW.risk IS DISTINCT FROM OLD.risk
               OR NEW.params IS DISTINCT FROM OLD.params
               OR NEW.drive_freq IS DISTINCT FROM OLD.drive_freq
               OR NEW.signal_freq IS DISTINCT FROM OLD.signal_freq
               OR NEW.exec_freq IS DISTINCT FROM OLD.exec_freq
               OR NEW.signal_trigger IS DISTINCT FROM OLD.signal_trigger
               OR NEW.intent_ttl_min IS DISTINCT FROM OLD.intent_ttl_min
               OR NEW.freqs IS DISTINCT FROM OLD.freqs
               OR NEW.subscribes_tick IS DISTINCT FROM OLD.subscribes_tick
               OR NEW.factor_ids IS DISTINCT FROM OLD.factor_ids
{trig}               OR NEW.template_key IS DISTINCT FROM OLD.template_key
               OR NEW.read_only IS DISTINCT FROM OLD.read_only
               OR NEW.derived_from IS DISTINCT FROM OLD.derived_from THEN
                RAISE EXCEPTION 'strategy_config row % is read-only (template)', OLD.id;
            END IF;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END $$ LANGUAGE plpgsql"""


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


def _norm_source(tok):
    try:
        return normalize_source(tok)
    except ValueError:
        return None


def _derive_slot_source(factor_name: str, existing_source, freqs, drive_freq,
                        factor_inputs: dict) -> tuple[str | None, str | None]:
    """返回 (source, error_reason)。"""
    inp = factor_inputs.get(factor_name)
    if inp is None:
        return None, f"unmapped:{factor_name}"
    if inp in ("tick_orderbook", "tick_trade"):
        if existing_source and _norm_source(existing_source) != inp:
            return None, f"source_mismatch:{factor_name}:{existing_source}"
        return inp, None
    if existing_source:
        src = _norm_source(existing_source)
        if not src or src in ("tick_orderbook", "tick_trade"):
            return None, f"bad_source:{factor_name}:{existing_source}"
        return src, None
    if freqs:
        if len(freqs) == 1:
            src = _norm_source(freqs[0])
            if src and src not in ("tick_orderbook", "tick_trade"):
                return src, None
            return None, f"bad_freq:{freqs[0]}"
        return None, f"ambiguous_multifreq:{factor_name}"
    src = _norm_source(drive_freq or "bar_minute")
    if src and src not in ("tick_orderbook", "tick_trade"):
        return src, None
    return None, f"bad_drive_freq:{drive_freq}"


def _migrate_factors(factors, freqs, drive_freq, factor_inputs: dict):
    """返回 (new_factors, sources, errors)。"""
    errors: list[str] = []
    sources: set[str] = set()
    out = []
    for fc in factors or []:
        if not isinstance(fc, dict):
            out.append(fc)
            continue
        g = dict(fc)
        name = g.get("name") or g.get("identifier") or ""
        if not name:
            continue
        src, err = _derive_slot_source(name, g.get("source"), freqs, drive_freq, factor_inputs)
        if err:
            errors.append(f"{name}:{err}")
        elif src:
            g["source"] = src
            sources.add(src)
        out.append(g)
    return out, sources, errors


def upgrade() -> None:
    conn = op.get_bind()
    op.execute("ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS trigger_on TEXT")
    op.execute(_guard_sql(True))
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    factor_inputs = {
        r[0]: r[1] for r in conn.execute(sa.text(
            "SELECT identifier, input FROM factor_def")).fetchall()
    }
    s_types = {c: _col_type(conn, "strategy_config", c) for c in ("factors",)}
    errors: list[str] = []
    rows = conn.execute(sa.text(
        "SELECT id, type, factors, drive_freq, freqs FROM strategy_config")).fetchall()
    for sid, stype, factors_raw, drive_freq, freqs_raw in rows:
        factors = _decode(factors_raw, [])
        freqs = _decode(freqs_raw, [])
        if stype == "python":
            conn.execute(sa.text("UPDATE strategy_config SET trigger_on=NULL WHERE id=:id"),
                         {"id": sid})
            continue
        new_factors, sources, errs = _migrate_factors(factors, freqs, drive_freq, factor_inputs)
        errors += [f"strategy_config:{sid}:{e}" for e in errs]
        trigger_on = None
        if len(sources) > 1:
            cand = _norm_source(drive_freq or "bar_minute")
            if cand in sources:
                trigger_on = cand
            else:
                errors.append(f"strategy_config:{sid}:trigger_ambiguous:sources={sorted(sources)}")
        elif len(sources) == 1 and False:
            trigger_on = None
        conn.execute(sa.text(
            f"UPDATE strategy_config SET factors={_json_expr(s_types['factors'], ':f')}, "
            "trigger_on=:t, backtest_verified=false WHERE id=:id"),
            {"f": json.dumps(new_factors, ensure_ascii=False), "t": trigger_on, "id": sid})
    # live_task snapshots
    l_cols = {c: _col_type(conn, "live_task", c) for c in ("strategy_snapshot",)}
    if l_cols.get("strategy_snapshot"):
        for tid, snap_raw in conn.execute(sa.text(
                "SELECT id, strategy_snapshot FROM live_task")).fetchall():
            snap = _decode(snap_raw, {})
            if not isinstance(snap, dict):
                continue
            snap = dict(snap)
            stype = snap.get("type") or "combo"
            if stype == "python":
                snap["trigger_on"] = None
            else:
                factors = snap.get("factors") or []
                freqs = snap.get("freqs") or []
                drive_freq = snap.get("drive_freq") or "bar_minute"
                new_factors, sources, errs = _migrate_factors(
                    factors, freqs, drive_freq, factor_inputs)
                errors += [f"live_task:{tid}:{e}" for e in errs]
                trigger_on = None
                if len(sources) > 1:
                    cand = _norm_source(drive_freq)
                    if cand in sources:
                        trigger_on = cand
                    else:
                        errors.append(f"live_task:{tid}:trigger_ambiguous:sources={sorted(sources)}")
                snap["factors"] = new_factors
                snap["trigger_on"] = trigger_on
            conn.execute(sa.text(
                f"UPDATE live_task SET strategy_snapshot="
                f"{_json_expr(l_cols['strategy_snapshot'], ':s')} WHERE id=:id"),
                {"s": json.dumps(snap, ensure_ascii=False), "id": tid})
    if errors:
        raise RuntimeError("FACTOR_MIGRATION_UNMAPPED/AMBIGUOUS: " + "; ".join(errors))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    for table, col in (("strategy_config", "factors"),):
        ctype = _col_type(conn, table, col)
        for sid, raw in conn.execute(sa.text(f"SELECT id, {col} FROM {table}")).fetchall():
            items = _decode(raw, [])
            if isinstance(items, list):
                new = [{k: v for k, v in f.items() if k not in ("source",)} if isinstance(f, dict) else f
                       for f in items]
                conn.execute(sa.text(
                    f"UPDATE {table} SET {col}={_json_expr(ctype, ':f')} WHERE id=:id"),
                    {"f": json.dumps(new, ensure_ascii=False), "id": sid})
    ltype = _col_type(conn, "live_task", "strategy_snapshot")
    if ltype:
        for tid, raw in conn.execute(sa.text(
                "SELECT id, strategy_snapshot FROM live_task")).fetchall():
            snap = _decode(raw, {})
            if not isinstance(snap, dict):
                continue
            snap = dict(snap)
            snap.pop("trigger_on", None)
            if isinstance(snap.get("factors"), list):
                snap["factors"] = [
                    {k: v for k, v in f.items() if k != "source"} if isinstance(f, dict) else f
                    for f in snap["factors"]
                ]
            conn.execute(sa.text(
                f"UPDATE live_task SET strategy_snapshot="
                f"{_json_expr(ltype, ':s')} WHERE id=:id"),
                {"s": json.dumps(snap, ensure_ascii=False), "id": tid})
    op.execute(_guard_sql(False))
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS trigger_on")
