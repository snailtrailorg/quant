"""回填 Python 策略 factor_names：从 params.python_code 的 ctx.get_factor 调用解析因子显示名。

批221 预置 Python 策略在 seed 时 factors 恒为空、factor_names 只从 factors 推导，
导致代码里 ctx.get_factor(...) 调用的因子未出现在策略列表因子列。
本迁移对全部 Python 模式存量行（含预置与用户策略）重算 factor_names；
后续保存路径由 routes/strategy.py::_build_factor_names 同步解析代码调用。

Revision ID: 0225
Revises: 0224
"""
from __future__ import annotations

import ast
import json

import sqlalchemy as sa
from alembic import op

revision = "0225"
down_revision = "0224"
branch_labels = None
depends_on = None

_LANGS = ("zh", "en", "zh-tw")
_PICK_ORDER = ("zh", "en", "zh-tw")
_FALLBACK_LABELS = {
    "double_low": {"zh": "可转债双低", "en": "Convertible Double-Low", "zh-tw": "可轉債雙低"},
    "ma_dev": {"zh": "均线偏离", "en": "MA Deviation", "zh-tw": "均線偏離"},
    "rsi": {"zh": "RSI强弱", "en": "RSI Strength", "zh-tw": "RSI強弱"},
    "volume_ratio": {"zh": "量比", "en": "Volume Ratio", "zh-tw": "量比"},
    "funding_rate": {"zh": "资金费率", "en": "Funding Rate", "zh-tw": "資金費率"},
}


def _extract_factor_names(code: str) -> list[str]:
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


def _pick(name_obj, lang, fallback):
    if isinstance(name_obj, dict):
        for k in (lang,) + _PICK_ORDER:
            v = name_obj.get(k)
            if isinstance(v, str) and v.strip():
                return v
    fallback_obj = _FALLBACK_LABELS.get(fallback, {})
    if isinstance(fallback_obj, dict):
        for k in (lang,) + _PICK_ORDER:
            v = fallback_obj.get(k)
            if isinstance(v, str) and v.strip():
                return v
    return fallback


def _name_map(conn) -> dict:
    names: dict = {}
    for ident, raw in conn.execute(sa.text("SELECT identifier, name FROM factor_def")).fetchall():
        nm = raw
        if isinstance(nm, str):
            try:
                nm = json.loads(nm)
            except ValueError:
                nm = {}
        if isinstance(nm, dict) and nm:
            names[ident] = nm
    for ident, nm in _FALLBACK_LABELS.items():
        names.setdefault(ident, nm)
    return names


def _factor_names_json(idents: list[str], names: dict) -> str:
    parts = {lang: [] for lang in _LANGS}
    for ident in idents:
        nm = names.get(ident, {})
        for lang in _LANGS:
            parts[lang].append(_pick(nm, lang, ident))
    return json.dumps({k: ", ".join(v) for k, v in parts.items()}, ensure_ascii=False)


def upgrade() -> None:
    conn = op.get_bind()
    names = _name_map(conn)
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    rows = conn.execute(
        sa.text("SELECT id, params FROM strategy_config WHERE coalesce(params::jsonb->>'mode', '') = 'python'")
    ).fetchall()
    for sid, raw in rows:
        params = raw
        if isinstance(raw, str):
            try:
                params = json.loads(raw)
            except ValueError:
                params = {}
        code = (params or {}).get("python_code", "") if isinstance(params, dict) else ""
        fnames = _factor_names_json(_extract_factor_names(code), names)
        conn.execute(
            sa.text("UPDATE strategy_config SET factor_names=:fn WHERE id=:id"),
            {"fn": fnames, "id": sid},
        )


def downgrade() -> None:
    conn = op.get_bind()
    names = _name_map(conn)
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    rows = conn.execute(
        sa.text("SELECT id, factors FROM strategy_config WHERE coalesce(params::jsonb->>'mode', '') = 'python'")
    ).fetchall()
    for sid, raw in rows:
        factors = raw
        if isinstance(raw, str):
            try:
                factors = json.loads(raw)
            except ValueError:
                factors = []
        idents = []
        for f in factors or []:
            if isinstance(f, dict):
                ident = f.get("name") or f.get("identifier") or ""
                if ident and ident not in idents:
                    idents.append(ident)
        conn.execute(
            sa.text("UPDATE strategy_config SET factor_names=:fn WHERE id=:id"),
            {"fn": _factor_names_json(idents, names), "id": sid},
        )
