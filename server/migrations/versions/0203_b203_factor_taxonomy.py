"""批203：因子类型正名 + 通用多周期配置（forward，不动已部署 0202）。

- factor_def.type: 'python' → 'bar_factor'（只改 type 值，code 不变）
- strategy_config 增 freqs(jsonb) / subscribes_tick(bool)（保留 0202 旧列，contract 步另 DROP）
- 新表 strategy_schedule：DB cron 声明载体（cron 表达式 + tz + 固定回调名）
- tick_factor 供给：stream_tick 从 L2 占位升格（代码层，无 DDL）

Revision ID: 0203
Revises: 0202
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op
from sqlalchemy import text

revision = "0203"
down_revision = "0202"


def upgrade() -> None:
    # 1) 因子类型正名（只读模板行需 GUC 覆盖 0197 守卫）
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(text("UPDATE factor_def SET type='bar_factor' WHERE type='python'"))
    conn.execute(text("RESET quant.allow_template_write"))
    # 2) strategy_config 增列（保留 0202 旧列，兼容期双写）
    op.add_column("strategy_config", sa.Column(
        "freqs", postgresql.JSONB(), nullable=False, server_default='[]'))
    op.add_column("strategy_config", sa.Column(
        "subscribes_tick", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint(
        "ck_strategy_config_freqs_array", "strategy_config",
        "freqs IS NULL OR jsonb_typeof(freqs) = 'array'")
    # 3) DB cron 声明载体
    op.create_table(
        "strategy_schedule",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("strategy_id", sa.Text(), nullable=False),
        sa.Column("tid", sa.Text(), nullable=True),      # 实盘任务 id（空=策略级）
        sa.Column("cron", sa.Text(), nullable=False),
        sa.Column("tz", sa.Text(), nullable=False, server_default="Asia/Shanghai"),
        sa.Column("callback", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_fire", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index("ix_strategy_schedule_tid", "strategy_schedule", ["tid"])


def downgrade() -> None:
    op.drop_index("ix_strategy_schedule_tid", "strategy_schedule")
    op.drop_table("strategy_schedule")
    op.drop_constraint("ck_strategy_config_freqs_array", "strategy_config", type_="check")
    op.drop_column("strategy_config", "subscribes_tick")
    op.drop_column("strategy_config", "freqs")
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(text("UPDATE factor_def SET type='python' WHERE type='bar_factor'"))
    conn.execute(text("RESET quant.allow_template_write"))
