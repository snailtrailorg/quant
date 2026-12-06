# EXPAND-CONTRACT: phase=expand pair=0207
"""批214 expand 步：factor_def 加 identifier/name_json/domain 三新列 + 逐字回填。

按用户裁定走 expand-contract 两步走（旧列权威 + 新列影子写）：本步只加列回填，
代码继续读写旧列、行为零变化；contract 步（0207）再切读新列 + 删旧列。

回填撞 0197 只读守卫（OLD.read_only），照 0201 先例 SET LOCAL GUC 覆盖。

Revision ID: 0206
Revises: 0204
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy import text

revision = "0206"
down_revision = "0204"


def upgrade() -> None:
    op.add_column("factor_def", sa.Column("identifier", sa.Text(), nullable=True))
    op.add_column("factor_def", sa.Column("name_json", postgresql.JSONB(), nullable=True))
    op.add_column("factor_def", sa.Column("domain", sa.Text(), nullable=True))
    # 只读模板行需 GUC 覆盖（0197 守卫；0201:73/92 先例）
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    op.execute("UPDATE factor_def SET identifier=name, "
               "name_json=display_name_json, domain=category")
    conn.execute(text("RESET quant.allow_template_write"))
    op.create_unique_constraint("uq_factor_def_identifier", "factor_def", ["identifier"])
    # JSONB 守卫（test_jsonb_columns_guarded）：NULL 放行，对象值须为 jsonb object
    op.execute("ALTER TABLE factor_def ADD CONSTRAINT ck_factor_def_name_json_object "
               "CHECK (name_json IS NULL OR jsonb_typeof(name_json)='object'::text)")
    # 旧列 display_name_json 同款守卫（批212 遗漏，本批顺手补齐）
    op.execute("ALTER TABLE factor_def ADD CONSTRAINT ck_factor_def_display_name_json_object "
               "CHECK (display_name_json IS NULL OR jsonb_typeof(display_name_json)='object'::text)")


def downgrade() -> None:
    op.execute("ALTER TABLE factor_def DROP CONSTRAINT IF EXISTS ck_factor_def_name_json_object")
    op.execute("ALTER TABLE factor_def DROP CONSTRAINT IF EXISTS ck_factor_def_display_name_json_object")
    op.drop_constraint("uq_factor_def_identifier", "factor_def", type_="unique")
    op.drop_column("factor_def", "domain")
    op.drop_column("factor_def", "name_json")
    op.drop_column("factor_def", "identifier")
