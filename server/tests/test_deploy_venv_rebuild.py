"""批 247 · 应用 venv 解释器切换机制不变量守门（A06 §1.2② / §9 / §11）。

钉住四件不可漂移的事：
1. 唯一声明真源 = group_vars/all.yml:venv_python（3.12）；
2. release.yml 的 venv_rebuild 禁快车道、阶段 2.2 在 2.5 之前、preflight 版本断言；
3. rescue(2-5) 四重守卫（含 is defined）与文案条件同构；
4. rollback-tasks.yml 由目标 release lock 的 cpNNN 标签判定跨 ABI 还原（未知 fail-closed），位于 flip 之前。

反向注入自证：monkeypatch 模块级文本，调用同一守门断言函数，必抛 AssertionError。
"""
from __future__ import annotations

from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_DEPLOY = _REPO / "deploy"
_RELEASE = (_DEPLOY / "playbooks" / "release.yml").read_text(encoding="utf-8")
_ROLLBACK = (_DEPLOY / "playbooks" / "rollback-tasks.yml").read_text(encoding="utf-8")
_ALL = (_DEPLOY / "inventory" / "group_vars" / "all.yml").read_text(encoding="utf-8")
_A06 = (_REPO / "docs" / "architecture" / "A06-部署管道架构.md").read_text(encoding="utf-8")

_RESCUE_GUARD = (
    "(venv_rebuild | default(false) | bool) and (venv_rebuild_result is defined) "
    "and (venv_rebuild_result is succeeded) and ((prev_release_id | default('')) | length > 0)"
)


def check_declaration(all_txt: str, lock_txt: str, txt_txt: str) -> None:
    assert "venv_python: /usr/bin/python3.12" in all_txt
    assert "venv_python_previous: /usr/bin/python3.11" in all_txt
    assert all_txt.count("venv_python:") == 1
    assert "vnpy_xtp-2.2.32.2.3-cp312-cp312-linux_x86_64.whl" in lock_txt
    assert "vnpy_xtp-2.2.32.2.3-cp312-cp312-linux_x86_64.whl" in txt_txt
    assert "Python 3.12" in lock_txt.splitlines()[1]
    assert "--hash=sha256:" in lock_txt


def check_release(release_txt: str, a06_txt: str) -> None:
    pre = release_txt.index("preflight —— venv_python 在位与版本断言")
    staged = release_txt.index("阶段 2 —— staged 目录就位")
    assert pre < staged
    assert "target_venv_ver.stdout == (venv_python | regex_search('[0-9]+\\\\.[0-9]+'))" in release_txt
    changed = release_txt[release_txt.index("server_changed:") :]
    changed = changed[: changed.index("\n\n")]
    assert "(venv_rebuild | default(false) | bool)" in changed
    s2 = release_txt.index("阶段 2 —— staged 目录就位")
    s22 = release_txt.index("阶段 2.2 —— venv 解释器重建")
    s25 = release_txt.index("阶段 2.5 前置 —— emd .so 在位探针")
    assert s2 < s22 < s25
    assert "{{ quant_pip_cmd }} rebuild {{ venv_python }} {{ release_id }}" in release_txt
    rescue = release_txt[release_txt.index("rescue:") :]
    block = rescue[: rescue.index("rescue(2-5) —— 中止收尾")]
    assert "venv_rebuild | default(false) | bool" in block
    assert "venv_rebuild_result is defined" in block
    assert "venv_rebuild_result is succeeded" in block
    assert "(prev_release_id | default('')) | length > 0" in block
    assert "venv_python_previous" in block
    msg = release_txt[release_txt.index("rescue(2-5) —— 中止收尾") :]
    assert _RESCUE_GUARD in msg, "rescue 文案条件必须与还原任务守卫同构"
    assert "venv 已重建并还原至旧版 ABI" in msg
    assert "{% else %} 线上未触碰除 venv 依赖追加{% endif %}" in msg
    sec = a06_txt[a06_txt.index("## 11.") :]
    assert "`venv_python`" in sec
    assert "rollback-tasks.yml:162" in sec


def check_rollback(rollback_txt: str) -> None:
    detect = rollback_txt.index("目标 release lock ABI 判定")
    restore = rollback_txt.index("跨 ABI venv 还原（目标 lock=cp311 时）")
    flip = rollback_txt.index("flip 回上一 release（原子")
    assert detect < restore < flip
    assert "set -o pipefail" in rollback_txt
    assert "is not match('^cp[0-9]{3}$')" in rollback_txt
    assert "when: (rb_target_abi.stdout | trim) == 'cp311'" in rollback_txt


class TestVenvPythonDeclaration:
    def test_single_source_declares_312_and_previous_311(self):
        check_declaration(
            _ALL,
            (_REPO / "server" / "requirements.lock").read_text(encoding="utf-8"),
            (_REPO / "server" / "requirements.txt").read_text(encoding="utf-8"),
        )


class TestReleaseChainInvariants:
    def test_release_and_a06_map_invariants(self):
        check_release(_RELEASE, _A06)


class TestRollbackAbiGuard:
    def test_rollback_reads_target_lock_abi_fail_closed_before_flip(self):
        check_rollback(_ROLLBACK)


class TestNegativeInjection:
    """反向注入自证：monkeypatch 改坏文本后调用同一断言函数，必抛 AssertionError。"""

    def test_guard_detects_missing_fast_track_binding(self):
        broken = _RELEASE.replace("or (venv_rebuild | default(false) | bool)\n", "", 1)
        with pytest.raises(AssertionError):
            check_release(broken, _A06)

    def test_guard_detects_missing_rescue_is_defined(self):
        broken = _RELEASE.replace(" - venv_rebuild_result is defined\n", "\n", 1)
        with pytest.raises(AssertionError):
            check_release(broken, _A06)

    def test_guard_detects_fail_open_abi_detection(self):
        broken = _ROLLBACK.replace("set -o pipefail", "", 1)
        with pytest.raises(AssertionError):
            check_rollback(broken)

    @pytest.mark.parametrize("bad", ["venv_python: /usr/bin/python3.13", "venv_python: /usr/bin/python3.11"])
    def test_guard_detects_wrong_declaration(self, bad):
        with pytest.raises(AssertionError):
            check_declaration(bad, "lock", "txt")
