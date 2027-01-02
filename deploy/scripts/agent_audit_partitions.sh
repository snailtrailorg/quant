#!/usr/bin/env bash
# agent_audit 月分区预建巡检（D35 P0-2，层1 之外运维脚本；运行时 src/ 禁 DDL）。
# 迁移 0235 建当月+后两月；本脚本幂等补齐后续月份，由 quant 身份执行（cron/运维通道）。
# quant 为父表属主（拥有 schema CREATE），建分区后剥夺 quant 写权、授予 NOLOGIN 写角色
# INSERT/SELECT 并授予 quant SELECT；与迁移 0235 ACL 保持一致。
# 运行前须注入 QUANT_DB_URL（cd shared && set -a && . ./.env && set +a）。
set -euo pipefail

MONTHS_AHEAD=${1:-3}
DB_URL=${QUANT_DB_URL:-postgresql://quant@127.0.0.1:5432/quant}

# 用 python 标准库算精确年月边界（避开 GNU date 月份溢出差异）
SQL=$(python3 - "$MONTHS_AHEAD" <<'PY'
import sys
from datetime import datetime, timezone
now = datetime.now(timezone.utc)
n = int(sys.argv[1])
lines = ["BEGIN;"]
for offset in range(n):
    total = now.month - 1 + offset
    y, m = now.year + total // 12, total % 12 + 1
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    name = f"agent_audit_{y:04d}{m:02d}"
    lo = f"{y:04d}-{m:02d}-01 00:00:00+00"
    hi = f"{ny:04d}-{nm:02d}-01 00:00:00+00"
    lines.append(
        f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF agent_audit "
        f"FOR VALUES FROM ('{lo}') TO ('{hi}');"
    )
    lines.append(f"REVOKE ALL ON {name} FROM PUBLIC;")
    lines.append(f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {name} FROM quant;")
    lines.append(f"GRANT INSERT, SELECT ON {name} TO quant_audit_writer;")
    lines.append(f"GRANT SELECT ON {name} TO quant;")
lines += ["COMMIT;"]
print("\n".join(lines))
PY
)

psql "$DB_URL" -v ON_ERROR_STOP=1 -q <<< "$SQL"
# 逐分区后置断言：writer-only INSERT 触发器必须已启用（分区自动继承触发器）
missing=$(psql "$DB_URL" -v ON_ERROR_STOP=1 -q -tAc "
  SELECT c.relname FROM pg_inherits i
  JOIN pg_class c ON c.oid = i.inhrelid
  JOIN pg_class p ON p.oid = i.inhparent
  WHERE p.relname = 'agent_audit'
    AND NOT EXISTS (
      SELECT 1 FROM pg_trigger t
      WHERE t.tgrelid = c.oid AND t.tgname = 'trg_agent_audit_writer_only' AND t.tgenabled = 'O'
    )")
[ -z "$missing" ] || { echo "✗ 分区缺启用态 writer-only 触发器: $missing" >&2; exit 1; }
echo "OK: agent_audit 月分区巡检完成（$MONTHS_AHEAD 个月）"
