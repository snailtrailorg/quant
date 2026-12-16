"""部署链 SQL 表名/退役 artifact 闸门（拆表漏改 wrapper 的教训）。

## 为什么需要这条闸门

wrapper 是服务器侧特权脚本（/usr/local/sbin，bootstrap 一次性装位，不进常态 release 管道）——
pytest 套件、server/src 扫描、前端构建全都看不见它们。表被拆/改名时读点清单必须显式
包含部署链：deploy/wrappers/ 的 SQL 表名须命中 schema_expectations.txt，且 deploy/** 与
server/scripts/** 的 SQL 行不得再出现退役表名/域谓词。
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

_TABLE_REF_RE = re.compile(
    r"\b(?:from|into|update|join)\s+([a-z_][a-z0-9_]*)\b(?!\.|\s+import)", re.IGNORECASE
)
_SQL_LINE_RE = re.compile(r"\b(select|insert|update|delete|from|where|join|into)\b", re.IGNORECASE)
_RETIRED = {
    "trading_account": "0192 已退役接口表（由 market_interface/trade_interface 取代）",
    "external_interface": "0116 已退役合表（由 data_source/trading_account 拆分）",
    "ANY(capabilities)": "退役的域谓词——拆表后表本身即域",
}
_SKIP_PARTS = {".venv", "__pycache__", "node_modules", ".git"}
_SKIP_SUFFIX = {".pyc", ".log"}


def _schema_tables() -> set[str]:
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
    for i, raw in enumerate(_read(path).splitlines(), 1):
        if raw.lstrip().startswith("#"):
            continue
        if _SQL_LINE_RE.search(raw):
            yield i, raw


@pytest.mark.skipif(not _WRAPPERS.is_dir(), reason="无 deploy/wrappers（非本仓布局）")
def test_wrapper_sql_tables_exist_in_schema():
    tables = _schema_tables()
    offenders = []
    for path in _iter_files(_WRAPPERS):
        for ln, line in _sql_lines(path):
            for tbl in _TABLE_REF_RE.findall(line):
                if tbl.lower() in tables:
                    continue
                offenders.append(f"{path.relative_to(_REPO)}:{ln}: 表 {tbl} 不在 schema → {line.strip()[:90]}")
    assert not offenders, (
        "deploy/wrappers 的 SQL 引用了 schema 中不存在的表（拆表/改名后 wrapper 漏改？）:\n  "
        + "\n  ".join(offenders)
    )


@pytest.mark.parametrize("token,reason", sorted(_RETIRED.items()))
def test_retired_artifacts_absent_from_deploy_chain(token: str, reason: str):
    offenders = []
    for root in (_DEPLOY, _SERVER_SCRIPTS):
        if not root.is_dir():
            continue
        for path in _iter_files(root):
            for ln, line in _sql_lines(path):
                if token in line:
                    offenders.append(f"{path.relative_to(_REPO)}:{ln}: {line.strip()[:100]}")
    assert not offenders, (
        f"退役 artifact {token}（{reason}）重现于部署链 SQL:\n  "
        + "\n  ".join(offenders)
    )


def test_schema_expectations_source_is_alive():
    assert _SCHEMA_EXP.is_file(), f"缺 schema 真源：{_SCHEMA_EXP}"
    assert len(_schema_tables()) > 0, "schema_expectations.txt 解析出 0 张表——真源失效"


# === 开发期只读任意表通道（quant-dbro sql，用户 2026-12-15 授权）守门 ===
@pytest.mark.skipif(not _WRAPPERS.is_dir(), reason="无 deploy/wrappers（非本仓布局）")
class TestQuantDBroSqlReadOnly:
    @staticmethod
    def _run(sql_text: str, tmp_path: Path) -> subprocess.CompletedProcess:
        qf = tmp_path / "query.sql"
        qf.write_text(sql_text, encoding="utf-8")
        fake = tmp_path / "psql"
        fake.write_text('#!/usr/bin/env bash\necho "PSQL_CALLED: $*"\n', encoding="utf-8")
        fake.chmod(0o755)
        env = {**os.environ,
               "QUANT_DBRO_QUERY_FILE": str(qf),
               "PATH": f"{tmp_path}:{os.environ['PATH']}"}
        return subprocess.run(
            ["bash", str(_WRAPPERS / "quant-dbro"), "sql"],
            capture_output=True, text=True, env=env, timeout=30,
        )

    def test_select_allowed(self, tmp_path):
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
        assert "SELECT count(*) FROM security_master" in proc.stdout

    def test_non_select_rejected(self, tmp_path):
        proc = self._run("DELETE FROM security_master", tmp_path)
        assert proc.returncode != 0 and "只读" in proc.stderr

    def test_semicolon_rejected(self, tmp_path):
        proc = self._run("SELECT 1; DROP TABLE x", tmp_path)
        assert proc.returncode != 0 and "分号" in proc.stderr

    def test_leading_comment_select_allowed(self, tmp_path):
        proc = self._run("-- 注释\nSELECT 1 FROM security_master", tmp_path)
        assert proc.returncode == 0, proc.stderr
