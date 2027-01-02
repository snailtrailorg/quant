#!/usr/bin/env bash
# d35_p0_2_acceptance.sh —— 批254 / D35 P0-2 可执行验收脚本（判据语义见批254 L2）
# 双模式：
#   --target   目标机（michael sudo 通道，staging/prod）：真库迁移/权限/审计链 + M23/M28 注入与轮换
#               + M07 白名单真实内核 peer 单元下 M09/M25 类①/类② UDS 端到端与反向拒放
#   --control  控制机（deploy 目录，仅白名单只读断言）
# 纪律：逐项 fail-closed、可重复运行、无残留（trap 无条件清理且清理后残留计红）、不新增 sudoers 别名、
#       不写生产 Valkey 与持久审计表（探针句柄用进程内 namespace，DB 探针只读或事务回滚）。
set -euo pipefail

MODE=${1:-}
ROOT=${QUANT_DEPLOY_ROOT:-/data/websites/snailtrail.cc/quant}
RUN_DIR=/run/quant
SCRATCH="$RUN_DIR/p02_scratch"
PROBE_PY="$SCRATCH/p02_probe.py"
BROKER_SOCK="$RUN_DIR/agent-token-broker.sock"
TARGET_SOCK="$RUN_DIR/agent-p02-target.sock"
SERVER_UNITS=(quant-p02-token-server.service quant-p02-entry-server.service)
CLIENT_UNITS=(quant-p02-token-client.service quant-p02-entry-client.service quant-p02-unlisted.service)
ALL_UNITS=("${SERVER_UNITS[@]}" "${CLIENT_UNITS[@]}")
PY_AGENT=${QUANT_AGENT_PY:-/usr/bin/python3.12}

fail() { echo "✗ [d35_p0_2_acceptance] $*" >&2; exit 1; }
dump_logs() { local f; for f in "$@"; do if [ -f "$f" ] && [ -s "$f" ]; then echo "--- $f" >&2; cat "$f" >&2; fi; done; }
dump_journal() { journalctl -u quant-p02-token-server.service -u quant-p02-entry-server.service --no-pager -n 80 >&2 || true; }
need_root() { [ "$(id -u)" -eq 0 ] || fail "本模式须 root（michael sudo 通道）"; }

cleanup_target() {
  local u n clean
  for n in $(seq 1 12); do
    for u in "${ALL_UNITS[@]}"; do
      systemctl stop "$u" >/dev/null 2>&1 || true
      systemctl reset-failed "$u" >/dev/null 2>&1 || true
    done
    rm -rf "$SCRATCH" "$BROKER_SOCK" "$TARGET_SOCK" >/dev/null 2>&1 || true
    clean=1
    for u in "${ALL_UNITS[@]}"; do
      if systemctl is-active --quiet "$u" 2>/dev/null; then clean=0; fi
      if [ "$(systemctl show -p LoadState --value "$u" 2>/dev/null || true)" = "loaded" ]; then clean=0; fi
    done
    [ ! -e "$BROKER_SOCK" ] || clean=0
    [ ! -e "$TARGET_SOCK" ] || clean=0
    [ ! -e "$SCRATCH" ] || clean=0
    [ "$clean" -eq 1 ] && return 0
    sleep 0.2
  done
  echo "✗ 清理后仍有残留（瞬态单元或探针 socket）" >&2
  return 1
}

