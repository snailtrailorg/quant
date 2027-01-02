#!/usr/bin/env bash
# make_sandbox_root.sh —— 生成/重置 3a 沙箱树（deploy/tests/sandbox_root/）
#
# 结构:
#   sandbox_root/quant/{bin,releases,shared/{runtime},var}   —— 部署根（prod 同形）
#   sandbox_root/stage/                                       —— 发布源（fixtures/baseline 占位符替换；场景注入点）
#   quant/shared/.env                                         —— 沙箱服务环境（占位值）
#   quant/shared/venv/                                        —— 真 venv（alembic/sqlalchemy/psycopg，场景 2 真链路）
#   quant/bin/run-current                                     —— 与生产同源（deploy/run-current）
#
# 场景 2 数据面（设计稿 §6 道具化真验）: 开发机本地 PG（dev-init-db.sh 机制 = sudo 翻 pg_hba，
# 本机禁 sudo 不通；但 quant 角色/库已就绪且 trust 免密）——在 quant 库内重置 sbx_deploy schema，
# 真 alembic 走真 PG18 连接（非 sqlite 假 alembic，高于任务降级预案的保真度）。
#
# 用法: bash deploy/tests/make_sandbox_root.sh
set -euo pipefail

# 双盲审修补: 互斥锁——rm -rf 整棵沙箱树非原子，防与 run_scenarios/另一实例并发互踩
# （独立锁文件，不与 run_scenarios.sh 互锁——后者串行调用本脚本）
exec 9>"$(dirname "$0")/.make_sandbox_root.lock"
flock -n 9 || { echo "✗ 已有 make_sandbox_root 实例在跑（flock 拒并发）" >&2; exit 9; }

HERE=$(cd "$(dirname "$0")" && pwd)            # deploy/tests
FIX=$HERE/fixtures/baseline
SBX=$HERE/sandbox_root
ROOT=$SBX/quant
STAGE=$SBX/stage

# 沙箱 venv 依赖 pin（2026-08-26 清华镜像实测定案；全局 pip wheel 缓存使重复安装 ~14s）
SBX_VENV_PYTHON=python3.10
SBX_VENV_PINS="alembic==1.19.1 SQLAlchemy==2.0.52 psycopg==3.3.4 psycopg-binary==3.3.4"
SBX_PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple

# --- 0) 停掉上一轮沙箱单元（rm 树前必停——进程 cwd 指向被删树会变僵尸态） ---
systemctl --user stop quant-sbx-web.service quant-sbx-celery.service quant-sbx-hub.service 2>/dev/null || true
systemctl --user reset-failed 'quant-sbx-*' 2>/dev/null || true

# --- 1) 树骨架 ---
rm -rf "$SBX"
mkdir -p "$ROOT/bin" "$ROOT/releases" "$ROOT/shared/runtime" "$ROOT/var" "$STAGE"

# --- 1b) dbro 假 SQL 输出道具（v3.3 quant-dbro 沙箱模式；空清单=波次 task/feishu 与静态空等值，
#         每个场景顺带回归 wrapper 通道接线；错误注入道具由 run_scenarios.sh 临时目录自建） ---
mkdir -p "$SBX/dbro"
: > "$SBX/dbro/live.out"
: > "$SBX/dbro/feishu.out"
# 批189（0189）：hub 期望集道具由数字 id 改为接口 code（dbro 新态输出 code|provider）——
# 仍保持单行（沙箱彩排只需一个 hub 实例）；缺=沙箱 release 全在 preflight dbro hub 处中止。
printf 'md-xtp|xtp\n' > "$SBX/dbro/hub.out"
: > "$SBX/dbro/td.out"     # 批188 td_exec 波次采集道具（空=沙箱无在跑 TD 实例）

