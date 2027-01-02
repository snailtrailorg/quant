#!/usr/bin/env bash
# d35_p0_4_acceptance.sh —— 批256 / D35 P0-4 可执行验收脚本（判据语义见批256 L2）
# 双模式：
#   --control  控制机（deploy 目录，仅仓库口径 + 两环境 deploy 只读断言）
#   --target   目标机（michael sudo root 通道）：5 单元 cwd 收敛、launcher EnvironmentFile、
#              M17 env≡M04/drop-in 双重检查点、socket 归属、类①/②/③ 链与反向拒放
# 纪律：逐项 fail-closed、无生产写（scratch 隔离）、清理后残留计红、不新增 sudoers 别名。
set -euo pipefail

MODE=${1:-}
ROOT=${QUANT_DEPLOY_ROOT:-/data/websites/snailtrail.cc/quant}
RUN_DIR=/run/quant
SCRATCH="$RUN_DIR/p04_scratch"
PROBE_PY="$SCRATCH/p04_probe.py"
AGENT_UNITS=(
  quant-agent-launcher@token-broker.service
  quant-agent-launcher@session.service
  quant-agent-launcher@llm-proxy.service
  quant-agent-launcher@mcp-gateway.service
  quant-agent-orchestrator.service
)

fail() { echo "✗ [d35_p0_4_acceptance] $*" >&2; exit 1; }
need_root() { [ "$(id -u)" -eq 0 ] || fail "本模式须 root（michael sudo 通道）"; }
dump_logs() { local f; for f in "$@"; do if [ -f "$f" ] && [ -s "$f" ]; then echo "--- $f" >&2; cat "$f" >&2; fi; done; }

cleanup_target() {
  local n clean
  for n in $(seq 1 10); do
    rm -rf "$SCRATCH" >/dev/null 2>&1 || true
    clean=1
    [ ! -e "$SCRATCH" ] || clean=0
    [ "$clean" -eq 1 ] && return 0
    sleep 0.2
  done
  echo "✗ 清理后仍有 scratch 残留" >&2
  return 1
}
trap cleanup_target EXIT

