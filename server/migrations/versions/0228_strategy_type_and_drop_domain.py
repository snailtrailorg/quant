# EXPAND-CONTRACT: phase=offline-atomic reason="批222 策略类型改为写法类型（combo/python）+ 彻底删除因子适配域（drop factor_def.domain 与品类兼容校验）" backup="发布前全库 pg_dump 备份产物（release 管道 stage 备份，保留至冒烟通过）" restore=rehearsed
"""策略类型重定义（combo/python）+ 删除因子 domain 列。

- strategy_config.type：按旧 params.mode 迁移为 combo/python（python_code 一类 python，其余 combo），并从 params 移除 mode 键；
- live_task.strategy_snapshot / params：同步 type 与移除 mode；
- factor_def：DROP COLUMN domain（适配域概念彻底删除）。

Revision ID: 0228
Revises: 0227
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0228"
down_revision = "0227"
branch_labels = None
depends_on = None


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
        "WHERE table_name=:t AND column_name=:c"
    ), {"t": table, "c": column}).scalar() or ""


def _json_expr(col_type: str, param: str) -> str:
    return f"CAST({param} AS jsonb)" if col_type == "jsonb" else param


def upgrade() -> None:
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS domain")
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    s_types = {c: _col_type(conn, "strategy_config", c) for c in ("params",)}
    rows = conn.execute(sa.text("SELECT id, params FROM strategy_config")).fetchall()
    for sid, params_raw in rows:
        params = _decode(params_raw, {})
        if not isinstance(params, dict):
            params = {}
        mode = params.pop("mode", None)
        new_type = "python" if mode == "python" else "combo"
        conn.execute(
            sa.text(
                f"UPDATE strategy_config SET type=:t, params={_json_expr(s_types['params'], ':p')} "
                "WHERE id=:id"
            ),
            {"t": new_type, "p": json.dumps(params, ensure_ascii=False), "id": sid},
        )
    live_cols = {c: _col_type(conn, "live_task", c) for c in ("strategy_snapshot", "params")}
    if live_cols.get("strategy_snapshot"):
        lrows = conn.execute(sa.text("SELECT id, strategy_snapshot, params FROM live_task")).fetchall()
        for lid, snap_raw, tparams_raw in lrows:
            snap = _decode(snap_raw, {})
            tparams = _decode(tparams_raw, {})
            if not isinstance(snap, dict):
                snap = {}
            if not isinstance(tparams, dict):
                tparams = {}
            snap_params = snap.get("params") if isinstance(snap.get("params"), dict) else {}
            snap_params = dict(snap_params)
            mode = snap_params.pop("mode", None)
            if mode is None:
                mode = tparams.pop("mode", None)
            else:
                tparams.pop("mode", None)
            snap["type"] = "python" if mode == "python" else "combo"
            snap["params"] = snap_params
            conn.execute(
                sa.text(
                    f"UPDATE live_task SET strategy_snapshot={_json_expr(live_cols['strategy_snapshot'], ':s')}, "
                    f"params={_json_expr(live_cols['params'], ':p')} WHERE id=:id"
                ),
                {
                    "s": json.dumps(snap, ensure_ascii=False),
                    "p": json.dumps(tparams, ensure_ascii=False),
                    "id": lid,
                },
            )


def downgrade() -> None:
    op.add_column("factor_def", sa.Column("domain", sa.Text(), nullable=True))
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    s_types = {c: _col_type(conn, "strategy_config", c) for c in ("params",)}
    rows = conn.execute(sa.text("SELECT id, type, params FROM strategy_config")).fetchall()
    for sid, stype, params_raw in rows:
        params = _decode(params_raw, {})
        if not isinstance(params, dict):
            params = {}
        params["mode"] = "python" if stype == "python" else "dsl"
        conn.execute(
            sa.text(
                f"UPDATE strategy_config SET type='astock_analysis', "
                f"params={_json_expr(s_types['params'], ':p')} WHERE id=:id"
            ),
            {"p": json.dumps(params, ensure_ascii=False), "id": sid},
        )
    live_cols = {c: _col_type(conn, "live_task", c) for c in ("strategy_snapshot", "params")}
    if live_cols.get("strategy_snapshot"):
        lrows = conn.execute(sa.text("SELECT id, strategy_snapshot, params FROM live_task")).fetchall()
        for lid, snap_raw, tparams_raw in lrows:
            snap = _decode(snap_raw, {})
            tparams = _decode(tparams_raw, {})
            if not isinstance(snap, dict):
                snap = {}
            if not isinstance(tparams, dict):
                tparams = {}
            snap_params = snap.get("params") if isinstance(snap.get("params"), dict) else {}
            snap_params = dict(snap_params)
            snap_params["mode"] = "python" if snap.get("type") == "python" else "dsl"
            snap["type"] = "astock_analysis"
            snap["params"] = snap_params
            conn.execute(
                sa.text(
                    f"UPDATE live_task SET strategy_snapshot={_json_expr(live_cols['strategy_snapshot'], ':s')}, "
                    f"params={_json_expr(live_cols['params'], ':p')} WHERE id=:id"
                ),
                {
                    "s": json.dumps(snap, ensure_ascii=False),
                    "p": json.dumps(tparams, ensure_ascii=False),
                    "id": lid,
                },
            )
