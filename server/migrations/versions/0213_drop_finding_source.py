# EXPAND-CONTRACT: phase=contract pair=0190
"""删除废弃列 `security_finding.source`（当前阶段无正式用户，用户裁定直接删、不做两步走）。

`scanner` 列自批185 起已是唯一扫描器列（`security_store.py` 全读写 scanner），
`source` 为零消费者残留；0165 之前的历史迁移 0145 基线已改直接建 scanner，
本迁移对全新库幂等（IF EXISTS），对存量库（prod）真删。

当前阶段按用户裁定不做 expand-contract 两步走——release 显式 `-e allow_contract=true` 放行 DDL 门。
将来真正进入生产治理阶段（有正式用户），此类破坏性变更再按两步走立法。

Revision ID: 0213
Revises: 0212
"""
from alembic import op

revision = "0213"
down_revision = "0212"


def upgrade() -> None:
    op.execute("ALTER TABLE security_finding DROP COLUMN IF EXISTS source")


def downgrade() -> None:
    # 受控回退：加回列并从 scanner 回填（当前阶段无正式用户，此路径仅为完整性）
    op.execute("ALTER TABLE security_finding ADD COLUMN IF NOT EXISTS source text")
    op.execute("UPDATE security_finding SET source = scanner WHERE source IS NULL")