_write_probe_py() {
  mkdir -p "$SCRATCH"
  chmod 0700 "$SCRATCH"
  chown quant:quant "$SCRATCH"
  cat > "$PROBE_PY" <<'PY'
import json, logging, os, socket, sys, time
sys.path.insert(0, os.environ["P02_SERVER_DIR"])
from src.agent_platform import entry_gate, key_supply, peer_auth, token_broker, uds_launcher
from src.quant_common.agent_dto import AuditEvent, SigningKey
from src.quant_common.errors import ApiErrorBase, api_error_response
from src.data_platform import agent_audit, agent_event_vocab as vocab

RUN = "/run/quant"
KEYS = os.environ["QUANT_AGENT_KEY_DIR"]  # 与 M28 key_dir 同一唯一注入口，漏传即 fail-closed
BROKER_SOCK = RUN + "/agent-token-broker.sock"
TARGET_SOCK = RUN + "/agent-p02-target.sock"

# 进程内 Valkey 替代（不写生产 Valkey），支持 set(nx/ex)/get
class MemNS:
    def __init__(self): self.data = {}
    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.data: return False
        self.data[k] = str(v); return True
    def get(self, k): return self.data.get(k)

def _configure_broker():
    token_keys = key_supply.load_signing_keys("token")
    kid = key_supply.active_signing_key("token")[0]
    token_broker.configure(signing_key=SigningKey(kid, token_keys[kid]),
                           verify_keys=token_keys, namespace=MemNS(), epoch="p02-probe")

def _broker_conn(peer, cfd):
    with socket.socket(fileno=cfd) as conn:
        buf = b""
        while b"\n" not in buf:
            part = conn.recv(65536)
            if not part: break
            buf += part
            if len(buf) > 1 << 20: break
        line = buf.split(b"\n", 1)[0]
        try: body = json.loads(line.decode("utf-8")) if line else {}
        except Exception: body = {}
        resp = token_broker.dispatch_uds(peer, "agent-token-broker.sock", "POST", body)
        conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")

def cmd_broker():
    _configure_broker()
    fd = uds_launcher.bind_uds(BROKER_SOCK, "quant-agent", 0o660)
    uds_launcher.accept_with_peer(fd, _broker_conn)

def cmd_target():
    _configure_broker()
    entry_gate.configure(verifier=entry_gate.UdsCredentialVerifier(BROKER_SOCK))
    fd = uds_launcher.bind_uds(TARGET_SOCK, "quant-agent", 0o660)
    def handler(peer, cfd):
        with socket.socket(fileno=cfd) as conn:
            data = b""
            while b"\n" not in data:
                part = conn.recv(65536)
                if not part: break
                data += part
            req = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
            try:
                authorized = entry_gate.authorize_entry(
                    peer, req["credential"], "agent-p02-target.sock", "POST", None)
                resp = {"ok": True, "sub": authorized.cred_claims["sub"],
                        "tools_digest_hash": authorized.session_anchor["tools_digest_hash"]}
            except Exception as e:
                resp = api_error_response(e) if hasattr(e, "detail") else {"detail": str(e)}
            conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
    uds_launcher.accept_with_peer(fd, handler)

def _uds_call(path, body):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        conn.connect(path)
        conn.sendall(json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\n")
        return json.loads(conn.recv(65536).split(b"\n", 1)[0].decode("utf-8"))

def cmd_token_client():
    from types import SimpleNamespace
    from src.data_platform.db import get_conn
    _configure_broker()
    # 取真库已启用账号：M03 严格模式（M09 exchange_for_handle 与 M25 authorize_entry）均真实生效
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE enabled = true AND deleted_at IS NULL "
            "ORDER BY id ASC LIMIT 1"
        ).fetchone()
    assert row is not None, "真库无可用启用账号"
    sub = str(row[0])
    ctx = SimpleNamespace(user_id=sub, username="probe", role="admin", enabled=True,
                          deleted_at=None, perms=set(), sources={})
    token = token_broker.issue_user_request_token(ctx, "web", "conv_p02")
    ref = token_broker.derive_handle_ref(token)
    def call(op, params): return _uds_call(BROKER_SOCK, {"op": op, "params": params})
    ex = call("exchange_for_handle", {"token": token, "handle_ref": ref})
    assert ex.get("ok") is True, ex
    handle = ex["result"]
    replay = call("exchange_for_handle", {"token": token, "handle_ref": ref})
    assert replay.get("reason") == vocab.CREDENTIAL_REPLAY_REASON, replay
    dg = call("attach_digest", {"handle": handle, "digest": "p02-signed-digest"})
    assert dg.get("ok") is True, dg
    mint = call("mint_credential", {"handle": dg["result"],
                                    "cred_target": ["agent-p02-target.sock", "POST", None]})
    assert mint.get("ok") is True, mint
    bad_target = call("mint_credential", {"handle": dg["result"],
                                          "cred_target": ["other.sock", "POST", None]})
    assert bad_target.get("reason") == "target_not_allowed", bad_target
    self_report = call("exchange_for_handle", {"token": token, "handle_ref": ref,
                                               "peer_pid": 999})
    assert self_report.get("reason") == vocab.SELF_REPORTED_FIELD_REASON, self_report
    with open(RUN + "/p02_scratch/cred.json", "w", encoding="utf-8") as fh:
        json.dump({"credential": mint["result"]}, fh)
    print("TOKEN_CHAIN_OK")

def cmd_entry_client():
    cred = json.load(open(RUN + "/p02_scratch/cred.json", encoding="utf-8"))["credential"]
    r1 = _uds_call(TARGET_SOCK, {"credential": cred})
    assert r1.get("ok") is True and r1["sub"].isdigit(), r1
    r2 = _uds_call(TARGET_SOCK, {"credential": cred})
    assert r2.get("code") == "CREDENTIAL_REPLAY", r2
    print("ENTRY_OK")

def cmd_unlisted():
    r = _uds_call(BROKER_SOCK, {"op": "verify_user_request_token", "params": {"token": "x"}})
    assert r.get("reason") == vocab.PEER_DENIED_REASON, r
    print("PEER_DENY_OK")

def cmd_rotation():
    # M23 注入的初始 token kid 仍在宽限窗口内，须计入轮换后的验签多键集合
    vp = os.path.join(KEYS, "token", "versions.json")
    initial = json.load(open(vp, encoding="utf-8"))
    initial_kids = set(key_supply.load_signing_keys("token"))
    assert initial["active_kid"] in initial_kids
    kid1 = key_supply.rotate_signing_key("token")
    keys1 = key_supply.load_signing_keys("token")
    assert kid1 in keys1
    assert set(keys1) == initial_kids | {kid1}, keys1.keys()
    kid2 = key_supply.rotate_signing_key("token")
    keys2 = key_supply.load_signing_keys("token")
    assert set(keys2) == initial_kids | {kid1, kid2}, keys2.keys()
    assert key_supply.active_signing_key("token")[0] == kid2
    assert set(key_supply.load_signing_keys("audit_chain")).isdisjoint(keys2)
    # 老化全部宽限窗口内旧 kid（含 M23 注入初始 kid），仅保留当前 kid2
    data = json.load(open(vp, encoding="utf-8"))
    data["retired"] = [{"kid": kid, "rotated_at": time.time() - key_supply.KEY_ROTATION_GRACE_S - 10}
                       for kid in sorted(initial_kids | {kid1})]
    with open(vp, "w", encoding="utf-8") as fh: json.dump(data, fh)
    assert set(key_supply.load_signing_keys("token")) == {kid2}
    logging.basicConfig(level=logging.ERROR)
    records = []
    class H(logging.Handler):
        def emit(self, record): records.append(record.getMessage())
    logging.getLogger("agent_platform.key_supply").addHandler(H())
    orig = open(vp, encoding="utf-8").read()
    try:
        with open(vp, "w", encoding="utf-8") as fh: fh.write("{broken")
        try:
            key_supply.rotate_signing_key("token")
        except ApiErrorBase as e:
            assert e.code == "FAIL_CLOSED", e
        else:
            raise AssertionError("轮换失败未 fail-closed")
    finally:
        # 恢复 scratch 版本表与失败拒签闸，后续 UDS 阶段才能与 broker 共用同一密钥真源
        with open(vp, "w", encoding="utf-8") as fh: fh.write(orig)
        key_supply._FAILED_ROTATIONS.clear()
    assert any(key_supply.KEY_ROTATION_FAILED in m for m in records), records
    assert key_supply.active_signing_key("token")[0] == kid2
    print("ROTATION_OK")

def cmd_dbcheck():
    checks = {
        "ck_agent_approval_state": vocab.APPROVAL_STATES,
        "ck_agent_audit_action": vocab.AUDIT_ACTIONS,
        "ck_agent_audit_outcome": vocab.AUDIT_OUTCOMES,
        "ck_agent_message_role": vocab.MESSAGE_ROLES,
    }
    import re
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0235"
        for name, literals in checks.items():
            row = conn.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s", (name,)
            ).fetchone()
            assert row is not None, name
            actual = set(re.findall(r"'([^']*)'", row[0]))
            assert actual == set(literals), (name, actual ^ set(literals))
        acl = conn.execute("SELECT relacl::text FROM pg_class WHERE relname='agent_audit'").fetchone()[0]
        priv = re.search(r"[{,]\s*quant=([^/]*)/", acl)
        assert priv is not None and set(priv.group(1)) <= {"r", "x", "t", "m"}, acl
        assert conn.execute(
            "SELECT has_schema_privilege('quant_audit_writer','public','CREATE')"
        ).fetchone()[0] is False
        assert conn.execute(
            "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid "
            "JOIN pg_class p ON p.oid=i.inhparent WHERE p.relname='agent_audit'"
        ).fetchone()[0] >= 3
        # 逐月分区断言 writer-only INSERT 触发器已启用（防未来分区路径变化漏防护）
        parts = conn.execute(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid "
            "JOIN pg_class p ON p.oid=i.inhparent WHERE p.relname='agent_audit'"
        ).fetchall()
        assert parts, "agent_audit 无月分区"
        for (part,) in parts:
            assert conn.execute(
                "SELECT count(*) FROM pg_trigger WHERE tgrelid = %s::regclass "
                "AND tgname = 'trg_agent_audit_writer_only' AND tgenabled = 'O'", (part,)
            ).fetchone()[0] == 1, f"分区 {part} 缺启用态 writer-only 触发器"
        # 反向断言：裸 quant（未切写角色）直接 INSERT 必被 writer-only 触发器拒绝
        conn.execute("BEGIN")
        try:
            try:
                conn.execute(
                    "INSERT INTO agent_audit (event_seq, actor_user_id, action, target, outcome, ts, "
                    "detail_digest, kid, prev_hash, entry_hash) "
                    "VALUES (nextval('agent_audit_event_seq_seq'), '7', 'entry_denied', "
                    "'probe', 'ok', '2027-01-01T00:00:00+00:00', 'd', 'k1', "
                    "repeat('0', 64), repeat('a', 64))"
                )
            except Exception as e:
                assert "quant_audit_writer" in str(e) or "permission denied" in str(e), e
            else:
                raise AssertionError("裸 quant 竟可直接写 agent_audit")
        finally:
            conn.execute("ROLLBACK")
    audit_keys = key_supply.load_signing_keys("audit_chain")
    audit_kid = key_supply.active_signing_key("audit_chain")[0]
    agent_audit.configure(SigningKey(audit_kid, audit_keys[audit_kid]), audit_keys)
    assert agent_audit.agent_audit_verify(None, None) is True
    # 伪造 HMAC / 链断反向注入（内存 fake conn，不写持久审计表）
    class _R:
        def __init__(self, row): self.row = row
        def fetchone(self): return self.row
    k = SigningKey("probe-k", b"probe-key-32-bytes-000000000001")
    agent_audit.configure(k, {k.kid: k.key})
    ev = AuditEvent("7", "entry_denied", "probe", "ok", "2027-01-01T00:00:00+00:00")
    tail = (1, "7", "entry_denied", "probe", "ok", "2027-01-01T00:00:00+00:00",
            "d" * 64, k.kid, vocab.GENESIS_PREV_HASH, "f" * 64)
    fake = type("F", (), {"execute": lambda self, sql, args=(): (
        _R(None) if "pg_advisory" in sql else _R((2,)) if "nextval" in sql else _R(tail))})()
    try:
        agent_audit.append_audit(fake, ev)
    except ApiErrorBase as e:
        assert e.code == "AUDIT_CHAIN_BROKEN", e
    else:
        raise AssertionError("伪造 HMAC 未检出")
    print("DB_CHECK_OK")

