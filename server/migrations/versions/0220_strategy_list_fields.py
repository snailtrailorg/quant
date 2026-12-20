# EXPAND-CONTRACT: phase=expand pair=0226
"""策略列表派生字段落库：因子显示名静态快照 + 最近回测动态缓存。

- factor_names：保存策略时由因子注册表解析出的三语显示名（JSON map），列表直接读取；
- last_backtest_run_id / last_backtest_return_pct / last_backtest_at：回测 run 完成（done）时
  同步写入，删除最近回测时重算，列表不再遍历回测列表。

Revision ID: 0220
Revises: 0219
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0220"
down_revision = "0219"
branch_labels = None
depends_on = None

_PICK_ORDER = ("zh", "en", "zh-tw")
_LANGS = ("zh", "en", "zh-tw")
_PRESET_LABELS = {
    "double_low": {"zh": "可转债双低", "en": "Convertible Double-Low", "zh-tw": "可轉債雙低"},
    "ma_dev": {"zh": "均线偏离", "en": "MA Deviation", "zh-tw": "均線偏離"},
    "rsi": {"zh": "RSI强弱", "en": "RSI Strength", "zh-tw": "RSI強弱"},
    "volume_ratio": {"zh": "量比", "en": "Volume Ratio", "zh-tw": "量比"},
    "funding_rate": {"zh": "资金费率", "en": "Funding Rate", "zh-tw": "資金費率"},
}


def _pick(name_obj, lang, fallback):
    if isinstance(name_obj, dict):
        for k in (lang,) + _PICK_ORDER:
            v = name_obj.get(k)
            if isinstance(v, str) and v.strip():
                return v
    return fallback


def upgrade() -> None:
    op.add_column("strategy_config", sa.Column("factor_names", sa.Text()))
    op.add_column("strategy_config", sa.Column("last_backtest_run_id", sa.BigInteger()))
    op.add_column("strategy_config", sa.Column("last_backtest_return_pct", sa.Double()))
    op.add_column("strategy_config", sa.Column("last_backtest_at", sa.DateTime(timezone=True)))

    bind = op.get_bind()
    # 回填 factor_names：因子注册表名（factor_def.name JSON）+ 预装因子代码底座
    name_map = {}
    for ident, raw in bind.execute(sa.text("SELECT identifier, name FROM factor_def")).fetchall():
        nm = raw
        if isinstance(nm, str):
            try:
                nm = json.loads(nm)
            except ValueError:
                nm = {}
        if not isinstance(nm, dict) or not nm:
            nm = _PRESET_LABELS.get(ident, {})
        name_map[ident] = nm
    for ident, nm in _PRESET_LABELS.items():
        name_map.setdefault(ident, nm)

    rows = bind.execute(sa.text("SELECT id, factors FROM strategy_config")).fetchall()
    for sid, raw in rows:
        try:
            factors = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except ValueError:
            factors = []
        parts = {lang: [] for lang in _LANGS}
        for f in factors or []:
            if not isinstance(f, dict):
                continue
            ident = f.get("name") or f.get("identifier") or ""
            if not ident:
                continue
            nm = name_map.get(ident, {})
            for lang in _LANGS:
                parts[lang].append(_pick(nm, lang, ident))
        bind.exec_driver_sql(
            "UPDATE strategy_config SET factor_names=%s WHERE id=%s",
            (json.dumps({k: ", ".join(v) for k, v in parts.items()}, ensure_ascii=False), sid))

    # 回填最近回测缓存（取每策略最新 done run）
    latest = bind.execute(sa.text(
        "SELECT DISTINCT ON (strategy_config_id) id, strategy_config_id, summary_metrics, finished_at "
        "FROM backtest_runs WHERE status='done' AND strategy_config_id IS NOT NULL "
        "ORDER BY strategy_config_id, finished_at DESC NULLS LAST, id DESC"
    )).fetchall()
    for run_id, sid, sm_raw, finished in latest:
        try:
            sm = json.loads(sm_raw) if isinstance(sm_raw, str) else (sm_raw or {})
        except ValueError:
            sm = {}
        ret = sm.get("total_return_pct") if isinstance(sm, dict) else None
        bind.exec_driver_sql(
            "UPDATE strategy_config SET last_backtest_run_id=%s, "
            "last_backtest_return_pct=%s, last_backtest_at=%s WHERE id=%s",
            (run_id, ret, finished, sid))


def downgrade() -> None:
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS last_backtest_at")
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS last_backtest_return_pct")
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS last_backtest_run_id")
    op.execute("ALTER TABLE strategy_config DROP COLUMN IF EXISTS factor_names")
