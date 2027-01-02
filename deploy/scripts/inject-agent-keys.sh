#!/usr/bin/env bash
# M23 密钥材料部署注入通道（D35 P0-2，随 M28 同批落地）。
# 落点在 shared/agent_keys/（quant:quant 0700；密钥文件 0600），不进 release 切片、
# 不新增 sudoers 别名；由 michael 以 quant 身份一次性注入，应用进程只读。
# 用法：sudo -u quant bash inject-agent-keys.sh [--root <DEPLOY_ROOT>]
set -euo pipefail
umask 077

fail() { echo "✗ [inject-agent-keys] $*" >&2; exit 1; }
assert_mode() { [ "$(stat -c '%a %U %G' "$1")" = "$2" ] || fail "属性不符: $1 期望 $2 实得 $(stat -c '%a %U %G' "$1")"; }

ROOT="/data/websites/snailtrail.cc/quant"
if [ "${1:-}" = "--root" ]; then
  ROOT="${2:?--root 需给路径}"
  shift 2
fi
BASE="$ROOT/shared/agent_keys"
PURPOSES=(token tools_digest audit_chain im_identity)

mkdir -p "$BASE"
chmod 0700 "$BASE"
chown quant:quant "$BASE"
assert_mode "$BASE" "700 quant quant"

for purpose in "${PURPOSES[@]}"; do
  dir="$BASE/$purpose"
  mkdir -p "$dir"
  chmod 0700 "$dir"
  chown quant:quant "$dir"
  assert_mode "$dir" "700 quant quant"
  if [ -f "$dir/versions.json" ]; then
    assert_mode "$dir/versions.json" "600 quant quant"
    # 幂等重入也必须核对当前签发密钥材料，禁 versions.json 在而 .key 缺失的假绿
    active=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["active_kid"])' \
      "$dir/versions.json") || fail "active_kid 解析失败: $purpose"
    [[ "$active" =~ ^[A-Za-z0-9._-]+$ ]] || fail "active_kid 非法: $purpose"
    assert_mode "$dir/${active}.key" "600 quant quant"
    echo "skip (already injected): $purpose"
    continue
  fi
  kid="${purpose}-$(date -u +%Y%m%d%H%M%S)-$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  key="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  tmp="$dir/.${kid}.tmp"
  printf '%s\n' "$key" > "$tmp"
  chmod 0600 "$tmp"
  chown quant:quant "$tmp"
  assert_mode "$tmp" "600 quant quant"
  mv "$tmp" "$dir/${kid}.key"
  assert_mode "$dir/${kid}.key" "600 quant quant"
  vtmp="$dir/.versions.tmp"
  printf '{"active_kid": "%s", "retired": []}\n' "$kid" > "$vtmp"
  chmod 0600 "$vtmp"
  chown quant:quant "$vtmp"
  assert_mode "$vtmp" "600 quant quant"
  mv "$vtmp" "$dir/versions.json"
  assert_mode "$dir/versions.json" "600 quant quant"
  echo "injected: $purpose kid=$kid"
done

echo "OK: M23 密钥材料注入完成（$BASE）"
