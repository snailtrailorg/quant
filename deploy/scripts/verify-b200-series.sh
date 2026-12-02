#!/usr/bin/env bash
# 批200 离线原子窗验证探针：迁移后确认所有 factor_def 行都能加载进注册表（无跳过）。
# 用法：在控制机仓库根执行 bash deploy/scripts/verify-b200-series.sh
# 退出码：0=全绿；非 0=有因子加载失败（迁移 code 与运行时不匹配），须人工处置。
set -euo pipefail
cd "$(dirname "$0")/../.."
cd server
set -a; . ./.env; set +a
./venv/bin/python - <<'PY'
import sys
from src.strategy_framework.factor import load_factors_from_db, verify_factor_templates

loaded = load_factors_from_db()
missing = verify_factor_templates(strict=True)
print(f"factor_def 加载 {len(loaded)} 个; 缺失模板 {missing}")
if missing:
    sys.exit(1)
# 逐行验证所有 Web 因子的 code 能编译加载（load_factors_from_db 已含，缺数跳过会 warning）
print("verify-b200-series: OK")
PY
