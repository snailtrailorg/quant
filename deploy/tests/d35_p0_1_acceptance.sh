#!/usr/bin/env bash
# d35_p0_1_acceptance.sh —— 批253 / D35 P0-1 可执行验收脚本（判据语义见批253 L2）
# 双模式：
#   --target   目标机（michael sudo 通道，staging/prod）：装位/上产后跑真机探针与管道外输入探针
#   --control  控制机（deploy 目录，仅白名单只读断言）：deploy ansible 核对 /run/quant 与 quant-pinned
# 纪律：逐项 fail-closed、可重复运行、无残留（trap 无条件清理且清理后残留计红）、不新增 sudoers 别名。
set -euo pipefail

MODE=${1:-}
ROOT=${QUANT_DEPLOY_ROOT:-/data/websites/snailtrail.cc/quant}
RUN_DIR=/run/quant
PROBE_SOCK="$RUN_DIR/quant-probe.sock"
HANDOFF_SOCK="$RUN_DIR/quant-handoff.sock"
LISTENER_UNIT=quant-probe-listener.service
PEER_UNIT=quant-peer-probe.service
HANDOFF_UNIT=quant-handoff-probe.service
PY_AGENT=${QUANT_AGENT_PY:-/usr/bin/python3.12}

fail() { echo "✗ [d35_p0_1_acceptance] $*" >&2; exit 1; }
need_root() { [ "$(id -u)" -eq 0 ] || fail "本模式须 root（michael sudo 通道）"; }

cleanup_target() {
  local u rc=0 n clean
  for n in $(seq 1 10); do
    for u in "$LISTENER_UNIT" "$PEER_UNIT" "$HANDOFF_UNIT"; do
      systemctl stop "$u" >/dev/null 2>&1 || true
      systemctl reset-failed "$u" >/dev/null 2>&1 || true
    done
    rm -f "$PROBE_SOCK" "$HANDOFF_SOCK" >/dev/null 2>&1 || true
    clean=1
    for u in "$LISTENER_UNIT" "$PEER_UNIT" "$HANDOFF_UNIT"; do
      if systemctl is-active --quiet "$u" 2>/dev/null; then clean=0; fi
      if [ "$(systemctl show -p LoadState --value "$u" 2>/dev/null || true)" = "loaded" ]; then clean=0; fi
    done
    [ ! -e "$PROBE_SOCK" ] || clean=0
    [ ! -e "$HANDOFF_SOCK" ] || clean=0
    [ "$clean" -eq 1 ] && return 0
    sleep 0.2
  done
  echo "✗ 清理后仍有残留（瞬态单元或探针 socket）" >&2
  return 1
}

