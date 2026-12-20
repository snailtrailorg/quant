"""预置因子标识统一加 preset_ 前缀，与预置策略 ID 一致；同步所有引用。

- factor_def：15 个 read_only 预置因子 identifier 加 preset_ 前缀；克隆因子 derived_from 同步；
- strategy_config：factors JSON 中 name、params.python_code 中 ctx.get_factor 字面量同步，
  并重算 factor_ids（组合 + Python 调用）。

Revision ID: 0227
Revises: 0226
"""
from __future__ import annotations

import ast
import json
import re

import sqlalchemy as sa
from alembic import op

revision = "0227"
down_revision = "0226"
branch_labels = None
depends_on = None

_PREFIX = "preset_"
_IDS = (
    "double_low", "ma_dev", "rsi", "volume_ratio", "range_position",
    "normalized_volatility", "zscore_ma_dev", "dynamic_rsi", "price_volume_corr",
    "cross_daily_ma_dev", "order_book_imbalance", "mean_obi", "obi_volatility",
    "order_flow_imbalance", "tick_price_momentum",
)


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


def _map_ident(ident: str, mapping: dict) -> str:
    return mapping.get(ident, ident)


def _map_factors(factors, mapping):
    out = []
    for f in factors if isinstance(factors, list) else []:
        if isinstance(f, dict):
            g = dict(f)
            name = g.get("name") or g.get("identifier")
            if name in mapping:
                if "name" in g or "identifier" not in g:
                    g["name"] = mapping[name]
                else:
                    g["identifier"] = mapping[name]
            out.append(g)
        elif isinstance(f, str) and f in mapping:
            out.append(mapping[f])
        else:
            out.append(f)
    return out


def _map_python_code(code: str, mapping: dict) -> str:
    if not code:
        return code
    for old, new in mapping.items():
        code = re.sub(
            r"(ctx\.get_factor\s*\(\s*['\"])" + re.escape(old) + r"(['\"])",
            lambda m: m.group(1) + new + m.group(2),
            code,
        )
    return code


def _map_text(text: str, mapping: dict) -> str:
    if not text:
        return text
    for old, new in mapping.items():
        text = re.sub(
            r"(?<![A-Za-z0-9_])" + re.escape(old) + r"(?![A-Za-z0-9_]|\()",
            new, text,
        )
    return text


def _factor_ids(factors, params) -> str:
    idents: list[str] = []
    for f in factors or []:
        ident = (f.get("name") or f.get("identifier") or "") if isinstance(f, dict) else (f if isinstance(f, str) else "")
        if ident and ident not in idents:
            idents.append(ident)
    if isinstance(params, dict) and params.get("mode") == "python":
        for ident in _extract_python_ids(params.get("python_code", "")):
            if ident not in idents:
                idents.append(ident)
    return ", ".join(idents)


def _apply(mapping: dict) -> None:
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    for old, new in mapping.items():
        conn.execute(
            sa.text("UPDATE factor_def SET identifier=:new, template_key='builtin.'||:new "
                    "WHERE identifier=:old AND read_only=true"),
            {"old": old, "new": new},
        )
        conn.execute(
            sa.text("UPDATE factor_def SET derived_from=:new WHERE derived_from=:old"),
            {"old": old, "new": new},
        )
    col_types = dict(conn.execute(sa.text(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_name='strategy_config' AND column_name IN ('factors','params')"
    )).fetchall())
    rows = conn.execute(sa.text("SELECT id, factors, params FROM strategy_config")).fetchall()
    for sid, factors_raw, params_raw in rows:
        factors = _map_factors(_decode(factors_raw, []), mapping)
        params = _decode(params_raw, {})
        if isinstance(params, dict) and params.get("mode") == "python":
            params = dict(params)
            params["python_code"] = _map_python_code(params.get("python_code", ""), mapping)
        f_expr = "CAST(:f AS jsonb)" if col_types.get("factors") == "jsonb" else ":f"
        p_expr = "CAST(:p AS jsonb)" if col_types.get("params") == "jsonb" else ":p"
        conn.execute(
            sa.text(
                f"UPDATE strategy_config SET factors={f_expr}, "
                f"params={p_expr}, factor_ids=:ids WHERE id=:id"
            ),
            {
                "f": json.dumps(factors, ensure_ascii=False),
                "p": json.dumps(params, ensure_ascii=False),
                "ids": _factor_ids(factors, params),
                "id": sid,
            },
        )
    preset_rows = conn.execute(sa.text(
        "SELECT id, description FROM strategy_config WHERE read_only=true"
    )).fetchall()
    for pid, desc in preset_rows:
        nd = _map_text(desc or "", mapping).replace("调用预置 preset_", "调用 preset_")
        if nd != (desc or ""):
            conn.execute(
                sa.text("UPDATE strategy_config SET description=:d WHERE id=:id"),
                {"d": nd, "id": pid},
            )


def upgrade() -> None:
    _apply({old: _PREFIX + old for old in _IDS})


def downgrade() -> None:
    _apply({_PREFIX + old: old for old in _IDS})
