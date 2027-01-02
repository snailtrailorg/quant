#!/usr/bin/env bash
# agent_peer_env.sh —— D35 P0-4 打包期生成 M17 systemd 环境行（零字面量）
#
# 读取层0 M01 `PEER_DENIED_ENV_VAR` 变量名与层1 M04 `PEER_DENIED_REASON` 字面量，
# 替换 stage 树中 `quant-agent-orchestrator.service` 的 `@QUANT_AGENT_PEER_ENV@` 占位行。
# 仅在非沙箱 preflight 生成；仓库模板保持零字面量（断言对象=生成的 stage 树）。
set -euo pipefail

STAGE=${1:?用法: agent_peer_env.sh <stage_root> [repo_server_root]}
REPO=${2:-$(cd "$(dirname "$0")/../.." && pwd)/server}
UNIT="$STAGE/scripts/systemd/quant-agent-orchestrator.service"
[ -f "$UNIT" ] || { echo "✗ stage 缺 M17 单元模板: $UNIT" >&2; exit 1; }

read -r ENV_VAR REASON < <(PYTHONPATH="$REPO" python3.12 - <<'PY'
from src.quant_common import errors
from src.data_platform import agent_event_vocab as vocab
name = errors.PEER_DENIED_ENV_VAR
val = vocab.PEER_DENIED_REASON
if not isinstance(name, str) or not name or not isinstance(val, str) or not val:
    raise SystemExit("M01/M04 环境变量名或字面量缺失")
print(name, val)
PY
)
line="Environment=${ENV_VAR}=${REASON}"
grep -q '^@QUANT_AGENT_PEER_ENV@$' "$UNIT" || { echo "✗ M17 单元模板缺唯一占位行" >&2; exit 1; }
sed -i "s|^@QUANT_AGENT_PEER_ENV@\$|$line|" "$UNIT"
! grep -q '^@QUANT_AGENT_PEER_ENV@$' "$UNIT" || { echo "✗ 占位行未替换" >&2; exit 1; }
echo "OK: $(basename "$UNIT") <- ${ENV_VAR}=${REASON}"