mode_target() {
  need_root
  local py="${QUANT_ACCEPT_PY:-$ROOT/shared/venv/bin/python}"
  [ -x "$py" ] || py="$PY_AGENT"
  [ -x "$py" ] || fail "找不到 quant 域 3.12 解释器"
  [ -x "$PY_AGENT" ] || fail "找不到 /usr/bin/python3.12（quant-agent 域解释器）"
  local server_dir; server_dir=$(readlink -f "$ROOT/server")
  [ -d "$server_dir" ] || fail "release server 目录不存在: $server_dir"

  # 1) 无残留前置（socket + 瞬态单元 LoadState/is-active）
  [ ! -e "$PROBE_SOCK" ] || fail "残留探针 socket: $PROBE_SOCK"
  [ ! -e "$HANDOFF_SOCK" ] || fail "残留探针 socket: $HANDOFF_SOCK"
  local u ls
  for u in "$LISTENER_UNIT" "$PEER_UNIT" "$HANDOFF_UNIT"; do
    ls=$(systemctl show -p LoadState --value "$u" 2>/dev/null || true)
    if [ "$ls" = "loaded" ] || systemctl is-active --quiet "$u" 2>/dev/null; then
      fail "残留瞬态单元: $u (LoadState=$ls)"
    fi
  done
  trap 'cleanup_target || { echo "✗ 清理后仍有残留" >&2; exit 1; }' EXIT

  # 2) quant-agent 域解释器可用（shared 0700 不可达）
  ( cd "$RUN_DIR" 2>/dev/null || cd /; sudo -u quant-agent "$PY_AGENT" -c 'pass' ) \
    || fail "quant-agent 无法执行 $PY_AGENT"

  # 3) tmpfiles.d 配置与 /run/quant 属性
  [ -f /usr/lib/tmpfiles.d/quant.conf ] || fail "缺 /usr/lib/tmpfiles.d/quant.conf"
  [ "$(stat -c '%a %U %G' /usr/lib/tmpfiles.d/quant.conf)" = "644 root root" ] || fail "tmpfiles.d 配置属性不符"
  grep -qx 'd /run/quant 1775 quant quant-agent -' /usr/lib/tmpfiles.d/quant.conf || fail "tmpfiles.d 声明内容不符"
  systemd-tmpfiles --create /usr/lib/tmpfiles.d/quant.conf
  [ "$(stat -c '%a %U %G' $RUN_DIR)" = "1775 quant quant-agent" ] || fail "/run/quant 属性不符"

  # 4) 常驻瞬态 listener（User=quant + Group=quant-agent；M08 bind_uds + accept_with_peer）
  local listener_py='
import logging, sys
sys.path.insert(0, ".")
from src.agent_platform import uds_launcher, peer_auth

class DenialCounter(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.count = 0
    def emit(self, record):
        if record.name == "agent_platform.peer_auth" and "peer denied" in record.getMessage():
            self.count += 1

peer_auth._logger.setLevel(logging.WARNING)
cap = DenialCounter()
peer_auth._logger.addHandler(cap)
logging.basicConfig(level=logging.INFO, format="ACCEPT %(message)s")

def handler(peer, conn_fd):
    ok = peer_auth.authorize_peer(peer, "probe", "GET")
    logging.info("PEER_UNIT=%s AUTHORIZE=%s DENIAL_LOGGED=%s",
                 peer.peer_unit, ok, cap.count > 0)

uds_launcher.accept_with_peer(
    uds_launcher.bind_uds("/run/quant/quant-probe.sock", "quant-agent", 0o660),
    handler,
)
'
  systemd-run --collect --unit="${LISTENER_UNIT%.service}" -p User=quant -p Group=quant-agent \
    -p "WorkingDirectory=$server_dir" -p Environment=PYTHONPATH=. \
    "$py" -c "$listener_py"
  local inv; inv=$(systemctl show -p InvocationID --value "$LISTENER_UNIT")
  local ready=0
  for _ in $(seq 1 30); do
    if [ -S "$PROBE_SOCK" ] && systemctl is-active --quiet "$LISTENER_UNIT" \
        && [ "$(stat -c '%a %U %G' "$PROBE_SOCK" 2>/dev/null || true)" = "660 quant quant-agent" ]; then
      ready=1; break
    fi
    sleep 0.2
  done
  [ "$ready" -eq 1 ] || fail "listener 未就绪（超时 fail-closed）"

  # 5) quant-agent unlink 仅 EPERM(1) 通过且 socket 未变
  if ! ( cd "$RUN_DIR" && sudo -u quant-agent "$PY_AGENT" -c 'import os,errno,sys; exec("try: os.unlink(\"/run/quant/quant-probe.sock\")\nexcept OSError as e: sys.exit(0 if e.errno == errno.EPERM else 1)\nelse: sys.exit(1)")' ); then
    fail "quant-agent unlink 未收敛 EPERM(1)"
  fi
  [ "$(stat -c '%a %U %G' "$PROBE_SOCK")" = "660 quant quant-agent" ] || fail "unlink 后 socket 已变化"

  # 6) 低信任真实单元 peer 保活 + 日志调用隔离 + 实际留痕断言
  systemd-run --collect --unit="${PEER_UNIT%.service}" -p User=quant-agent "$PY_AGENT" -c \
    'import socket,time; s=socket.socket(socket.AF_UNIX); s.connect("/run/quant/quant-probe.sock"); time.sleep(30)'
  local ok=0
  for _ in $(seq 1 30); do
    if journalctl -u "$LISTENER_UNIT" _SYSTEMD_INVOCATION_ID="$inv" --no-pager 2>/dev/null \
        | grep -q 'PEER_UNIT=quant-peer-probe.service AUTHORIZE=False DENIAL_LOGGED=True' \
       && journalctl -u "$LISTENER_UNIT" _SYSTEMD_INVOCATION_ID="$inv" --no-pager 2>/dev/null \
        | grep -q 'peer denied:'; then ok=1; break; fi
    sleep 0.2
  done
  [ "$ok" -eq 1 ] || fail "低信任 peer 零命中拒放/留痕断言未通过"

  # 7) handoff_fd 真机子例：fd 继承 -> 子进程 accept/应答 -> 权限保持、无第二 socket
  local parent_py='
import os, sys
sys.path.insert(0, ".")
from src.agent_platform.uds_launcher import bind_uds, handoff_fd
fd = bind_uds("/run/quant/quant-handoff.sock", "quant-agent", 0o660)
child = (
 "import socket,sys\n"
 "idx=sys.argv.index(\"--fd\")\n"
 "fd=int(sys.argv[idx+1])\n"
 "s=socket.socket(fileno=fd)\n"
 "s.settimeout(20)\n"
 "c,_=s.accept()\n"
 "data=c.recv(64)\n"
 "c.sendall(b\"pong:\"+data)\n"
 "c.close(); s.close()\n"
)
handoff_fd(fd, [sys.executable, "-c", child, "--fd", str(fd)])
'
  systemd-run --collect --unit="${HANDOFF_UNIT%.service}" -p User=quant -p Group=quant-agent \
    -p "WorkingDirectory=$server_dir" -p Environment=PYTHONPATH=. \
    "$py" -c "$parent_py"
  local hready=0
  for _ in $(seq 1 30); do
    if [ -S "$HANDOFF_SOCK" ] \
        && [ "$(stat -c '%a %U %G' "$HANDOFF_SOCK" 2>/dev/null || true)" = "660 quant quant-agent" ]; then
      hready=1; break
    fi
    sleep 0.2
  done
  [ "$hready" -eq 1 ] || fail "handoff 探针 socket 未就绪"
  local socks; socks=$(find "$RUN_DIR" -maxdepth 1 -type s -printf '%f\n' | sort | tr '\n' ' ')
  [ "$socks" = "quant-handoff.sock quant-probe.sock " ] || fail "无第二 socket 断言失败: $socks"
  local reply
  reply=$( ( cd "$RUN_DIR" && timeout 15s sudo -u quant-agent "$PY_AGENT" -c 'import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(10); s.connect("/run/quant/quant-handoff.sock"); s.sendall(b"ping"); print(s.recv(64).decode())' ) ) \
    || fail "handoff 客户端超时/失败"
  [ "$reply" = "pong:ping" ] || fail "handoff 子进程应答不符: $reply"
  local hwait=0
  for _ in $(seq 1 50); do
    if ! systemctl is-active --quiet "$HANDOFF_UNIT" 2>/dev/null; then hwait=1; break; fi
    sleep 0.2
  done
  [ "$hwait" -eq 1 ] || fail "handoff 单元超时未退出"
  [ "$(stat -c '%a %U %G' "$HANDOFF_SOCK")" = "660 quant quant-agent" ] || fail "handoff 后 socket 权限变化"

  # 8) 管道外输入探针：libsystemd 族（候选列表取自 M07 常量，不复制路径）
  ( cd "$server_dir" && PYTHONPATH=. "$py" -c '
from src.agent_platform import peer_auth
lib = peer_auth._load_sd_pid_get_unit()
assert lib is not None, "libsystemd 族未探测到 sd_pid_get_unit"
print("LIB_OK")
' ) || fail "libsystemd 族管道外输入探针失败"
  echo "✓ target 验收全通过"
}

mode_control() {
  cd "$(dirname "$0")/.."
  python3 - <<'PY' || fail "control 仓库口径断言失败"
import re
from pathlib import Path

# sudoers 三别名成员计数（按条目计数，不跨别名）
s = Path("templates/sudoers-quant-deploy.j2").read_text(encoding="utf-8")
blocks, cur = {}, None
for line in s.splitlines():
    m = re.match(r"Cmnd_Alias\s+(\w+)\s*=\s*(.*)", line)
    if m:
        cur = m.group(1)
        blocks[cur] = m.group(2)
        continue
    if cur and line[:1] in (" ", "\t"):
        blocks[cur] += " " + line.strip()
        continue
    cur = None
counts = {k: len(re.findall(r"/usr/local/sbin/quant-[a-z0-9-]+", v))
          for k, v in blocks.items()}
assert counts.get("QUANT_DEPLOY_ROOT") == 8, counts
assert counts.get("QUANT_DEPLOY_SYS") == 1, counts
assert counts.get("QUANT_DEPLOY_QUANT") == 6, counts

# bootstrap_server 两条 install 命令的装位属主计数（13 root + 2 quant）
raw_lines = Path("scripts/bootstrap_server.sh").read_text(encoding="utf-8").splitlines()
joined, buf = [], ""
for ln in raw_lines:
    if buf:
        buf += " " + ln.strip()
    else:
        buf = ln.strip()
    if buf.endswith("\\"):
        buf = buf[:-1].rstrip()
        continue
    joined.append(buf)
    buf = ""
root_cnt = quant_cnt = 0
for ln in joined:
    if "/usr/local/sbin/" not in ln or not ln.startswith("install "):
        continue
    names = 0
    for grp in re.findall(r"quant-\{([^}]*)\}", ln):
        names += len([x for x in grp.split(",") if x])
    names += len(re.findall(r"\$[A-Za-z_]+/quant-[a-z0-9-]+", ln))
    if " -o root -g root " in ln:
        root_cnt += names
    elif " -o quant -g quant " in ln:
        quant_cnt += names
assert (root_cnt, quant_cnt) == (13, 2), (root_cnt, quant_cnt)

wrappers = sorted(p.name for p in Path("wrappers").glob("quant-*"))
assert len(wrappers) == 16 and "quant-hbfile" in wrappers, wrappers
PY
  local env out
  for env in quant-staging quant-prod; do
    out=$(.venv/bin/ansible "$env" -i "inventory/$env.yml" -m shell -o -a \
      'stat -c "%a %U %G" /run/quant | grep -qx "1775 quant quant-agent" && pinned=$(sudo -n /usr/local/sbin/quant-pinned | sort -u) && rid=$(basename "$(readlink -f /data/websites/snailtrail.cc/quant/server)") && [ "$pinned" = "$rid" ] && echo OK')
    echo "$out" | grep -q OK || fail "$env deploy 只读断言失败: $out"
  done
  echo "✓ control 验收全通过"
}

case "$MODE" in
  --target) mode_target ;;
  --control) mode_control ;;
  *) fail "用法: d35_p0_1_acceptance.sh --target|--control" ;;
esac
