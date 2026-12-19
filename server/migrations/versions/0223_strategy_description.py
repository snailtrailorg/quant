"""策略描述字段：strategy_config 增加 description 列。

策略列表新增「描述」列；旧策略回填空字符串。

Revision ID: 0223
Revises: 0222
"""
import sqlalchemy as sa
from alembic import op

revision = "0223"
down_revision = "0222"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "strategy_config",
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("strategy_config", "description")
