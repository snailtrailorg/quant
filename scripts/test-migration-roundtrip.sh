#!/usr/bin/env bash
# 破坏性/改写过的迁移：在 **scratch schema** 里真跑一遍 upgrade + downgrade（真 PG + 在线 alembic）
#
# 为什么需要它（2026-09-30 实证）
#   1. staging 的 DB 版本**可能领先部署代码**（当日实测 staging DB=0121 而部署 release 只到 0115）
#      ⇒ 彩排根本跑不到中间那些迁移的 upgrade；
#   2. downgrade 在**任何**自动化路径里都不执行（`deploy/playbooks/rollback-tasks.yml` 无 alembic：
#      回滚只回代码、schema 一律不后退）。
#   ⇒ 改写迁移后要验证，**这是唯一手段**。判据背景见 `flow/任务/批85-破坏性迁移两步走立法.md`。
#
# 安全：全程只碰 scratch schema（`PGOPTIONS=-c search_path=<scratch>`），`public` 真库一根汗毛不动，
#       且脚本首尾各记一次 `public.alembic_version` 并比对——不一致立即报错退出。
#
# 用法
#   scripts/test-migration-roundtrip.sh              # 跑内置用例（0116 拆表 expand，见「用例区」）
#   KEEP=1 scripts/test-migration-roundtrip.sh       # 跑完保留 scratch schema（人工翻查）
#   SCRATCH=migtest2 scripts/test-migration-roundtrip.sh
#
# 换迁移怎么用：**通用机器不用动**，照「用例区」克隆一份 case —— 改 ① 前置 fixture（迁移前的表形态 +
#   样本行）② FROM/TO 修订号 ③ 断言清单。断言清单是本脚本的价值所在，别只留「upgrade 没报错」。
#
# 连接：默认 127.0.0.1 / quant / quant（本地开发库），可用 PGHOST/PGUSER/PGDATABASE 覆盖。
#   不依赖 .env，不读仓库凭证。
set -uo pipefail

# ─────────────────────────── 配置 ───────────────────────────
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRV="$ROOT/server"
ALEMBIC_BIN="${ALEMBIC_BIN:-$SRV/venv/bin/alembic}"
SCRATCH="${SCRATCH:-migtest}"
KEEP="${KEEP:-0}"

export PGHOST="${PGHOST:-127.0.0.1}"
export PGUSER="${PGUSER:-quant}"
export PGDATABASE="${PGDATABASE:-quant}"
export PGOPTIONS="-c search_path=$SCRATCH"     # ← 隔离关键：迁移 DDL 与 alembic_version 全落 scratch

PSQL="psql -X -q -v ON_ERROR_STOP=1"
FAIL=0
PUB_VER_BEFORE=""

# ────────────────────────── 通用机器 ──────────────────────────
# （这一段与具体迁移无关，换迁移不用改）

chk() {   # chk <描述> <实得> <期望>
  if [ "$2" = "$3" ]; then echo "  ✓ $1: $2"
  else echo "  ✗ $1: 期望[$3] 实得[$2]"; FAIL=1; fi
}
q()   { $PSQL -tA -c "SET search_path = $SCRATCH; $1" 2>&1; }        # 查（钉在 scratch）
x()   { $PSQL -c "SET search_path = $SCRATCH; $1" >/dev/null 2>&1; } # 写（钉在 scratch）
alp() { ( cd "$SRV" && "$ALEMBIC_BIN" "$@" 2>&1 ); }                 # alembic（靠 PGOPTIONS 落 scratch）

precheck() {
  local bad=0
  command -v psql >/dev/null || { echo "✗ 缺 psql"; bad=1; }
  [ -x "$ALEMBIC_BIN" ] || { echo "✗ 找不到 alembic：$ALEMBIC_BIN（可用 ALEMBIC_BIN= 指定）"; bad=1; }
  # 致命护栏：scratch 名必须合法且**绝不是** public（否则 DROP ... CASCADE 会毁真库）
  case "$SCRATCH" in
    public|pg_catalog|information_schema|"") echo "✗ SCRATCH 非法：[$SCRATCH]"; bad=1 ;;
  esac
  [[ "$SCRATCH" =~ ^[a-z_][a-z0-9_]*$ ]] || { echo "✗ SCRATCH 须匹配 ^[a-z_][a-z0-9_]*$：[$SCRATCH]"; bad=1; }
  $PSQL -tA -c 'select 1' >/dev/null 2>&1 || { echo "✗ 连不上 PG（$PGUSER@$PGHOST/$PGDATABASE）"; bad=1; }
  [ "$bad" -eq 0 ] || { echo "—— 预检未过，退出 ——"; exit 2; }
  PUB_VER_BEFORE="$($PSQL -tA -c 'select version_num from public.alembic_version' 2>/dev/null)"
  [ -n "$PUB_VER_BEFORE" ] || echo "⚠️  读不到 public.alembic_version（真库未初始化？）——继续，收尾仍会比对"
  echo "预检：PG=$PGUSER@$PGHOST/$PGDATABASE  scratch=$SCRATCH  public 当前版本=[${PUB_VER_BEFORE:-?}]"
}

drop_scratch() { $PSQL -c "DROP SCHEMA IF EXISTS $SCRATCH CASCADE" >/dev/null 2>&1; }
mk_scratch()   { $PSQL -c "CREATE SCHEMA $SCRATCH" >/dev/null 2>&1; }
reset_scratch() { drop_scratch; mk_scratch; }

stamp() { local a; a="$(alp stamp "$1")"; echo "    stamp $1 → $(echo "$a" | tail -1)"; }
step()  { # step <up|down> <target> <方向名>  —— 跑一步并判成败
  local dir="$1" target="$2" label="$3" a
  a="$(alp "$dir"grade "$target")"
  if echo "$a" | grep -qi 'error\|Traceback'; then
    echo "  ✗ $label（$dir $target）失败"; echo "$a" | tail -12; FAIL=1
  else echo "  ✓ $label（$dir $target）执行成功"; fi
}
offline_render() { # offline_render <up|down> <from:to> <outfile> —— 离线渲染（不连库），返回退出码
  ( cd "$SRV" && "$ALEMBIC_BIN" "$1"grade "$2" --sql ) >"$3" 2>"$3.err"
}

finish() {
  echo
  echo "########## 收尾 ##########"
  PUB_VER_AFTER="$($PSQL -tA -c 'select version_num from public.alembic_version' 2>/dev/null)"
  if [ "$PUB_VER_AFTER" = "$PUB_VER_BEFORE" ]; then
    echo "  ✓ public.alembic_version 未变（[${PUB_VER_AFTER:-?}]）——真库未受污染"
  else
    echo "  ✗✗ public.alembic_version 变了：[${PUB_VER_BEFORE:-?}] → [${PUB_VER_AFTER:-?}] —— 立刻人工介入！"
    FAIL=1
  fi
  if [ "$KEEP" = "1" ]; then
    echo "  （KEEP=1）scratch schema [$SCRATCH] 已保留，人工翻查后手动：DROP SCHEMA $SCRATCH CASCADE"
  else
    drop_scratch && echo "  ✓ scratch schema [$SCRATCH] 已删"
  fi
  echo
  if [ "$FAIL" = 0 ]; then echo "=== 全部通过 ==="; else echo "=== 有失败项 ==="; fi
  exit $FAIL
}

# ═════════════════════════ 用例区（换迁移改这里） ═════════════════════════
# 用例：0116 拆表 expand（external_interface → data_source + trading_account），2026-09-30
FROM=0115
TO=0116
# 批201 open_→open（独立 case，FROM_B201/TO_B201 自持，不覆盖上面全局变量）
FROM_B201=0200
TO_B201=0201

# 迁移前的表形态（= 真实 0115 的相关面：主表 + 7 张 account_id FK 子表）+ 样本行。
# 三条样本各有用意：xtp主（多能力，带 account_key/exchanges，迁到 trading_account）、
#                   tushare源（纯数据源，迁到 data_source）、
#                   腾讯僵尸（provider=tencent，迁移会按设计删掉）。
fixture() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE external_interface (
  id bigserial PRIMARY KEY, name text NOT NULL, provider text NOT NULL, market text NOT NULL,
  exchanges text[], credentials_encrypted text, params jsonb, capabilities text[] NOT NULL,
  position integer NOT NULL DEFAULT 0, enabled boolean DEFAULT true,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(), account_key text);
CREATE UNIQUE INDEX ix_external_interface_account_key ON external_interface(provider, account_key);
CREATE TABLE live_task (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_live_task_account FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE RESTRICT);
CREATE TABLE position_snapshot (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_position_snapshot_account FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE CASCADE);
CREATE TABLE position_refresh (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_position_refresh_account FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE CASCADE);
CREATE TABLE account_snapshot (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_account_snapshot_account FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE CASCADE);
CREATE TABLE order_log (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_order_log_account FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE SET NULL);
CREATE TABLE trade_log (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_trade_log_account FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE SET NULL);
CREATE TABLE account_permission (account_id bigint PRIMARY KEY,
  CONSTRAINT account_permission_account_id_fkey FOREIGN KEY (account_id) REFERENCES external_interface(id) ON DELETE CASCADE);
INSERT INTO external_interface (name, provider, market, capabilities, exchanges, account_key) VALUES
  ('xtp主','xtp','astock','{trading,rt_quote}','{SSE,SZSE}','8888'),
  ('tushare源','tushare','astock','{hist_quote}',NULL,NULL),
  ('腾讯僵尸','tencent','astock','{rt_quote}',NULL,NULL);
SQL
}

# 7 张子表的 FK 指向（应指向谁，是拆表最易漏的面）
FK_TABLES="'live_task'::regclass,'position_snapshot'::regclass,'position_refresh'::regclass,'account_snapshot'::regclass,'order_log'::regclass,'trade_log'::regclass,'account_permission'::regclass"
fktargets() { q "select coalesce(string_agg(distinct c.confrelid::regclass::text, ','),'(none)') from pg_constraint c where c.contype='f' and c.conrelid in ($FK_TABLES)"; }

# ── 用例 A：正常往返（upgrade → 并存期真实变更 → downgrade 须回得来） ──
case_a() {
echo
echo "########## 用例 A：正常往返回归 ##########"
reset_scratch
fixture
stamp "$FROM"
step up "$TO" "A1 upgrade"

chk "旧表仍在（expand 关键：不许 drop）" "$(q "select to_regclass('external_interface') is not null")" "t"
chk "旧表已删 tencent 僵尸行（2 剩 / 3 原）" "$(q "select count(*) from external_interface")" "2"
chk "新表行数 data_source/trading_account" "$(q "select (select count(*) from data_source)||'/'||(select count(*) from trading_account)")" "1/1"
chk "id 零重映射（交易账号/数据源）" "$(q "select (select id from trading_account)||'/'||(select id from data_source)")" "1/2"
chk "data_source 无 exchanges 列" "$(q "select count(*) from information_schema.columns where table_schema='$SCRATCH' and table_name='data_source' and column_name='exchanges'")" "0"
chk "trading_account 有 exchanges" "$(q "select exchanges::text from trading_account")" "{SSE,SZSE}"
chk "7 张子表 FK 已重指" "$(fktargets)" "trading_account"

echo "-- A2 并存期真实变更：新表改名 + 新增一行数据源"
x "update trading_account set name='xtp主改名' where id=1"
x "insert into data_source (name,provider,market,capabilities) values ('新建源','akshare','astock','{hist_quote}')"
echo "    data_source ids=$(q "select string_agg(id::text,',') from data_source")  （两表独立序列 → 新行将与 trading_account id 撞号）"

step down "$FROM" "A3 downgrade"

chk "旧表行数（2 原 + 1 新）" "$(q "select count(*) from external_interface")" "3"
chk "并存期改名已随真源刷新" "$(q "select name from external_interface where id=1")" "xtp主改名"
chk "新增行已回填" "$(q "select count(*) from external_interface where name='新建源'")" "1"
chk "新表已删 data_source" "$(q "select to_regclass('data_source') is null")" "t"
chk "新表已删 trading_account" "$(q "select to_regclass('trading_account') is null")" "t"
chk "子表 FK 已回退" "$(fktargets)" "external_interface"
}

# ── 用例 B：跨域 id 撞号（降级必须**响亮拒绝**，不许静默丢行） ──
# 背景：拆表后两域各持独立 BIGSERIAL ⇒ 撞号是必然，不是异常。降级若用
# `ON CONFLICT DO NOTHING` 合并回单表 = **静默丢整行账号**（2026-09-30 实修）。
case_b() {
echo
echo "########## 用例 B：跨域 id 撞号（降级须响亮拦停） ##########"
reset_scratch
fixture
stamp "$FROM"
step up "$TO" "B1 upgrade"
x "insert into trading_account (name,provider,market,capabilities,exchanges) values ('新交易账号','xtp','astock','{trading}','{SSE}')"
echo "    data_source ids=$(q "select string_agg(id::text,',') from data_source")  trading_account ids=$(q "select string_agg(id::text,',') from trading_account")  ← 撞号"
a="$(alp downgrade "$FROM")"
if echo "$a" | grep -q '撞号'; then
  echo "  ✓ 降级被响亮拦停"; echo "    $(echo "$a" | grep -m1 '撞号')"
else
  echo "  ✗ 撞号未被拦停（或错误形态不对）"; echo "$a" | tail -8; FAIL=1
fi
chk "被拦停后两新表仍在（未半途残毁）" "$(q "select (to_regclass('data_source') is not null) and (to_regclass('trading_account') is not null)")" "t"
}

# ── 用例 C：离线渲染完整性（不连库，专钉 `op.get_bind()` 截断坑） ──
# 坑：`op.get_bind()` 在 `alembic --sql` 离线模式下会渲成裸 SELECT，且**截断其后全部 SQL**
#     ⇒ upgrade/downgrade 的渲染产物会只剩半截（末尾的 alembic_version 更新与 COMMIT 消失）。
#     迁移里若要用 get_bind() 做断言，必须 `if not context.is_offline_mode():` 短路。
#     判据：渲染产物**必须以版本更新 + COMMIT 收尾**。
case_c() {
echo
echo "########## 用例 C：离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM:$TO" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO:$FROM" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染未被截断（含版本推进）" "$(grep -c "SET version_num='$TO'" "$tmp/up.sql")" "1"
chk "downgrade 渲染未被截断（含版本回退）" "$(grep -c "SET version_num='$FROM'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染以 COMMIT 收尾" "$(tail -2 "$tmp/up.sql" | grep -c '^COMMIT;')" "1"
rm -rf "$tmp"
}

# ── 用例 D：0122 contract（两步走收口步：DROP 旧表），2026-10-01 ──
# 前置 = 0116 expand 后的**并存态**（0121）：两新表为真源 + 旧表留存（停止写入的陈旧快照）
# + 7 子表 FK 已重指 trading_account。旧表里故意留一条「并存期被删账号」的陈旧行（id=3）——
# 验证「重建以新表为真源」：陈旧行不得复活。
FROM_D=0121
TO_D=0122

fixture_contract() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE data_source (
  id bigserial PRIMARY KEY, name text NOT NULL, provider text NOT NULL, market text NOT NULL,
  credentials_encrypted text, params jsonb, capabilities text[] NOT NULL,
  position integer NOT NULL DEFAULT 0, enabled boolean DEFAULT true,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now());
CREATE TABLE trading_account (
  id bigserial PRIMARY KEY, name text NOT NULL, provider text NOT NULL, market text NOT NULL,
  exchanges text[], account_key text, credentials_encrypted text, params jsonb,
  capabilities text[] NOT NULL, position integer NOT NULL DEFAULT 0, enabled boolean DEFAULT true,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now());
CREATE UNIQUE INDEX ix_trading_account_account_key ON trading_account(provider, account_key);
CREATE TABLE external_interface (
  id bigserial PRIMARY KEY, name text NOT NULL, provider text NOT NULL, market text NOT NULL,
  exchanges text[], credentials_encrypted text, params jsonb, capabilities text[] NOT NULL,
  position integer NOT NULL DEFAULT 0, enabled boolean DEFAULT true,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(), account_key text);
