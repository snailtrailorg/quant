"""执行规则迁移到任务级：backtest_runs / live_task 增加 execution_rules 并回填。

旧配置在 strategy_config.params（volume_type/volume/volume_pct/price_type/order_validity），
任务创建时快照/并入 params；本迁移把历史任务按当时生效值回填到任务列，运行时改读任务列。

Revision ID: 0221
Revises: 0220
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0221"
down_revision = "0220"
branch_labels = None
depends_on = None

_DEFAULT = {
    "volume_type": "SHARES", "volume": 100, "volume_pct": 10,
    "price_type": "LIMIT", "order_validity": "DAY",
}


def _legacy(params_raw) -> dict:
    try:
        p = json.loads(params_raw) if isinstance(params_raw, str) else (params_raw or {})
    except ValueError:
        p = {}
    if not isinstance(p, dict):
        p = {}
    out = dict(_DEFAULT)
    for k in ("volume_type", "volume", "volume_pct", "price_type", "order_validity"):
        if p.get(k) is not None:
            out[k] = p[k]
    if out["volume_type"] not in ("SHARES", "PERCENT", "ALL_IN"):
        out["volume_type"] = "SHARES"
    if out["price_type"] not in ("LIMIT", "MARKET"):
        out["price_type"] = "LIMIT"
    if out["order_validity"] not in ("DAY", "GTC"):
        out["order_validity"] = "DAY"
    try:
        out["volume"] = float(out["volume"])
        if out["volume"].is_integer():
            out["volume"] = int(out["volume"])
        out["volume_pct"] = float(out["volume_pct"])
    except (TypeError, ValueError):
        out["volume"], out["volume_pct"] = 100, 10.0
    return out


def upgrade() -> None:
    op.add_column("backtest_runs", sa.Column("execution_rules", sa.Text()))
    op.add_column("live_task", sa.Column("execution_rules", sa.Text()))

    bind = op.get_bind()
    strat_params = {}
    for sid, raw in bind.execute(sa.text("SELECT id, params FROM strategy_config")).fetchall():
        strat_params[sid] = raw

    rows = bind.execute(sa.text(
        "SELECT id, strategy_config_id FROM backtest_runs WHERE execution_rules IS NULL"
    )).fetchall()
    for rid, sid in rows:
        rules = _legacy(strat_params.get(sid))
        bind.exec_driver_sql(
            "UPDATE backtest_runs SET execution_rules=%s WHERE id=%s",
            (json.dumps(rules, ensure_ascii=False), rid))

    rows = bind.execute(sa.text(
        "SELECT id, strategy_id, strategy_snapshot, params FROM live_task WHERE execution_rules IS NULL"
    )).fetchall()
    for tid, sid, snap_raw, params_raw in rows:
        snap_params = None
        try:
            snap = json.loads(snap_raw) if isinstance(snap_raw, str) else (snap_raw or {})
            if isinstance(snap, dict):
                snap_params = snap.get("params")
        except ValueError:
            snap_params = None
        # 旧 runtime params = snapshot.params ⊕ task.params；优先任务 params 里的覆盖
        merged = {}
        if isinstance(snap_params, dict):
            merged.update(snap_params)
        try:
            tp = json.loads(params_raw) if isinstance(params_raw, str) else (params_raw or {})
            if isinstance(tp, dict):
                merged.update(tp)
        except ValueError:
            pass
        if not merged:
            merged = json.loads(strat_params.get(sid) or "{}") if strat_params.get(sid) else {}
        rules = _legacy(merged)
        bind.exec_driver_sql(
            "UPDATE live_task SET execution_rules=%s WHERE id=%s",
            (json.dumps(rules, ensure_ascii=False), tid))


def downgrade() -> None:
    op.execute("ALTER TABLE live_task DROP COLUMN IF EXISTS execution_rules")
    op.execute("ALTER TABLE backtest_runs DROP COLUMN IF EXISTS execution_rules")
