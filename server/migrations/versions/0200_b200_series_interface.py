# EXPAND-CONTRACT: phase=offline-atomic reason="批200 统一序列接口：删除 ctx.history/daily_history，存量 factor_def.code 经 AST 语义映射改写为 ctx.series；strategy_config 增 drive_freq 配置列；停服原子窗随发布执行（同 0192/0194 先例）" backup="factor_code_backup_0200 逐字留存原 code+needs；全库 pg_dump 备份产物（校验≥900MB，保留至冒烟通过）" restore=rehearsed
"""批200：ctx.series 统一序列接口（存量因子代码迁移 + drive_freq 配置列）。

upgrade：
  1) 建 factor_code_backup_0200 备份表（逐字留存 name/code/needs/needs_history）；
  2) strategy_config 增 drive_freq varchar(16) NOT NULL DEFAULT 'bar_minute'；
  3) 逐行扫描 factor_def.code：ctx.history → ctx.series(ctx.drive_freq, N)、
     ctx.daily_history → ctx.series('bar_daily', N)；N 来自 needs.bar_minute/bar_daily
     或 needs_history，下限 WARMUP_BASELINE=100；同步把 N 写回 needs 对应键。
  4) GUC quant.allow_template_write='on' 覆盖只读模板行（0197 守卫）。

downgrade：按备份表逐字回填 code/needs/needs_history，删 drive_freq 列，删备份表。

Revision ID: 0200
Revises: 0198
"""
from __future__ import annotations

import io
import json
import re
import tokenize

from alembic import op
from sqlalchemy import text

revision = "0200"
down_revision = "0198"

WARMUP_BASELINE = 100
_HISTORY_RE = re.compile(r"\bctx\.history\b")
_DAILY_RE = re.compile(r"\bctx\.daily_history\b")


def _n_from_needs(needs, needs_history) -> int:
    if isinstance(needs, str):
        try:
            needs = json.loads(needs)
        except (ValueError, TypeError):
            needs = {}
    needs = needs if isinstance(needs, dict) else {}
    raw = needs.get("bar_minute") or needs.get("bar_daily") or needs_history or 0
    try:
        n = int(raw)
    except (ValueError, TypeError):
        n = 0
    return max(WARMUP_BASELINE, n)


def _rewrite(code: str, n: int) -> str:
    """按字段语义映射：history → 驱动槽，daily_history → 跨频日线。
    用 tokenize 定位 NAME 节点（排除字符串/注释），只改代码里的属性访问。"""
    if not code:
        return code
    lines = code.splitlines(keepends=True)
    # 记录需要替换的 (行, 列起, 列止, 文本) —— 从后往前替换避免位移
    repls = []
    for tok in tokenize.generate_tokens(io.StringIO(code).readline):
        if tok.type != tokenize.NAME or tok.string not in ("history", "daily_history"):
            continue
        # 确认前一个有效 token 是 '.'（属性访问 ctx.history），排除普通标识符/字符串
        row, col = tok.start
        prefix = lines[row - 1][:col]
        if not re.search(r"\.\s*$", prefix):
            continue
        # 前面的 ctx. 已在原文，这里只替换属性名 history/daily_history 本身
        repl = ("series('bar_daily', %d)" % n) if tok.string == "daily_history" \
            else ("series(ctx.drive_freq, %d)" % n)
        repls.append((row, col, tok.end[1], repl))
    out = code
    for row, c0, c1, repl in sorted(repls, key=lambda x: (x[0], x[1]), reverse=True):
        line = out.splitlines(keepends=True)[row - 1]
        out = "".join(out.splitlines(keepends=True)[:row - 1]) + line[:c0] + repl + line[c1:] + \
            "".join(out.splitlines(keepends=True)[row:])
    return out


def _needs_writeback(needs, n: int, use_daily: bool) -> str:
    if isinstance(needs, str):
        try:
            d = json.loads(needs)
        except (ValueError, TypeError):
            d = {}
    else:
        d = dict(needs or {})
    key = "bar_daily" if use_daily else "bar_minute"
    d[key] = max(int(d.get(key, 0) or 0), n)
    return json.dumps(d)


def upgrade() -> None:
    conn = op.get_bind()
    # 1) 备份表
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS factor_code_backup_0200 (
            name text PRIMARY KEY,
            code text,
            needs jsonb,
            needs_history integer,
            drive_freq text,
            revision text NOT NULL DEFAULT '0200',
            CONSTRAINT factor_code_backup_0200_needs_type CHECK
              (needs IS NULL OR jsonb_typeof(needs) = 'object')
        )
    """))
    # 2) 配置列
    conn.execute(text("""
        ALTER TABLE strategy_config
        ADD COLUMN IF NOT EXISTS drive_freq varchar(16) NOT NULL DEFAULT 'bar_minute'
    """))
    # 3) 逐行改写 factor_def.code
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    rows = conn.execute(text(
        "SELECT name, code, needs, needs_history FROM factor_def "
        "WHERE code LIKE '%ctx.history%' OR code LIKE '%ctx.daily_history%'")).fetchall()
    for name, code, needs, needs_history in rows:
        code = code or ""
        n = _n_from_needs(needs, needs_history)
        new_code = _rewrite(code, n)
        if new_code == code:
            continue
        use_daily = bool(_DAILY_RE.search(code))
        conn.execute(text("""
            INSERT INTO factor_code_backup_0200 (name, code, needs, needs_history)
            VALUES (:n, :code, :needs, :nh)
            ON CONFLICT (name) DO NOTHING
        """), {"n": name, "code": code,
               "needs": json.dumps(needs) if not isinstance(needs, str) else needs,
               "nh": needs_history})
        conn.execute(text("""
            UPDATE factor_def SET code=:code, needs=CAST(:needs AS jsonb), updated_at=now()
            WHERE name=:n
        """), {"n": name, "code": new_code,
               "needs": _needs_writeback(needs, n, use_daily)})
    conn.execute(text("RESET quant.allow_template_write"))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    rows = conn.execute(text(
        "SELECT name, code, needs, needs_history FROM factor_code_backup_0200")).fetchall()
    for name, code, needs, needs_history in rows:
        needs_json = json.dumps(needs) if not isinstance(needs, str) else needs
        conn.execute(text("""
            UPDATE factor_def SET code=:code, needs=CAST(:needs AS jsonb),
                   needs_history=:nh, updated_at=now() WHERE name=:n
        """), {"n": name, "code": code, "needs": needs_json, "nh": needs_history})
    conn.execute(text("RESET quant.allow_template_write"))
    conn.execute(text("DROP TABLE IF EXISTS factor_code_backup_0200"))
    conn.execute(text("ALTER TABLE strategy_config DROP COLUMN IF EXISTS drive_freq"))
