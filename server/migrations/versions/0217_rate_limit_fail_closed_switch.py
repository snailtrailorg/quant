"""rate_limit fail-closed 降级开关（V2-4b）。

per-api 限流闸 Valkey 故障时，critical 写路径默认 fail-open（灰度安全侧）；
运维置该键为 'true' 才启用 fail-closed（跳过本次拉取+告警，不裸放行打爆上游配额）。
缺失/false/0/off/no 一律 fail-open——与代码 _fail_closed_enabled 语义一致。

Revision ID: 0217_rate_limit_fail_closed_switch
Revises: 0216_integrity_snapshot
"""
from alembic import op

revision = "0217"
down_revision = "0216"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO system_config (key, value, value_type, description, updated_by) VALUES "
        "('rate_limit_fail_closed_enabled', 'false', 'bool', "
        "'per-api 限流闸 Valkey 故障 fail-closed 开关；false/缺失=fail-open(灰度默认)，"
        "仅显式 true=fail-closed(跳过本次API拉取+告警)', 'migration') "
        "ON CONFLICT (key) DO NOTHING")


def downgrade() -> None:
    op.execute("DELETE FROM system_config WHERE key='rate_limit_fail_closed_enabled'")