CMDS = {"broker": cmd_broker, "target": cmd_target, "token-client": cmd_token_client,
        "entry-client": cmd_entry_client, "unlisted": cmd_unlisted,
        "rotation": cmd_rotation, "dbcheck": cmd_dbcheck}
if __name__ == "__main__":
    CMDS[sys.argv[1]]()
PY
  chmod 0600 "$PROBE_PY"
  chown quant:quant "$PROBE_PY"
}

mode_target() {
  need_root
  local py="${QUANT_ACCEPT_PY:-$ROOT/shared/venv/bin/python}"
  [ -x "$py" ] || py="$PY_AGENT"
  [ -x "$py" ] || fail "找不到 quant 域 3.12 解释器"
  local server_dir; server_dir=$(readlink -f "$ROOT/server")
  [ -d "$server_dir" ] || fail "release server 目录不存在: $server_dir"
  [ "$(stat -c '%a %U %G' "$RUN_DIR")" = "1775 quant quant-agent" ] || fail "/run/quant 属性不符"
  [ -f "$server_dir/migrations/versions/0235_agent_platform_core.py" ] || fail "缺 0235 迁移"

  # 0) 无残留前置
  local u ls
  for u in "${ALL_UNITS[@]}"; do
    ls=$(systemctl show -p LoadState --value "$u" 2>/dev/null || true)
    if [ "$ls" = "loaded" ] || systemctl is-active --quiet "$u" 2>/dev/null; then
      fail "残留瞬态单元: $u"
    fi
  done
  [ ! -e "$BROKER_SOCK" ] && [ ! -e "$TARGET_SOCK" ] && [ ! -e "$SCRATCH" ] || fail "残留 P0-2 探针文件"
  trap 'cleanup_target || { echo "✗ 清理后仍有残留" >&2; exit 1; }' EXIT

  _write_probe_py
  # 辅助脚本既可随 SRC 扁平投递，也可在仓库 tests/../scripts 原位；缺件显式报出已搜路径
  local here helper_dir=""
  here=$(cd "$(dirname "$0")" && pwd)
  for d in "${P02_HELPER_DIR:-}" "$here" "$here/../scripts"; do
    if [ -n "$d" ] && [ -f "$d/inject-agent-keys.sh" ] && [ -f "$d/agent_audit_partitions.sh" ]; then
      helper_dir=$(cd "$d" && pwd); break
    fi
  done
  [ -n "$helper_dir" ] || fail "缺辅助脚本 inject-agent-keys.sh / agent_audit_partitions.sh（已查: ${P02_HELPER_DIR:-<unset>} $here $here/../scripts）"
  local inject="$SCRATCH/inject-agent-keys.sh"
  cp "$helper_dir/inject-agent-keys.sh" "$inject"
  chmod 0755 "$inject"; chown quant:quant "$inject"

  # 与生产单元同机制：以 quant 身份从 shared/.env 注入 QUANT_DB_URL 等运行配置
  _run_quant() {
    ( cd "$ROOT/shared" && sudo -u quant bash -c \
        'set -a && . ./.env && set +a && \
         PYTHONPATH="$1" P02_SERVER_DIR="$1" QUANT_AGENT_KEY_DIR="$2" \
         exec "$3" "$4" "${@:5}"' \
        _ "$server_dir" "$SCRATCH/shared/agent_keys" "$py" "$PROBE_PY" "$@" )
  }

  # 1) M23 密钥注入通道 + M28 轮换/宽限窗口/失败留痕（scratch root，不写 release/真实 shared）
  sudo -u quant bash "$inject" --root "$SCRATCH" || fail "M23 注入通道失败"
  [ "$(stat -c '%a' "$SCRATCH/shared/agent_keys/token")" = "700" ] || fail "密钥目录属性不符"
  local keyfile; keyfile=$(find "$SCRATCH/shared/agent_keys/token" -name '*.key' | head -1)
  [ "$(stat -c '%a' "$keyfile")" = "600" ] || fail "密钥文件属性不符"
  _run_quant rotation >"$SCRATCH/rotation.log" 2>&1 || { cat "$SCRATCH/rotation.log" >&2; fail "M28 轮换探针失败"; }
  grep -qx ROTATION_OK "$SCRATCH/rotation.log" || { cat "$SCRATCH/rotation.log" >&2; fail "M28 轮换断言缺失"; }
  echo "✓ M23/M28 注入与轮换探针通过"

  # 2) 真库迁移/CHECK/权限/审计链与伪造 HMAC 反向注入 + 月分区巡检幂等
  _run_quant dbcheck >"$SCRATCH/dbcheck.log" 2>&1 || { cat "$SCRATCH/dbcheck.log" >&2; fail "真库与审计链探针失败"; }
  grep -qx DB_CHECK_OK "$SCRATCH/dbcheck.log" || { cat "$SCRATCH/dbcheck.log" >&2; fail "真库与审计链断言缺失"; }
  local patrol="$SCRATCH/agent_audit_partitions.sh"
  cp "$helper_dir/agent_audit_partitions.sh" "$patrol"
  chmod 0755 "$patrol"; chown quant:quant "$patrol"
  ( cd "$ROOT/shared" && sudo -u quant bash -c 'set -a && . ./.env && set +a && exec bash "$1" 3' _ "$patrol" ) \
    >"$SCRATCH/patrol.log" 2>&1 || { cat "$SCRATCH/patrol.log" >&2; fail "月分区巡检失败"; }
  grep -qx 'OK: agent_audit 月分区巡检完成（3 个月）' "$SCRATCH/patrol.log" \
    || { cat "$SCRATCH/patrol.log" >&2; fail "月分区巡检哨兵缺失"; }
  echo "✓ 真库 CHECK/权限/审计链与月分区巡检通过"

  # 3) 真实 systemd 单元 + M07 白名单内核 peer 判定 + 类①/类② UDS 端到端
  #    EnvironmentFile= 覆盖 Environment=；PYTHONPATH/P02_SERVER_DIR/密钥目录统一用
  #    ExecStart 命令前缀 env 钉死，与 _run_quant 的 bash 前缀赋值同构，
  #    杜绝 .env 同名键造成配置/密钥真源分叉。systemd 239 无 append: 属性，常驻服务诊断走 journalctl。
  
  systemd-run --collect --unit=quant-p02-token-server -p User=quant -p Group=quant-agent \
    -p "WorkingDirectory=$ROOT/shared" -p "EnvironmentFile=$ROOT/shared/.env" \
    env PYTHONPATH="$server_dir" P02_SERVER_DIR="$server_dir" \
    QUANT_AGENT_KEY_DIR="$SCRATCH/shared/agent_keys" "$py" "$PROBE_PY" broker \
    >"$SCRATCH/token_sr.log" 2>&1 || { dump_logs "$SCRATCH/token_sr.log"; dump_journal; fail "token-broker 服务启动失败"; }
  systemd-run --collect --unit=quant-p02-entry-server -p User=quant -p Group=quant-agent \
    -p "WorkingDirectory=$ROOT/shared" -p "EnvironmentFile=$ROOT/shared/.env" \
    env PYTHONPATH="$server_dir" P02_SERVER_DIR="$server_dir" \
    QUANT_AGENT_KEY_DIR="$SCRATCH/shared/agent_keys" "$py" "$PROBE_PY" target \
    >"$SCRATCH/entry_sr.log" 2>&1 || { dump_logs "$SCRATCH/entry_sr.log"; dump_journal; fail "entry-target 服务启动失败"; }
  local ready=0
  for _ in $(seq 1 40); do
    [ -S "$BROKER_SOCK" ] && [ -S "$TARGET_SOCK" ] && { ready=1; break; }
    sleep 0.2
  done
  [ "$ready" -eq 1 ] || { dump_logs "$SCRATCH/token_sr.log" "$SCRATCH/entry_sr.log"; dump_journal; fail "UDS 服务未就绪（超时 fail-closed）"; }
  [ "$(stat -c '%a %U %G' "$BROKER_SOCK" 2>/dev/null || true)" = "660 quant quant-agent" ] \
    || fail "token-broker socket 属性不符"
  [ "$(stat -c '%a %U %G' "$TARGET_SOCK" 2>/dev/null || true)" = "660 quant quant-agent" ] \
    || fail "entry-target socket 属性不符"

  systemd-run --collect --wait --pipe --unit=quant-p02-token-client -p User=quant \
    -p "WorkingDirectory=$ROOT/shared" -p "EnvironmentFile=$ROOT/shared/.env" \
    env PYTHONPATH="$server_dir" P02_SERVER_DIR="$server_dir" \
    QUANT_AGENT_KEY_DIR="$SCRATCH/shared/agent_keys" "$py" "$PROBE_PY" token-client \
    >"$SCRATCH/tc.log" 2>&1 || { dump_logs "$SCRATCH/tc.log"; fail "类①令牌链探针失败"; }
  grep -qx TOKEN_CHAIN_OK "$SCRATCH/tc.log" \
    || { dump_logs "$SCRATCH/tc.log"; dump_journal; fail "类①令牌链断言缺失"; }

  systemd-run --collect --wait --pipe --unit=quant-p02-entry-client -p User=quant \
    -p "WorkingDirectory=$ROOT/shared" -p "EnvironmentFile=$ROOT/shared/.env" \
    env PYTHONPATH="$server_dir" P02_SERVER_DIR="$server_dir" \
    QUANT_AGENT_KEY_DIR="$SCRATCH/shared/agent_keys" "$py" "$PROBE_PY" entry-client \
    >"$SCRATCH/ec.log" 2>&1 || { dump_logs "$SCRATCH/ec.log"; fail "类②入口门探针失败"; }
  grep -qx ENTRY_OK "$SCRATCH/ec.log" \
    || { dump_logs "$SCRATCH/ec.log"; dump_journal; fail "类②入口门断言缺失"; }

  systemd-run --collect --wait --pipe --unit=quant-p02-unlisted -p User=quant \
    -p "WorkingDirectory=$ROOT/shared" -p "EnvironmentFile=$ROOT/shared/.env" \
    env PYTHONPATH="$server_dir" P02_SERVER_DIR="$server_dir" \
    QUANT_AGENT_KEY_DIR="$SCRATCH/shared/agent_keys" "$py" "$PROBE_PY" unlisted \
    >"$SCRATCH/ul.log" 2>&1 || { dump_logs "$SCRATCH/ul.log"; fail "反向拒放探针失败"; }
  grep -qx PEER_DENY_OK "$SCRATCH/ul.log" \
    || { dump_logs "$SCRATCH/ul.log"; dump_journal; fail "反向拒放断言缺失"; }

  echo "✓ target 验收全通过"
}

