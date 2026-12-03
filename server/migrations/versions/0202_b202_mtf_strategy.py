"""批202 MTF 多时间框架策略：strategy_config 增 4 列（非破坏性）。

signal_freq / exec_freq 空串=单频策略（走原 on_bar）；两者都配=MTF 策略（双回调）。
signal_trigger 仅 pre_open；intent_ttl_min 整数分钟，默认 240。

Revision ID: 0202
Revises: 0201
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0202"
down_revision = "0201"


def upgrade() -> None:
    op.add_column("strategy_config", sa.Column(
        "signal_freq", sa.String(16), nullable=False, server_default=""))
    op.add_column("strategy_config", sa.Column(
        "exec_freq", sa.String(16), nullable=False, server_default=""))
    op.add_column("strategy_config", sa.Column(
        "signal_trigger", sa.String(16), nullable=False, server_default="pre_open"))
    op.add_column("strategy_config", sa.Column(
        "intent_ttl_min", sa.Integer(), nullable=False, server_default="240"))
    op.create_check_constraint(
        "ck_strategy_config_signal_freq", "strategy_config",
        "signal_freq IN ('', 'bar_daily')")
    op.create_check_constraint(
        "ck_strategy_config_exec_freq", "strategy_config",
        "exec_freq IN ('', 'bar_minute')")
    op.create_check_constraint(
        "ck_strategy_config_signal_trigger", "strategy_config",
        "signal_trigger = 'pre_open'")
    op.create_check_constraint(
        "ck_strategy_config_intent_ttl_min", "strategy_config",
        "intent_ttl_min BETWEEN 1 AND 10080")


def downgrade() -> None:
    op.drop_constraint("ck_strategy_config_intent_ttl_min", "strategy_config", type_="check")
    op.drop_constraint("ck_strategy_config_signal_trigger", "strategy_config", type_="check")
    op.drop_constraint("ck_strategy_config_exec_freq", "strategy_config", type_="check")
    op.drop_constraint("ck_strategy_config_signal_freq", "strategy_config", type_="check")
    op.drop_column("strategy_config", "intent_ttl_min")
    op.drop_column("strategy_config", "signal_trigger")
    op.drop_column("strategy_config", "exec_freq")
    op.drop_column("strategy_config", "signal_freq")
