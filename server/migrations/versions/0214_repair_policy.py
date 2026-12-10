"""数据同步统一规划：sync_gap 加策略建议列 + 修复阈值 seed（方案 §10.2）。

- sync_gap.suggested_strategy：系统策略选择器输出（逐标的/按日批量/全量/不补/待评估）
- sync_gap.profile：缺口画像快照 jsonb（可观测/可复现，非人工结论）
- system_config 修复阈值 4 键 + fallback（读取失败用代码默认值 + warning）

当前阶段无正式用户（用户裁定），不做 expand-contract 两步走——直接改对。
Revision ID: 0214
Revises: 0213
"""
from alembic import op

revision = "0214"
down_revision = "0213"


def upgrade() -> None:
    op.execute("ALTER TABLE sync_gap ADD COLUMN IF NOT EXISTS suggested_strategy text")
    op.execute("ALTER TABLE sync_gap ADD COLUMN IF NOT EXISTS profile jsonb")
    op.execute(
        "INSERT INTO system_config (key, value, value_type, description) VALUES "
        "('repair_sparse_max_symbols', '50', 'int', '回补：N小于此值选逐标的'), "
        "('repair_cluster_min_ratio', '0.3', 'float', '回补：同段占比门槛'), "
        "('repair_api_budget', '2000', 'int', '回补：单次API次数上界，超出转确认'), "
        "('repair_cost_weight_rows', '1.0', 'float', '回补：行数成本权重'), "
        "('repair_lazy_enabled', 'true', 'bool', 'lazy read-repair 总闸（false=只读不自动修）') "
        "ON CONFLICT (key) DO NOTHING")


def downgrade() -> None:
    op.execute("ALTER TABLE sync_gap DROP COLUMN IF EXISTS profile")
    op.execute("ALTER TABLE sync_gap DROP COLUMN IF EXISTS suggested_strategy")
    op.execute("DELETE FROM system_config WHERE key IN "
               "('repair_sparse_max_symbols', 'repair_cluster_min_ratio', "
               "'repair_api_budget', 'repair_cost_weight_rows', 'repair_lazy_enabled')")
