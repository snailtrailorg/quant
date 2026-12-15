"""一次性数据修复：清理 158008.OF 滞留的完整性快照行（V2-5 遗留孤例）。

158008（华夏国证储能电池 ETF）的正确身份是 158008.XSHE（SM category=listed_fund，正常在册、
bar 更新到今天）。bar_1D 里另有一份旧代码格式 `158008.OF` 的历史残留（59 根、停在 2026-11-27），
已被手工 DELETE bar 清除，但完整性快照行滞留（V2-5 replace_all 按 symbol 集删，.OF 不在任何
sid 的 symbol 来源里→永不重扫命中→快照行永久滞留）。本迁移一次性 DELETE 该行。

V2-6 已把 replace_all 改为"扫描前 truncate 目标 sid"的 full refresh 语义，从机制上避免此类
滞留；本迁移只清历史孤例。dev/prod 实测 .OF 全表仅 1 条，精确删不误删 158008.XSHE。

当前阶段无正式用户、该快照行是旧缓存无独立价值：downgrade no-op（下次扫描按真源重建，不丢业务数据）。
DELETE FROM 不在 ROLLBACK_UNSAFE_PATTERNS，不触发破坏性迁移门（不加 allow_contract）。

Revision ID: 0219
Revises: 0218
"""
from alembic import op

revision = "0219"
down_revision = "0218"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM integrity_snapshot WHERE freq='1D' AND symbol='158008.OF'")


def downgrade() -> None:
    # no-op：滞留快照行已删除且无独立价值；下次扫描按真源重建。无需恢复。
    pass
