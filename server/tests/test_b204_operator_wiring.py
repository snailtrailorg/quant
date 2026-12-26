"""批204：td_exec 把 cmd 顶层 operator 注入风控 order（策略自动单不再 OPERATOR_MISSING）。"""
from unittest.mock import MagicMock


def test_td_exec_injects_operator_into_order(monkeypatch):
    from src.td_exec import main as td_main
    from src.strategy_runner import trading as trading_mod

    seen = {}

    def fake_execute(adapter, *, account_id, order, signal_id, bar_fingerprint, req_id,
                     intent_id=None, slice_index=None, not_after=None):
        seen.update(order=order, account=account_id, req_id=req_id,
                    intent_id=intent_id, slice_index=slice_index, not_after=not_after)
        return {"accepted": True}

    monkeypatch.setattr(trading_mod, "execute_place_order", fake_execute)
    monkeypatch.setattr(trading_mod, "write_cmd_result", lambda *a, **kw: None)

    ex = td_main.TdExec.__new__(td_main.TdExec)   # 绕过网关构造，只测命令分发
    ex._adapter = MagicMock()
    ex.td_code = "td-xtp"
    ex._place_order({
        "verb": "place-order", "req_id": "r1", "signal_id": "s1",
        "operator": "admin", "operator_uid": 1,
        "order": {"symbol": "600000.XSHG", "action": "BUY", "volume": 100, "price": 10.3},
    })
    assert seen["order"]["operator"] == "admin"
    assert seen["order"]["operator_uid"] == 1
    assert seen["order"]["symbol"] == "600000.XSHG"
