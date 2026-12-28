"""批249：账户快照能力单源混入 + td_exec 装配期 fail-fast 与连续失败升级。

反向注入自证：_source_ok 为纯校验谓词，改坏任一真判据副本必判红。
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PORT_SRC = ROOT / "src" / "ports" / "execution.py"
ADAPTER_SRC = ROOT / "src" / "strategy_framework" / "adapters.py"
LEGACY_SRC = ROOT / "src" / "providers" / "xtp" / "td.py"
TDEXEC_SRC = ROOT / "src" / "td_exec" / "main.py"


def _source_ok(port_txt: str, adapter_txt: str, legacy_txt: str, td_txt: str) -> None:
    assert port_txt.count("return not self.paper_mode") == 1
    assert "class AccountSnapshotCapability:" in port_txt
    assert "class ExecutionAdapter(AccountSnapshotCapability, ABC):" in adapter_txt
    assert "class _LegacyCompat(AccountSnapshotCapability):" in legacy_txt
    assert "isinstance(self._adapter, AccountSnapshotCapability)" in td_txt
    assert "self._snapshot_fail_streak >= 3" in td_txt
    assert "logger.error(\"账户/持仓快照连续失败 %d 次" in td_txt


def test_single_derivation_source_across_src():
    hits = [p for p in (ROOT / "src").rglob("*.py")
            if "return not self.paper_mode" in p.read_text(encoding="utf-8")]
    assert hits == [PORT_SRC]
    _source_ok(PORT_SRC.read_text(encoding="utf-8"),
               ADAPTER_SRC.read_text(encoding="utf-8"),
               LEGACY_SRC.read_text(encoding="utf-8"),
               TDEXEC_SRC.read_text(encoding="utf-8"))


def test_all_snapshot_adapter_shapes_derive_capability():
    from src.ports.execution import AccountSnapshotCapability
    from src.providers.xtp.td import _LegacyCompat
    from src.strategy_framework.adapters import ExecutionAdapter, PaperAdapter

    def _walk(cls):
        yield cls
        for sub in cls.__subclasses__():
            yield from _walk(sub)

    shapes = list(_walk(ExecutionAdapter)) + [_LegacyCompat]
    for cls in shapes:
        assert issubclass(cls, AccountSnapshotCapability), cls.__name__
        prop = cls.supports_account_snapshot
        assert isinstance(prop, property), cls.__name__
        # 派生值完全由 paper_mode 决定
        assert prop.fget(SimpleNamespace(paper_mode=False)) is True
        assert prop.fget(SimpleNamespace(paper_mode=True)) is False

    compat = _LegacyCompat(None, "td-xtp")
    assert compat.paper_mode is False
    assert compat.supports_account_snapshot is True
    assert compat.supports_account_snapshot is (not compat.paper_mode)
    paper = PaperAdapter()
    paper.paper_mode = True
    assert paper.supports_account_snapshot is False


def test_legacy_compat_reaches_sb1_guard(caplog, monkeypatch):
    from src.providers.xtp.td import _LegacyCompat
    from src.strategy_runner import trading

    compat = _LegacyCompat(None, "td-xtp")
    compat.query_account = lambda: []

    def _boom():
        raise AssertionError("空账户不得写假快照")

    monkeypatch.setattr("src.data_platform.db.get_conn", _boom)
    with caplog.at_level(logging.WARNING, logger="strategy_runner.trading"):
        trading.snapshot_cycle(compat, "td-xtp", None, {"baseline": None})
    assert "query_account 无结果（TD 断线？）" in caplog.text


def test_td_exec_build_fails_fast_without_capability(monkeypatch):
    from src.td_exec import main as td_main

    class _FakeEE:
        def start(self):
            pass

    monkeypatch.setattr("src.strategy_runner.main.make_event_engine", lambda: _FakeEE())
    monkeypatch.setattr("src.strategy_runner.td_registry.code_terminal", lambda code: 2)
    monkeypatch.setattr("src.strategy_runner.td_registry.build_td_runtime",
                        lambda *a, **k: {"adapter": object(), "td_api": None})
    runner = td_main.TdExec("td-xtp")
    runner._row = {"provider": "xtp"}
    with pytest.raises(RuntimeError, match="AccountSnapshotCapability"):
        runner._build()


def test_consecutive_snapshot_failure_escalates_to_error(caplog, monkeypatch):
    from src.strategy_runner import trading
    from src.td_exec import main as td_main

    monkeypatch.setattr(td_main, "_redis", lambda *a, **k: None)
    runner = td_main.TdExec("td-xtp")
    runner._exec_port = SimpleNamespace(connected=True)
    runner._adapter = object()
    monkeypatch.setattr(trading, "snapshot_cycle",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AttributeError("'object' object has no attribute 'supports_account_snapshot'")))

    with caplog.at_level(logging.WARNING, logger="td_exec"):
        for _ in range(3):
            runner._last_flush = 0.0
            runner._maybe_flush_positions()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING
                and "账户/持仓快照刷新失败" in r.message]) == 2
    assert len([r for r in caplog.records if r.levelno == logging.ERROR
                and "账户/持仓快照连续失败 3 次" in r.message]) == 1
    assert runner._snapshot_fail_streak == 3

    # 成功一轮清零计数
    monkeypatch.setattr(trading, "snapshot_cycle", lambda *a, **k: None)
    runner._last_flush = 0.0
    runner._maybe_flush_positions()
    assert runner._snapshot_fail_streak == 0


def test_negative_injection_self_proof():
    good = (PORT_SRC.read_text(encoding="utf-8"),
            ADAPTER_SRC.read_text(encoding="utf-8"),
            LEGACY_SRC.read_text(encoding="utf-8"),
            TDEXEC_SRC.read_text(encoding="utf-8"))
    _source_ok(*good)
    p, a, l, t = good
    mutations = [
        (p.replace("return not self.paper_mode", "return True"), a, l, t),
        (p.replace("class AccountSnapshotCapability:", "class _OtherCapability:"), a, l, t),
        (p + "\n    def dup(self): return not self.paper_mode\n", a, l, t),
        (p, a.replace("AccountSnapshotCapability, ABC", "ABC"), l, t),
        (p, a, l.replace("class _LegacyCompat(AccountSnapshotCapability):", "class _LegacyCompat:"), t),
        (p, a, l, t.replace("isinstance(self._adapter, AccountSnapshotCapability)", "")),
        (p, a, l, t.replace("self._snapshot_fail_streak >= 3", "self._snapshot_fail_streak >= 99")),
        (p, a, l, t.replace('logger.error("账户/持仓快照连续失败 %d 次', 'logger.warning("账户/持仓快照连续失败 %d 次')),
    ]
    for args in mutations:
        with pytest.raises(AssertionError):
            _source_ok(*args)