CREATE UNIQUE INDEX ix_external_interface_account_key ON external_interface(provider, account_key);
CREATE TABLE live_task (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_live_task_account FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE RESTRICT);
CREATE TABLE position_snapshot (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_position_snapshot_account FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE CASCADE);
CREATE TABLE position_refresh (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_position_refresh_account FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE CASCADE);
CREATE TABLE account_snapshot (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_account_snapshot_account FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE CASCADE);
CREATE TABLE order_log (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_order_log_account FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE SET NULL);
CREATE TABLE trade_log (id bigserial PRIMARY KEY, account_id bigint,
  CONSTRAINT fk_trade_log_account FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE SET NULL);
CREATE TABLE account_permission (account_id bigint PRIMARY KEY,
  CONSTRAINT account_permission_account_id_fkey FOREIGN KEY (account_id) REFERENCES trading_account(id) ON DELETE CASCADE);
INSERT INTO trading_account (id, name, provider, market, capabilities, exchanges, account_key) VALUES
  (1, 'xtp主','xtp','astock','{trading,rt_quote}','{SSE,SZSE}','8888');
INSERT INTO data_source (id, name, provider, market, capabilities) VALUES
  (2, 'tushare源','tushare','astock','{hist_quote}');
-- 旧表 = 0116 搬迁时刻的陈旧快照 + 一条「并存期被删账号」（id=3，新表里已无此行）
INSERT INTO external_interface (id, name, provider, market, capabilities, exchanges, account_key) VALUES
  (1, 'xtp主','xtp','astock','{trading,rt_quote}','{SSE,SZSE}','8888'),
  (2, 'tushare源','tushare','astock','{hist_quote}',NULL,NULL),
  (3, '已删账号','xtp','astock','{trading}','{SSE}','9999');
-- 序列复位（对齐 0116 upgrade 的真实后置态：显式 id 插入后必须 setval，
-- 否则用例 E 的自增插入会 nextval=1 撞自家主键、静默失败，造不出撞号）
SELECT setval(pg_get_serial_sequence('trading_account','id'), (SELECT max(id) FROM trading_account));
SELECT setval(pg_get_serial_sequence('data_source','id'),    (SELECT max(id) FROM data_source));
SQL
}

case_d() {
echo
echo "########## 用例 D：0122 contract（并存 → 旧表消失 → 降级重建） ##########"
reset_scratch
fixture_contract
stamp "$FROM_D"
step up "$TO_D" "D1 upgrade（DROP 旧表）"

chk "旧表已消失（contract 关键）" "$(q "select to_regclass('external_interface') is null")" "t"
chk "两新表仍在（真源不动）" "$(q "select (to_regclass('data_source') is not null) and (to_regclass('trading_account') is not null)")" "t"
chk "子表 FK 不受 0122 影响" "$(fktargets)" "trading_account"

step down "$FROM_D" "D2 downgrade（重建旧表）"

chk "旧表已重建" "$(q "select to_regclass('external_interface') is not null")" "t"
chk "行数=新表合并（陈旧行 id=3 不复活）" "$(q "select count(*) from external_interface")" "2"
chk "陈旧行确未复活" "$(q "select count(*) from external_interface where id=3")" "0"
chk "交易行整行回填（exchanges/account_key）" "$(q "select exchanges::text||'/'||account_key from external_interface where id=1")" "{SSE,SZSE}/8888"
chk "数据源行 exchanges/account_key 为 NULL" "$(q "select exchanges is null and account_key is null from external_interface where id=2")" "t"
chk "重建含 0099 唯一索引" "$(q "select count(*) from pg_indexes where schemaname='$SCRATCH' and tablename='external_interface' and indexname='ix_external_interface_account_key'")" "1"
chk "子表 FK 仍指 trading_account（0122 不动 FK）" "$(fktargets)" "trading_account"
chk "两新表仍在" "$(q "select (to_regclass('data_source') is not null) and (to_regclass('trading_account') is not null)")" "t"
}

# ── 用例 E：contract 降级的跨域撞号拦停（同 0116 的 B 用例，钉 0122 的 downgrade 断言） ──
case_e() {
echo
echo "########## 用例 E：contract 降级撞号（须响亮拦停） ##########"
reset_scratch
fixture_contract
stamp "$FROM_D"
step up "$TO_D" "E1 upgrade"
x "insert into trading_account (name,provider,market,capabilities,exchanges) values ('新交易账号','xtp','astock','{trading}','{SSE}')"
echo "    trading_account ids=$(q "select string_agg(id::text,',') from trading_account")  data_source ids=$(q "select string_agg(id::text,',') from data_source")  ← 撞号"
a="$(alp downgrade "$FROM_D")"
if echo "$a" | grep -q '撞号'; then
  echo "  ✓ 降级被响亮拦停"; echo "    $(echo "$a" | grep -m1 '撞号')"
else
  echo "  ✗ 撞号未被拦停（或错误形态不对）"; echo "$a" | tail -8; FAIL=1
fi
chk "被拦停后旧表未半建" "$(q "select to_regclass('external_interface') is null")" "t"
}

