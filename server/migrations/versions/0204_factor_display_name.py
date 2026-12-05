"""批212：factor_def 加 display_name_json 多语言显示名列。

JSONB 存 {zh, en, zh-tw}——用户只输入一个显示名，程序按当前 locale 写对应键；
展示按固定顺序回退（见方案）。name 仍是稳定 ID，本列只做可读展示。

Downgrade：按批111门两步走——先回滚代码到不含本列的版本，再 DROP COLUMN；
禁止新代码 SELECT 不存在的列被 factor.py 整体 except 吞掉全部因子。

Revision ID: 0204
Revises: 0203
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0204"
down_revision = "0203"


def upgrade() -> None:
    op.add_column(
        "factor_def",
        sa.Column("display_name_json", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("factor_def", "display_name_json")
