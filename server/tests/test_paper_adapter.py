"""paper 任务的执行适配器（2026-12-01）。

paper 任务此前绑 td-paper 会因 provider=paper 无适配器 EX_CONFIG；绑真实账户则会建真网关。
现在 paper 统一走 PaperAdapter：不持网关、不下单、只落 paper_trade_log。
"""
from src.strategy_framework.adapters import PaperAdapter, Order, create_adapter


def test_factory_returns_paper_adapter():
    a = create_adapter("paper")
    assert isinstance(a, PaperAdapter)
    assert a._gateway is None
    assert a.paper_mode is False        # 模式由 runner 注入，默认关


def test_send_order_without_paper_mode_is_noop():
    a = create_adapter("paper")
    oid = a.send_order(Order(symbol="600000.XSHG", action="BUY", volume=100, price=10))
    assert oid.startswith("paper-")


def test_send_order_paper_mode_without_task_id_warns_not_crash(caplog):
    a = create_adapter("paper")
    a.paper_mode = True                 # paper_task_id 未注入 → 只告警，不阻断
    oid = a.send_order(Order(symbol="600000.XSHG", action="BUY", volume=100, price=10))
    assert oid.startswith("paper-")
    assert any("paper 成交记账缺 live_task_id" in r.message for r in caplog.records)


def test_query_surfaces_empty():
    a = create_adapter("paper")
    assert a.query_position() == []
    assert a.query_account() == []