# --- 2) staging 基线（__SBX_ROOT__ 占位符替换为实际沙箱根） ---
cp -a "$FIX/." "$STAGE/"
# 批 111：DDL 门判定真源从真仓复制（fixture 为精简面不含 data_platform）。
# ⚠ 副本=每次构建的产物，真源唯一在 server/src/data_platform/migration_policy.py——
# 不得把模块手抄进 fixtures/（那会造出第二真源，漂移无闸门看守）。
mkdir -p "$STAGE/src/data_platform"
cp "$HERE/../../server/src/data_platform/migration_policy.py" "$STAGE/src/data_platform/"
# 批 63 加 vendor 白名单切片后沙箱基线一直缺此目录（基线发布 rsync code 23 中止——66b 快审实跑暴露）；
# 补占位道具（vendor 内容随场景无关——同步通道存在性即所验）
mkdir -p "$STAGE/vendor"
echo ".sbx vendor 占位（make_sandbox_root 生成）" > "$STAGE/vendor/README"
# 2026-12-01：docs 进同步白名单（/api/help 手册镜像）——沙箱发布源需占位，否则 rsync src 缺失中止
mkdir -p "$STAGE/docs/manual"
echo "# 沙箱手册占位" > "$STAGE/docs/manual/索引.md"
# 批 191：requirements-dev.txt 已退役（不再进白名单/切片）。
# deps 复制真 vnpy wheel（quant-pip-wrapper 硬断言 releases/<id>/deps/vnpy-*.whl 在场——lock 的 file: URL 指它，dry-run 解析也需真文件）。
mkdir -p "$STAGE/deps"
cp "$HERE/../../server/deps/"*.whl "$STAGE/deps/"
# 批 106 同款：3980c0c 把 requirements.lock 加进白名单 + 改 quant-pip-wrapper 读 lock，
# 但基线只有 requirements.txt ⇒ 基线发布 rsync code 23 中止（整套六场景自 2026-09-29 起全红）。
# 补占位 lock：**注释-only ⇒ pip `--dry-run --require-hashes` rc=0**（已实测），
# 不引网络/不锁真实依赖（沙箱所验的是同步/pip **通道**，非真装）。
printf '# 沙箱占位 lock（make_sandbox_root 生成；注释-only ⇒ pip --require-hashes 空装成功）\n# vnpy_xtp-1.0.0-cp312-cp312（批247 跨 ABI 回滚形态闸的沙箱 ABI 锚；注释不参与 pip 解析）\n' \
  > "$STAGE/requirements.lock"
grep -rl '__SBX_ROOT__' "$STAGE" | while IFS= read -r f; do
  sed -i "s|__SBX_ROOT__|$ROOT|g" "$f"
done

# --- 3) shared/.env（沙箱服务环境；形态对齐生产 quant:quant 600） ---
cat > "$ROOT/shared/.env" <<EOF
# 沙箱 .env（占位值；生产对应真实 DB/Valkey 连串，属 quant 600，deploy 不可读）
QUANT_ALEMBIC_URL=postgresql+psycopg://quant@127.0.0.1:5432/quant
QUANT_ALEMBIC_SCHEMA=sbx_deploy
SBX_WEB_PORT=18923
SBX_HB_FILE=$ROOT/shared/runtime/hub_hb.json
EOF
chmod 600 "$ROOT/shared/.env"

# --- 4) run-current（与生产同源，单一真相） ---
install -m 755 "$HERE/../run-current" "$ROOT/bin/run-current"

# --- 5) shared/venv（真 venv；每次重建——pip 走全局 wheel 缓存，网络只冷一次） ---
"$SBX_VENV_PYTHON" -m venv "$ROOT/shared/venv"
# shellcheck disable=SC2086
"$ROOT/shared/venv/bin/pip" install -q -i "$SBX_PIP_INDEX" $SBX_VENV_PINS

# --- 6) PG 沙箱 schema 重置（quant 库内 sbx_deploy；场景间零残留） ---
psql -U quant -h 127.0.0.1 -d quant -v ON_ERROR_STOP=1 \
  -c "DROP SCHEMA IF EXISTS sbx_deploy CASCADE" \
  -c "CREATE SCHEMA sbx_deploy" >/dev/null
echo "✓ 沙箱树就绪: $ROOT"
echo "  staging: $STAGE（场景注入点）"
echo "  venv:    $ROOT/shared/venv（alembic 真链路）"
echo "  PG:      quant 库 sbx_deploy schema 已重置"
