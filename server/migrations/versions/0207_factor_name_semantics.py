# EXPAND-CONTRACT: phase=contract pair=0206
"""批215：因子字段语义终态——可读名 name(JSONB) + 标识 identifier + 适配域 domain。

承 0206（加 identifier/name_json/domain 并回填）。本步删链上残留旧列
（0023 的 name TEXT、category、0204 的 display_name_json），把 name_json
改名为 name——从此「名字」字段语义正确：name=可读名 JSONB，identifier=机器 ID。

无 expand-contract/三态/回滚门（开发阶段治理禁止）；一条普通迁移。

Revision ID: 0207
Revises: 0206
"""
from alembic import op

revision = "0207"
down_revision = "0206"


def upgrade() -> None:
    # 0197 触发器函数体引用 OLD.name（此时 name 还是 TEXT ID）——终态 name 变 JSONB 字典，
    # 报错文案改用 OLD.identifier。先重建函数（CREATE OR REPLACE 保留 OID，已绑定 trigger 不受影响）。
    op.execute("""CREATE OR REPLACE FUNCTION factor_def_readonly_guard() RETURNS trigger AS $fn$
    BEGIN
      IF OLD.read_only AND coalesce(current_setting('quant.allow_template_write', true), '') <> 'on' THEN
        RAISE EXCEPTION 'factor_def row % is read-only (template)', OLD.identifier;
      END IF;
      RETURN COALESCE(NEW, OLD);
    END
    $fn$ LANGUAGE plpgsql""")
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS category")
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS display_name_json")
    op.execute("ALTER TABLE factor_def DROP COLUMN IF EXISTS name")       # 0023 的旧 ID 列
    op.execute("ALTER TABLE factor_def RENAME COLUMN name_json TO name")  # 可读名 JSONB


def downgrade() -> None:
    # 终态不依赖旧列，downgrade 主要用于重建环境：回到 name_json 形态
    op.execute("ALTER TABLE factor_def RENAME COLUMN name TO name_json")
