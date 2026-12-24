# EXPAND-CONTRACT: phase=offline-atomic reason="批235 执行策略声明层：ADD exec_timing/exec_vwap_min，重建只读 guard 后 DROP 死列 signal_trigger/intent_ttl_min，建 exec_intent；当前阶段无正式用户、无旧代码重叠窗，升级/降级已在 chain_scratch 实证" backup="release 管道阶段4全库 pg_dump 备份产物（保留至冒烟通过）" restore=rehearsed
"""批235 执行策略声明层：strategy_config 执行时点列 + 退役死列 + exec_intent 意图表。

- strategy_config 新增 exec_timing/exec_vwap_min（含 CHECK）；重建只读 guard 纳入新列并
  移除被 DROP 的 signal_trigger/intent_ttl_min 引用；
- DROP 死列 signal_trigger/intent_ttl_min 与旧 CHECK；
- 新增 exec_intent（延迟执行意图持久化，幂等键 intent_key）。

Revision ID: 0232
Revises: 0231
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0232"
down_revision = "0231"
branch_labels = None
depends_on = None


def _guard_sql(*, include_dead: bool, include_exec: bool) -> str:
    dead = (
        "               OR NEW.signal_trigger IS DISTINCT FROM OLD.signal_trigger\n"
        "               OR NEW.intent_ttl_min IS DISTINCT FROM OLD.intent_ttl_min\n"
    ) if include_dead else ""
    ex = (
        "               OR NEW.exec_timing IS DISTINCT FROM OLD.exec_timing\n"
        "               OR NEW.exec_vwap_min IS DISTINCT FROM OLD.exec_vwap_min\n"
    ) if include_exec else ""
    return f"""CREATE OR REPLACE FUNCTION strategy_config_readonly_guard() RETURNS trigger AS $$
    BEGIN
        IF OLD.read_only AND coalesce(current_setting('quant.allow_template_write', true), '') <> 'on' THEN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'strategy_config row % is read-only (template)', OLD.id;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.name IS DISTINCT FROM OLD.name
               OR NEW.description IS DISTINCT FROM OLD.description
               OR NEW.type IS DISTINCT FROM OLD.type
               OR NEW.symbol IS DISTINCT FROM OLD.symbol
               OR NEW.adapter IS DISTINCT FROM OLD.adapter
               OR NEW.factors IS DISTINCT FROM OLD.factors
               OR NEW.aggregator IS DISTINCT FROM OLD.aggregator
               OR NEW.risk IS DISTINCT FROM OLD.risk
               OR NEW.params IS DISTINCT FROM OLD.params
               OR NEW.drive_freq IS DISTINCT FROM OLD.drive_freq
               OR NEW.signal_freq IS DISTINCT FROM OLD.signal_freq
               OR NEW.exec_freq IS DISTINCT FROM OLD.exec_freq
{dead}{ex}               OR NEW.freqs IS DISTINCT FROM OLD.freqs
               OR NEW.subscribes_tick IS DISTINCT FROM OLD.subscribes_tick
               OR NEW.factor_ids IS DISTINCT FROM OLD.factor_ids
               OR NEW.trigger_on IS DISTINCT FROM OLD.trigger_on
               OR NEW.template_key IS DISTINCT FROM OLD.template_key
               OR NEW.read_only IS DISTINCT FROM OLD.read_only
               OR NEW.derived_from IS DISTINCT FROM OLD.derived_from THEN
                RAISE EXCEPTION 'strategy_config row % is read-only (template)', OLD.id;
            END IF;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END $$ LANGUAGE plpgsql"""


def upgrade() -> None:
    op.add_column("strategy_config", sa.Column(
        "exec_timing", sa.String(16), nullable=False, server_default=""))
    op.add_column("strategy_config", sa.Column(
        "exec_vwap_min", sa.Integer(), nullable=False, server_default="5"))
    op.create_check_constraint(
        "ck_strategy_config_exec_timing", "strategy_config",
        "exec_timing IN ('', 'immediate', 'next_open', 'next_vwap')")
    op.create_check_constraint(
        "ck_strategy_config_exec_vwap_min", "strategy_config",
        "exec_vwap_min BETWEEN 1 AND 60")
    # guard 必须在 DROP 旧列之前重建，否则 PL/pgSQL 函数体残留旧列引用致写入失败
    op.execute(_guard_sql(include_dead=False, include_exec=True))
    op.drop_constraint("ck_strategy_config_intent_ttl_min", "strategy_config", type_="check")
    op.drop_constraint("ck_strategy_config_signal_trigger", "strategy_config", type_="check")
    op.drop_column("strategy_config", "intent_ttl_min")
    op.drop_column("strategy_config", "signal_trigger")

    op.create_table(
        "exec_intent",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("intent_key", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("strategy_id", sa.Text()),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("knowledge_ts", sa.DateTime(timezone=True)),
        sa.Column("event_ts", sa.DateTime(timezone=True)),
        sa.Column("signal_ts", sa.DateTime(timezone=True)),
        sa.Column("trigger_on", sa.Text()),
        sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("volume_explicit", sa.Float()),
        sa.Column("volume_type", sa.Text()),
        sa.Column("volume", sa.Float()),
        sa.Column("volume_pct", sa.Float()),
        sa.Column("planned_volume", sa.Float()),
        sa.Column("price_type", sa.Text()),
        sa.Column("order_validity", sa.Text()),
        sa.Column("reason", sa.Text()),
        sa.Column("exec_policy", sa.Text(), nullable=False),
        sa.Column("execute_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("execute_by", sa.DateTime(timezone=True), nullable=False),
        sa.Column("vwap_minutes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("filled_volume", sa.Float(), nullable=False, server_default="0"),
        sa.Column("avg_fill_price", sa.Float()),
        sa.Column("expire_reason", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("action IN ('BUY', 'SELL')", name="ck_exec_intent_action"),
        sa.CheckConstraint(
            "status IN ('pending', 'executing', 'done', 'expired', 'cancelled', 'failed')",
            name="ck_exec_intent_status"),
    )
    op.create_index("idx_exec_intent_task_status_due", "exec_intent",
                    ["task_id", "status", "execute_after"])
    op.create_index("uq_exec_intent_key", "exec_intent", ["intent_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_exec_intent_key", table_name="exec_intent")
    op.drop_index("idx_exec_intent_task_status_due", table_name="exec_intent")
    op.drop_table("exec_intent")
    op.add_column("strategy_config", sa.Column(
        "signal_trigger", sa.String(16), nullable=False, server_default="pre_open"))
    op.add_column("strategy_config", sa.Column(
        "intent_ttl_min", sa.Integer(), nullable=False, server_default="240"))
    op.create_check_constraint(
        "ck_strategy_config_signal_trigger", "strategy_config",
        "signal_trigger = 'pre_open'")
    op.create_check_constraint(
        "ck_strategy_config_intent_ttl_min", "strategy_config",
        "intent_ttl_min BETWEEN 1 AND 10080")
    # 还原 0231 版 guard（含 trigger_on、不含新列）
    op.execute(_guard_sql(include_dead=True, include_exec=False))
    op.drop_constraint("ck_strategy_config_exec_vwap_min", "strategy_config", type_="check")
    op.drop_constraint("ck_strategy_config_exec_timing", "strategy_config", type_="check")
    op.drop_column("strategy_config", "exec_vwap_min")
    op.drop_column("strategy_config", "exec_timing")
