"""清理 strategy_config.params 中的历史遗留字段。

执行规则已迁移到任务级（migration 0221）：旧 volume_type/volume/volume_pct/price_type/
order_validity 不再被运行时读取；needs_daily/needs_minute 也早无消费者。本迁移一次性从所有
策略 params JSON 中移除这些键。enabled 列仍被旧架构路径读取，保留不动。

Revision ID: 0222
Revises: 0221
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0222"
down_revision = "0221"
branch_labels = None
depends_on = None

_LEGACY_KEYS = (
    "volume_type", "volume", "volume_pct", "price_type", "order_validity",
    "needs_daily", "needs_minute",
)


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, params FROM strategy_config")).fetchall()
    for sid, raw in rows:
        if raw is None:
            continue
        try:
            params = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        if not isinstance(params, dict):
            continue
        if not any(k in params for k in _LEGACY_KEYS):
            continue
        cleaned = {k: v for k, v in params.items() if k not in _LEGACY_KEYS}
        bind.exec_driver_sql(
            "UPDATE strategy_config SET params=%s WHERE id=%s",
            (json.dumps(cleaned, ensure_ascii=False), sid))


def downgrade() -> None:
    # 一次性清理：旧字段已无消费者，不恢复。
    pass
