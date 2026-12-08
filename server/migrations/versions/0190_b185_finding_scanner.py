# EXPAND-CONTRACT: phase=expand pair=0213
"""批185：`security_finding` 扫描器列（现基线 0145 已直接建为 `scanner`）。

历史：原分两步走（0190 expand 加 scanner + 回填 → 0213 contract DROP source）。
2026-12-08 用户裁定「开发阶段不做迁移治理，重建 dev 基线推进」——基线 0145 直接把
该列建为 `scanner`（含 UNIQUE/索引），本迁移退化为幂等 no-op（生产库已部署过，不受影响：
其 scanner 列由本迁移历史执行加回、source 列仍在——生产库不重建，保持现状）。

`security_component.source` 是**域**（pip/os/binary），finding 的 scanner 是**扫描器**
（grype）——同名不同义的问题在基线里已不存在。

Revision ID: 0190
Revises: 0189
"""
from alembic import op

revision = "0190"
down_revision = "0189"


def upgrade() -> None:
    # 幂等 no-op：基线 0145 已建 scanner；老库（生产）本迁移历史已加过 scanner。
    op.execute("ALTER TABLE security_finding ADD COLUMN IF NOT EXISTS scanner text")


def downgrade() -> None:
    op.execute("ALTER TABLE security_finding DROP COLUMN IF EXISTS scanner")
