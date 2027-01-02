"""批254 D35 P0-2：智能体四业务表 + agent_audit 月分区哈希链 + 只读视图。

- 词表 CHECK 唯一真源 = 层1 data_platform/agent_event_vocab.py（迁移只读层1，禁导层2）；
- agent_audit 按月分区，PRIMARY KEY (event_seq, created_at)，序列 + advisory 事务锁分配全局单调
  event_seq；只追加（BEFORE UPDATE/DELETE 触发器 + quant INSERT 权限剥夺 + BEFORE INSERT 写角色强制），
  审计写入须同事务 SET LOCAL ROLE quant_audit_writer（角色由 michael 预建 NOLOGIN，不在迁移重复创建）；
- 预建当月与后续两月分区，巡检由 deploy/scripts/agent_audit_partitions.sh 补齐。
纯 expand，upgrade 无 DROP/RENAME/TYPE。

Revision ID: 0235
Revises: 0234
"""
from __future__ import annotations

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from src.data_platform.agent_event_vocab import (
    AUDIT_ACTIONS,
    AUDIT_OUTCOMES,
    APPROVAL_STATES,
    MESSAGE_ROLES,
)

revision = "0235"
down_revision = "0234"
branch_labels = None
depends_on = None

_AUDIT_PARTITIONS_AHEAD = 3


def _in_clause(values: tuple[str, ...]) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def _month_bounds(year: int, month: int) -> tuple[str, str]:
    if month == 12:
        ny, nm = year + 1, 1
    else:
        ny, nm = year, month + 1
    return (f"{year:04d}-{month:02d}-01 00:00:00+00",
            f"{ny:04d}-{nm:02d}-01 00:00:00+00")


