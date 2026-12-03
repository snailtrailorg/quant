"""批198a · quant-alembic-wrapper 受控 downgrade 与 rollback 接线守门。

用临时部署根 + 假 venv/python（逐行打印 argv）真跑 wrapper，不连真实 DB。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_WRAPPER = _REPO / "deploy" / "wrappers" / "quant-alembic-wrapper"
_RELEASE = "202612011636-3332943"


@pytest.fixture
def fake_root(tmp_path):
    root = tmp_path / "deployroot"
    rel = root / "releases" / _RELEASE
    rel.mkdir(parents=True)
    (rel / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
    py = root / "shared" / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    py.chmod(0o755)
    (root / "shared").mkdir(exist_ok=True)
    (root / "shared" / ".env").write_text("QUANT_TEST_ENV=1\n", encoding="utf-8")
    # 假 logger 抓审计行（wrapper 里 logger 失败不得吞动作）
    bindir = tmp_path / "bin"
    bindir.mkdir()
    logfile = tmp_path / "audit.log"
    (bindir / "logger").write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{logfile}"\n', encoding="utf-8")
    (bindir / "logger").chmod(0o755)
    env = dict(os.environ, QUANT_DEPLOY_ROOT=str(root), SUDO_USER="alice",
               PATH=f"{bindir}:{os.environ.get('PATH', '')}")
    return root, env, logfile


def _run(env, *args):
    return subprocess.run([str(_WRAPPER), *args], env=env, capture_output=True, text=True, timeout=10)


def test_upgrade_argv_unchanged(fake_root):
    _root, env, _log = fake_root
    out = _run(env, _RELEASE)
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["-m", "alembic", "upgrade", "head"]


def test_downgrade_argv_exact(fake_root):
    _root, env, _log = fake_root
    out = _run(env, _RELEASE, "downgrade", "0197")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["-m", "alembic", "downgrade", "0197"]
    assert "upgrade" not in out.stdout


@pytest.mark.parametrize("args", [(), (_RELEASE, "upgrade", "0197"),
                                  (_RELEASE, "downgrade", "0197", "extra"),
                                  (_RELEASE, "downgrade", "bad")])
def test_bad_args_rejected_without_calling_alembic(fake_root, args):
    _root, env, _log = fake_root
    out = _run(env, *args)
    assert out.returncode == 2, (args, out.stdout, out.stderr)
    assert "alembic" not in out.stdout


def test_usage_documents_downgrade(fake_root):
    _root, env, _log = fake_root
    out = _run(env)
    assert "downgrade <revision>" in out.stderr


def test_audit_records_sudo_user(fake_root):
    _root, env, logfile = fake_root
    out = _run(env, _RELEASE, "downgrade", "0197")
    assert out.returncode == 0, out.stderr
    assert "by=alice" in logfile.read_text(encoding="utf-8")


def test_audit_failure_does_not_swallow_downgrade(fake_root, tmp_path):
    root, env0, _log = fake_root
    bindir = tmp_path / "broken-bin"
    bindir.mkdir()
    (bindir / "logger").write_text('#!/usr/bin/env bash\nexit 1\n', encoding="utf-8")
    (bindir / "logger").chmod(0o755)
    env = dict(env0, PATH=f"{bindir}:{env0['PATH'].split(':', 1)[1]}")
    out = _run(env, _RELEASE, "downgrade", "0197")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["-m", "alembic", "downgrade", "0197"]


def test_audit_without_sudo_user_falls_back(fake_root):
    root, env0, logfile = fake_root
    env = dict(env0)
    env.pop("SUDO_USER", None)
    out = _run(env, _RELEASE, "downgrade", "0197")
    assert out.returncode == 0, out.stderr
    assert "by=" in logfile.read_text(encoding="utf-8")


def test_wrapper_syntax():
    out = subprocess.run(["bash", "-n", str(_WRAPPER)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


class TestRollbackWiring:
    """playbook 结构闸：无条件 current_release_id、断言后 downgrade、flip 前。"""

    @staticmethod
    def _text():
        return (_REPO / "deploy" / "playbooks" / "rollback-tasks.yml").read_text(encoding="utf-8")

    def test_current_release_id_unconditional(self):
        text = self._text()
        assert "current_release_id:" in text
        assert "when:" not in text.split("current_release_id:")[1].split("\n\n")[0]

    def test_current_release_id_reads_server_not_target(self):
        text = self._text()
        block = text.split("- name: 回滚 —— 当前指向版本读取")[1].split("- name:")[0]
        assert "readlink -f" in block and "/server" in block
        assert "rollback_target" not in block

    def test_downgrade_after_assert_before_flip(self):
        text = self._text()
        i_assert = text.index("回滚 —— 目标存在断言")
        i_down = text.index("回滚 —— 受控 DB downgrade")
        i_flip = text.index("回滚 —— flip 回上一 release")
        assert i_assert < i_down < i_flip

    def test_when_guard_and_wrapper_var(self):
        text = self._text()
        block = text.split("- name: 回滚 —— 受控 DB downgrade")[1].split("- name:")[0]
        assert "rollback_downgrade_to is defined" in block
        assert "(rollback_downgrade_to | length) > 0" in block
        assert "quant_alembic_cmd" in block


def test_downgrade_0198_allowed(fake_root):
    """批200：0200 的 down_revision=0198 回退点已加入白名单。"""
    _root, env, _log = fake_root
    out = _run(env, _RELEASE, "downgrade", "0198")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["-m", "alembic", "downgrade", "0198"]


def test_downgrade_0200_allowed(fake_root):
    """批201：0201 的 down_revision=0200 回退点已加入白名单。"""
    _root, env, _log = fake_root
    out = _run(env, _RELEASE, "downgrade", "0200")
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["-m", "alembic", "downgrade", "0200"]