mode_target() {
  need_root
  CUR=$(readlink -f "$ROOT/server" 2>/dev/null) || fail "server 链接不可读"
  REL=$(basename "$CUR")
  [ -d "$CUR/src/agent_platform" ] || fail "release 树缺 agent_platform: $CUR"
  echo "== target release=$REL =="

  # 1) 五单元逐实例 MainPID/cwd == releases/<id>，且 enabled+active
  for u in "${AGENT_UNITS[@]}"; do
    pid=$(systemctl show -p MainPID --value "$u" 2>/dev/null || true)
    [ -n "$pid" ] && [ "$pid" != "0" ] || fail "$u MainPID 为空"
    w=$(readlink "/proc/$pid/cwd" 2>/dev/null || true)
    [ "$w" = "$CUR" ] || fail "$u cwd=$w ≠ $CUR"
    st=$(systemctl is-active "$u" 2>/dev/null || true)
    en=$(systemctl is-enabled "$u" 2>/dev/null || true)
    [ "$st" = "active" ] && [ "$en" = "enabled" ] || fail "$u state=$st enabled=$en"
  done
  echo "✓ 5 单元 cwd/active/enabled 收敛于 $REL"

  # 2) /run/quant + 五 socket 归属/模式
  stat -c '%a %U %G' "$RUN_DIR" | grep -qx '1775 quant quant-agent' || fail "/run/quant 属性漂移"
  for s in agent-token-broker agent-session agent-llm-proxy agent-mcp-gateway; do
    stat -c '%a %U %G' "$RUN_DIR/$s.sock" | grep -qx '660 quant quant-agent' || fail "$s.sock 归属/模式漂移"
  done
  stat -c '%a %U %G' "$RUN_DIR/agent-orchestrator.sock" | grep -qx '660 quant-agent quant-agent' \
    || fail "agent-orchestrator.sock 归属/模式漂移"
  echo "✓ /run/quant 与五 socket 归属/模式断言通过"

  # 3) launcher EnvironmentFile 等值（release 树 + /etc 安装态）+ M17 env≡M04 + drop-in 缺失
  UNIT_SRC="$CUR/scripts/systemd/quant-agent-launcher@.service"
  UNIT_ETC="/etc/systemd/system/quant-agent-launcher@.service"
  for f in "$UNIT_SRC" "$UNIT_ETC"; do
    grep -qxF "EnvironmentFile=$ROOT/shared/.env" "$f" || fail "$f 缺 EnvironmentFile=<root>/shared/.env"
    grep -qF "ExecStart=/usr/bin/env QUANT_AGENT_KEY_DIR=$ROOT/shared/agent_keys " "$f" \
      || fail "$f 缺 QUANT_AGENT_KEY_DIR 注入"
    grep -qF "$ROOT/bin/run-current -m src.agent_platform.uds_launcher %i" "$f" \
      || fail "$f launcher argv 与 uds_launcher.__main__ 单参入口不一致"
  done
  for f in "$CUR/scripts/systemd/quant-web-api@.service" "/etc/systemd/system/quant-web-api@.service"; do
    grep -qF "ExecStart=/usr/bin/env QUANT_AGENT_KEY_DIR=$ROOT/shared/agent_keys " "$f" \
      || fail "$f 缺 M27 签发密钥目录注入"
  done
  [ -f "$ROOT/shared/.env" ] || fail "shared/.env 缺位（launcher 将 fail-closed）"
  [ -f "$ROOT/shared/agent_keys/token/versions.json" ] || fail "M28 token 密钥材料缺位"
  [ -f "$ROOT/shared/agent_keys/tools_digest/versions.json" ] || fail "M28 tools_digest 密钥材料缺位"
  read -r ENV_VAR REASON < <(PYTHONPATH="$CUR" /usr/bin/python3.12 - <<'PY'
from src.quant_common import errors
from src.data_platform import agent_event_vocab as vocab
assert errors.PEER_DENIED_ENV_VAR and vocab.PEER_DENIED_REASON
print(errors.PEER_DENIED_ENV_VAR, vocab.PEER_DENIED_REASON)
PY
  )
  want_line="Environment=${ENV_VAR}=${REASON}"
  for f in "$CUR/scripts/systemd/quant-agent-orchestrator.service" \
           "/etc/systemd/system/quant-agent-orchestrator.service"; do
    grep -qxF "$want_line" "$f" || fail "$f 缺等值环境行: $want_line"
    ! grep -q '^@QUANT_AGENT_PEER_ENV@$' "$f" || fail "$f 环境占位未替换"
  done
  compgen -G '/etc/systemd/system/quant-agent-orchestrator.service.d/*.conf' >/dev/null \
    && fail "检出 M17 drop-in（fail-closed）" || true
  echo "✓ launcher EnvironmentFile 与 M17 env≡M04 等值、drop-in 缺失"

  # 4) 反向注入：wrapper 精确表拒放缺 EnvironmentFile / 占位未替换（scratch 隔离）
  mkdir -p "$SCRATCH/releases/$REL/scripts/systemd" "$SCRATCH/units"
  printf '[Service]\nUser=quant\nGroup=quant-agent\n' \
    > "$SCRATCH/releases/$REL/scripts/systemd/quant-agent-launcher@.service"
  out=$(QUANT_DEPLOY_ROOT="$SCRATCH" QUANT_UNIT_DEST="$SCRATCH/units" \
    /usr/local/sbin/quant-install-units "$REL" 2>&1) && fail "launcher 缺 EnvironmentFile 未被拒"
  [[ "$out" == *"缺 EnvironmentFile"* ]] || fail "launcher 拒放原因不符: $out"
  [ -z "$(ls -A "$SCRATCH/units")" ] || fail "拒放后仍写入单元"
  rm -f "$SCRATCH/releases/$REL/scripts/systemd/quant-agent-launcher@.service"

  printf '[Service]\nUser=quant-agent\nGroup=quant-agent\n@QUANT_AGENT_PEER_ENV@\n' \
    > "$SCRATCH/releases/$REL/scripts/systemd/quant-agent-orchestrator.service"
  out=$(QUANT_DEPLOY_ROOT="$SCRATCH" QUANT_UNIT_DEST="$SCRATCH/units" \
    /usr/local/sbin/quant-install-units "$REL" 2>&1) && fail "M17 占位未替换未被拒"
  [[ "$out" == *"占位未替换"* ]] || fail "M17 拒放原因不符: $out"
  echo "✓ launcher/M17 反向注入 fail-closed"

  # 5) 运行期语义探针（scratch 隔离，零生产写）
  mkdir -p "$SCRATCH/shared/agent_keys"
  chown quant:quant "$SCRATCH" "$SCRATCH/shared"
  chmod 0700 "$SCRATCH" "$SCRATCH/shared"
  cat > "$PROBE_PY" <<'PY'
import asyncio, json, os, sys
from types import SimpleNamespace
sys.path.insert(0, os.environ["P04_SERVER_DIR"])
from src.quant_common import errors, jcs
from src.quant_common.agent_dto import CredentialBundle, SigningKey
from src.data_platform import agent_event_vocab as vocab, config_store
from src.agent_platform import (
    agent_tool_registry as tr, credential_bootstrap as cb,
    entry_gate, hmac_identity, key_supply, llm_proxy, mcp_gateway, orchestrator,
    peer_auth, tools_digest_payload as tdp, token_broker, uds_launcher,
)
from src.llm_gateway.gateway import LLMFailureSignal, LLMResponse, Tool as CoreTool

# M28 按用途注入真实签发/验签密钥（与可信组合根 agent_service_entry.py / web_api 同口径）
os.environ["QUANT_AGENT_KEY_DIR"] = os.environ["P04_KEY_DIR"]
tkid, tkey = key_supply.active_signing_key("token")
token_broker.configure(signing_key=SigningKey(tkid, tkey),
                       verify_keys=key_supply.load_signing_keys("token"))
dkid, dkey = key_supply.active_signing_key("tools_digest")
mcp_gateway.configure(signing_key=SigningKey(dkid, dkey),
                      verify_keys=key_supply.load_signing_keys("tools_digest"))

# M17 env 装配 + drop-in 反向注入
try:
    orchestrator.bootstrap_from_env()
    raise AssertionError("M17 缺 env 未 fail-fast")
except RuntimeError as e:
    assert "缺" in str(e)
os.environ[errors.PEER_DENIED_ENV_VAR] = vocab.PEER_DENIED_REASON
assert orchestrator.bootstrap_from_env() == vocab.PEER_DENIED_REASON
orig_glob = orchestrator._DROPIN_GLOB
drop = os.environ["P04_SCRATCH"] + "/dropin.conf"
open(drop, "w").write("[Service]\n")
orchestrator._DROPIN_GLOB = drop
try:
    orchestrator.bootstrap_from_env()
    raise AssertionError("M17 drop-in 未 fail-fast")
except RuntimeError as e:
    assert "drop-in" in str(e)
finally:
    orchestrator._DROPIN_GLOB = orig_glob

# M17 单步门 {forward} 与 peer 拒放
assert orchestrator.run({"action": "approve", "rpc_method": "x"}, {"x": lambda p: p}, peer=object()) == errors.uds_error_envelope(vocab.PEER_DENIED_REASON)
assert orchestrator.run({"action": "forward", "rpc_method": "x"}, {"x": lambda p: {"ok": True}}, peer=object()) == {"ok": True}

# M14/M15/M16 五只读工具与摘要验签
want_tools = {"query_position", "query_pnl", "query_strategy_status", "query_risk_state", "get_astock_analysis"}
assert want_tools == set(tr.TOOLS)
perms = {tr.TOOLS[n]["perm"] for n in want_tools}
dkid, dkey = key_supply.active_signing_key("tools_digest")
key = SigningKey(dkid, dkey)
mcp_gateway.configure(signing_key=key, verify_keys=key_supply.load_signing_keys("tools_digest"),
                      now_fn=lambda: 1000.0)
schemas = [{"name": n, "description": tr.TOOLS[n]["description"],
            "inputSchema": tr.TOOLS[n]["input_schema"]} for n in tr.authorized_tools(perms, "web")]
digest = tdp.encode_tools_digest(
    tdp.build_tools_digest("h-probe", jcs.tools_hash(schemas), "web", 1000, 1100), key)
claims = {"sub": "target-probe", "handle_ref": "h-probe", "aud": "a",
          "target_endpoint": "t", "rpc_method": None}
anchor = {"sub": "target-probe", "channel": "web", "conversation_id": None,
          "allowed_targets": [], "tools_digest_hash": jcs.digest_hash(digest)}
authorized = entry_gate.AuthorizedCall(
    "c-probe", claims, SimpleNamespace(user_id="target-probe", role="trader", perms=perms), anchor)
assert {t.name for t in mcp_gateway.tools_list(authorized, digest)} == want_tools
assert tdp.PREFIX_TOOLS_DIGEST == "td1." and tdp.PURPOSE_TOOLS_DIGEST == "tools_digest"
assert tdp.PREFIX_IM_IDENTITY == "ii1." and tdp.PURPOSE_IM_IDENTITY == "im_identity"
# M16 MCPTool JSON → 核心 Tool dataclass 转换；MCP SDK HTTP200 JSON-RPC 错误映射 403
core_tools = llm_proxy._core_tools([{"name": n, "description": "d", "inputSchema": {}} for n in want_tools])
assert isinstance(core_tools[0], CoreTool) and {t.name for t in core_tools} == want_tools
rpc_err = uds_launcher._error_envelope(200, {"jsonrpc": "2.0", "error": {"code": 0, "message": "denied"}})
assert rpc_err["status_code"] == 403 and rpc_err["code"] == "TOOL_DENIED"
# M16 真 HTTP/UDS 环回：解析解包、SDK lifespan 与 isError 拒绝映射
import socket, threading
_orig_auth = entry_gate.authorize_entry
entry_gate.authorize_entry = lambda peer, cred, target, method, rpc_method: authorized
def _http_uds_call(rpc, dig=digest):
    srv, cli = socket.socketpair()
    th = threading.Thread(target=mcp_gateway.handle_http_over_uds,
                          args=(srv.fileno(), object()),
                          kwargs={"target": "agent-mcp-gateway.sock", "method": "POST"}, daemon=True)
    th.start()
    try:
        raw = json.dumps(rpc, ensure_ascii=False).encode("utf-8")
        head = (f"POST /mcp HTTP/1.1\r\nHost: localhost:8001\r\nContent-Type: application/json\r\n"
                f"Accept: application/json, text/event-stream\r\nContent-Length: {len(raw)}\r\n"
                f"X-Quant-Credential: c-probe\r\nX-Quant-Tools-Digest: {dig}\r\n"
                f"Connection: close\r\n\r\n").encode("latin-1")
        cli.settimeout(5)
        cli.sendall(head + raw)
        out = b""
        while b"\r\n\r\n" not in out:
            part = cli.recv(65536)
            if not part: break
            out += part
        status_line, _, rest = out.partition(b"\r\n\r\n")
        clen = 0
        for line in status_line.decode("latin-1").split("\r\n"):
            k, s, v = line.partition(":")
            if s and k.strip().lower() == "content-length":
                clen = int(v.strip())
        while len(rest) < clen:
            part = cli.recv(65536)
            if not part: break
            rest += part
        th.join(5)
        return int(status_line.split(b" ")[1]), json.loads(rest[:clen])
    finally:
        srv.close(); cli.close()
try:
    st, data = _http_uds_call({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert st == 200 and {t["name"] for t in data["result"]["tools"]} == want_tools
    st, data = _http_uds_call({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "emergency_halt", "arguments": {}}})
    err = uds_launcher._error_envelope(st, data)
    assert err["status_code"] == 403 and err["code"] == "TOOL_DENIED"
finally:
    entry_gate.authorize_entry = _orig_auth
# M12 类② UDS 脱敏操作 + M27 类③ reason≡M04 解码边界（漂移 503）
from src.agent_platform import session_service
from src.quant_common.agent_dto import CredentialBundle
san = session_service.dispatch(authorized, {"op": "sanitize_context", "params": {
    "messages": [{"role": "user", "content": f"用户 {authorized.cred_claims['sub']} 持仓"}]}})
assert san["ok"] is True and authorized.cred_claims["sub"] not in san["result"]["messages"][0]["content"]
_orig_uds = uds_launcher.uds_json_call
uds_launcher.uds_json_call = lambda *a, **kw: errors.uds_error_envelope("dropin_denied")
try:
    cb.call_orchestrator(CredentialBundle("c", "td1.d", "h"), "proxy_chat", {"messages": []})
    raise AssertionError("M17 reason 漂移未 fail-closed")
except errors.ApiErrorBase as e:
    assert e.status_code == 503 and e.code == "FAIL_CLOSED"
finally:
    uds_launcher.uds_json_call = _orig_uds

# M27 类①全链重放 409 / 签发拒放 403（真实 M09 签发验签只读、内存下游端口，零生产写）
ctx = SimpleNamespace(sub="target-probe", user_id="target-probe", role="trader", channel="web")
issued = {}
def broker_port(op, params):
    if op == "issue_user_request_token":
        t = token_broker.issue_user_request_token(ctx, "web", None)
        issued["token"] = t
        return {"ok": True, "result": t}
    if op == "exchange_for_handle":
        if issued.get("used"):
            return errors.uds_error_envelope(vocab.CREDENTIAL_REPLAY_REASON)
        issued["used"] = True
        return {"ok": True, "result": "h-probe"}
    if op == "attach_digest":
        return {"ok": True, "result": params["handle"]}
    if op == "mint_credential":
        return {"ok": True, "result": "c-probe"}
    return {"ok": True, "result": params}
def mcp_port(op, params):
    return {"ok": True, "result": "td1.probe"} if op == "issue_tools_digest" else {"ok": True, "result": None}
cb.configure(broker_port=broker_port, mcp_port=mcp_port)
bundle = cb.establish_credential(ctx, "agent-mcp-gateway.sock", "POST", rpc_method="tools/list",
                        channel="web", conversation_id=None)
assert bundle.credential == "c-probe" and bundle.digest == "td1.probe"
try:
    cb.establish_credential(ctx, "agent-mcp-gateway.sock", "POST", rpc_method="tools/list",
                        channel="web", conversation_id=None)
    raise AssertionError("兑换域重放未报 409")
except errors.ApiErrorBase as e:
    assert e.status_code == 409 and e.code == "CREDENTIAL_CONSUMED"
cb.configure(broker_port=lambda op, p: errors.uds_error_envelope(vocab.PEER_DENIED_REASON),
             mcp_port=mcp_port)
try:
    cb.establish_credential(ctx, "agent-mcp-gateway.sock", "POST", rpc_method="tools/list",
                        channel="web", conversation_id=None)
    raise AssertionError("类①签发拒绝未报 403")
except errors.ApiErrorBase as e:
    assert e.status_code == 403 and e.code == "CREDENTIAL_ISSUANCE_DENIED"

# M13 真实配置读探测 + 结构化失败信号按类型映射（不改配置）
ver = config_store.llm_config_version()
models = config_store.load_llm_models_for_proxy()
assert isinstance(ver, str) and ver and isinstance(models, list)
llm_proxy.configure(version_probe=lambda: ver, models_probe=lambda: models)
llm_proxy._version_state = ver
# 配置读空集必须按 M13 503 FAIL_CLOSED（不假设生产库当前启用模型数）
llm_proxy.configure(version_probe=lambda: ver, models_probe=lambda: [])
try:
    llm_proxy.proxy_reload_config(authorized=object())
    raise AssertionError("M13 配置读空集未 fail-closed")
except errors.ApiErrorBase as e:
    assert e.status_code == 503 and e.code == "FAIL_CLOSED"
llm_proxy.configure(version_probe=lambda: ver, models_probe=lambda: models)
try:
    llm_proxy._to_json_dict(LLMResponse(content="x", failure=LLMFailureSignal("provider", "任何文案")))
    raise AssertionError("M13 结构化失败未转 503")
except errors.ApiErrorBase as e:
    assert e.status_code == 503 and e.code == "FAIL_CLOSED"

print("P04_PROBE_OK")
PY
  local py="${QUANT_ACCEPT_PY:-$ROOT/shared/venv/bin/python}"
  systemd-run --collect --wait --pipe --unit=quant-p04-probe \
    -p User=quant -p "WorkingDirectory=$CUR" -p "EnvironmentFile=$ROOT/shared/.env" \
    -p "Environment=PYTHONPATH=$CUR" \
    -p "Environment=P04_SERVER_DIR=$CUR" -p "Environment=P04_SCRATCH=$SCRATCH" \
    -p "Environment=P04_KEY_DIR=$ROOT/shared/agent_keys" \
    "$py" "$PROBE_PY" >"$SCRATCH/probe.log" 2>&1 \
    || { dump_logs "$SCRATCH/probe.log"; fail "运行期语义探针失败"; }
  grep -qx P04_PROBE_OK "$SCRATCH/probe.log" \
    || { dump_logs "$SCRATCH/probe.log"; fail "运行期语义探针断言缺失"; }
  echo "✓ target 验收全通过"
}

mode_control() {
  cd "$(dirname "$0")/.."
  /usr/bin/python3 - <<'PY' || fail "control 仓库口径断言失败"
from pathlib import Path
import re
files = [
  "run-current-agent", "scripts/agent_peer_env.sh",
  "wrappers/quant-install-units", "tests/d35_p0_4_acceptance.sh", "tests/run_scenarios.sh",
  "../server/scripts/agent_orchestrator_entry.py",
  "../server/scripts/agent_service_entry.py",
  "../server/scripts/systemd/quant-agent-launcher@.service",
  "../server/scripts/systemd/quant-agent-orchestrator.service",
  "../server/src/agent_platform/agent_tool_registry.py",
  "../server/src/agent_platform/hmac_identity.py",
  "../server/src/agent_platform/tools_digest_payload.py",
  "../server/src/agent_platform/credential_bootstrap.py",
  "../server/src/agent_platform/orchestrator.py",
  "../server/src/agent_platform/mcp_gateway.py",
  "../server/src/agent_platform/llm_proxy.py",
  "../server/src/web_api/routes/chat.py", "../web/src/views/AIChat.vue",
]
for f in files: assert Path(f).is_file(), f
w = Path("wrappers/quant-install-units").read_text(encoding="utf-8")
keys = re.findall(r'^  \["([^"]+)"\]="([^"]*)"$', w, re.M)
assert len(keys) == 12, len(keys)
assert dict(keys)["quant-web-api@.service"] == "quant:quant:quant-agent"
assert dict(keys)["quant-agent-launcher@.service"] == "quant:quant-agent:"
assert dict(keys)["quant-agent-orchestrator.service"] == "quant-agent:quant-agent:"
for env in ("quant-prod.yml", "quant-staging.yml"):
    text = Path("inventory/group_vars/" + env).read_text(encoding="utf-8")
    m = re.search(r"- name: agent_infra\s+units:\s*\n((?:\s+- \S+\n){5})", text)
    assert m, f"{env} 缺 agent_infra 五实例"
    assert text.index("agent_infra") < text.index("- name: web"), f"{env} agent_infra 须在 web 前"
tpl = Path("../server/scripts/systemd/quant-agent-orchestrator.service").read_text(encoding="utf-8")
assert "@QUANT_AGENT_PEER_ENV@" in tpl and "PEER_DENIED_REASON=" not in tpl
launcher = Path("../server/scripts/systemd/quant-agent-launcher@.service").read_text(encoding="utf-8")
web_unit = Path("../server/scripts/systemd/quant-web-api@.service").read_text(encoding="utf-8")
env_exec = "ExecStart=/usr/bin/env QUANT_AGENT_KEY_DIR=/data/websites/snailtrail.cc/quant/shared/agent_keys "
assert "EnvironmentFile=/data/websites/snailtrail.cc/quant/shared/.env" in launcher
assert env_exec in launcher and env_exec in web_unit
a = Path("../deploy/run-current").read_text(encoding="utf-8")
b = Path("../deploy/run-current-agent").read_text(encoding="utf-8")
assert 'CUR=$(readlink -f "$ROOT/server")' in a and 'cd "$CUR"' in a and 'export PYTHONPATH="$CUR' in a
assert 'CUR=$(readlink -f "$ROOT/server")' in b and 'cd "$CUR"' in b
lock = Path("../server/requirements.lock").read_text(encoding="utf-8")
assert re.search(r"^mcp==1\.25\.0 ", lock, re.M)
route = Path("../server/tests/test_route_auth_gate.py").read_text(encoding="utf-8")
assert "/ws/chat" not in route and "/ws/market" not in route
assert any(ln.rstrip().endswith("/bin/run-current -m src.agent_platform.uds_launcher %i")
           for ln in launcher.splitlines() if ln.startswith("ExecStart="))
PY
  local env out
  for env in quant-staging quant-prod; do
    out=$(.venv/bin/ansible "$env" -i "inventory/$env.yml" -m shell -o -a \
      'test -f "$(readlink -f /data/websites/snailtrail.cc/quant/server)/src/agent_platform/mcp_gateway.py" && echo P04_CODE_PRESENT') || true
    echo "$out" | grep -q 'P04_CODE_PRESENT$' || fail "$env deploy 只读断言失败: $out"
  done
  echo "✓ control 验收全通过"
}

case "$MODE" in
  --target) mode_target ;;
  --control) mode_control ;;
  *) fail "用法: d35_p0_4_acceptance.sh --target|--control" ;;
esac
