"""批240 收口批 B：结构化执行审计列 exec_meta（纯 expand）。

- order_log 与 paper_trade_log 增 exec_meta JSONB（nullable，无 default，无回填）；
- 替代 reason 字符串拼串审计，原 reason 回归策略原话。

Revision ID: 0234
Revises: 0233
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0234"
down_revision = "0233"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_log", sa.Column("exec_meta", sa.dialects.postgresql.JSONB(), nullable=True))
    op.add_column("paper_trade_log", sa.Column("exec_meta", sa.dialects.postgresql.JSONB(), nullable=True))
    # jsonb 类型守卫（test_jsonb_columns_guarded 三条律之 object；拒双重编码串 23514）
    op.create_check_constraint(
        "ck_order_log_exec_meta_object", "order_log",
        "exec_meta IS NULL OR jsonb_typeof(exec_meta) = 'object'")
    op.create_check_constraint(
        "ck_paper_trade_log_exec_meta_object", "paper_trade_log",
        "exec_meta IS NULL OR jsonb_typeof(exec_meta) = 'object'")


def downgrade() -> None:
    op.drop_constraint("ck_paper_trade_log_exec_meta_object", "paper_trade_log", type_="check")
    op.drop_constraint("ck_order_log_exec_meta_object", "order_log", type_="check")
    op.drop_column("paper_trade_log", "exec_meta")
    op.drop_column("order_log", "exec_meta")
