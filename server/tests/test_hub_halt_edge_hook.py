"""熔断沿撤单钩子（2026-12-01）。

回归：run() 内原写 account_id=self._account_id（模块函数无 self）⇒ 每拍 NameError，
被 EngineLoop 吞成 warning，熔断沿撤单从未执行。抽出 _halt_edge_once 后在此钉住。
"""
import threading

from src.strategy_runner import hub_worker


def test_forwards_account_id(monkeypatch):
    calls = {}

    def fake_cancel(adapter, state, sid, account_id=None):
        calls.update(adapter=adapter, state=state, sid=sid, account_id=account_id)

    hub_worker._halt_edge_once("A", "H", "S", "td-xtp", threading.Event(), cancel=fake_cancel)
    assert calls == {"adapter": "A", "state": "H", "sid": "S", "account_id": "td-xtp"}


def test_skips_while_closing(monkeypatch):
    called = []
    ev = threading.Event()
    ev.set()
    hub_worker._halt_edge_once("A", "H", "S", "td-xtp", ev,
                               cancel=lambda *a, **k: called.append(1))
    assert called == []
