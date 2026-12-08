# EXPAND-CONTRACT: phase=contract pair=0190
"""批185 续（contract 步）：`security_finding` 删 `source` 列，收口 source→scanner 改名。

**承 0190（expand 步，早于本版多批已上产）**：0190 加 `scanner` 列 + 回填
`UPDATE security_finding SET scanner = source WHERE scanner IS NULL`，代码自批185 起
读写扫描器列一律走 `scanner`（`security_store.py:90/94/158/167`），`source` 已成零消费者残留。

**为什么现在删才安全（批111 两步走立法）**：
- 上一版代码（= 本版之前的全部已部署版本）已 0 处实读 `source`（全仓 grep 仅
  `schema_expectations.txt` 期望清单含它，本版同步删）——删除不破坏任何在跑代码；
- 回滚不变量成立：`rollback-tasks.yml` 只回代码、不回 schema，回滚落点代码只读
  `scanner` ⇒ 列删了回滚照样活；若 0190 单步 DROP，回滚落点（批185 前代码）实读
  `source` 会硬崩——这正是拆两步买来的性质。
- 0190 已先行上产跨多个发布，满足「expand 先行、contract 后至」的跨发布要求。

**上产通道**：阶段 4 破坏性 DDL 门会命中本版 `DROP COLUMN` ⇒ 本版 release 必须显式
`-e allow_contract=true`（contract 版人工标记，禁静默破坏性上产）。

Revision ID: 0213
Revises: 0212
"""
from alembic import op

revision = "0213"
down_revision = "0212"


def upgrade() -> None:
    op.execute("ALTER TABLE security_finding DROP COLUMN IF EXISTS source")


def downgrade() -> None:
    # 受控回退：加回列并从 scanner 回填（回滚落点代码不读该列，仅供数据考古）
    op.execute("ALTER TABLE security_finding ADD COLUMN IF NOT EXISTS source text")
    op.execute("UPDATE security_finding SET source = scanner WHERE source IS NULL")