# ── 用例 F：0122 离线渲染完整性（不连库） ──
case_f() {
echo
echo "########## 用例 F：0122 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_D:$TO_D" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_D:$FROM_D" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染未被截断（含版本推进）" "$(grep -c "SET version_num='$TO_D'" "$tmp/up.sql")" "1"
chk "downgrade 渲染未被截断（含版本回退）" "$(grep -c "SET version_num='$FROM_D'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含 DROP TABLE IF EXISTS" "$(grep -c 'DROP TABLE IF EXISTS external_interface' "$tmp/up.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 G：0123 freeze_event（纯 expand 建表 + 幂等 seed），2026-10-01 批 76 ──
# 前置 = 0122 contract 之后。0123 **无破坏性 DDL**（只 CREATE TABLE + CREATE INDEX +
# INSERT ON CONFLICT DO NOTHING）⇒ 不需要 allow_contract，但 downgrade 有两条真断言：
#   ① drop_table freeze_event 须干净回收；
#   ② `DELETE FROM system_config WHERE key='web_base_url'` —— 依赖 system_config 表在
#      **scratch 里也必须存在**（stamp 到空 schema 时该表不存在，DELETE 会炸）。
#      这正是本用例的价值：把「降级依赖前序表」这个隐式前提显式钉住。
FROM_E=0122
TO_E=0123

fixture_freeze() {
$PSQL <<SQL
SET search_path = $SCRATCH;
-- 前序面：system_config（0123 downgrade 的 DELETE 目标）+ freeze_event 的引用面 live_task
CREATE TABLE system_config (
  key text PRIMARY KEY, value text, value_type text, description text,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now());
CREATE TABLE live_task (id bigserial PRIMARY KEY, symbol text, status text);
-- 预置一个「运维已填值」的 web_base_url —— 验幂等 seed 不覆盖（真上产场景）
INSERT INTO system_config (key, value, value_type, description)
  VALUES ('web_base_url', 'https://quant.snailtrail.cc', 'text', '运维预填')
  ON CONFLICT (key) DO NOTHING;
-- 一条无关键，验降级只删 web_base_url、不动邻居
INSERT INTO system_config (key, value, value_type, description)
  VALUES ('unrelated_key', 'keepme', 'text', 'downgrade 不得误删') ON CONFLICT (key) DO NOTHING;
SQL
}

case_g() {
echo
echo "########## 用例 G：0123 freeze_event（建表 + seed 幂等 + 降级回收） ##########"
reset_scratch
fixture_freeze
stamp "$FROM_E"

# --- G1 upgrade ---
step up "$TO_E" "G1 upgrade（建 freeze_event + seed）"
chk "freeze_event 表已在位" "$(q "select to_regclass('freeze_event') is not null" )" "t"
chk "进行中事件部分索引在位" "$(q "select count(*) from pg_indexes where schemaname='$SCRATCH' and indexname='ix_freeze_event_open'")" "1"
chk "时间线索引在位" "$(q "select count(*) from pg_indexes where schemaname='$SCRATCH' and indexname='ix_freeze_event_task_frozen_at'")" "1"
# scene：四 CHECK 里最易写错的两条——闭环一致性 + jsonb 守卫，各打一枪
chk "CHECK 闭环一致性拒绝「解了无方法」" \
  "$(q "insert into freeze_event (task_id,symbol,freeze_type,unfrozen_at) values (1,'X.SH','ts_gap',now())" | grep -c 'ck_freeze_event_close_consistent')" "1"
chk "CHECK jsonb 守卫拒绝非 object" \
  "$(q "insert into freeze_event (task_id,symbol,freeze_type,detail) values (2,'X.SH','ts_gap','[1,2]'::jsonb)" | grep -c 'ck_freeze_event_detail_jsonb')" "1"
chk "CHECK 冻结类型枚举拒绝非法值" \
  "$(q "insert into freeze_event (task_id,symbol,freeze_type) values (3,'X.SH','bogus')" | grep -c 'ck_freeze_event_type')" "1"
# 正向：一条合法行须能落（防「全拒绝」假绿）
x "insert into freeze_event (task_id,symbol,freeze_type,detail) values (9,'510300.SHSE','seq_gap','{\"gap\":65}'::jsonb)"
chk "合法行可插入" "$(q "select count(*) from freeze_event where task_id=9")" "1"
# seed 幂等：预填的运维值**不得被覆盖**（ON CONFLICT DO NOTHING 的关键语义）
chk "seed 不覆盖已填的 web_base_url" \
  "$(q "select value from system_config where key='web_base_url'")" "https://quant.snailtrail.cc"

# --- G2 downgrade ---
step down "$FROM_E" "G2 downgrade（删表 + 回收键）"
chk "freeze_event 表已消失" "$(q "select to_regclass('freeze_event') is null")" "t"
chk "web_base_url 键已回收" "$(q "select count(*) from system_config where key='web_base_url'")" "0"
chk "无关键未被误删" "$(q "select value from system_config where key='unrelated_key'")" "keepme"
}

# ── 用例 H：0123 离线渲染完整性（不连库） ──
case_h() {
echo
echo "########## 用例 H：0123 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_E:$TO_E" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_E:$FROM_E" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染未被截断（含版本推进）" "$(grep -c "SET version_num='$TO_E'" "$tmp/up.sql")" "1"
chk "downgrade 渲染未被截断（含版本回退）" "$(grep -c "SET version_num='$FROM_E'" "$tmp/dn.sql")" "1"
    chk "upgrade 渲染含建表" "$(grep -c 'CREATE TABLE freeze_event' "$tmp/up.sql")" "1"
chk "upgrade 渲染含 seed" "$(grep -c "VALUES ('web_base_url'" "$tmp/up.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 I：0124 补种 live_control（纯 permit 表 DML，无 DDL），2026-10-01 批 76b ──
# 前置 = 0123 之后。0124 **零 DDL**（只 INSERT/DELETE permission 行）⇒ 无 allow_contract。
# 本用例的价值全在**语义断言**（不是「upgrade 没报错」）：
#   ① 幂等：permission 的 UNIQUE 约束 + ON CONFLICT DO NOTHING ⇒ **重跑不报错、不重复**；
#   ② **不覆盖用户态**：用户若已把 live_control 设成 **deny**（或已在界面勾成 allow），
#      迁移**不得**翻转其 effect（这是「补种」与「强写」的分界——补种只在缺行时落行）；
#   ③ 边界：**只碰 live_control**，不得误动 halt/live_trading_control（批 77 续的 admin 独占裁定）；
#   ④ 降级回收：删 live_control 行 + **不误删邻居行**。
FROM_I=0123
TO_I=0124

fixture_liveperm() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE permission (
  id BIGSERIAL PRIMARY KEY,
  subject_type TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  dimension TEXT NOT NULL DEFAULT 'api',
  resource TEXT NOT NULL,
  effect TEXT NOT NULL DEFAULT 'allow',
  note TEXT, updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (subject_type, subject_id, dimension, resource, effect));
-- 复刻 prod 形状：四角色 api 行（0056 seed）+ market_op 行（0074）+ admin alerts_config（0061）。
-- 关键：**故意都不含 live_control**——这就是 P0 现场。
INSERT INTO permission (subject_type,subject_id,dimension,resource,effect,note) VALUES
  ('role','viewer','api','read','allow','0056 seed'),
  ('role','analyst','api','read','allow','0056 seed'),
  ('role','analyst','api','strategy_control','allow','0056 seed'),
  ('role','analyst','api','data_sync','allow','0056 seed'),
  ('role','trader','api','read','allow','0056 seed'),
  ('role','trader','api','strategy_control','allow','0056 seed'),
  ('role','trader','api','halt','allow','0056 seed'),
  ('role','trader','api','trade','allow','0056 seed'),
  ('role','trader','api','live_trading_control','allow','0056 seed'),
  ('role','admin','api','read','allow','0056 seed'),
  ('role','admin','api','halt','allow','0056 seed'),
  ('role','admin','api','live_trading_control','allow','0056 seed'),
  ('role','admin','api','alerts_config','allow','0061 seed'),
  ('role','admin','market_op','astock','allow','0074 seed'),
  ('role','trader','market_op','astock','allow','0074 seed');
-- 预置一条**用户态 deny**（模拟「运维已在界面显式拒绝某组用实盘面」）：
-- 用在 viewer 上（本迁移不碰 viewer）——同时可验「迁移只写 admin/trader」。
INSERT INTO permission (subject_type,subject_id,dimension,resource,effect,note)
  VALUES ('role','viewer','api','trade','deny','运维显式拒绝');
SQL
}

case_i() {
echo
echo "########## 用例 I：0124 补种 live_control（幂等 + 不覆盖 + 边界 + 回收） ##########"
reset_scratch
fixture_liveperm
stamp "$FROM_I"

# --- I1 upgrade ---
step up "$TO_I" "I1 upgrade（补种 admin/trader 的 live_control）"
chk "admin 已获 live_control" \
  "$(q "select count(*) from permission where subject_type='role' and subject_id='admin' and dimension='api' and resource='live_control' and effect='allow'")" "1"
chk "trader 已获 live_control" \
  "$(q "select count(*) from permission where subject_type='role' and subject_id='trader' and dimension='api' and resource='live_control' and effect='allow'")" "1"
# 原则守卫（批 77 §一）：analyst/viewer **不得**被补种——本迁移是「补漏」不是「扩权」
chk "analyst 未被补种（零 live_control 行）" \
  "$(q "select count(*) from permission where subject_id='analyst' and resource='live_control'")" "0"
chk "viewer 未被补种（零 live_control 行）" \
  "$(q "select count(*) from permission where subject_id='viewer' and resource='live_control'")" "0"
# 边界：只碰 live_control，halt/live_trading_control 行数不变（批 77 续 admin 独占裁定不受扰）
chk "halt 行数未变（2: admin+trader）" \
  "$(q "select count(*) from permission where resource='halt'")" "2"
chk "live_trading_control 行数未变（2）" \
  "$(q "select count(*) from permission where resource='live_trading_control'")" "2"
# 用户态不被覆盖：viewer 的显式 deny 行仍在（迁移不得清整表）
chk "用户显式 deny 行未被清" \
  "$(q "select count(*) from permission where subject_id='viewer' and resource='trade' and effect='deny'")" "1"
chk "market_op 维不受扰（2 行）" \
  "$(q "select count(*) from permission where dimension='market_op'")" "2"
chk "总行数 = 16 + 2（只多两行）" "$(q "select count(*) from permission")" "18"

# --- I2 幂等复跑（关键：真上产会 upgrade 两次/与 UI 勾选并发） ---
a="$(alp upgrade "$TO_I")"
if echo "$a" | grep -qi 'error\|Traceback'; then
  echo "  ✗ 复跑 upgrade 报错（幂等性破了）"; echo "$a" | tail -6; FAIL=1
else
  echo "  ✓ 复跑 upgrade 无错（ON CONFLICT DO NOTHING 生效）"
fi
chk "复跑后 admin 仍恰好 1 行（未重复插）" \
  "$(q "select count(*) from permission where subject_id='admin' and resource='live_control'")" "1"
chk "复跑后总行数不变（仍 18）" "$(q "select count(*) from permission")" "18"

# --- I3 模拟「用户已在界面勾选」（迁移前已有 allow 行）⇒ 迁移须为 no-op 且不覆盖 note ---
x "update permission set note='用户手工勾选' where subject_id='admin' and resource='live_control'"
b="$(alp upgrade "$TO_I")"
if echo "$b" | grep -qi 'error\|Traceback'; then
  echo "  ✗ 有行时复跑报错"; echo "$b" | tail -6; FAIL=1
else
  echo "  ✓ 已有行时复跑无错（no-op）"
fi
chk "既有行的 note 未被迁移覆写（真 no-op）" \
  "$(q "select note from permission where subject_id='admin' and resource='live_control'")" "用户手工勾选"

# --- I4 downgrade ---
step down "$FROM_I" "I4 downgrade（回收 live_control 行）"
chk "live_control 行已全清" \
  "$(q "select count(*) from permission where resource='live_control'")" "0"
chk "admin 其余行未被误删" \
  "$(q "select count(*) from permission where subject_id='admin' and dimension='api'")" "4"
chk "trader 其余行未被误删" \
  "$(q "select count(*) from permission where subject_id='trader' and dimension='api'")" "5"
chk "用户显式 deny 行仍在（降级不碰无关行）" \
  "$(q "select count(*) from permission where subject_id='viewer' and resource='trade' and effect='deny'")" "1"
chk "market_op 维未动（2 行）" \
  "$(q "select count(*) from permission where dimension='market_op'")" "2"
chk "总行数回到 16" "$(q "select count(*) from permission")" "16"
}

# ── 用例 J：0124 离线渲染完整性（不连库） ──
case_j() {
echo
echo "########## 用例 J：0124 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_I:$TO_I" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_I:$FROM_I" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染未被截断（含版本推进）" "$(grep -c "SET version_num='$TO_I'" "$tmp/up.sql")" "1"
chk "downgrade 渲染未被截断（含版本回退）" "$(grep -c "SET version_num='$FROM_I'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含 admin 补种" "$(grep -c "'admin', 'api', 'live_control'" "$tmp/up.sql")" "1"
chk "upgrade 渲染含 trader 补种" "$(grep -c "'trader', 'api', 'live_control'" "$tmp/up.sql")" "1"
chk "upgrade 渲染含幂等子句" "$(grep -c 'ON CONFLICT DO NOTHING' "$tmp/up.sql")" "2"
rm -rf "$tmp"
}

# ── 用例 K：0125/0126/0127 三连（批 86-B 纸上交易），2026-10-02 ──
# 前置 = 0124 之后（live_control 行已在）。三连内容：
#   0125 live_task+mode（CHECK 锁 live/paper）  0126 补种 paper_trade + nav 行
#   0127 paper_trade_log 表 + trading_account.is_virtual + 虚拟账户 + 其 account_permission
# 本用例的价值（不是「upgrade 没报错」）：
#   ① mode 默认值：存量行**必须**被 DEFAULT 'live' 正确语义化（零回填立法的落点）；
#   ② CHECK 拦截：mode='bogus' 必须**被拒**（非法值静默落库=本仓立法明令禁止），
#     且 mode='paper' 正常放行（正反两面都要证）；
#   ③ 两维行数：api（3 行）与 nav（6 行：paper-trade×4 + live-task×2）逐格断言；
#   ④ 隔离真源：虚拟账户恰好 1 行 + 它的 account_permission 三维放行**非空**（0127 注释里
#     「空数组=静默零权限」陷阱的直接防线）；真实账户行不被误标 is_virtual；
#   ⑤ **强制复跑**（比 case_i 的「alembic 已在 head 再 upgrade」更狠）：stamp 回 0124 再
#     upgrade——三个迁移在**已迁移过的 schema 上原样重执行**（对应「部署中断后重跑」的真实场景），
#     依 IF NOT EXISTS / ON CONFLICT / WHERE NOT EXISTS 三重守卫须零副作用；
#   ⑥ 降级回收：表/列/行四层全回收，且**不误伤**真实账户与其权限行。
FROM_K=0124
TO_K=0127

fixture_paper() {
$PSQL <<SQL
SET search_path = $SCRATCH;
-- permission（prod 形状，0124 已应用的语义——含 live_control 两行）
CREATE TABLE permission (
  id BIGSERIAL PRIMARY KEY,
  subject_type TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  dimension TEXT NOT NULL DEFAULT 'api',
  resource TEXT NOT NULL,
  effect TEXT NOT NULL DEFAULT 'allow',
  note TEXT, updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (subject_type, subject_id, dimension, resource, effect));
INSERT INTO permission (subject_type,subject_id,dimension,resource,effect,note) VALUES
  ('role','viewer','api','read','allow','0056 seed'),
  ('role','analyst','api','read','allow','0056 seed'),
  ('role','analyst','api','strategy_control','allow','0056 seed'),
  ('role','analyst','api','data_sync','allow','0056 seed'),
  ('role','trader','api','read','allow','0056 seed'),
  ('role','trader','api','strategy_control','allow','0056 seed'),
  ('role','trader','api','halt','allow','0056 seed'),
  ('role','trader','api','trade','allow','0056 seed'),
  ('role','trader','api','live_trading_control','allow','0056 seed'),
  ('role','admin','api','read','allow','0056 seed'),
  ('role','admin','api','halt','allow','0056 seed'),
  ('role','admin','api','alerts_config','allow','0061 seed'),
  ('role','admin','api','live_control','allow','0124 seed'),
  ('role','trader','api','live_control','allow','0124 seed');
-- trading_account（0116 拆表后的形状，**无 is_virtual**——0127 才加）
CREATE TABLE trading_account (
  id bigserial PRIMARY KEY, name text NOT NULL, provider text NOT NULL, market text NOT NULL,
  exchanges text[], account_key text, credentials_encrypted text, params jsonb,
  capabilities text[] NOT NULL, position integer NOT NULL DEFAULT 0, enabled boolean DEFAULT true,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now());
CREATE UNIQUE INDEX ix_trading_account_account_key ON trading_account (provider, account_key);
INSERT INTO trading_account (name, provider, market, capabilities, account_key) VALUES
  ('xtp主','xtp','astock','{trading,rt_quote}','8888');
-- account_permission（真实形状：三维 NOT NULL DEFAULT '{}'——空数组=零权限的陷阱载体）
CREATE TABLE account_permission (
  account_id bigint PRIMARY KEY,
  allowed_categories text[] NOT NULL DEFAULT '{}',
  allowed_exchanges text[] NOT NULL DEFAULT '{}',
  allowed_boards text[] NOT NULL DEFAULT '{}',
  is_st_allowed boolean NOT NULL DEFAULT false,
  convertible_allowed boolean NOT NULL DEFAULT false,
  created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
  CONSTRAINT account_permission_account_id_fkey FOREIGN KEY (account_id)
    REFERENCES trading_account(id) ON DELETE CASCADE);
INSERT INTO account_permission (account_id, allowed_categories, allowed_exchanges, allowed_boards, is_st_allowed, convertible_allowed)
  SELECT id, '{stock,etf}', '{SHSE,SZSE}', '{main,star}', false, false FROM trading_account WHERE provider='xtp';
-- live_task（0116 后形状，**无 mode**——0125 才加）+ 一条存量行（验 DEFAULT 'live' 语义化）
CREATE TABLE live_task (
  id bigserial PRIMARY KEY, name text NOT NULL, strategy_id text, symbol text, params jsonb,
  status text NOT NULL DEFAULT 'pending',
  account_id bigint CONSTRAINT fk_live_task_account REFERENCES trading_account(id) ON DELETE RESTRICT,
  initial_capital numeric, created_at timestamptz DEFAULT now());
INSERT INTO live_task (name, status, account_id, initial_capital)
  VALUES ('存量实盘任务', 'pending', (SELECT id FROM trading_account WHERE provider='xtp'), 1000000);
SQL
}

case_k() {
echo
echo "########## 用例 K：0125/0126/0127 三连（mode 默认/CHECK/两维行数/隔离真源/强制复跑） ##########"
reset_scratch
fixture_paper
stamp "$FROM_K"

# --- K1 upgrade 0124→0127（三连一次跑完） ---
step up "$TO_K" "K1 upgrade（0125+0126+0127）"
chk "存量行 mode 被默认为 live（正确语义，非占位）" \
  "$(q "select mode from live_task where name='存量实盘任务'")" "live"
chk "live_task 的 CHECK 存在" \
  "$(q "select count(*) from pg_constraint where conname='live_task_mode_chk' and connamespace=current_schema()::regnamespace")" "1"
chk "paper_trade_log 表已建" \
  "$(q "select count(*) from information_schema.tables where table_name='paper_trade_log' and table_schema=current_schema()")" "1"
chk "paper_trade_log 复合索引已建" \
  "$(q "select count(*) from pg_indexes where indexname='idx_paper_trade_log_task_ts' and schemaname=current_schema()")" "1"
chk "真实账户未被误标 virtual" \
  "$(q "select count(*) from trading_account where provider='xtp' and is_virtual=false")" "1"
chk "虚拟账户恰好 1 行（provider=paper）" \
  "$(q "select count(*) from trading_account where provider='paper' and is_virtual=true")" "1"
chk "虚拟账户的三维放行非空（反『空数组=静默零权限』陷阱）" \
  "$(q "select count(*) from account_permission ap join trading_account ta on ta.id=ap.account_id where ta.provider='paper' and array_length(ap.allowed_categories,1) >= 3 and array_length(ap.allowed_exchanges,1) >= 3 and array_length(ap.allowed_boards,1) >= 3")" "1"
chk "api 维 paper_trade 恰 3 行（analyst/trader/admin，无 viewer）" \
  "$(q "select count(*) from permission where dimension='api' and resource='paper_trade'")" "3"
chk "viewer 无 paper_trade 行" \
  "$(q "select count(*) from permission where subject_id='viewer' and resource='paper_trade'")" "0"
chk "nav 维共 6 行（paper-trade×4 + live-task hidden×2）" \
  "$(q "select count(*) from permission where dimension='nav' and resource in ('paper-trade','live-task')")" "6"
chk "nav paper-trade readwrite × 三角色" \
  "$(q "select count(*) from permission where dimension='nav' and resource='paper-trade' and effect='readwrite'")" "3"
chk "nav paper-trade hidden × viewer" \
  "$(q "select count(*) from permission where dimension='nav' and resource='paper-trade' and effect='hidden'")" "1"
chk "nav live-task hidden × analyst+viewer" \
  "$(q "select count(*) from permission where dimension='nav' and resource='live-task' and effect='hidden' and subject_id in ('analyst','viewer')")" "2"

# --- K2 CHECK 拦截（反证 + 正证） ---
if x "insert into live_task (name, status, mode) values ('非法mode', 'pending', 'bogus')"; then
  echo "  ✗ CHECK 未拦截 mode='bogus'（非法值落库）"; FAIL=1
else
  echo "  ✓ CHECK 拦截 mode='bogus'"
fi
chk "非法行未落库" "$(q "select count(*) from live_task where name='非法mode'")" "0"
if x "insert into live_task (name, status, mode) values ('纸上任务', 'pending', 'paper')"; then
  echo "  ✓ mode='paper' 正常放行"
else
  echo "  ✗ mode='paper' 被误拒（CHECK 值域写错了）"; FAIL=1
fi

# --- K3 强制复跑（stamp 回 0124 再 upgrade：三迁移在已迁移 schema 上原样重执行） ---
stamp "$FROM_K"
step up "$TO_K" "K3 强制复跑（部署中断重跑场景）"
chk "复跑后 mode 列仍 1 个（IF NOT EXISTS）" \
  "$(q "select count(*) from information_schema.columns where table_name='live_task' and column_name='mode' and table_schema=current_schema()")" "1"
chk "复跑后 CHECK 仍 1 个（DO \$\$ 幂等）" \
  "$(q "select count(*) from pg_constraint where conname='live_task_mode_chk' and connamespace=current_schema()::regnamespace")" "1"
chk "复跑后虚拟账户仍恰 1 行（WHERE NOT EXISTS）" \
  "$(q "select count(*) from trading_account where provider='paper'")" "1"
chk "复跑后 api paper_trade 仍 3 行（ON CONFLICT）" \
  "$(q "select count(*) from permission where dimension='api' and resource='paper_trade'")" "3"
chk "复跑后 nav 两资源仍 6 行" \
  "$(q "select count(*) from permission where dimension='nav' and resource in ('paper-trade','live-task')")" "6"
chk "复跑后总行数不变（permission=23：fixture 14 + api 3 + nav 6）" "$(q "select count(*) from permission")" "23"

# --- K4 downgrade 0127→0124（四层回收 + 不误伤） ---
step down "$FROM_K" "K4 downgrade（回收三连）"
chk "paper_trade_log 已删" \
  "$(q "select count(*) from information_schema.tables where table_name='paper_trade_log' and table_schema=current_schema()")" "0"
chk "复合索引已删" \
  "$(q "select count(*) from pg_indexes where indexname='idx_paper_trade_log_task_ts' and schemaname=current_schema()")" "0"
chk "is_virtual 列已删" \
  "$(q "select count(*) from information_schema.columns where table_name='trading_account' and column_name='is_virtual' and table_schema=current_schema()")" "0"
chk "虚拟账户行已删（真实账户保留）" \
  "$(q "select count(*) from trading_account")" "1"
chk "真实账户的 account_permission 保留（不误伤）" \
  "$(q "select count(*) from account_permission")" "1"
chk "api paper_trade 行已清" \
  "$(q "select count(*) from permission where dimension='api' and resource='paper_trade'")" "0"
chk "nav paper-trade 行已清" \
  "$(q "select count(*) from permission where dimension='nav' and resource='paper-trade'")" "0"
chk "nav live-task hidden 行已清" \
  "$(q "select count(*) from permission where dimension='nav' and resource='live-task'")" "0"
chk "mode 列已删（0125 降级）" \
  "$(q "select count(*) from information_schema.columns where table_name='live_task' and column_name='mode' and table_schema=current_schema()")" "0"
chk "CHECK 已删（0125 降级）" \
  "$(q "select count(*) from pg_constraint where conname='live_task_mode_chk' and connamespace=current_schema()::regnamespace")" "0"
chk "live_task 存量行仍在（降级不丢任务）" \
  "$(q "select count(*) from live_task")" "2"
chk "permission 总行数回到 14" "$(q "select count(*) from permission")" "14"
}

# ── 用例 L：0128 虚拟账户 enabled 翻转（批 86-B 彩排红修复），2026-10-03 ──
# 彩排实录（202610030826-072149c staging）：阶段 8 quant-hbcheck wrapper v2 报
# 「行 id=502 键 quant:hb:md-hub:502 缺失/过期（期望 4 行，1 行不健康）」——wrapper
# 期望集 SQL=SELECT id FROM trading_account WHERE enabled（deploy/wrappers/quant-hbcheck:64，
# 「期望集层面不过滤防漏报」是批 66b 立法），0127 种下的虚拟账户进期望集但 md-hub 不为
# 它写心跳 ⇒ 永久红 ⇒ rescue 自动回滚。修在数据侧（enabled 语义=启用中的真实交易通道）。
# 前置注意：fixture_paper=0124 形态（无 is_virtual），而 **stamp 只改版本号不执行迁移体**
# （本用例首跑实证：直接 stamp 0127 ⇒ 0128 撞「column is_virtual does not exist」）——
# 故 L0 须 stamp 0124 真跑三连到 0127（三连本体已由用例 K 验过，此处只借其产物），
# 并显式断言「病灶态起点」（期望集 2 行、虚拟账户 enabled=true）——证明翻转不是空转。
# 本用例的价值（不是「upgrade 没报错」）：
#   ① 病灶清除：enabled 翻 false 后 wrapper 期望集恰 1 行（xtp）——彩排红的直接防线，
#     且正面点名「期望集里不得混入非 xtp 行」；
#   ② 不误伤：真实账户 enabled 不动、is_virtual 语义不碰；
#   ③ 纸任务链路无损：get_virtual_account_id 读 is_virtual（paper_trade.py:47 无 enabled
#     条件）——虚拟账户仍恰 1 行可被找到；
#   ④ 强制复跑幂等：enabled=false 后重跑 0128（WHERE ... AND enabled 不命中）零行更新
#     （部署中断重跑场景）；
#   ⑤ 降级诚实回翻：down 恢复 enabled=true（0127 时点数据语义），且结构零变化
#     （0128 是纯数据迁移，无 DDL——is_virtual 删列是 0127.down 的职责）。
FROM_L=0127
TO_L=0128

case_l() {
echo
echo "########## 用例 L：0128 虚拟账户 enabled 翻转（hbcheck 期望集防线/复跑幂等/降级回翻） ##########"
reset_scratch
fixture_paper
stamp "$FROM_K"
step up "$TO_K" "L0 真跑三连至 0127（借用例 K 产物，stamp 不执行迁移体）"
chk "病灶态起点：虚拟账户 enabled=true（0127 种下即病灶）" \
  "$(q "select count(*) from trading_account where provider='paper' and is_virtual=true and enabled=true")" "1"
chk "病灶态起点：wrapper 期望集 2 行（xtp+虚拟账户——彩排红现场复刻）" \
  "$(q "select count(*) from trading_account where enabled")" "2"

# --- L1 upgrade 0127→0128（病灶清除） ---
step up "$TO_L" "L1 upgrade（0128 enabled 翻转）"
chk "虚拟账户 enabled 已翻 false（病灶清除）" \
  "$(q "select count(*) from trading_account where provider='paper' and is_virtual=true and enabled=false")" "1"
chk "is_virtual 语义不碰（仍 true）" \
  "$(q "select count(*) from trading_account where provider='paper' and is_virtual=true")" "1"
chk "wrapper 期望集恰 1 行（enabled 驱动=只含 xtp；彩排红的直接防线）" \
  "$(q "select count(*) from trading_account where enabled")" "1"
chk "期望集里无非 xtp 行（正面点名）" \
  "$(q "select count(*) from trading_account where enabled and provider<>'xtp'")" "0"
chk "真实账户 enabled 不误伤" \
  "$(q "select count(*) from trading_account where provider='xtp' and enabled=true")" "1"
chk "纸任务读点无损（is_virtual 驱动，无 enabled 条件）" \
  "$(q "select count(*) from trading_account where is_virtual=true")" "1"

# --- L2 强制复跑（stamp 回 0127 再 upgrade：部署中断重跑场景，UPDATE 零行命中） ---
stamp "$FROM_L"
step up "$TO_L" "L2 强制复跑（enabled 已 false，WHERE 不命中）"
chk "复跑后虚拟账户仍恰 1 行且 enabled=false" \
  "$(q "select count(*) from trading_account where provider='paper' and is_virtual=true and enabled=false")" "1"
chk "复跑后期望集仍 1 行" \
  "$(q "select count(*) from trading_account where enabled")" "1"
chk "复跑后真实账户仍 enabled=true" \
  "$(q "select count(*) from trading_account where provider='xtp' and enabled=true")" "1"

# --- L3 downgrade 0128→0127（诚实回翻 + 结构零变化） ---
step down "$FROM_L" "L3 downgrade（回翻 enabled=true，0127 时点语义）"
chk "虚拟账户 enabled 回翻 true（downgrade 诚实还原 0127 时点数据）" \
  "$(q "select count(*) from trading_account where provider='paper' and is_virtual=true and enabled=true")" "1"
chk "真实账户仍 enabled=true" \
  "$(q "select count(*) from trading_account where provider='xtp' and enabled=true")" "1"
chk "is_virtual 列仍在（0128 无 DDL）" \
  "$(q "select count(*) from information_schema.columns where table_name='trading_account' and column_name='is_virtual' and table_schema=current_schema()")" "1"
chk "paper_trade_log 表仍在（结构零变化）" \
  "$(q "select count(*) from information_schema.tables where table_name='paper_trade_log' and table_schema=current_schema()")" "1"
chk "live_task 行数不变（0128 不碰任务）" \
  "$(q "select count(*) from live_task")" "1"
}

# ── 用例 M：0132 加密永续日线配置两行（纯 expand DML），2026-10-06 批 101 ──
# 前置 = 0131 之后（sync_config 已有 supports_backfill/start_floor 两列）。0132 **零 DDL**
# （只 INSERT sync_config + sync_kind_config 各一行）⇒ 无 allow_contract。
# 本用例的价值（不是「upgrade 没报错」）：
#   ① 两行**值级**断言：provider/trade_day_filter/supports_backfill/start_floor/data_type/
#      sync_mode/schedule + kind/sub_kind/pg_table/rebuild——crypto=**连续轴**
#      （trade_day_filter='none'，无交易日历）与 T+1 cron（'30 8 * * *' 北京＝00:30 UTC，
#      在 UTC 前一日文件落盘之后）都是设计要点，写错即**静默错调度**；
#   ② **不误伤**：邻居行（astock_basic 的 start_floor / astock_daily 的 supports_backfill）
#      零改动——防「顺手 UPDATE 整表」式写法；
#   ③ **幂等复跑**（部署中断重跑场景）：stamp 回 0131 再 upgrade，仍恰两行、无重复；
#   ④ **不覆盖运维编辑**：预置运维改过的行 ⇒ ON CONFLICT DO NOTHING 保其值；
#   ⑤ 降级对称回收：两行都删，邻居行不受扰。
FROM_M=0131
TO_M=0132

fixture_crypto() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE sync_config (
  id text PRIMARY KEY, name text NOT NULL, tushare_api text, pg_table text,
  data_type text NOT NULL, sync_mode text NOT NULL, schedule text,
  enabled boolean NOT NULL DEFAULT true,
  last_sync_date text, last_sync_ts timestamptz, last_sync_count integer DEFAULT 0,
  last_status text, description text, created_at timestamptz DEFAULT now(),
  trade_day_filter text DEFAULT 'none', provider text DEFAULT 'tushare',
  supports_backfill boolean NOT NULL DEFAULT false, start_floor date);
CREATE TABLE sync_kind_config (
  sync_id text PRIMARY KEY, kind text NOT NULL, sub_kind text,
  pg_table text NOT NULL, pk_cols text, float_cols text, text_cols text, rebuild text NOT NULL);
-- 邻居行：一条参考数据（有 start_floor）+ 一条 bar 族（supports_backfill=true）
INSERT INTO sync_config (id,name,tushare_api,pg_table,data_type,sync_mode,schedule,trade_day_filter,provider,supports_backfill,start_floor) VALUES
  ('astock_basic','A股基本面','stock_basic','astock_basic','basic','incremental','0 8 * * *','none','tushare',true,'1990-12-19'),
  ('astock_daily','A股日线','daily','bar_1D','quote','incremental','20 17 * * *','none','tushare',true,NULL);
INSERT INTO sync_kind_config (sync_id,kind,sub_kind,pg_table,pk_cols,float_cols,text_cols,rebuild) VALUES
  ('astock_daily','bar_daily','stock','bar_1d','{symbol,ts}','{open,high,low,close,volume,amount}','{}','incremental');
SQL
}

case_m() {
echo
echo "########## 用例 M：0132 加密永续日线配置（值级 + 不误伤 + 幂等 + 降级） ##########"
reset_scratch
fixture_crypto
stamp "$FROM_M"

# --- M1 upgrade ---
step up "$TO_M" "M1 upgrade（插两行配置）"
chk "sync_config 行已插（值级：provider/过滤/可回补/下界/类型/形态/cron）" \
  "$(q "select provider||'/'||trade_day_filter||'/'||supports_backfill::text||'/'||start_floor::text||'/'||data_type||'/'||sync_mode||'/'||schedule from sync_config where id='binance_perp_daily'")" \
  "binance/none/true/2019-09-08/crypto/incremental/30 8 * * *"
chk "sync_kind_config 归置行已插（值级）" \
  "$(q "select kind||'/'||sub_kind||'/'||pg_table||'/'||rebuild from sync_kind_config where sync_id='binance_perp_daily'")" \
  "bar_daily/perp/bar_1d/incremental"
chk "邻居行数不变（sync_config 3 行）" "$(q "select count(*) from sync_config")" "3"
chk "astock_basic 的 start_floor 未被动" \
  "$(q "select start_floor::text from sync_config where id='astock_basic'")" "1990-12-19"
chk "astock_daily 的 supports_backfill 未被动" \
  "$(q "select supports_backfill::text from sync_config where id='astock_daily'")" "true"
chk "sync_kind_config 邻居行数不变（2 行）" "$(q "select count(*) from sync_kind_config")" "2"

# --- M2 幂等复跑（stamp 回 0131 再 upgrade：部署中断重跑场景） ---
stamp "$FROM_M"
step up "$TO_M" "M2 强制复跑（部署中断重跑场景）"
chk "复跑后 crypto 配置行仍恰 1 行" \
  "$(q "select count(*) from sync_config where id='binance_perp_daily'")" "1"
chk "复跑后 kind 归置行仍恰 1 行" \
  "$(q "select count(*) from sync_kind_config where sync_id='binance_perp_daily'")" "1"

# --- M3 幂等复跑 + 不覆盖运维编辑（真上产：upgrade 与界面改 schedule 并发） ---
x "update sync_config set schedule='0 9 * * *', enabled=false where id='binance_perp_daily'"
stamp "$FROM_M"
step up "$TO_M" "M3 幂等复跑（运维已改该行）"
chk "运维改过的 schedule 未被覆盖（ON CONFLICT DO NOTHING）" \
  "$(q "select schedule from sync_config where id='binance_perp_daily'")" "0 9 * * *"
chk "运维置的 enabled=false 未被翻回" \
  "$(q "select enabled::text from sync_config where id='binance_perp_daily'")" "false"

# --- M4 downgrade ---
step down "$FROM_M" "M4 downgrade（回收两行）"
chk "crypto 配置行已回收" "$(q "select count(*) from sync_config where id='binance_perp_daily'")" "0"
chk "kind 归置行已回收" "$(q "select count(*) from sync_kind_config where sync_id='binance_perp_daily'")" "0"
chk "邻居行未被误删（sync_config）" "$(q "select count(*) from sync_config")" "2"
chk "邻居行未被误删（sync_kind_config）" "$(q "select count(*) from sync_kind_config")" "1"
}

# ── 用例 N：0132 离线渲染完整性（不连库） ──
case_n() {
echo
echo "########## 用例 N：0132 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_M:$TO_M" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_M:$FROM_M" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染未被截断（含版本推进）" "$(grep -c "SET version_num='$TO_M'" "$tmp/up.sql")" "1"
chk "downgrade 渲染未被截断（含版本回退）" "$(grep -c "SET version_num='$FROM_M'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含两条幂等子句" "$(grep -c 'ON CONFLICT' "$tmp/up.sql")" "2"
chk "upgrade 渲染含 binance_perp_daily（两行配置各一）" "$(grep -c 'binance_perp_daily' "$tmp/up.sql")" "2"
rm -rf "$tmp"
}

# ── 用例 O：0134 币安永续盘中 bar 配置三行（纯 expand DML），2026-10-06 批 101b ──
# 表前置与用例 M 同（0131 之后：sync_config 已有 supports_backfill/start_floor），故复用
# fixture_crypto。0134 **零 DDL**（sync_config×3 + sync_kind_config×3，仅 INSERT）。
# 本用例的价值：
#   ① 三行**值级**：provider/data_type/sync_mode/trade_day_filter/supports_backfill +
#      kind='bar_minute'/sub_kind='perp' + pg_table=bar_1h/bar_1min/bar_15min 一一对应；
#   ② 🔴 `schedule='manual'`＝**存储闸门**（不是笔误）：批量站日频发布 + 1min≈450MB/天
#      ⇒ cron 化＝无界增长，prod 8.3G 可用约 18 天打满。断言值级钉死，防"顺手改回 cron"；
#   ③ `start_floor` 是**执行日相对量**（hourly 前推 7 天 / 1min·15min 前推 1 天）⇒ 断言
#      用 (CURRENT_DATE - start_floor) 差值，别硬编码日期（跨日跑会假红）；
#   ④ 幂等复跑 + 不覆盖运维编辑（on conflict do nothing）+ 降级对称回收三行、邻居不动。
FROM_O=0133
TO_O=0134

case_o() {
echo
echo "########## 用例 O：0134 币安永续盘中 bar 配置（值级 + 相对下界 + 幂等 + 降级） ##########"
reset_scratch
fixture_crypto
stamp "$FROM_O"

# --- O1 upgrade ---
step up "$TO_O" "O1 upgrade（插三行配置）"
chk "hourly 行值级（provider/manual 闸门/连续轴/可回补/类型/形态）" \
  "$(q "select provider||'/'||schedule||'/'||trade_day_filter||'/'||supports_backfill::text||'/'||data_type||'/'||sync_mode from sync_config where id='binance_perp_hourly'")" \
  "binance/manual/none/true/crypto/incremental"
chk "hourly 下界＝执行日前推 7 天（相对量）" \
  "$(q "select (CURRENT_DATE - start_floor) from sync_config where id='binance_perp_hourly'")" "7"
chk "1min/15min 下界＝执行日前推 1 天（两行）" \
  "$(q "select count(*) from sync_config where id in ('binance_perp_1min','binance_perp_15min') and (CURRENT_DATE - start_floor)=1")" "2"
chk "三行归置 kind/sub_kind 一致（bar_minute/perp）" \
  "$(q "select count(*) from sync_kind_config where sync_id like 'binance_perp_%' and kind='bar_minute' and sub_kind='perp'")" "3"
chk "pg_table 三表各一（bar_1h/bar_1min/bar_15min）" \
  "$(q "select string_agg(pg_table,',' order by pg_table) from sync_kind_config where sync_id like 'binance_perp_%'")" "bar_15min,bar_1h,bar_1min"
chk "sync_config 邻居未被增删（2 邻居 + 3 新 = 5）" "$(q "select count(*) from sync_config")" "5"
chk "sync_kind_config 邻居未被增删（1 邻居 + 3 新 = 4）" "$(q "select count(*) from sync_kind_config")" "4"
chk "astock_basic 的 start_floor 未被动" \
  "$(q "select start_floor::text from sync_config where id='astock_basic'")" "1990-12-19"

# --- O2 幂等复跑 ---
stamp "$FROM_O"
step up "$TO_O" "O2 强制复跑（部署中断重跑场景）"
chk "复跑后三行仍恰 3 行" "$(q "select count(*) from sync_config where id like 'binance_perp_%'")" "3"
chk "复跑后归置行仍恰 3 行" "$(q "select count(*) from sync_kind_config where sync_id like 'binance_perp_%'")" "3"

# --- O3 幂等复跑 + 不覆盖运维编辑（运维把 1min 改 cron 并停用） ---
x "update sync_config set schedule='30 8 * * *', enabled=false where id='binance_perp_1min'"
stamp "$FROM_O"
step up "$TO_O" "O3 幂等复跑（运维已改 1min 行）"
chk "运维改过的 schedule 未被覆盖（ON CONFLICT DO NOTHING）" \
  "$(q "select schedule from sync_config where id='binance_perp_1min'")" "30 8 * * *"
chk "运维置的 enabled=false 未被翻回" \
  "$(q "select enabled::text from sync_config where id='binance_perp_1min'")" "false"

# --- O4 downgrade ---
step down "$FROM_O" "O4 downgrade（回收三行）"
chk "三行配置已回收" "$(q "select count(*) from sync_config where id like 'binance_perp_%'")" "0"
chk "三行归置行已回收" "$(q "select count(*) from sync_kind_config where sync_id like 'binance_perp_%'")" "0"
chk "邻居行未被误删（sync_config）" "$(q "select count(*) from sync_config")" "2"
chk "邻居行未被误删（sync_kind_config）" "$(q "select count(*) from sync_kind_config")" "1"
}

# ── 用例 P：0134 离线渲染完整性（不连库） ──
case_p() {
echo
echo "########## 用例 P：0134 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_O:$TO_O" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_O:$FROM_O" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染未被截断（含版本推进）" "$(grep -c "SET version_num='$TO_O'" "$tmp/up.sql")" "1"
chk "downgrade 渲染未被截断（含版本回退）" "$(grep -c "SET version_num='$FROM_O'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含三条 sync_config 幂等子句" "$(grep -c 'ON CONFLICT (id) DO NOTHING' "$tmp/up.sql")" "3"
chk "upgrade 渲染含三条 sync_kind_config 幂等子句" "$(grep -c 'ON CONFLICT (sync_id) DO NOTHING' "$tmp/up.sql")" "3"
rm -rf "$tmp"
}

# ── 用例 Q：0135 代理配置体系（expand-only 建两表：池 + 按消费方绑定），2026-10-05 ──
# 断言清单（三层，缺一层就不算验证过）：
#   ① DDL 真建出两表且**零 seed**（DSN 属运维态，见迁移 docstring）；
#   ② **DB 层两条语义约束真在**：`ON DELETE SET NULL`（池行删→绑定行的 proxy_name 变 NULL、
#      绑定行本身不消失）＋ `CHECK (NOT proxy_enabled OR proxy_name IS NOT NULL)`
#      （→「启用了却没有代理」被 DB 拒；也是路由层 `PROXY_IN_USE` 报错的**根据**）；
#   ③ **幂等**：建表用 `IF NOT EXISTS`（本仓 16/17 建表迁移惯例）⇒ 部署中断强制复跑
#      **不清既有行**、不炸；降级对称回收两表。
# 无需前置 fixture（expand-only 建表，scratch 空库即「迁移前」形态）。
FROM_Q=0134
TO_Q=0135

case_q() {
echo
echo "########## 用例 Q：0135 代理配置体系（建两表 + FK/CHECK 语义 + 幂等复跑 + 降级） ##########"
reset_scratch
stamp "$FROM_Q"

count_tables() {
  q "select count(*) from information_schema.tables where table_schema='$SCRATCH' and table_name in ('proxy_config','proxy_binding')"
}

# --- Q1 upgrade ---
step up "$TO_Q" "Q1 upgrade（建 proxy_config + proxy_binding）"
chk "两表已建" "$(count_tables)" "2"
chk "池表零 seed（DSN 属运维态）" "$(q "select count(*) from proxy_config")" "0"
chk "绑定表零 seed" "$(q "select count(*) from proxy_binding")" "0"

# --- Q2 CHECK：启用却没选代理 → DB 拒 ---
if $PSQL -c "SET search_path = $SCRATCH; insert into proxy_binding(consumer,proxy_enabled,proxy_name) values ('bad',true,null)" >/dev/null 2>&1; then
  echo "  ✗ CHECK 未拦住「enabled 且 name 为空」"; FAIL=1
else echo "  ✓ CHECK 拦住「enabled 且 name 为空」（往坏里写被 DB 拒）"; fi

# --- Q3 FK ON DELETE SET NULL：池行删 → 绑定行 proxy_name 变 NULL，绑定行不消失 ---
x "insert into proxy_config(name,url) values ('aws','socks5h://h:1080')"
x "insert into proxy_binding(consumer,proxy_enabled,proxy_name) values ('binance',false,'aws')"
chk "绑定指向池行" "$(q "select proxy_name from proxy_binding where consumer='binance'")" "aws"
x "delete from proxy_config where name='aws'"
chk "删池行 → proxy_name 置 NULL（ON DELETE SET NULL）" \
  "$(q "select coalesce(proxy_name,'<NULL>') from proxy_binding where consumer='binance'")" "<NULL>"
chk "绑定行本身未被级联删除" "$(q "select count(*) from proxy_binding where consumer='binance'")" "1"

# --- Q4 删「被**启用**绑定引用」的池行 → FK 置 NULL 违 CHECK → 整条 DELETE 被拒 ---
x "insert into proxy_config(name,url) values ('aws2','socks5h://h:1080')"
x "insert into proxy_binding(consumer,proxy_enabled,proxy_name) values ('okx',true,'aws2')"
if $PSQL -c "SET search_path = $SCRATCH; delete from proxy_config where name='aws2'" >/dev/null 2>&1; then
  echo "  ✗ 删被启用绑定引用的池行未被拒（会留下悬空启用态）"; FAIL=1
else echo "  ✓ 删被启用绑定引用的池行被拒（＝路由层 PROXY_IN_USE 的 DB 层根据）"; fi
chk "被拒后池行仍在（事务回滚）" "$(q "select count(*) from proxy_config where name='aws2'")" "1"

# --- Q5 强制复跑（部署中断重跑场景）：IF NOT EXISTS ⇒ 不炸且不清既有行 ---
stamp "$FROM_Q"
step up "$TO_Q" "Q5 强制复跑（幂等建表）"
chk "复跑后仍 2 表" "$(count_tables)" "2"
chk "复跑不清既有池行（aws2 仍在）" "$(q "select count(*) from proxy_config where name='aws2'")" "1"
chk "复跑不清既有绑定行（okx 仍在）" "$(q "select count(*) from proxy_binding where consumer='okx'")" "1"

# --- Q6 downgrade ---
step down "$FROM_Q" "Q6 downgrade（回收两表）"
chk "两表已回收" "$(count_tables)" "0"
}

# ── 用例 R：0135 离线渲染完整性（不连库） ──
case_r() {
echo
echo "########## 用例 R：0135 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_Q:$TO_Q" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_Q:$FROM_Q" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_Q'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_Q'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含两条幂等建表" "$(grep -c 'CREATE TABLE IF NOT EXISTS' "$tmp/up.sql")" "2"
rm -rf "$tmp"
}

# ── 用例 S：0136 OKX 永续日线配置两行（纯 expand DML），2026-10-06 批 102b ──
# 表前置与用例 M 同（0131 之后：sync_config 已有 supports_backfill/start_floor），故复用
# fixture_crypto。0136 **零 DDL**（sync_config + sync_kind_config 各一行，仅 INSERT）。
# 不建 proxy 表也能跑：本迁移不触代理表。
# 本用例的价值：
#   ① 两行**值级**：provider='okx'（第 2 个 crypto 数据源）/ trade_day_filter='none'（连续轴）/
#      supports_backfill=true / data_type='crypto' / schedule='40 8 * * *'（与币安 30 8 错峰）
#      + kind/sub_kind/pg_table；
#   ② 🔴 **`start_floor` 必须 NULL**：币安行填 '2019-09-08' 是**已实证**上线日；OKX 最早可得日
#      未验证（dev 出不到、prod 未实测）⇒ 按「只填已实证下界」的纪律留空。本断言是**反臆造钉**；
#   ③ **多加密市场共存**：`okx_perp_daily` 与 `astock_daily` 的 kind/pg_table 一致性由本用例
#      的 kind 断言覆盖（两者在此 fixture 中并存，同表 bar_1d）；
#   ④ 幂等复跑 + 不覆盖运维编辑 + 降级对称回收、邻居不动。
FROM_S=0135
TO_S=0136

case_s() {
echo
echo "########## 用例 S：0136 OKX 永续日线配置（值级 + 零下界 + 幂等 + 降级） ##########"
reset_scratch
fixture_crypto
stamp "$FROM_S"

# --- S1 upgrade ---
step up "$TO_S" "S1 upgrade（插两行配置）"
chk "sync_config 行值级（provider/过滤/可回补/类型/形态/cron）" \
  "$(q "select provider||'/'||trade_day_filter||'/'||supports_backfill::text||'/'||data_type||'/'||sync_mode||'/'||schedule from sync_config where id='okx_perp_daily'")" \
  "okx/none/true/crypto/incremental/40 8 * * *"
chk "🔴 start_floor 必须 NULL（未实证，禁臆造下界）" \
  "$(q "select coalesce(start_floor::text,'<NULL>') from sync_config where id='okx_perp_daily'")" "<NULL>"
chk "sync_kind_config 归置行值级（复用 bar_daily/perp 子类）" \
  "$(q "select kind||'/'||sub_kind||'/'||pg_table||'/'||rebuild from sync_kind_config where sync_id='okx_perp_daily'")" \
  "bar_daily/perp/bar_1d/incremental"
chk "sync_config 邻居行数不变（2 邻居 + 1 新 = 3）" "$(q "select count(*) from sync_config")" "3"
chk "sync_kind_config 邻居行数不变（1 邻居 + 1 新 = 2）" "$(q "select count(*) from sync_kind_config")" "2"
chk "astock_basic 的 start_floor 未被动" \
  "$(q "select start_floor::text from sync_config where id='astock_basic'")" "1990-12-19"
chk "astock_daily 的 supports_backfill 未被动" \
  "$(q "select supports_backfill::text from sync_config where id='astock_daily'")" "true"

# --- S2 幂等复跑（stamp 回 0135 再 upgrade：部署中断重跑场景） ---
stamp "$FROM_S"
step up "$TO_S" "S2 强制复跑（部署中断重跑场景）"
chk "复跑后 okx 配置行仍恰 1 行" \
  "$(q "select count(*) from sync_config where id='okx_perp_daily'")" "1"
chk "复跑后 kind 归置行仍恰 1 行" \
  "$(q "select count(*) from sync_kind_config where sync_id='okx_perp_daily'")" "1"

# --- S3 幂等复跑 + 不覆盖运维编辑（真上产：upgrade 与界面改 schedule 并发） ---
x "update sync_config set schedule='45 9 * * *', enabled=false where id='okx_perp_daily'"
stamp "$FROM_S"
step up "$TO_S" "S3 幂等复跑（运维已改该行）"
chk "运维改过的 schedule 未被覆盖（ON CONFLICT DO NOTHING）" \
  "$(q "select schedule from sync_config where id='okx_perp_daily'")" "45 9 * * *"
chk "运维置的 enabled=false 未被翻回" \
  "$(q "select enabled::text from sync_config where id='okx_perp_daily'")" "false"

# --- S4 downgrade ---
step down "$FROM_S" "S4 downgrade（回收两行）"
chk "okx 配置行已回收" "$(q "select count(*) from sync_config where id='okx_perp_daily'")" "0"
chk "kind 归置行已回收" "$(q "select count(*) from sync_kind_config where sync_id='okx_perp_daily'")" "0"
chk "邻居行未被误删（sync_config）" "$(q "select count(*) from sync_config")" "2"
chk "邻居行未被误删（sync_kind_config）" "$(q "select count(*) from sync_kind_config")" "1"
}

# ── 用例 T：0136 离线渲染完整性（不连库） ──
case_t() {
echo
echo "########## 用例 T：0136 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_S:$TO_S" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_S:$FROM_S" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_S'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_S'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含两条幂等子句" "$(grep -c 'ON CONFLICT' "$tmp/up.sql")" "2"
chk "upgrade 渲染含 okx_perp_daily（两行配置各一）" "$(grep -c 'okx_perp_daily' "$tmp/up.sql")" "2"
rm -rf "$tmp"
}

# ── 用例 U：0137 OKX start_floor 回填（值级 + 守卫 + 幂等 + 降级） ──
FROM_U=0136
TO_U=0137
case_u() {
echo
echo "########## 用例 U：0137 start_floor 回填（值级 + 不覆盖手改 + 降级） ##########"
reset_scratch
fixture_crypto
stamp "$FROM_S"          # 0135
step up "$TO_S" "前置：0136 建 okx 行（start_floor 留 NULL）"
chk "前置：0136 后 okx 的 start_floor 仍为 NULL" \
  "$(q "select coalesce(start_floor::text,'<NULL>') from sync_config where id='okx_perp_daily'")" "<NULL>"

# --- U1 upgrade ---
step up "$TO_U" "U1 upgrade（回填 start_floor）"
chk "okx start_floor 已回填（实测 K 线保留边界）" \
  "$(q "select start_floor::text from sync_config where id='okx_perp_daily'")" "2020-01-01"
chk "邻居行 start_floor 未被动（astock_basic）" \
  "$(q "select start_floor::text from sync_config where id='astock_basic'")" "1990-12-19"
chk "行数不变（纯 UPDATE，无插入）" "$(q "select count(*) from sync_config")" "3"

# --- U2 幂等复跑（stamp 回 0136 再 upgrade：部署中断重跑场景） ---
stamp "$FROM_U"
step up "$TO_U" "U2 强制复跑（部署中断重跑场景）"
chk "复跑后仍为 2020-01-01（幂等）" \
  "$(q "select start_floor::text from sync_config where id='okx_perp_daily'")" "2020-01-01"

# --- U3 downgrade ---
step down "$FROM_U" "U3 downgrade（回收为 NULL）"
chk "okx start_floor 已回收为 NULL" \
  "$(q "select coalesce(start_floor::text,'<NULL>') from sync_config where id='okx_perp_daily'")" "<NULL>"
chk "邻居行未被误动（astock_basic）" \
  "$(q "select start_floor::text from sync_config where id='astock_basic'")" "1990-12-19"

# --- U4 再 upgrade（可重放）---
step up "$TO_U" "U4 再 upgrade（可重放）"
chk "重放后回到 2020-01-01" \
  "$(q "select start_floor::text from sync_config where id='okx_perp_daily'")" "2020-01-01"

# --- U5 不覆盖运维手改（IS NULL 守卫；真上产：upgrade 与界面手填并发）---
x "update sync_config set start_floor='2019-11-12' where id='okx_perp_daily'"
stamp "$FROM_U"
step up "$TO_U" "U5 幂等复跑（运维已按 listTime 手填）"
chk "运维手填的 2019-11-12 未被覆盖（IS NULL 守卫）" \
  "$(q "select start_floor::text from sync_config where id='okx_perp_daily'")" "2019-11-12"
step down "$FROM_U" "U5b downgrade（现值非本迁移所设 ⇒ 不动）"
chk "手填值未被降级清空（降级同守卫）" \
  "$(q "select start_floor::text from sync_config where id='okx_perp_daily'")" "2019-11-12"
}

# ── 用例 V：0137 离线渲染完整性（不连库） ──
case_v() {
echo
echo "########## 用例 V：0137 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_U:$TO_U" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_U:$FROM_U" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_U'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_U'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含回填 UPDATE（值=实测边界）" "$(grep -c "2020-01-01" "$tmp/up.sql")" "1"
chk "downgrade 渲染含回收 UPDATE" "$(grep -c "start_floor = NULL" "$tmp/dn.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 W：0138 供给面 7 字面量项归置（补两行 + 修 pg_table 错配），2026-10-06 批 107 ──
# 0138 **零 DDL**（sync_kind_config 两行 INSERT + sync_config 一行 UPDATE）。
# 本用例的价值：
#   ① 🔴 **跨项数据丢失修复**：`UPDATE sync_config ... WHERE id='etf_list' AND pg_table='asset_static_info'`
#      —— 无 `id=` 过滤的「整表 UPDATE」会把**邻居 `astock_list`**（同值 'asset_static_info'）
#      一起改掉。故「astock_list 未被误改」是本用例的核心断言（不是凑数）；
#   ② **旧值守卫（双向）**：upgrade 的 `AND pg_table='asset_static_info'` 与 downgrade 的
#      `AND pg_table='etf_basic_info'` 都是守卫 ⇒ 运维若已手改成第三值（如 'my_etf'），
#      双向都让位（W3b 专门钉这条）；
#   ③ 两行归置**值级**：kind/sub_kind/pg_table/rebuild（`terms` 走 jsonb、不进 float/text 分类）；
#   ④ 幂等复跑（部署中断重跑）+ 不覆盖运维编辑（ON CONFLICT DO NOTHING）；
#   ⑤ 降级对称回收 + 邻居不受扰 + 干净 A→B→A 往返（W4/W5 另起 scratch，避免被 W3 的扰动污染）。
# ⚠️ 已知**有意不对称**（同 0132/0136 口径）：upgrade 用 `DO NOTHING` 尊重运维对**内容**的编辑，
#    而 downgrade 按 `sync_id` 直接 DELETE ⇒ 若某行本就是运维手加，降级会连它一起删
#    （「行是否存在」是 0138 的贡献）。这是接受的取舍，非缺陷（W3b2 亦钉此点）。
FROM_W=0137
TO_W=0138

fixture_supply() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE sync_config (
  id text PRIMARY KEY, name text NOT NULL, tushare_api text, pg_table text,
  data_type text NOT NULL, sync_mode text NOT NULL, schedule text,
  enabled boolean NOT NULL DEFAULT true,
  last_sync_date text, last_sync_ts timestamptz, last_sync_count integer DEFAULT 0,
  last_status text, description text, created_at timestamptz DEFAULT now(),
  trade_day_filter text DEFAULT 'none', provider text DEFAULT 'tushare',
  supports_backfill boolean NOT NULL DEFAULT false, start_floor date);
-- 列型**照真库**：pk_cols/float_cols/text_cols 为 text[]（既有用例用 text 属近似）
CREATE TABLE sync_kind_config (
  sync_id text PRIMARY KEY, kind text NOT NULL, sub_kind text,
  pg_table text NOT NULL, pk_cols text[], float_cols text[], text_cols text[],
  rebuild text NOT NULL);
-- 🔴 etf_list 的 pg_table 是**错配值**（应为 etf_basic_info）；astock_list 是**同值邻居**
INSERT INTO sync_config (id,name,tushare_api,pg_table,data_type,sync_mode,schedule,trade_day_filter,provider,supports_backfill) VALUES
  ('astock_list','A股清单','stock_basic','asset_static_info','basic','full','0 7 * * *','none','tushare',false),
  ('etf_list','ETF清单','fund_basic','asset_static_info','basic','full','0 7 * * *','none','tushare',false),
  ('static_symbols','静态符号表','stock_basic','static_symbols','basic','full','0 7 * * *','none','tushare',false);
INSERT INTO sync_kind_config (sync_id,kind,sub_kind,pg_table,pk_cols,float_cols,text_cols,rebuild) VALUES
  ('astock_list','static_list','stock','asset_static_info','{ts_code}','{}','{name,industry,market,list_status,list_date,delist_date}','full_rebuild'),
  ('etf_list','static_list','etf','etf_basic_info','{ts_code}','{}','{name,management,fund_type,invest_type,list_date}','full_rebuild');
SQL
}

case_w() {
echo
echo "########## 用例 W：0138 补归置行 + 修 etf_list.pg_table 错配（值级 + 不误伤邻居 + 幂等 + 降级） ##########"
reset_scratch
fixture_supply
stamp "$FROM_W"

# --- W1 upgrade ---
step up "$TO_W" "W1 upgrade（补两行 + 修一行 pg_table）"
chk "static_symbols 归置行值级" \
  "$(q "select kind||'/'||sub_kind||'/'||pg_table||'/'||rebuild from sync_kind_config where sync_id='static_symbols'")" \
  "static_list/symbols/static_symbols/full_rebuild"
chk "static_symbols 列声明（pk/text）" \
  "$(q "select pk_cols::text||'|'||text_cols::text from sync_kind_config where sync_id='static_symbols'")" \
  "{ts_code}|{name,industry}"
chk "convertible_terms 归置行值级" \
  "$(q "select kind||'/'||sub_kind||'/'||pg_table||'/'||rebuild from sync_kind_config where sync_id='convertible_terms'")" \
  "static_list/terms/convertible_terms/full_rebuild"
chk "convertible_terms 列分类为空（terms 走 jsonb，非 float/text）" \
  "$(q "select coalesce(float_cols::text,'<>')||'|'||coalesce(text_cols::text,'<>') from sync_kind_config where sync_id='convertible_terms'")" \
  "{}|{}"
chk "🔴 etf_list.pg_table 已修为 etf_basic_info（跨项数据丢失修复）" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "etf_basic_info"
chk "🔴 同值邻居 astock_list 未被误改（整表 UPDATE 会误伤）" \
  "$(q "select pg_table from sync_config where id='astock_list'")" "asset_static_info"
chk "sync_config 行数不变（纯 UPDATE，无插入）" "$(q "select count(*) from sync_config")" "3"
chk "sync_kind_config 邻居行数不变 + 新增 2 = 4" "$(q "select count(*) from sync_kind_config")" "4"

# --- W2 幂等复跑（stamp 回 0137 再 upgrade：部署中断重跑场景） ---
stamp "$FROM_W"
step up "$TO_W" "W2 强制复跑（部署中断重跑场景）"
chk "复跑后 static_symbols 仍恰 1 行" \
  "$(q "select count(*) from sync_kind_config where sync_id='static_symbols'")" "1"
chk "复跑后 sync_kind_config 仍 4 行" "$(q "select count(*) from sync_kind_config")" "4"
chk "复跑后 etf_list 仍为 etf_basic_info" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "etf_basic_info"

# --- W3 不覆盖运维编辑（归置行**内容**：ON CONFLICT DO NOTHING） ---
x "update sync_kind_config set pg_table='ops_symbols' where sync_id='static_symbols'"
stamp "$FROM_W"
step up "$TO_W" "W3 幂等复跑（运维已手改归置行内容）"
chk "运维手改的归置行内容未被覆盖（ON CONFLICT DO NOTHING）" \
  "$(q "select pg_table from sync_kind_config where sync_id='static_symbols'")" "ops_symbols"
chk "W3 未扰 etf_list（本步不动该行）" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "etf_basic_info"

# --- W3b 旧值守卫（etf_list 的 UPDATE 双向有守卫；另起干净 scratch） ---
# 语义：upgrade 只在**现值 == 迁移前值**（asset_static_info）时改写；downgrade 只在
#       **现值 == 本迁移所设值**（etf_basic_info）时复原。运维手改成第三种值 ⇒ 双向都让位。
reset_scratch
fixture_supply
x "update sync_config set pg_table='my_etf' where id='etf_list'"
stamp "$FROM_W"
step up "$TO_W" "W3b upgrade（运维已把 etf_list.pg_table 手修为 my_etf）"
chk "运维手修值未被 upgrade 覆盖（旧值守卫：现值≠asset_static_info ⇒ 不动）" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "my_etf"
step down "$FROM_W" "W3b2 downgrade（现值非本迁移所设 ⇒ 同守卫让位）"
chk "手修值未被 downgrade 改写" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "my_etf"
chk "W3b2 归置行仍已回收（行存在性归 0138 管，与值守卫无关）" \
  "$(q "select count(*) from sync_kind_config where sync_id in ('static_symbols','convertible_terms')")" "0"

# --- W4 downgrade（干净往返：A→B→A） ---
reset_scratch
fixture_supply
stamp "$FROM_W"
step up "$TO_W" "W4-前置 upgrade"
chk "W4-前置：etf_list 已是 etf_basic_info" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "etf_basic_info"
step down "$FROM_W" "W4 downgrade（回收两行 + 复原 pg_table）"
chk "static_symbols 归置行已回收" \
  "$(q "select count(*) from sync_kind_config where sync_id='static_symbols'")" "0"
chk "convertible_terms 归置行已回收" \
  "$(q "select count(*) from sync_kind_config where sync_id='convertible_terms'")" "0"
chk "邻居归置行未被误删（剩 2）" "$(q "select count(*) from sync_kind_config")" "2"
chk "邻居 sync_config 行未被误删（仍 3）" "$(q "select count(*) from sync_config")" "3"
chk "etf_list.pg_table 已复原为 asset_static_info" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "asset_static_info"
chk "复原只动本行（astock_list 未受扰）" \
  "$(q "select pg_table from sync_config where id='astock_list'")" "asset_static_info"

# --- W5 再 upgrade（可重放） ---
step up "$TO_W" "W5 再 upgrade（可重放）"
chk "重放后 etf_list 回到 etf_basic_info" \
  "$(q "select pg_table from sync_config where id='etf_list'")" "etf_basic_info"
chk "重放后两行归置复位" \
  "$(q "select count(*) from sync_kind_config where sync_id in ('static_symbols','convertible_terms')")" "2"
}

# ── 用例 X：0138 离线渲染完整性（不连库） ──
case_x() {
echo
echo "########## 用例 X：0138 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_W:$TO_W" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_W:$FROM_W" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_W'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_W'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含两条幂等子句" "$(grep -c 'ON CONFLICT' "$tmp/up.sql")" "2"
chk "upgrade 渲染含 static_symbols" "$(grep -c "static_symbols" "$tmp/up.sql")" "1"
chk "upgrade 渲染含 convertible_terms" "$(grep -c "convertible_terms" "$tmp/up.sql")" "1"
chk "upgrade 渲染含 etf_list 修复 UPDATE" "$(grep -c "pg_table='etf_basic_info'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含复原 UPDATE" "$(grep -c "pg_table='asset_static_info'" "$tmp/dn.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 Y：0139 `sync_config.retention` 正名（一列三义拆解），2026-10-07 批 108·步 3 ──
# 0139 的 DDL 只有一句 `ADD COLUMN IF NOT EXISTS retention date`，**价值全在回填的逐行归义**：
#   ① 🔴 **只回填 5 行**：7 行 `start_floor` 里只有 5 行是 retention 语义；另 2 行是
#      **inception**（binance_perp_daily）与**源可达下界**（okx_perp_daily）——照抄＝把源属性/
#      上币日坐进策略列，正是本次要消灭的「一列三义」同病复发 ⇒ **必须留 NULL**（核心断言）；
#   ② 🔴 **`start_floor` 不得被删/改**：expand-only 两步走的**第一步**，删列留下版；降级亦不后退；
#   ③ 幂等（`ADD COLUMN IF NOT EXISTS` + `AND retention IS NULL`）+ **不覆盖运维手改**（Y3）；
#   ④ 降级对称回收 `retention`、`start_floor` 分毫不动。
FROM_Y=0138
TO_Y=0139

fixture_retention() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE sync_config (
  id text PRIMARY KEY, name text NOT NULL, tushare_api text, pg_table text,
  data_type text NOT NULL, sync_mode text NOT NULL, schedule text,
  enabled boolean NOT NULL DEFAULT true,
  last_sync_date text, last_sync_ts timestamptz, last_sync_count integer DEFAULT 0,
  last_status text, description text, created_at timestamptz DEFAULT now(),
  trade_day_filter text DEFAULT 'none', provider text DEFAULT 'tushare',
  supports_backfill boolean NOT NULL DEFAULT false, start_floor date);
-- 7 行非空 start_floor ＝ 真库现状；最后一行为「未声明的邻居」
INSERT INTO sync_config (id,name,tushare_api,pg_table,data_type,sync_mode,schedule,trade_day_filter,provider,start_floor) VALUES
  ('binance_perp_daily','币安永续日线','','bar_1d','crypto','incremental','30 8 * * *','none','binance',DATE '2019-09-08'),
  ('okx_perp_daily','OKX永续日线','','bar_1d','crypto','incremental','40 8 * * *','none','okx',DATE '2020-01-01'),
  ('binance_perp_hourly','币安永续小时','','bar_1h','crypto','incremental','manual','none','binance',DATE '2026-09-29'),
  ('binance_perp_1min','币安永续1min','','bar_1min','crypto','incremental','manual','none','binance',DATE '2026-10-05'),
  ('binance_perp_15min','币安永续15min','','bar_15min','crypto','incremental','manual','none','binance',DATE '2026-10-05'),
  ('index_daily','基准指数日线','index_daily','index_daily','index','incremental','30 16 * * 1-5','none','tushare',DATE '2005-04-08'),
  ('astock_basic','A股基本面','daily_basic','daily_basic','astock','incremental','0 9 * * 1-5','none','tushare',DATE '1990-12-19'),
  ('astock_daily','A股日线','daily','bar_1d','astock','incremental','30 16 * * 1-5','none','tushare',NULL);
SQL
}

case_y() {
echo
echo "########## 用例 Y：0139 retention 正名（逐行归义 + start_floor 不动 + 幂等 + 降级） ##########"
reset_scratch
fixture_retention
stamp "$FROM_Y"

# --- Y1 upgrade ---
step up "$TO_Y" "Y1 upgrade（加列 + 按语义回填 5 行）"
chk "retention 列已加（可空 date）" \
  "$(q "select data_type||'/'||is_nullable from information_schema.columns where table_name='sync_config' and column_name='retention' and table_schema=current_schema()")" \
  "date/YES"
chk "🔴 非空恰 5 行（7 行 start_floor 里只有 5 行是 retention 语义）" \
  "$(q "select count(*) from sync_config where retention is not null")" "5"
chk "hourly 照抄旧值（本就是 retention）" \
  "$(q "select retention::text from sync_config where id='binance_perp_hourly'")" "2026-09-29"
chk "1min/15min 照抄旧值（存储闸门）" \
  "$(q "select count(*) from sync_config where id in ('binance_perp_1min','binance_perp_15min') and retention=DATE '2026-10-05'")" "2"
chk "index_daily 照抄（无 inception 族，设计 §九.7）" \
  "$(q "select retention::text from sync_config where id='index_daily'")" "2005-04-08"
chk "astock_basic 照抄（无 inception 族）" \
  "$(q "select retention::text from sync_config where id='astock_basic'")" "1990-12-19"
chk "🔴 binance_perp_daily 留 NULL（旧值是 inception ⇒ 归 SM，不得坐进策略列）" \
  "$(q "select coalesce(retention::text,'<NULL>') from sync_config where id='binance_perp_daily'")" "<NULL>"
chk "🔴 okx_perp_daily 留 NULL（旧值是源下限 ⇒ 归 available_range）" \
  "$(q "select coalesce(retention::text,'<NULL>') from sync_config where id='okx_perp_daily'")" "<NULL>"
chk "未声明的邻居保持 NULL" \
  "$(q "select coalesce(retention::text,'<NULL>') from sync_config where id='astock_daily'")" "<NULL>"
chk "🔴 start_floor 列仍在（expand-only 第一步）" \
  "$(q "select count(*) from information_schema.columns where table_name='sync_config' and column_name='start_floor' and table_schema=current_schema()")" "1"
chk "🔴 start_floor 值分毫未动（仍 7 行非空）" \
  "$(q "select count(*) from sync_config where start_floor is not null")" "7"
chk "行数不变（纯加列 + UPDATE，无插入）" "$(q "select count(*) from sync_config")" "8"

# --- Y2 幂等复跑（部署中断重跑场景） ---
stamp "$FROM_Y"
step up "$TO_Y" "Y2 强制复跑（部署中断重跑场景）"
chk "复跑后非空仍恰 5 行（ADD COLUMN IF NOT EXISTS + 幂等 UPDATE）" \
  "$(q "select count(*) from sync_config where retention is not null")" "5"
chk "复跑后 start_floor 仍 7 行" "$(q "select count(*) from sync_config where start_floor is not null")" "7"

# --- Y3 不覆盖运维手改 ---
x "update sync_config set retention = DATE '2021-01-01' where id='index_daily'"
step up "$TO_Y" "Y3 幂等复跑（运维已手改 index_daily.retention）"
chk "运维手改值被尊重（AND retention IS NULL 让位）" \
  "$(q "select retention::text from sync_config where id='index_daily'")" "2021-01-01"

# --- Y4 downgrade（对称回收 retention；不后退 0131） ---
step down "$FROM_Y" "Y4 downgrade（只回收 retention）"
chk "retention 列已删" \
  "$(q "select count(*) from information_schema.columns where table_name='sync_config' and column_name='retention' and table_schema=current_schema()")" "0"
chk "🔴 start_floor 与值仍在（降级不后退 0131）" \
  "$(q "select count(*) from sync_config where start_floor is not null")" "7"

# --- Y5 再 upgrade（可重放 / 干净 A→B→A） ---
step up "$TO_Y" "Y5 再 upgrade（可重放）"
chk "重放后非空复位 5 行（Y3 的手改已随降级消失）" \
  "$(q "select count(*) from sync_config where retention is not null")" "5"
}

# ── 用例 Z：0139 离线渲染完整性（不连库） ──
case_z() {
echo
echo "########## 用例 Z：0139 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_Y:$TO_Y" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_Y:$FROM_Y" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_Y'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_Y'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含 ADD COLUMN IF NOT EXISTS retention" \
  "$(grep -ci 'add column if not exists retention' "$tmp/up.sql")" "1"
chk "upgrade 渲染含 5 条带守卫的回填 UPDATE" "$(grep -ci 'retention is null' "$tmp/up.sql")" "5"
chk "🔴 upgrade 渲染不含 DROP COLUMN（expand-only）" "$(grep -ci 'drop column' "$tmp/up.sql")" "0"
chk "downgrade 渲染含 DROP COLUMN IF EXISTS retention" \
  "$(grep -ci 'drop column if exists retention' "$tmp/dn.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 AA：0140 sync_gap（纯 expand 建表 + CHECK/UNIQUE 真拦 + 强制复跑 + 降级回收），2026-10-07 批 109 ──
# 前置 = 0139 之后。0140 **无破坏性 DDL**（只 `CREATE TABLE IF NOT EXISTS` + 2×`CREATE INDEX
# IF NOT EXISTS`）⇒ 不需要 allow_contract，但对账结果表带**两条真约束**，必须逐条证「真拦」：
#   ① CHECK：非法 `state` 必须**被拒**（静默落库＝本仓立法明令禁止），合法值放行（正反两面）；
#   ② UNIQUE (sync_id, symbol, gap_start)：**锚键＝起点非整区间**（步 2 双盲审 P0-1 修正）——
#      同锚重复插入必须被拒，否则视图式同步的集合差失去唯一性前提；
#   ③ `symbol` 默认空串（非 NULL）——NULL 会让 UNIQUE 去重失效（家族级行的正确形态）；
#   ④ **强制复跑**（stamp 回 0139 再 upgrade ＝「部署中断后重跑」真实场景）：`IF NOT EXISTS`
#      须零副作用、**不丢已有行**（裸 CREATE TABLE 会在此炸 DuplicateTable，本用例当场抓红）；
#   ⑤ 降级 DROP 干净回收（派生数据可重建，无信息损失）。
FROM_AA=0139
TO_AA=0140

case_aa() {
echo
echo "########## 用例 AA：0140 sync_gap（建表 + CHECK/UNIQUE 真拦 + 强制复跑 + 降级回收） ##########"
reset_scratch
stamp "$FROM_AA"

# --- AA1 upgrade ---
step up "$TO_AA" "AA1 upgrade（建 sync_gap + 2 索引）"
chk "sync_gap 表已在位" "$(q "select to_regclass('sync_gap') is not null")" "t"
chk "open 部分索引在位" "$(q "select count(*) from pg_indexes where schemaname='$SCRATCH' and indexname='idx_sync_gap_open'")" "1"
chk "scope 索引在位" "$(q "select count(*) from pg_indexes where schemaname='$SCRATCH' and indexname='idx_sync_gap_scope'")" "1"
# CHECK 真拦（非法 state）
chk "CHECK 拒绝非法 state" \
  "$(q "insert into sync_gap (sync_id,gap_start,gap_end,state) values ('s',DATE '2026-10-01',DATE '2026-10-01','bogus')" | grep -c 'sync_gap_state_chk')" "1"
# 正向：合法行须能落（防「全拒绝」假绿）+ symbol 默认空串
x "insert into sync_gap (sync_id,gap_start,gap_end,state) values ('s',DATE '2026-10-02',DATE '2026-10-02','open')"
chk "合法行可插入 + symbol 默认空串" "$(q "select symbol||'/'||state from sync_gap where sync_id='s'")" "/open"
# UNIQUE 锚键真拦（同 (sync_id,symbol,gap_start) 重复插入）
chk "UNIQUE 锚键拒绝重复插入" \
  "$(q "insert into sync_gap (sync_id,symbol,gap_start,gap_end,state) values ('s','',DATE '2026-10-02',DATE '2026-10-03','open')" | grep -c 'sync_gap_ident')" "1"
chk "重复插入未落新行（仍 1 行）" "$(q "select count(*) from sync_gap")" "1"

# --- AA2 强制复跑（部署中断后重跑） ---
stamp "$FROM_AA"
step up "$TO_AA" "AA2 强制复跑 upgrade（IF NOT EXISTS 须零副作用）"
chk "复跑后行数不变（已有行未丢）" "$(q "select count(*) from sync_gap")" "1"

# --- AA3 downgrade ---
step down "$FROM_AA" "AA3 downgrade（DROP TABLE）"
chk "sync_gap 表已消失" "$(q "select to_regclass('sync_gap') is null")" "t"
}

# ── 用例 AB：0140 离线渲染完整性（不连库） ──
case_ab() {
echo
echo "########## 用例 AB：0140 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_AA:$TO_AA" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_AA:$FROM_AA" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_AA'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_AA'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含建表" "$(grep -c 'CREATE TABLE IF NOT EXISTS sync_gap' "$tmp/up.sql")" "1"
chk "upgrade 渲染含 CHECK 约束" "$(grep -c 'sync_gap_state_chk' "$tmp/up.sql")" "1"
chk "upgrade 渲染含 UNIQUE 锚键" "$(grep -c 'sync_gap_ident' "$tmp/up.sql")" "1"
chk "downgrade 渲染含 DROP TABLE IF EXISTS" "$(grep -c 'DROP TABLE IF EXISTS sync_gap' "$tmp/dn.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 AC：0141 sync_gap 判据三列（add column + 存量回填 + 复跑不重置 + 降级），2026-10-07 批 110 ──
# 0141 的 DDL 只有三句 `ADD COLUMN IF NOT EXISTS`，**价值不在「有没有列」而在三条语义**：
#   ① 🔴 **存量行回填**：`NOT NULL DEFAULT 0` ⇒ 0140 起已有的 `sync_gap` 行必须被回填 `0`
#      （不是 NULL、也不是拒绝加列）——判据的**初始态**必须是「未命中」，而非「未知」；
#   ② 🔴 **强制复跑不得重置**：`ADD COLUMN IF NOT EXISTS` 在列已存在时是 **no-op** ⇒ 引擎/运维
#      已推进的 `hit_rounds/last_hit_round` **不得被清零**（部署中断后重跑是真实场景；
#      若写成 `DROP + ADD` 或无条件 `UPDATE ... SET 0`，本用例当场抓红 = **静默丢失判据史**）；
#   ③ 降级只回收这三列（`sync_gap` 基表与数据分毫不动）＋ 可重放。
FROM_AC=0140
TO_AC=0141
FROM_AD=0144
TO_AD=0145

fixture_judge() {
$PSQL <<SQL
SET search_path = $SCRATCH;
-- 形态照 0140 建表后的真库（**不含** 0141 的三列）
CREATE TABLE sync_gap (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sync_id     text        NOT NULL,
    symbol      text        NOT NULL DEFAULT '',
    gap_start   date        NOT NULL,
    gap_end     date        NOT NULL,
    state       text        NOT NULL,
    reason      text,
    pull_count  int         NOT NULL DEFAULT 0,
    first_seen  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz NOT NULL DEFAULT now(),
    closed_at   timestamptz,
    CONSTRAINT sync_gap_state_chk CHECK (state IN
        ('open','closed','unreachable','policy_discard','uncertain')),
    CONSTRAINT sync_gap_ident UNIQUE (sync_id, symbol, gap_start)
);
INSERT INTO sync_gap (sync_id, symbol, gap_start, gap_end, state) VALUES
  ('p110','BTCUSDT.BINANCE',DATE '2026-10-02',DATE '2026-10-02','open');
SQL
}

case_ac() {
echo
echo "########## 用例 AC：0141 sync_gap 判据三列（add column + 存量回填 + 复跑不重置 + 降级） ##########"
reset_scratch
fixture_judge
stamp "$FROM_AC"

# --- AC1 upgrade ---
step up "$TO_AC" "AC1 upgrade（加两列）"
chk "hit_rounds 列形状（int / NOT NULL / 默认 0）" \
  "$(q "select data_type||'/'||is_nullable||'/'||coalesce(column_default,'<>') from information_schema.columns where table_name='sync_gap' and column_name='hit_rounds' and table_schema=current_schema()")" \
  "integer/NO/0"
chk "last_hit_round 列形状（bigint）" \
  "$(q "select data_type||'/'||is_nullable from information_schema.columns where table_name='sync_gap' and column_name='last_hit_round' and table_schema=current_schema()")" \
  "bigint/NO"
chk "🔴 **无** false_rounds 列（步 4 盲审 P1-2：R2 检测器结构不可达 ⇒ 死列 ⇒ 删）" \
  "$(q "select count(*) from information_schema.columns where table_name='sync_gap' and column_name='false_rounds' and table_schema=current_schema()")" "0"
chk "🔴 存量行被回填 0（判据初始态＝「未命中」，非「未知」）" \
  "$(q "select hit_rounds||'/'||last_hit_round from sync_gap where sync_id='p110'")" \
  "0/0"
chk "既有约束未动（CHECK + UNIQUE 仍在）" \
  "$(q "select count(*) from pg_constraint where conrelid='sync_gap'::regclass and conname in ('sync_gap_state_chk','sync_gap_ident')")" "2"
chk "行数不变（纯加列，无插入）" "$(q "select count(*) from sync_gap")" "1"

# --- AC2 强制复跑（stamp 回 0140 再 upgrade：部署中断重跑场景） ---
x "update sync_gap set hit_rounds=3, last_hit_round=42 where sync_id='p110'"
stamp "$FROM_AC"
step up "$TO_AC" "AC2 强制复跑（部署中断重跑场景）"
chk "🔴 复跑**不重置**已推进的判据状态（ADD COLUMN IF NOT EXISTS 是 no-op）" \
  "$(q "select hit_rounds||'/'||last_hit_round from sync_gap where sync_id='p110'")" "3/42"

# --- AC3 downgrade（只回收两列，基表与数据分毫不动） ---
step down "$FROM_AC" "AC3 downgrade（回收两列）"
chk "两列已回收" \
  "$(q "select count(*) from information_schema.columns where table_name='sync_gap' and column_name in ('hit_rounds','last_hit_round') and table_schema=current_schema()")" "0"
chk "基表仍在 + 数据未丢" "$(q "select count(*) from sync_gap")" "1"
chk "既有约束仍在" \
  "$(q "select count(*) from pg_constraint where conrelid='sync_gap'::regclass and conname in ('sync_gap_state_chk','sync_gap_ident')")" "2"

# --- AC4 再 upgrade（可重放 / 干净 A→B→A） ---
step up "$TO_AC" "AC4 再 upgrade（可重放）"
chk "重放后两列复位（存量行回填 0）" \
  "$(q "select hit_rounds||'/'||last_hit_round from sync_gap where sync_id='p110'")" "0/0"
}

# ── 用例 AD：0141 离线渲染完整性（不连库） ──
case_ad() {
echo
echo "########## 用例 AD：0141 离线渲染完整性（不连库） ##########"
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_AC:$TO_AC" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_AC:$FROM_AC" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_AC'" "$tmp/up.sql")" "1"
chk "downgrade 渲染含版本回退" "$(grep -c "SET version_num='$FROM_AC'" "$tmp/dn.sql")" "1"
chk "upgrade 渲染含两条 ADD COLUMN IF NOT EXISTS" "$(grep -ci 'add column if not exists' "$tmp/up.sql")" "2"
chk "upgrade 渲染含 hit_rounds" "$(grep -c 'hit_rounds' "$tmp/up.sql")" "1"
chk "upgrade 渲染含 last_hit_round" "$(grep -c 'last_hit_round' "$tmp/up.sql")" "1"
chk "🔴 upgrade 渲染**不含** false_rounds（死列已删）" "$(grep -c 'false_rounds' "$tmp/up.sql")" "0"
chk "🔴 upgrade 渲染不含 DROP COLUMN（expand-only）" "$(grep -ci 'drop column' "$tmp/up.sql")" "0"
chk "downgrade 渲染含两条 DROP COLUMN IF EXISTS" "$(grep -ci 'drop column if exists' "$tmp/dn.sql")" "2"
rm -rf "$tmp"
}

# ── 用例 AE：0145 安全态势两表（批 120 线①）——真跑 upgrade→downgrade→upgrade + 断言 ──
FROM_AE=0144
TO_AE=0145

FROM_AF=0157
TO_AF=0158

FROM_AG=0158
TO_AG=0159

FROM_AH=0159
TO_AH=0160
case_ae() {
echo
echo "########## 用例 AE：0145 安全态势两表（upgrade→downgrade→upgrade 往返） ##########"
reset_scratch
stamp "$FROM_AE"
step up "$TO_AE" "AE1 upgrade"

chk "security_snapshot 已建" "$(q "select to_regclass('security_snapshot') is not null")" "t"
chk "security_finding 已建" "$(q "select to_regclass('security_finding') is not null")" "t"
chk "snapshot 唯一键 scan_date（同日二写被拒）" \
    "$(q "insert into security_snapshot (scan_date,status) values ('2026-10-12','ok'); insert into security_snapshot (scan_date,status) values ('2026-10-12','ok'); select count(*) from security_snapshot" 2>&1 | grep -c 'duplicate key')" \
    "1"
chk "finding 唯一键 (source,pkg,vuln_id)" \
    "$(q "insert into security_finding (source,pkg,vuln_id,first_seen,last_seen) values ('pip-audit','x','V1','2026-10-12','2026-10-12'); insert into security_finding (source,pkg,vuln_id,first_seen,last_seen) values ('pip-audit','x','V1','2026-10-12','2026-10-12'); select count(*) from security_finding" 2>&1 | grep -c 'duplicate key')" \
    "1"
chk "jsonb 形状律咬双重编码（json.dumps 串被 23514 拒）" \
    "$(x "insert into security_snapshot (scan_date, components) values ('2026-10-13', '\"double-encoded\"')"; q "select count(*) from security_snapshot where scan_date='2026-10-13'")" "0"
chk "合法 object 快照可写" "$(x "insert into security_snapshot (scan_date, status, components) values ('2026-10-14', 'degraded', '{\"nginx\":null}')"; q "select count(*) from security_snapshot where scan_date='2026-10-14'")" "1"

step down "$FROM_AE" "AE2 downgrade"
chk "downgrade 后两表已删" "$(q "select (to_regclass('security_snapshot') is null) and (to_regclass('security_finding') is null)")" "t"

step up "$TO_AE" "AE3 复 upgrade（复跑幂等）"
chk "复 upgrade 后表在" "$(q "select to_regclass('security_snapshot') is not null")" "t"

# 离线渲染完整性（同 case_c 判据）
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_AE:$TO_AE" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_AE:$FROM_AE" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_AE'" "$tmp/up.sql")" "1"
chk "upgrade 渲染含五条形状律" "$(grep -c "jsonb_typeof" "$tmp/up.sql")" "5"
chk "🔴 upgrade 渲染不含 DROP TABLE（expand-only）" "$(grep -ci 'drop table' "$tmp/up.sql")" "0"
rm -rf "$tmp"
}

case_af() {
echo
echo "########## 用例 AF：0158 DROP sync_config.data_type（contract pair=0154；upgrade→downgrade→upgrade 往返） ##########"
reset_scratch
# fixture：0157 形态最小 sync_config（列集=0157 链末形态的关键子集；含 data_type NOT NULL + 样本行）
fixture() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE sync_config (
  id text PRIMARY KEY, name text NOT NULL, tushare_api text, pg_table text,
  data_type text NOT NULL,
  sync_mode text NOT NULL DEFAULT 'incremental', schedule text NOT NULL DEFAULT 'manual',
  trade_day_filter text DEFAULT 'none', enabled boolean DEFAULT true,
  last_sync_date text, last_sync_ts timestamptz, last_sync_count integer DEFAULT 0,
  last_status text DEFAULT 'idle', description text, created_at timestamptz DEFAULT now(),
  provider text NOT NULL DEFAULT 'tushare', supports_backfill boolean, start_floor date, retention date);
INSERT INTO sync_config (id, name, data_type) VALUES
  ('binance_perp_daily', '币安永续日线', 'crypto'),
  ('listed_fund_daily', '场内基金日线行情', 'listed_fund');
SQL
}
fixture
stamp "$FROM_AF"
step up "$TO_AF" "AF1 upgrade（DROP COLUMN）"

chk "data_type 列已删" "$(q "select count(*) from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_config' and column_name='data_type'")" "0"
chk "邻居列不动（18 列名集不变——显式对比防 fixture 漂移）" "$(q "select string_agg(column_name, ',' order by column_name) from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_config'")" "created_at,description,enabled,id,last_status,last_sync_count,last_sync_date,last_sync_ts,name,pg_table,provider,retention,schedule,start_floor,supports_backfill,sync_mode,trade_day_filter,tushare_api"
chk "样本行无损（2 行）" "$(q "select count(*) from sync_config")" "2"
chk "行内容不漂（id 集合）" "$(q "select string_agg(id, ',' order by id) from sync_config")" "binance_perp_daily,listed_fund_daily"

step down "$FROM_AF" "AF2 downgrade（列回归）"
chk "data_type 列已回" "$(q "select count(*) from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_config' and column_name='data_type'")" "1"
chk "downgrade 语义＝可空（is_nullable=YES，不 resurrect 数据）" "$(q "select is_nullable from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_config' and column_name='data_type'")" "YES"
chk "downgrade 后样本行仍在且值为 NULL" "$(q "select count(*) from sync_config where data_type is null")" "2"
chk "NOT NULL 不在行写入面复活（NULL 行可存在）" "$(q "select count(*) from sync_config")" "2"

step up "$TO_AF" "AF3 复 upgrade（复跑幂等）"
chk "复 upgrade 后列已再删" "$(q "select count(*) from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_config' and column_name='data_type'")" "0"
chk "复 upgrade 后行数不丢" "$(q "select count(*) from sync_config")" "2"

# 离线渲染完整性
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_AF:$TO_AF" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_AF:$FROM_AF" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_AF'" "$tmp/up.sql")" "1"
chk "upgrade 渲染含 DROP COLUMN" "$(grep -ci 'drop column' "$tmp/up.sql")" "1"
rm -rf "$tmp"
}

case_ag() {
echo
echo "########## 用例 AG：0159 OKX 盘中三行（expand-only 配置行；upgrade→downgrade 往返） ##########"
reset_scratch
# fixture：0158 形态最小 sync_config（无 data_type——0158 已删）+ sync_kind_config 表
fixture() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE sync_config (
  id text PRIMARY KEY, name text NOT NULL, tushare_api text, pg_table text,
  sync_mode text NOT NULL DEFAULT 'incremental', schedule text NOT NULL DEFAULT 'manual',
  trade_day_filter text DEFAULT 'none', enabled boolean DEFAULT true,
  last_sync_date text, last_sync_ts timestamptz, last_sync_count integer DEFAULT 0,
  last_status text DEFAULT 'idle', description text, created_at timestamptz DEFAULT now(),
  provider text NOT NULL DEFAULT 'tushare', supports_backfill boolean, start_floor date, retention date);
CREATE TABLE sync_kind_config (
  sync_id text PRIMARY KEY, kind text NOT NULL, sub_kind text, pg_table text,
  pk_cols text, float_cols text, text_cols text, rebuild text);
SQL
}
fixture
stamp "$FROM_AG"
step up "$TO_AG" "AG1 upgrade（三行 INSERT）"

chk "sync_config +3 行" "$(q "select count(*) from sync_config where id in ('okx_perp_hourly','okx_perp_1min','okx_perp_15min')")" "3"
chk "retention 非空（错列即红——start_floor 已死列）" "$(q "select count(*) from sync_config where id in ('okx_perp_hourly','okx_perp_1min','okx_perp_15min') and retention is not null")" "3"
chk "schedule=manual 钉（存储+代理双闸门）" "$(q "select count(*) from sync_config where id in ('okx_perp_hourly','okx_perp_1min','okx_perp_15min') and schedule='manual'")" "3"
chk "kind_config +3 行（bar_minute/perp）" "$(q "select count(*) from sync_kind_config where kind='bar_minute' and sub_kind='perp'")" "3"

step down "$FROM_AG" "AG2 downgrade（三行 DELETE）"
chk "downgrade 后 sync_config 清零" "$(q "select count(*) from sync_config where id like 'okx_perp_%'")" "0"
chk "downgrade 后 kind_config 清零" "$(q "select count(*) from sync_kind_config where sync_id like 'okx_perp_%'")" "0"

step up "$TO_AG" "AG3 复 upgrade（幂等）"
chk "复 upgrade 后三行回" "$(q "select count(*) from sync_config where id like 'okx_perp_%'")" "3"
}

case_ah() {
echo
echo "########## 用例 AH：0160 sync_kind_config 参数两列（UPDATE 型首例；upgrade→downgrade 往返+幂等） ##########"
reset_scratch
fixture() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE sync_kind_config (
  sync_id text PRIMARY KEY, kind text NOT NULL, sub_kind text, pg_table text,
  pk_cols text, float_cols text, text_cols text, rebuild text);
INSERT INTO sync_kind_config (sync_id, kind, sub_kind, pg_table, pk_cols, float_cols, text_cols, rebuild) VALUES
  ('forecast_sync', 'financial_stmt', 'forecast', 'forecast', '{ts_code,ann_date}', '{}', '{}', 'incremental'),
  ('income', 'financial_stmt', 'income', 'income', '{ts_code,end_date}', '{}', '{}', 'incremental'),
  ('dividend', 'holder_structure', 'dividend', 'dividend', '{ts_code,ann_date}', '{}', '{}', 'incremental'),
  ('margin_detail_sync', 'featured_daily', 'margin_detail', 'margin_detail', '{trade_date,ts_code}', '{}', '{}', 'incremental'),
  ('astock_list', 'static_list', 'stock', 'asset_static_info', '{ts_code}', '{}', '{}', 'full');
SQL
}
fixture
stamp "$FROM_AH"
step up "$TO_AH" "AH1 upgrade（两列+回填）"

chk "两列已加" "$(q "select count(*) from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_kind_config' and column_name in ('overlap_days','lag_trade_days')")" "2"
chk "overlap=3 精确种（forecast/margin）" "$(q "select string_agg(sync_id, ',' order by sync_id) from sync_kind_config where overlap_days=3")" "forecast_sync,margin_detail_sync"
chk "overlap=7 精确种（income）" "$(q "select string_agg(sync_id, ',' order by sync_id) from sync_kind_config where overlap_days=7")" "income"
chk "lag=1 仅 margin" "$(q "select string_agg(sync_id, ',' order by sync_id) from sync_kind_config where lag_trade_days=1")" "margin_detail_sync"
chk "死值禁种（dividend/astock_list 恒 NULL）" "$(q "select count(*) from sync_kind_config where sync_id in ('dividend','astock_list') and (overlap_days is not null or lag_trade_days is not null)")" "0"

x "update sync_kind_config set overlap_days=99 where sync_id='income'"
step up "$TO_AH" "AH2 复 upgrade（幂等——手改不覆盖）"
chk "手改值保留" "$(q "select overlap_days from sync_kind_config where sync_id='income'")" "99"

step down "$FROM_AH" "AH3 downgrade（两列 DROP 行零损）"
chk "列已删" "$(q "select count(*) from information_schema.columns where table_schema='$SCRATCH' and table_name='sync_kind_config' and column_name in ('overlap_days','lag_trade_days')")" "0"
chk "行零损（5 行）" "$(q "select count(*) from sync_kind_config")" "5"

step up "$TO_AH" "AH4 复 upgrade（downgrade 后重升——守卫允许重种）"
chk "重升后 income 回种 7" "$(q "select overlap_days from sync_kind_config where sync_id='income'")" "7"
}

# ── 用例 AI：0161 DROP alert_history（contract pair=0027；upgrade→downgrade→upgrade 往返） ──
FROM_AI=0160
TO_AI=0161
case_ai() {
echo
echo "########## 用例 AI：0161 DROP alert_history（contract pair=0027；upgrade→downgrade→upgrade 往返） ##########"
reset_scratch
# fixture：0027 形态 alert_history（六列）+ 样本行（表删前非空，验证 DROP 不挑行）
fixture() {
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE alert_history (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ DEFAULT now(),
  level TEXT, title TEXT, body TEXT, channel TEXT);
INSERT INTO alert_history (level, title, body, channel) VALUES
  ('warn', '样本告警', '内容', 'feishu');
SQL
}
fixture
stamp "$FROM_AI"
step up "$TO_AI" "AI1 upgrade（DROP TABLE）"

chk "表已删" "$(q "select to_regclass('alert_history') is null")" "t"

step down "$FROM_AI" "AI2 downgrade（按 0027 形态重建）"
chk "表已回" "$(q "select to_regclass('alert_history') is not null")" "t"
chk "六列列集不变（显式对比防形态漂移）" "$(q "select string_agg(column_name, ',' order by column_name) from information_schema.columns where table_schema='$SCRATCH' and table_name='alert_history'")" "body,channel,id,level,title,ts"
chk "数据不复活（0 行——结构可回滚语义）" "$(q "select count(*) from alert_history")" "0"

step up "$TO_AI" "AI3 复 upgrade（复跑幂等）"
chk "复 upgrade 后表再删" "$(q "select to_regclass('alert_history') is null")" "t"

# 离线渲染完整性（同 case_c 判据）
local tmp; tmp="$(mktemp -d)"
if offline_render up "$FROM_AI:$TO_AI" "$tmp/up.sql"; then
  chk "upgrade --sql 退出码" "0" "0"
else
  echo "  ✗ upgrade --sql 渲染失败"; tail -6 "$tmp/up.sql.err"; FAIL=1
fi
if offline_render down "$TO_AI:$FROM_AI" "$tmp/dn.sql"; then
  chk "downgrade --sql 退出码" "0" "0"
else
  echo "  ✗ downgrade --sql 渲染失败"; tail -6 "$tmp/dn.sql.err"; FAIL=1
fi
chk "upgrade 渲染含版本推进" "$(grep -c "SET version_num='$TO_AI'" "$tmp/up.sql")" "1"
chk "upgrade 渲染含 DROP TABLE alert_history" "$(grep -ci 'DROP TABLE alert_history' "$tmp/up.sql")" "1"
chk "downgrade 渲染含 CREATE TABLE alert_history" "$(grep -ci 'create table alert_history' "$tmp/dn.sql")" "1"
rm -rf "$tmp"
}

# ── 用例 B201：0201 open_→open（属性层+DSL 词法层改写；备份表逐字；downgrade 可逆） ──
case_b201() {
echo
echo "########## 用例 B201：0201 ctx.open_→ctx.open（属性/算术位/窗口/字符串 + 备份逐字） ##########"
reset_scratch
$PSQL <<SQL
SET search_path = $SCRATCH;
CREATE TABLE factor_def (
  name text PRIMARY KEY, category text, description text, code text, params jsonb,
  needs jsonb, needs_history integer, type text, read_only boolean DEFAULT false,
  template_key text, derived_from text, updated_at timestamptz DEFAULT now(),
  CONSTRAINT factor_def_needs_type CHECK (needs IS NULL OR jsonb_typeof(needs)='object'));
-- 只读守卫（与 0197 同形态；迁移须以 GUC 覆盖）
CREATE OR REPLACE FUNCTION factor_def_readonly_guard() RETURNS trigger AS \$\$
BEGIN
  IF OLD.read_only AND coalesce(current_setting('quant.allow_template_write', true),'')<>'on' THEN
    RAISE EXCEPTION 'factor_def row % is read-only (template)', OLD.name;
  END IF;
  RETURN COALESCE(NEW, OLD);
END \$\$ LANGUAGE plpgsql;
CREATE TRIGGER factor_def_readonly BEFORE UPDATE OR DELETE ON factor_def
  FOR EACH ROW EXECUTE FUNCTION factor_def_readonly_guard();
INSERT INTO factor_def (name,category,code,params,needs,needs_history,type,read_only) VALUES
  ('__b201_attr','custom','def compute(ctx):\n    return ctx.open_ / ctx.close','{}','{"bar_minute":20}',20,'python',false),
  ('__b201_ro','trend','def compute(ctx):\n    return mean(open_,20)','{}','{"bar_minute":20}',20,'python',true);
SQL
stamp "$FROM_B201"

# B201-1 upgrade：属性层+DSL 裸名改写；只读行也须改写（GUC 覆盖）
step up "$TO_B201" "B201-1 upgrade（属性/窗口 open_→open）"
chk "属性层改写" "$(q "select code like '%ctx.open / ctx.close%' from factor_def where name='__b201_attr'")" "t"
chk "DSL 裸名改写" "$(q "select code like '%mean(open,20)%' from factor_def where name='__b201_ro'")" "t"
chk "备份表在位" "$(q "select to_regclass('factor_code_backup_0201') is not null")" "t"
chk "备份行数=2（含只读行）" "$(q "select count(*) from factor_code_backup_0201")" "2"
chk "备份逐字（只读行原文）" "$(q "select code like '%mean(open_,20)%' from factor_code_backup_0201 where name='__b201_ro'")" "t"

# B201-2 downgrade：逐字回填 + 备份表回收
step down "$FROM_B201" "B201-2 downgrade（逐字恢复）"
chk "属性层逐字恢复" "$(q "select code like '%ctx.open_ / ctx.close%' from factor_def where name='__b201_attr'")" "t"
chk "DSL 裸名逐字恢复" "$(q "select code like '%mean(open_,20)%' from factor_def where name='__b201_ro'")" "t"
chk "备份表已回收" "$(q "select to_regclass('factor_code_backup_0201') is null")" "t"
}

# ═══════════════════════════ 主流程 ═══════════════════════════
echo "########## 迁移往返回归（scratch=$SCRATCH  revisions=$FROM→$TO + $FROM_D→$TO_D + $FROM_E→$TO_E + $FROM_I→$TO_I + $FROM_K→$TO_K + $FROM_L→$TO_L + $FROM_M→$TO_M + $FROM_O→$TO_O + $FROM_Q→$TO_Q + $FROM_S→$TO_S + $FROM_U→$TO_U + $FROM_W→$TO_W + $FROM_Y→$TO_Y + $FROM_B201→$TO_B201 + $FROM_AA→$TO_AA + $FROM_AC→$TO_AC + $FROM_AF→$TO_AF） ##########"
precheck
case_a
case_b
case_c
case_d
case_e
case_f
case_g
case_h
case_i
case_j
case_k
case_l
case_m
case_n
case_o
case_p
case_q
case_r
case_s
case_t
case_u
case_v
case_w
case_x
case_y
case_z
case_aa
case_ab
case_ac
case_ad
case_ae
case_af
case_ag
case_ah
case_ai
case_b201
finish
