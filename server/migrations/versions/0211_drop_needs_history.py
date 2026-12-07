# EXPAND-CONTRACT: phase=contract pair=0206
"""删除 factor_def.needs_history 列——needs JSONB 是唯一真源。

needs_history 原是 needs.bar_minute 的冗余糖字段（merge_needs 做双向映射），
实际数据依赖全在 needs 字典（bar_minute/bar_daily/tick_*/static_list）。
前端静态/动态列、编辑弹窗历史窗输入框、API 字段同步删除。

Revision ID: 0211
Revises: 0210
"""
from alembic import op

revision = "0211"
down_revision = "0210"


def upgrade() -> None:
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS needs_history")


def downgrade() -> None:
    op.execute("ALTER TABLE factor_def ADD COLUMN IF NOT EXISTS needs_history integer NOT NULL DEFAULT 0")
    op.execute(
        "UPDATE factor_def SET needs_history = "
        "COALESCE((needs->>'bar_minute')::int, 0) WHERE needs IS NOT NULL"
    )
