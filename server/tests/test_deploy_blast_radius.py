"""拆表/改表影响面闸门：deploy/ 运维 SQL 的表名必须存在于 schema（批 83a 盲区教训）。

## 为什么需要这条闸门

批 83a 拆表（`external_interface` → `data_source` + `trading_account`）的**审核盲区**：
影响面只扫了 `server/src` + `web/src`，**漏了 `deploy/wrappers/` 里的运维 SQL**。
staging 彩排 preflight（阶段 1 `quant-dbro hub`）当场撞
`ERROR: relation "external_interface" does not exist` → 部署拦停（阻断级）。

这些 wrapper 是**服务器侧特权脚本**（`/usr/local/sbin`，`bootstrap.yml` 一次性 root 级装位，
不进常态 release 管道）——pytest 套件、`server/src` 扫描、前端构建**全都看不见它们**。
于是「表被拆/改名」这类改动的读点清单必须**显式包含部署链**，否则同类回归**无任何东西会响**。

同类工具面：`server/scripts/`（随 rsync 上服务器的运维脚本，如 `verify_integration.py`）
同样是 pytest 视野外的读点——本例中它也残留了退役域谓词（`'trading' = ANY(capabilities)`）。

## 钉四段

1. **表名一致性**（`deploy/wrappers/`）：SQL 里 `FROM/INTO/UPDATE/JOIN <t>` 的表名必须命中
   `schema_expectations.txt`（列集合真源，迁移链生成物）。表被拆/改名后旧名不在其中即红。
   wrapper 是 bash，SQL 面极小且**无 Python `from X import` 撞名**，可安全枚举；
   `server/scripts/*.py` 含大量 `from … import`，故**不**对其实施本法（改用第 2 段的字面量法）。
2. **退役 artifact 字面量**（`deploy/**` + `server/scripts/**`）：`external_interface`（83a 已 DROP 的
   表）与 `ANY(capabilities)`（退役域谓词——拆表后「表本身即域」）不得再出现在 **SQL 语句行**里。
   只扫「含 SQL 关键字且非注释」的行：注释/文档串里提历史表名是**合法**的（如「批 83a：
   external_interface 拆 data_source + trading_account」），不构成回归。
   **例外＝第 4 段的哨兵行**（显式声明的过渡期兼容分支）。
3. **真源在效**：`schema_expectations.txt` 必须存在且非空——第 1 段赖以成立的基线不能退化成空集假绿。
4. **过渡期哨兵纪律（`TRANSITION-0115`）**：装位件不随 release 版本化，且 `quant-dbro hub` 在
   alembic **之前**跑、`quant-hbcheck` 在 **之后**跑（阶段 8 postverify，`failed_when: rc != 0`）
   ——单态 wrapper **无装位时序可解**：先装查新表 → preflight 撞未建的表拦停；不装 → postverify
   读到已停止写入的旧表（真源漂移）。（2026-09-30 对 prod 实查后定论。）
   **2026-09-30 补**：`0116` 由单步 contract 改成 **expand 步**（旧表留存、DROP 拆到 `0122`，
   两次发布＝「两步走」裁定）——此后「两表并存」由「迁移半途异常」变为**长期正常态**，
   wrapper 必须**优先选 `trading_account`**（详见第 5 段）。
   代价要**被声明、有界、可检测**，而不是悄悄留在代码里：
   - 旧态 SQL 行须带哨兵——两形态：**行内**（该行出现 `TRANSITION-0115`）或**域内**
     （被 `TRANSITION-0115:BEGIN` / `:END` 包住的整段，用于跨行 SQL 串），且该行引用的非
     schema 表只许是 `external_interface`；
   - 带哨兵的文件须在文件头写明 `TRANSITION-0115:收口=<条件>`（非空）——不写声明即红；
   - **成对**：带哨兵的文件须同时存在新表形态（`trading_account`）——防只留旧分支；
   - **残留也红**：声明还在但已无哨兵行（收口后忘删声明）同样报错——逼收口动作闭环；
   - 哨兵只许出现在 `deploy/wrappers/`（装位件目录），不得扩散到其它部署链文件。

5. **双态选表的**行为**回归（假 `psql` 驱动真 wrapper）**：第 1-4 段全是**静态文本**判据——
   `11) …return 1` 这种**行为**回归（把「两表并存」当异常拒绝）它们**一条都看不见**。而
   0116 改 expand 后并存态是正常态，旧行为会在 expand 环境**自锁死 preflight**。故本段用
   一个假 `psql`（只应答 `to_regclass` 探测）驱动真 wrapper 跑 `hub`，钉四态：
   `11`→`trading_account`、`01`→`trading_account`、`10`→`external_interface`、`00`→非零退出。

**覆盖边界（诚实声明）**：本闸门只保证「**部署链的表名/退役谓词不漂移 + 过渡期哨兵有据 +
双态选表行为不回归**」，不覆盖 SQL 语义（列名、占位符形态、JOIN 正确性）——那类靠真库往返钉
（本例：两态 scratch schema 跑真 wrapper 的回归已人工执行，见提交信息）。也不扫
`server/migrations/`（迁移**本就**引用历史表名，如 0116 搬迁段的 `FROM external_interface`）。
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_WRAPPERS = _REPO / "deploy" / "wrappers"
_DEPLOY = _REPO / "deploy"
_SERVER_SCRIPTS = _REPO / "server" / "scripts"
_SCHEMA_EXP = _REPO / "server" / "src" / "data_platform" / "schema_expectations.txt"

# 表引用：FROM/INTO/UPDATE/JOIN <ident>（wrapper 为 bash——无 Python `from … import` 撞名。
# 例外（批 122）：quant-sectrigger 内联 `python -c 'from src.scheduler.app import …'`——
# python 的 from-import 不构成 SQL 表引用，负向排除 `import` 尾随形态）
_TABLE_REF_RE = re.compile(
    r"\b(?:from|into|update|join)\s+([a-z_][a-z0-9_]*)\b(?!\.|\s+import)", re.IGNORECASE
)

# SQL 语句行判据（排除注释/文档串/散文里的历史提法）
_SQL_LINE_RE = re.compile(r"\b(select|insert|update|delete|from|where|join|into)\b", re.IGNORECASE)

# 已退役 artifact：出现（于 SQL 行）即回归——除哨兵行外
_RETIRED = {
    "external_interface": "批 83a 拆表中退役的表（0116 expand 后已停止写入，0122 才 DROP 物理删）",
    "ANY(capabilities)": "退役的域谓词——拆表后「表本身即域」，勿再按 capabilities 过滤域",
}

# ---- 第 4 段：过渡期哨兵（双态兼容分支；支持多代并存）----
# 每代哨兵声明：allowed=该块允许引用的旧表名；new_form=该块的「新态」表名（成对检查用）。
# 0115（批83a）：external_interface → trading_account
# 0189（批189）：trading_account → market_interface / trade_interface（0192 后 trading_account 退役）
_TRANSITIONS: dict[str, dict] = {
    "TRANSITION-0115": {"allowed": frozenset({"external_interface"}),
                        "new_form": "trading_account"},
    "TRANSITION-0189": {"allowed": frozenset({"trading_account", "external_interface"}),
                        "new_form": "market_interface"},
}
_SENTINEL_ALLOWED_TABLES = frozenset().union(*(t["allowed"] for t in _TRANSITIONS.values()))
# 文件头声明形态：`<哨兵>:收口=<非空条件>`（逐哨兵参数化）
_TRANSITION_DECL_RE = re.compile(r"(TRANSITION-\d+):收口=(\S+)")

# 扫描时跳过的目录（第三方/缓存/日志）
_SKIP_PARTS = {".venv", "__pycache__", "node_modules", ".git"}
_SKIP_SUFFIX = {".pyc", ".log"}


def _schema_tables() -> set[str]:
    """`schema_expectations.txt` 行形如 `table :: col1,col2,…` → 表名集合。"""
    tables: set[str] = set()
    for line in _SCHEMA_EXP.read_text(encoding="utf-8").splitlines():
        if "::" in line:
            tables.add(line.split("::", 1)[0].strip())
    return tables


def _iter_files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in _SKIP_PARTS for part in path.parts):
            continue
        if path.suffix in _SKIP_SUFFIX:
            continue
        yield path


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _sql_lines(path: Path):
    """产出 (行号, 文本)：跳过 `#` 整行注释，要求行内含 SQL 关键字。"""
    for i, raw in enumerate(_read(path).splitlines(), 1):
        if raw.lstrip().startswith("#"):
            continue
        if _SQL_LINE_RE.search(raw):
            yield i, raw


def _sentinel_marked_lines(path: Path) -> tuple[set[int], list[str]]:
    """产出 (带哨兵的行号集合, 纪律错误)。

    哨兵两形态：**行内**（该行文本含任一 TRANSITION-*）或**域内**（处于
    `<哨兵>:BEGIN` … `<哨兵>:END` 之间——跨行 SQL 串用）。
    域不成对（`END` 无 `BEGIN` / `BEGIN` 未闭合 / `BEGIN` 嵌套）即报错。
    """
    marked: set[int] = set()
    errs: list[str] = []
    depth = 0
    for i, raw in enumerate(_read(path).splitlines(), 1):
        begins = [s for s in _TRANSITIONS if f"{s}:BEGIN" in raw]
        ends = [s for s in _TRANSITIONS if f"{s}:END" in raw]
        if begins:
            if depth or len(begins) > 1:
                errs.append(f"{path.name}:{i}: 哨兵 BEGIN 嵌套/重复")
            depth += 1
            marked.add(i)
            continue
        if ends:
            depth -= 1
            if depth < 0:
                errs.append(f"{path.name}:{i}: 哨兵 END 无匹配的 BEGIN")
                depth = 0
            marked.add(i)
            continue
        if any(s in raw for s in _TRANSITIONS) or depth > 0:
            marked.add(i)
    if depth > 0:
        errs.append(f"{path.name}: 哨兵 BEGIN 未闭合")
    return marked, errs


@pytest.mark.skipif(not _WRAPPERS.is_dir(), reason="无 deploy/wrappers（非本仓布局）")
def test_wrapper_sql_tables_exist_in_schema():
    """**本闸门核心**：deploy/wrappers/ 的 SQL 表名必须存在于 schema（拆表漏改即红）。

    例外：带哨兵的旧态行（见第 4 段）——且其上只许是已知旧表名。
    """
    tables = _schema_tables()
    offenders = []
    for path in _iter_files(_WRAPPERS):
        marked_lines, _ = _sentinel_marked_lines(path)
        for ln, line in _sql_lines(path):
            marked = ln in marked_lines
            for tbl in _TABLE_REF_RE.findall(line):
                if tbl.lower() in tables:
                    continue
                if marked and tbl.lower() in _SENTINEL_ALLOWED_TABLES:
                    continue
                why = "哨兵行/域上出现非已知旧表名" if marked else "表不在 schema"
                offenders.append(
                    f"{path.relative_to(_REPO)}:{ln}: 表 `{tbl}` {why} → {line.strip()[:90]}"
                )
    assert not offenders, (
        "deploy/wrappers 的 SQL 引用了 schema 中不存在的表（拆表/改名后 wrapper 漏改？）:\n  "
        + "\n  ".join(offenders)
        + "\n→ 这些是服务器侧特权脚本（bootstrap.yml 装位），pytest/src 扫描看不见，"
          "拆表类改动必须显式扫部署链。过渡期双态须走哨兵纪律（第 4 段）而非硬留旧表名"
    )


@pytest.mark.parametrize("token,reason", sorted(_RETIRED.items()))
def test_retired_artifacts_absent_from_deploy_chain(token: str, reason: str):
    """退役 artifact 不得再出现在 deploy/** 与 server/scripts/** 的 **SQL 行**里（哨兵行除外）。"""
    offenders = []
    for root in (_DEPLOY, _SERVER_SCRIPTS):
        if not root.is_dir():
            continue
        for path in _iter_files(root):
            marked_lines, _ = _sentinel_marked_lines(path)
            for ln, line in _sql_lines(path):
                if token in line and ln not in marked_lines:
                    offenders.append(f"{path.relative_to(_REPO)}:{ln}: {line.strip()[:100]}")
    assert not offenders, (
        f"退役 artifact `{token}`（{reason}）重现于部署链 SQL:\n  "
        + "\n  ".join(offenders)
        + "\n→ 注释/文档里提历史表名合法；但 SQL 语句里出现即回归（对照 83a 拆表的 2 个 wrapper 事故）。"
          "确需过渡期双态 → 按第 4 段打哨兵并写收口声明"
    )


def test_schema_expectations_source_is_alive():
    """第 1 段的真源必须非空（否则闸门退化成空集假绿）。"""
    assert _SCHEMA_EXP.is_file(), f"缺 schema 真源：{_SCHEMA_EXP}"
    assert len(_schema_tables()) > 0, "schema_expectations.txt 解析出 0 张表——真源失效，表名闸门形同虚设"


def test_transition_sentinel_is_declared_and_paired():
    """第 4 段：每代哨兵须**声明 + 成对**，收口后残留声明同样报错（逼闭环）。"""
    errs: list[str] = []

    for path in _iter_files(_WRAPPERS):
        text = _read(path)
        rel = path.relative_to(_REPO)
        decls = dict(_TRANSITION_DECL_RE.findall(text))  # 哨兵 -> 收口条件
        marked_lines, span_errs = _sentinel_marked_lines(path)
        errs.extend(span_errs)
        marked = [(ln, line) for ln, line in _sql_lines(path) if ln in marked_lines]
        # 逐哨兵：该块标记行（行内含此哨兵 或 处于其 BEGIN/END 域内）
        for sent, spec in _TRANSITIONS.items():
            sent_lines = [ln for ln, line in marked if sent in line]
            # 域内行不带哨兵名——用「本文件是否有该哨兵的 BEGIN 块」近似判定
            in_span = bool(re.search(rf"{sent}:BEGIN", text)) and bool(marked)
            has_mark = bool(sent_lines) or in_span
            has_decl = sent in decls
            if has_mark and not has_decl:
                errs.append(
                    f"{rel}: 有 `{sent}` 哨兵行但缺文件头声明 `{sent}:收口=<条件>`"
                )
            if has_decl and not has_mark:
                errs.append(
                    f"{rel}: 声明 `{sent}:收口=` 仍在但已无哨兵行 —— 收口后过期声明须删除"
                )
            if has_mark and spec["new_form"] not in text:
                errs.append(
                    f"{rel}: 有 `{sent}` 旧态哨兵行但文件内无新表形态 `{spec['new_form']}` —— "
                    "兼容分支不成对（只留旧分支＝把兼容当常态）"
                )

    # 哨兵只许出现在装位件目录（deploy/wrappers/），不得扩散到其它部署链文件
    for root in (_DEPLOY, _SERVER_SCRIPTS):
        if not root.is_dir():
            continue
        for path in _iter_files(root):
            if _WRAPPERS in path.parents:
                continue
            found = [s for s in _TRANSITIONS if s in _read(path)]
            if found:
                errs.append(
                    f"{path.relative_to(_REPO)}: 哨兵 {found} 只允许出现在 deploy/wrappers/"
                    "（装位件）——其它位置的旧表名引用一律按回归处理"
                )

    assert not errs, "过渡期哨兵纪律违规:\n  " + "\n  ".join(errs)


# ---- 第 5 段：双态选表的**行为**回归（假 psql 驱动真 wrapper）----

# (to_regclass 探测对, 期望选表, 期望 rc==0)
#   11 = 两表并存 —— 0116 改 expand 后的**长期正常态**：核心回归点（旧版在此 return 1 会自锁）
#   01 = 仅新表（0122 contract 后）; 10 = 仅旧表（真 0115，本版上产前）; 00 = 两表皆缺
_SELECT_CASES = (
    ("11", "trading_account", True),
    ("01", "trading_account", True),
    ("10", "external_interface", True),
    ("00", None, False),
)

# 假 psql：只应答 to_regclass 探测（回带 $FAKE_PAIR），其余调用返回空集。
# 生产 wrapper 用裸 `psql` 名调用 ⇒ PATH 前置即可替换，wrapper 本体零改动。
_FAKE_PSQL = """#!/usr/bin/env bash
for a in "$@"; do
  case "$a" in
    *to_regclass*) printf '%s\\n' "$FAKE_PAIR"; exit 0 ;;
  esac
done
exit 0
"""


@pytest.mark.skipif(not _WRAPPERS.is_dir(), reason="无 deploy/wrappers（非本仓布局）")
@pytest.mark.parametrize("pair,expect_tbl,expect_ok", _SELECT_CASES)
def test_transition_two_state_selection_is_behavioral(
    tmp_path: Path, pair: str, expect_tbl: str | None, expect_ok: bool
) -> None:
    """§5：双态选表**行为**——防「11 报错」式回归（静态闸门看不见这层）。"""
    fake = tmp_path / "psql"
    fake.write_text(_FAKE_PSQL, encoding="utf-8")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE_PAIR": pair}

    proc = subprocess.run(
        ["bash", str(_WRAPPERS / "quant-dbro"), "hub"],
        capture_output=True, text=True, env=env, timeout=30,
    )

    assert (proc.returncode == 0) is expect_ok, (
        f"pair={pair}: rc={proc.returncode}（期望 {'0' if expect_ok else '非 0'}）\n"
        f"stderr: {proc.stderr.strip()[:400]}"
    )
    if expect_tbl is None:
        assert "两表皆不在位" in proc.stderr, (
            f"pair={pair}: 两表皆缺须响亮拒绝（stderr）:\n{proc.stderr.strip()[:400]}"
        )
    else:
        assert f"选表={expect_tbl}" in proc.stderr, (
            f"pair={pair}: 选表应为 `{expect_tbl}`（stderr 无 `选表={expect_tbl}`）:\n"
            f"{proc.stderr.strip()[:400]}\n"
            "→ 0116 为 expand 步（旧表留存）⇒ 并存态必须优先取 trading_account，不得报错"
        )


# === 开发期只读任意表通道（quant-dbro sql，用户 2026-12-15 授权）守门 ===
@pytest.mark.skipif(not _WRAPPERS.is_dir(), reason="无 deploy/wrappers（非本仓布局）")
class TestQuantDBroSqlReadOnly:
    """sql action 只读约束：仅 SELECT/WITH 开头、禁分号；非只读 SQL 必须响亮拒绝（非零退出）。"""

    @staticmethod
    def _run(sql_text: str, tmp_path: Path) -> subprocess.CompletedProcess:
        qf = tmp_path / "query.sql"
        qf.write_text(sql_text, encoding="utf-8")
        # fake psql 让只读放行时走通（输出哨兵），不触真库
        fake = tmp_path / "psql"
        fake.write_text('#!/usr/bin/env bash\necho "PSQL_CALLED: $*"\n', encoding="utf-8")
        fake.chmod(0o755)
        env = {**os.environ,
               "QUANT_DBRO_QUERY_FILE": str(qf),
               # 沙箱道具优先（不触库），但只读约束在沙箱分支之前——仍需真 sql 文本过约束
               "PATH": f"{tmp_path}:{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", str(_WRAPPERS / "quant-dbro"), "sql"],
            capture_output=True, text=True, env=env, timeout=30,
        )

    def test_select_allowed(self, tmp_path):
        # 走真 psql 分支（fake psql 在 PATH）——验证 SQL 真被传给 psql，只读约束放行
        qf = tmp_path / "query.sql"
        qf.write_text("SELECT count(*) FROM security_master", encoding="utf-8")
        fake = tmp_path / "psql"
        fake.write_text('#!/usr/bin/env bash\necho "PSQL_CALLED: $*"\n', encoding="utf-8")
        fake.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "QUANT_DBRO_SQL_DIR"}
        env.update({"QUANT_DBRO_QUERY_FILE": str(qf), "PATH": f"{tmp_path}:{os.environ['PATH']}"})
        proc = subprocess.run(
            ["bash", str(_WRAPPERS / "quant-dbro"), "sql"],
            capture_output=True, text=True, env=env, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert "SELECT count(*) FROM security_master" in proc.stdout   # SQL 真传到 psql

    def test_non_select_rejected(self, tmp_path):
        proc = self._run("DELETE FROM security_master", tmp_path)
        assert proc.returncode != 0 and "只读" in proc.stderr

    def test_semicolon_rejected(self, tmp_path):
        proc = self._run("SELECT 1; DROP TABLE x", tmp_path)
        assert proc.returncode != 0 and "分号" in proc.stderr

    def test_leading_comment_select_allowed(self, tmp_path):
        proc = self._run("-- 注释\nSELECT 1 FROM security_master", tmp_path)
        assert proc.returncode == 0, proc.stderr