def upgrade() -> None:
    op.create_table(
        "agent_conversation",
        sa.Column("conversation_id", sa.Text(), primary_key=True),
        sa.Column("actor_user_id", sa.Text(), nullable=False),
        sa.Column("origin_channel", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_agent_conversation_actor", "agent_conversation",
                    ["actor_user_id", "updated_at"])

    op.create_table(
        "agent_message",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("actor_user_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["conversation_id"], ["agent_conversation.conversation_id"]),
        sa.CheckConstraint(f"role IN ({_in_clause(MESSAGE_ROLES)})", name="ck_agent_message_role"),
    )
    op.create_index("ix_agent_message_conv", "agent_message", ["conversation_id", "id"])
    op.create_index("ix_agent_message_actor", "agent_message", ["actor_user_id", "created_at"])

    op.create_table(
        "agent_channel_session_ref",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("actor_user_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("channel_ref", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["conversation_id"], ["agent_conversation.conversation_id"]),
        sa.UniqueConstraint("actor_user_id", "conversation_id", "channel", "channel_ref",
                            name="uq_agent_channel_ref"),
    )
    op.create_index("ix_agent_channel_ref_lookup", "agent_channel_session_ref",
                    ["actor_user_id", "channel", "channel_ref"])

    op.create_table(
        "agent_approval",
        sa.Column("approval_id", sa.Text(), primary_key=True),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("actor_user_id", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("normalized_args", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("approval_nonce", sa.Text(), nullable=False, unique=True),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_key", sa.Text(), nullable=True),
        sa.Column("outcome_status", sa.Text(), nullable=True),
        sa.Column("outcome_result", sa.dialects.postgresql.JSONB(), nullable=True),
        sa.Column("outcome_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["conversation_id"], ["agent_conversation.conversation_id"]),
        sa.CheckConstraint(f"state IN ({_in_clause(APPROVAL_STATES)})", name="ck_agent_approval_state"),
        sa.CheckConstraint("jsonb_typeof(normalized_args) = 'object'",
                           name="ck_agent_approval_args_object"),
        sa.CheckConstraint("outcome_result IS NULL OR jsonb_typeof(outcome_result) = 'object'",
                           name="ck_agent_approval_outcome_result_object"),
    )
    op.create_index("ix_agent_approval_actor", "agent_approval", ["actor_user_id", "created_at"])
    op.create_index("ix_agent_approval_lease", "agent_approval", ["state", "lease_expires_at"])

    op.execute("CREATE SEQUENCE agent_audit_event_seq_seq AS BIGINT START 1")
    op.create_table(
        "agent_audit",
        sa.Column("event_seq", sa.BigInteger(), nullable=False,
                  server_default=sa.text("nextval('agent_audit_event_seq_seq')")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("actor_user_id", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("ts", sa.Text(), nullable=False),
        sa.Column("detail_digest", sa.Text(), nullable=False),
        sa.Column("kid", sa.Text(), nullable=False),
        sa.Column("prev_hash", sa.Text(), nullable=False),
        sa.Column("entry_hash", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("event_seq", "created_at"),
        sa.CheckConstraint(f"action IN ({_in_clause(AUDIT_ACTIONS)})", name="ck_agent_audit_action"),
        sa.CheckConstraint(f"outcome IN ({_in_clause(AUDIT_OUTCOMES)})", name="ck_agent_audit_outcome"),
        postgresql_partition_by="RANGE (created_at)",
    )

    now = datetime.now(timezone.utc)
    base_year, base_month = now.year, now.month
    for offset in range(_AUDIT_PARTITIONS_AHEAD):
        total = base_month - 1 + offset
        y, m = base_year + total // 12, total % 12 + 1
        lo, hi = _month_bounds(y, m)
        op.execute(
            f"CREATE TABLE IF NOT EXISTS agent_audit_{y:04d}{m:02d} "
            f"PARTITION OF agent_audit FOR VALUES FROM ('{lo}') TO ('{hi}')"
        )

    op.execute("""
        CREATE OR REPLACE FUNCTION agent_audit_append_only() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'agent_audit is append-only: % %', TG_OP, TG_TABLE_NAME
                USING ERRCODE = '42501';
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_agent_audit_append_only
        BEFORE UPDATE OR DELETE ON agent_audit
        FOR EACH ROW EXECUTE FUNCTION agent_audit_append_only()
    """)
    # quant ∈ quant_audit_writer 默认 INHERIT，单靠 REVOKE 无法剥夺继承来的 INSERT；
    # BEFORE INSERT 触发器把写权限强制绑定到同事务 SET LOCAL ROLE 后的 current_user。
    op.execute("""
        CREATE OR REPLACE FUNCTION agent_audit_writer_only() RETURNS trigger AS $$
        BEGIN
            IF current_user <> 'quant_audit_writer' THEN
                RAISE EXCEPTION 'agent_audit insert requires quant_audit_writer role (current=%)',
                    current_user USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_agent_audit_writer_only
        BEFORE INSERT ON agent_audit
        FOR EACH ROW EXECUTE FUNCTION agent_audit_writer_only()
    """)

    op.execute("""
        CREATE OR REPLACE VIEW agent_audit_view AS
        SELECT event_seq, created_at, actor_user_id, action, target, outcome,
               ts, detail_digest, kid, prev_hash, entry_hash
        FROM agent_audit
    """)

    # 审计写角色 NOLOGIN 已由 michael 预建并 GRANT 给 quant（admin=false）；迁移不重复创建。
    # quant 为属主（可巡检建月分区），显式 ACL 仅保留 SELECT；INSERT 须同事务切 NOLOGIN
    # quant_audit_writer 并由 trg_agent_audit_writer_only 强制校验 current_user（堵住角色继承）；
    # 该角色无 schema CREATE 权、无权限变更能力，UPDATE/DELETE 由触发器禁。
    op.execute("GRANT USAGE ON SCHEMA public TO quant_audit_writer")
    op.execute("REVOKE CREATE ON SCHEMA public FROM quant_audit_writer")
    op.execute("GRANT USAGE ON SEQUENCE agent_audit_event_seq_seq TO quant_audit_writer")
    op.execute("REVOKE ALL ON agent_audit FROM PUBLIC")
    op.execute("REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON agent_audit FROM quant")
    op.execute("GRANT INSERT, SELECT ON agent_audit TO quant_audit_writer")
    op.execute("GRANT SELECT ON agent_audit, agent_audit_view TO quant")
    op.execute("""
        DO $$
        DECLARE part text;
        BEGIN
            FOR part IN SELECT c.relname FROM pg_inherits i
                        JOIN pg_class c ON c.oid = i.inhrelid
                        JOIN pg_class p ON p.oid = i.inhparent
                        WHERE p.relname = 'agent_audit' LOOP
                EXECUTE format('REVOKE ALL ON %I FROM PUBLIC', part);
                EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON %I FROM quant', part);
                EXECUTE format('GRANT INSERT, SELECT ON %I TO quant_audit_writer', part);
                EXECUTE format('GRANT SELECT ON %I TO quant', part);
            END LOOP;
        END $$;
    """)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS agent_audit_view")
    op.execute("DROP TRIGGER IF EXISTS trg_agent_audit_append_only ON agent_audit")
    op.execute("DROP TRIGGER IF EXISTS trg_agent_audit_writer_only ON agent_audit")
    op.execute("DROP FUNCTION IF EXISTS agent_audit_append_only()")
    op.execute("DROP FUNCTION IF EXISTS agent_audit_writer_only()")
    op.execute("""
        DO $$
        DECLARE part text;
        BEGIN
            FOR part IN SELECT c.relname FROM pg_class c
                        JOIN pg_inherits i ON i.inhrelid = c.oid
                        JOIN pg_class p ON p.oid = i.inhparent
                        WHERE p.relname = 'agent_audit' LOOP
                EXECUTE format('DROP TABLE IF EXISTS %I', part);
            END LOOP;
        END $$;
    """)
    op.drop_table("agent_audit")
    op.execute("DROP SEQUENCE IF EXISTS agent_audit_event_seq_seq")
    op.drop_table("agent_approval")
    op.drop_table("agent_channel_session_ref")
    op.drop_table("agent_message")
    op.drop_table("agent_conversation")
