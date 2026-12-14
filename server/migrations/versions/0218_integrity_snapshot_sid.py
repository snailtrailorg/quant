"""完整性快照表加 sid 列（V2-5 按 sid 拆页签）。

快照表原本只有 (freq,symbol)，同一 freq 混多个数据集 sid。本迁移加 sid 派生属性列
（可索引、允许 NULL、不进唯一键），使 SQL 可 WHERE freq=? AND sid=? 分页/聚合/覆盖。
存量 1D 行按 SM category + crypto 后缀回填；SM 未登记 symbol（如 158008.OF）回填 NULL
（存库不丢，归 __unclassified__ 伪页签，扫描时 warning 计数）。

当前阶段无正式用户，加列 additive 直接改对，不做 expand-contract 两步走。
Revision ID: 0218
Revises: 0217
"""
from alembic import op

revision = "0218"
down_revision = "0217"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE integrity_snapshot ADD COLUMN sid text")
    op.execute(
        "CREATE INDEX ix_integrity_snapshot_freq_sid "
        "ON integrity_snapshot (freq, sid, scanned_at)")
    # 存量回填（prod 仅 freq='1D' 有数据，~11047 行）——与 sid_for_integrity_row 同口径：
    # crypto 按后缀；SM category stock/convertible/listed_fund/fund/reits 归一；未登记→NULL。
    op.execute("""
        UPDATE integrity_snapshot i SET sid = CASE
          WHEN i.symbol LIKE '%.XBIN' THEN 'binance_perp_daily'
          WHEN i.symbol LIKE '%.XOKX' THEN 'okx_perp_daily'
          ELSE CASE s.category
            WHEN 'stock'       THEN 'astock_daily'
            WHEN 'convertible' THEN 'cb_daily'
            WHEN 'listed_fund' THEN 'listed_fund_daily'
            WHEN 'fund'        THEN 'listed_fund_daily'
            WHEN 'reits'       THEN 'listed_fund_daily'
            ELSE NULL END
        END
        FROM security_master s
        WHERE s.vt_symbol = i.symbol AND i.freq = '1D'
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_integrity_snapshot_freq_sid")
    op.execute("ALTER TABLE integrity_snapshot DROP COLUMN sid")
