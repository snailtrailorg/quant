# EXPAND-CONTRACT: phase=offline-atomic reason="批201 命名一致性：ctx.open_ → ctx.open，删 open/open_ 双别名；存量 factor_def.code 属性层+DSL词法层改写；停服原子窗随发布执行（同 0200 先例）" backup="factor_code_backup_0201 逐字留存原 code；全库 pg_dump 备份产物（校验≥900MB，保留至冒烟通过）" restore=rehearsed
"""批201：ctx.open_ → ctx.open（存量因子代码改写）。

upgrade：
  1) 建 factor_code_backup_0201 备份表；
  2) 属性层：tokenize 定位 ctx.open_ 的 Attribute 节点（排除字符串/注释）→ ctx.open；
  3) 词法层：DSL code 中所有裸 open_ NAME token 与字符串字面量 "open_" → open
     （覆盖算术位 close/open_、open_-low，以及窗口首参 mean(open_,20)）。
  4) GUC quant.allow_template_write='on' 覆盖只读模板行。

downgrade：按备份表逐字回填 code。

Revision ID: 0201
Revises: 0200
"""
from __future__ import annotations

import io
import json
import re
import tokenize

from alembic import op
from sqlalchemy import text

revision = "0201"
down_revision = "0200"

_DSL_FIELDS = {"close", "high", "low", "open", "volume"}


def _rewrite(code: str) -> str:
    """属性层 ctx.open_→ctx.open；词法层 DSL 裸 open_ NAME/STRING→open。
    用 tokenize 定位，排除字符串/注释里的属性形态误伤；字符串字面量 "open_" 单独改写。"""
    if not code:
        return code
    lines = code.splitlines(keepends=True)
    repls = []            # (row, c0, c1, repl)
    for tok in tokenize.generate_tokens(io.StringIO(code).readline):
        row, col = tok.start
        if tok.type == tokenize.NAME and tok.string == "open_":
            prefix = lines[row - 1][:col]
            if re.search(r"\.\s*$", prefix):
                # 属性形态 ctx.open_ —— 只替换属性名本身
                repls.append((row, col, tok.end[1], "open"))
            else:
                # 裸字段形态（DSL 算术位/窗口首参）—— 字段名真源是 open
                repls.append((row, col, tok.end[1], "open"))
        elif tok.type == tokenize.STRING and tok.string.strip("\"'") == "open_":
            # 字符串字面量 "open_" → "open"
            repls.append((row, col, tok.end[1], tok.string.replace("open_", "open")))
    out = code
    for row, c0, c1, repl in sorted(repls, key=lambda x: (x[0], x[1]), reverse=True):
        parts = out.splitlines(keepends=True)
        line = parts[row - 1]
        out = "".join(parts[:row - 1]) + line[:c0] + repl + line[c1:] + "".join(parts[row:])
    return out


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS factor_code_backup_0201 (
            name text PRIMARY KEY,
            code text,
            needs jsonb,
            needs_history integer,
            revision text NOT NULL DEFAULT '0201',
            CONSTRAINT factor_code_backup_0201_needs_type CHECK
              (needs IS NULL OR jsonb_typeof(needs) = 'object')
        )
    """))
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    rows = conn.execute(text(
        "SELECT name, code, needs, needs_history FROM factor_def "
        "WHERE code LIKE '%open_%'")).fetchall()
    for name, code, needs, needs_history in rows:
        code = code or ""
        new_code = _rewrite(code)
        if new_code == code:
            continue
        conn.execute(text("""
            INSERT INTO factor_code_backup_0201 (name, code, needs, needs_history)
            VALUES (:n, :code, :needs, :nh)
            ON CONFLICT (name) DO NOTHING
        """), {"n": name, "code": code,
               "needs": json.dumps(needs) if not isinstance(needs, str) else needs,
               "nh": needs_history})
        conn.execute(text("""
            UPDATE factor_def SET code=:code, updated_at=now() WHERE name=:n
        """), {"n": name, "code": new_code})
    conn.execute(text("RESET quant.allow_template_write"))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    rows = conn.execute(text(
        "SELECT name, code FROM factor_code_backup_0201")).fetchall()
    for name, code in rows:
        conn.execute(text("""
            UPDATE factor_def SET code=:code, updated_at=now() WHERE name=:n
        """), {"n": name, "code": code})
    conn.execute(text("RESET quant.allow_template_write"))
    conn.execute(text("DROP TABLE IF EXISTS factor_code_backup_0201"))