mode_control() {
  cd "$(dirname "$0")/.."
  python3 - <<'PY' || fail "control 仓库口径断言失败"
from pathlib import Path
import re
files = [
  "scripts/inject-agent-keys.sh", "scripts/agent_audit_partitions.sh", "tests/d35_p0_2_acceptance.sh",
  "../server/migrations/versions/0235_agent_platform_core.py",
  "../server/src/quant_common/agent_dto.py", "../server/src/quant_common/jcs.py",
  "../server/src/data_platform/agent_event_vocab.py",
  "../server/src/data_platform/agent_store.py", "../server/src/data_platform/agent_audit.py",
  "../server/src/agent_platform/key_supply.py", "../server/src/agent_platform/token_broker.py",
  "../server/src/agent_platform/entry_gate.py",
  "../web/src/auth401.js", "../web/tests/test-auth-401.mjs",
]
for f in files: assert Path(f).is_file(), f
exp = Path("../server/src/data_platform/schema_expectations.txt").read_text(encoding="utf-8")
for tbl in ("agent_conversation", "agent_message", "agent_channel_session_ref",
            "agent_approval", "agent_audit"):
    assert re.search(rf"^{tbl} :: ", exp, re.M), tbl
a = Path("../web/src/auth401.js").read_text(encoding="utf-8")
assert "'AUTH_UNAVAILABLE'" in a and "'CREDENTIAL_REPLAY'" in a
assert "'ACCOUNT_UNAVAILABLE'" not in a
s = Path("templates/sudoers-quant-deploy.j2").read_text(encoding="utf-8")
assert not re.search(r"quant-(inject|agent-key)", s)
# M23 shell PURPOSES ≡ M28 Python KEY_PURPOSES（唯一用途声明，禁双真源分叉）
sh = Path("scripts/inject-agent-keys.sh").read_text(encoding="utf-8")
py = Path("../server/src/agent_platform/key_supply.py").read_text(encoding="utf-8")
sh_purposes = tuple(re.search(r"^PURPOSES=\(([^)]*)\)", sh, re.M).group(1).split())
py_purposes = tuple(re.findall(r'"([a-z_]+)"', re.search(
    r"^KEY_PURPOSES: tuple\[str, \.\.\.\] = \((.*?)\)", py, re.M).group(1)))
assert sh_purposes == py_purposes, (sh_purposes, py_purposes)
PY
  local env out
  for env in quant-staging quant-prod; do
    out=$(.venv/bin/ansible "$env" -i "inventory/$env.yml" -m shell -o -a \
      'test -f "$(readlink -f /data/websites/snailtrail.cc/quant/server)/migrations/versions/0235_agent_platform_core.py" && echo P02_0235_PRESENT') || true
    echo "$out" | grep -q 'P02_0235_PRESENT$' || fail "$env deploy 只读断言失败: $out"
  done
  echo "✓ control 验收全通过"
}

case "$MODE" in
  --target) mode_target ;;
  --control) mode_control ;;
  *) fail "用法: d35_p0_2_acceptance.sh --target|--control" ;;
esac
