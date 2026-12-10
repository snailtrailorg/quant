"""给 sync_gap.profile（批204 加的 jsonb 画像列）补 object 类型守卫 CHECK。

纪律（tests/test_jsonb_columns_guarded.py）：每个 json/jsonb 列必须有类型守卫，
否则 json.dumps(json.dumps(x)) 双重编码会静默降级成 jsonb 字符串，读端兜底自愈、
只有 `col->>'k'` 消费方悄悄失效。profile 是画像快照（object），按 object 律。

0214 已上产（列已存在），本迁移只加约束（幂等 IF NOT EXISTS）。
当前阶段无正式用户（用户裁定），不做 expand-contract 两步走。
Revision ID: 0215
Revises: 0214
"""
from alembic import op

revision = "0215"
down_revision = "0214"


def upgrade() -> None:
    # PG ADD CONSTRAINT 无 IF NOT EXISTS——用 DO 块幂等
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint
                           WHERE conname='ck_sync_gap_profile_object') THEN
                ALTER TABLE sync_gap ADD CONSTRAINT ck_sync_gap_profile_object
                    CHECK (profile IS NULL OR jsonb_typeof(profile) = 'object');
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE sync_gap DROP CONSTRAINT IF EXISTS ck_sync_gap_profile_object")
