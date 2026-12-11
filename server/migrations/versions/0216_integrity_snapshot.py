"""完整性扫描快照表（方案《完整性扫描持久化和策略回补UI》§3）。

- 粒度 `(freq, symbol)` 唯一，每 freq 每标的仅一行，手动扫描重扫覆盖。
- 存总体比例 pct/status + 指向派生视图 sync_gap 的聚合指针 gap_segments/gap_days；
  **不重复存缺口日期**（明细在 sync_gap，派生视图非真源）。
- crypto 24/7 口径由 data_platform.integrity.expected_bars 统一算，本表只存结果。

当前阶段无正式用户（用户裁定），不做 expand-contract 两步走。
Revision ID: 0216
Revises: 0215
"""
from alembic import op

revision = "0216"
down_revision = "0215"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS integrity_snapshot (
          id            bigserial PRIMARY KEY,
          freq          text NOT NULL,
          symbol        text NOT NULL,
          local_count   int  NOT NULL,
          first         date,
          last          date,
          expected      int  NOT NULL,
          suspended_days int NOT NULL DEFAULT 0,
          pct           numeric(5,2) NOT NULL,
          status        text NOT NULL,
          gap_segments  int  NOT NULL DEFAULT 0,
          gap_days      int  NOT NULL DEFAULT 0,
          suggested_strategy text,
          scanned_at    timestamptz NOT NULL DEFAULT now(),
          UNIQUE (freq, symbol)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_integrity_snapshot_freq_scanned "
               "ON integrity_snapshot (freq, scanned_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS integrity_snapshot")
