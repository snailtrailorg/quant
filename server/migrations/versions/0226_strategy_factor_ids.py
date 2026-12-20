# EXPAND-CONTRACT: phase=contract pair=0220
"""策略因子列改为存因子标识（factor_ids）：全局唯一 ID、语言无关，不受显示名改名/翻译影响。

- strategy_config.factor_names（三语显示名 JSON 快照）重命名为 factor_ids（逗号分隔标识文本）；
- 重建只读 trigger 函数引用新列；
- 全量重算：组合模式取 factors[].name，Python 模式追加 params.python_code 内 ctx.get_factor 字面量。

Revision ID: 0226
Revises: 0225
"""
from __future__ import annotations

import ast
import json

import sqlalchemy as sa
from alembic import op

revision = "0226"
down_revision = "0225"
branch_labels = None
depends_on = None

_TRIGGER_SQL = """CREATE OR REPLACE FUNCTION strategy_config_readonly_guard() RETURNS trigger AS $$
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
               OR NEW.{col} IS DISTINCT FROM OLD.{col}
               OR NEW.template_key IS DISTINCT FROM OLD.template_key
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

_FALLBACK_LABELS = {
    "double_low": {"zh": "可转债双低", "en": "Convertible Double-Low", "zh-tw": "可轉債雙低"},
    "ma_dev": {"zh": "均线偏离", "en": "MA Deviation", "zh-tw": "均線偏離"},
    "rsi": {"zh": "RSI强弱", "en": "RSI Strength", "zh-tw": "RSI強弱"},
    "volume_ratio": {"zh": "量比", "en": "Volume Ratio", "zh-tw": "量比"},
    "funding_rate": {"zh": "资金费率", "en": "Funding Rate", "zh-tw": "資金費率"},
}
_LANGS = ("zh", "en", "zh-tw")


def _decode(raw, default):
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return raw


def _extract_python_ids(code: str) -> list[str]:
    names: list[str] = []
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return names
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get_factor"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx"
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            fn = node.args[0].value
            if fn and fn not in names:
                names.append(fn)
    return names


def _factor_ids(factors, params) -> list[str]:
    idents: list[str] = []
    for f in factors or []:
        ident = (f.get("name") or f.get("identifier") or "") if isinstance(f, dict) else (f if isinstance(f, str) else "")
        if ident and ident not in idents:
            idents.append(ident)
    if isinstance(params, dict) and params.get("mode") == "python":
        for ident in _extract_python_ids(params.get("python_code", "")):
            if ident not in idents:
                idents.append(ident)
    return idents


def _name_map(conn) -> dict:
    names: dict = {}
    for ident, raw in conn.execute(sa.text("SELECT identifier, name FROM factor_def")).fetchall():
        nm = _decode(raw, {})
        if isinstance(nm, dict) and nm:
            names[ident] = nm
    for ident, nm in _FALLBACK_LABELS.items():
        names.setdefault(ident, nm)
    return names


def _names_json(idents: list[str], names: dict) -> str:
    parts = {lang: [] for lang in _LANGS}
    for ident in idents:
        nm = names.get(ident, {})
        for lang in _LANGS:
            v = None
            if isinstance(nm, dict):
                for k in (lang, "zh", "en"):
                    cand = nm.get(k)
                    if isinstance(cand, str) and cand.strip():
                        v = cand
                        break
            parts[lang].append(v or ident)
    return json.dumps({k: ", ".join(v) for k, v in parts.items()}, ensure_ascii=False)


def _rows(conn):
    return conn.execute(sa.text(
        "SELECT id, factors, params FROM strategy_config"
    )).fetchall()


def upgrade() -> None:
    op.alter_column("strategy_config", "factor_names", new_column_name="factor_ids")
    op.execute(_TRIGGER_SQL.format(col="factor_ids"))
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    for sid, factors_raw, params_raw in _rows(conn):
        idents = _factor_ids(_decode(factors_raw, []), _decode(params_raw, {}))
        conn.execute(
            sa.text("UPDATE strategy_config SET factor_ids=:v WHERE id=:id"),
            {"v": ", ".join(idents), "id": sid},
        )


def downgrade() -> None:
    op.execute(_TRIGGER_SQL.format(col="factor_names"))
    op.alter_column("strategy_config", "factor_ids", new_column_name="factor_names")
    conn = op.get_bind()
    names = _name_map(conn)
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    for sid, factors_raw, params_raw in _rows(conn):
        idents = _factor_ids(_decode(factors_raw, []), _decode(params_raw, {}))
        conn.execute(
            sa.text("UPDATE strategy_config SET factor_names=:v WHERE id=:id"),
            {"v": _names_json(idents, names), "id": sid},
        )
