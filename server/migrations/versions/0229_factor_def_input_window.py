# EXPAND-CONTRACT: phase=offline-atomic reason="批223 FactorDef 严格单源契约：factor_def 加 input/window 并退役 needs 列" backup="发布前全库 pg_dump 备份产物（release 管道 stage 备份，保留至冒烟通过）" restore=rehearsed
"""FactorDef 严格单源契约：factor_def 增加 input/window，回填后退役 needs。

- input ∈ {bar, tick_orderbook, tick_trade}；window 为正整数（bar=历史根数上限/tick=事件条数）；
- 旧 needs 字典按 tick 键 / bar 键 / DSL 表达式窗口回填；无法映射的行 fail-closed 中止并列清单；
- 删除 needs 列；只读 trigger 不受影响（新增列不影响既有函数）。

Revision ID: 0229
Revises: 0228
"""
from __future__ import annotations

import ast
import json
import re

import sqlalchemy as sa
from alembic import op

revision = "0229"
down_revision = "0228"
branch_labels = None
depends_on = None

_BAR_KEYS = ("bar_minute", "bar_daily", "bar_1min", "bar_5min", "bar_15min",
             "bar_30min", "bar_1h", "bar_4h", "bar_1d")
_TICK_KEYS = ("tick_orderbook", "tick_trade")


def _decode(raw):
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _literal_ints(code: str) -> list[int]:
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return []
    vals: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            vals.append(node.value)
    return vals


def _infer_tick_source(code: str) -> str | None:
    found = re.findall(r"tick_(?:series|stat)\s*\(\s*['\"](tick_orderbook|tick_trade)['\"]", code or "")
    if len(set(found)) == 1:
        return found[0]
    return None


def _infer_window(ftype: str, code: str, needs: dict) -> int:
    if ftype == "tick_factor":
        for k in _TICK_KEYS:
            if int(needs.get(k) or 0) > 0:
                return int(needs[k])
        ints = [v for v in _literal_ints(code) if v > 0]
        return max(ints) if ints else 0
    for k in _BAR_KEYS:
        if int(needs.get(k) or 0) > 0:
            return int(needs[k])
    ints = [v for v in _literal_ints(code) if v > 0]
    return max(ints) if ints else 0


def upgrade() -> None:
    conn = op.get_bind()
    # 0197 只读守卫：模板行（read_only=true）禁止普通 UPDATE；迁移专用 GUC（设计通道，非绕过）
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS input TEXT")
    op.execute('ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS "window" INTEGER')
    rows = conn.execute(sa.text(
        "SELECT identifier, type, code, needs FROM factor_def")).fetchall()
    errors: list[str] = []
    for ident, ftype, code, needs_raw in rows:
        ftype = "bar_factor" if ftype == "python" or not ftype else ftype
        needs = _decode(needs_raw)
        if ftype == "tick_factor":
            inp = next((k for k in _TICK_KEYS if k in needs), None) or _infer_tick_source(code or "")
            win = _infer_window("tick_factor", code or "", needs) if inp else 0
        elif ftype == "dsl":
            inp, win = "bar", _infer_window("dsl", code or "", needs)
        else:
            inp, win = "bar", _infer_window("bar_factor", code or "", needs)
        if inp not in ("bar", "tick_orderbook", "tick_trade") or win <= 0 or win > 5000:
            errors.append(f"{ident}(type={ftype}, input={inp}, window={win})")
            continue
        conn.execute(sa.text(
            'UPDATE factor_def SET input=:i, "window"=:w WHERE identifier=:id'),
            {"i": inp, "w": int(win), "id": ident})
    if errors:
        raise RuntimeError("FACTOR_MIGRATION_UNMAPPED: 无法映射 input/window 的因子: " + ", ".join(errors))
    op.execute("ALTER TABLE factor_def ALTER COLUMN input SET NOT NULL")
    op.execute('ALTER TABLE factor_def ALTER COLUMN "window" SET NOT NULL')
    op.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_factor_def_input') THEN
            ALTER TABLE factor_def ADD CONSTRAINT ck_factor_def_input
                CHECK (input IN ('bar','tick_orderbook','tick_trade'));
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_factor_def_window') THEN
            ALTER TABLE factor_def ADD CONSTRAINT ck_factor_def_window
                CHECK ("window" > 0);
        END IF;
    END $$""")
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS needs")


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("SET LOCAL quant.allow_template_write='on'"))
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS needs JSONB")
    rows = conn.execute(sa.text(
        'SELECT identifier, type, input, "window" FROM factor_def')).fetchall()
    for ident, ftype, inp, win in rows:
        if ftype == "tick_factor" and inp in _TICK_KEYS:
            needs = {inp: int(win or 1)}
        else:
            needs = {"bar_minute": int(win or 1)}
        conn.execute(sa.text(
            "UPDATE factor_def SET needs=CAST(:n AS jsonb) WHERE identifier=:id"),
            {"n": json.dumps(needs), "id": ident})
    op.execute("ALTER TABLE factor_def DROP CONSTRAINT IF EXISTS ck_factor_def_input")
    op.execute("ALTER TABLE factor_def DROP CONSTRAINT IF EXISTS ck_factor_def_window")
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS input")
    op.execute('ALTER TABLE factor_def DROP COLUMN IF EXISTS "window"')
