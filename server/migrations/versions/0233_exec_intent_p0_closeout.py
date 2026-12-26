"""批239 收口批 A：执行意图切片 PG 状态与幂等关联列（纯 expand）。

- order_log 增 intent_id/slice_index + 部分索引；paper_trade_log 增 intent_id + 部分唯一索引；
- exec_intent 增 place_attempted_at/stop_reason；新建 exec_intent_slice（切片认领状态机）。
纯 expand，无 DROP/RENAME/TYPE；两个部分索引走 CONCURRENTLY 避免阻塞 WAL 写。

Revision ID: 0233
Revises: 0232
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0233"
down_revision = "0232"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_log", sa.Column("intent_id", sa.BigInteger(), nullable=True))
    op.add_column("order_log", sa.Column("slice_index", sa.Integer(), nullable=True))
    op.add_column("paper_trade_log", sa.Column("intent_id", sa.BigInteger(), nullable=True))
    op.add_column("exec_intent", sa.Column("place_attempted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("exec_intent", sa.Column("stop_reason", sa.Text(), nullable=True))

    op.create_table(
        "exec_intent_slice",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("intent_id", sa.BigInteger(), nullable=False),
        sa.Column("slice_index", sa.Integer(), nullable=False),
        sa.Column("volume", sa.Float(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="claiming"),
        sa.Column("req_id", sa.Text(), nullable=False),
        sa.Column("not_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_id", sa.BigInteger(), nullable=True),
        sa.Column("order_row_id", sa.BigInteger(), nullable=True),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("intent_id", "slice_index", name="uq_exec_intent_slice"),
        sa.CheckConstraint("status IN ('claiming', 'submitted', 'rejected', 'aborted')",
                           name="ck_exec_intent_slice_status"),
        sa.CheckConstraint("slice_index >= 0", name="ck_exec_intent_slice_index"),
    )

    with op.get_context().autocommit_block():
        op.create_index(
            "idx_order_log_intent", "order_log", ["intent_id"],
            unique=False, postgresql_concurrently=True,
            postgresql_where=sa.text("intent_id IS NOT NULL"))
        op.create_index(
            "uq_paper_trade_intent", "paper_trade_log", ["intent_id"],
            unique=True, postgresql_concurrently=True,
            postgresql_where=sa.text("intent_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("uq_paper_trade_intent", table_name="paper_trade_log")
    op.drop_index("idx_order_log_intent", table_name="order_log")
    op.drop_table("exec_intent_slice")
    op.drop_column("exec_intent", "stop_reason")
    op.drop_column("exec_intent", "place_attempted_at")
    op.drop_column("paper_trade_log", "intent_id")
    op.drop_column("order_log", "slice_index")
    op.drop_column("order_log", "intent_id")
