"""批205：在途查询三态驱动撤单——失败不盲撤、空集零撤、非空仅撤交集。"""
from types import SimpleNamespace

from src.quant_common.domain import OrderStatus


def _adapter():
    called = []

    class A:
        def query_orders(self):
            return [SimpleNamespace(vt_orderid="XTP.999", symbol="600000.XSHG",
                                    status=OrderStatus.SUBMITTED)]

        def cancel_order(self, vt):
            called.append(vt)
    return A(), called


def _run(broker_query):
    from src.strategy_runner import trading
    adapter, called = _adapter()
    out = trading._cancel_working_orders(adapter, "td-xtp", broker_query=broker_query)
    return out, called


def test_query_failed_skips_all_cancels():
    out, called = _run(lambda: None)
    assert out["query_failed"] == 1
    assert out["requested"] == 0
    assert called == []


def test_success_empty_inflight_skips_all_cancels():
    out, called = _run(lambda: {})
    assert out["query_failed"] == 0
    assert out["requested"] == 0
    assert called == []


def test_nonempty_inflight_cancels_only_intersection():
    out, called = _run(lambda: {"888": {}})
    assert out["requested"] == 0
    assert called == []
    out, called = _run(lambda: {"999": {}})
    assert out["requested"] >= 1
    assert "XTP.999" in called


def test_adapter_without_query_capability_still_cancels():
    """无 query_unfinished 的 adapter（EMT/测试桩）保留原缓存/DB 回退撤单。"""
    from src.strategy_runner import trading
    called = []

    class A:
        def query_orders(self):
            return [SimpleNamespace(vt_orderid="XTP.555", symbol="600000.XSHG",
                                    status=OrderStatus.SUBMITTED)]

        def cancel_order(self, vt):
            called.append(vt)

    out = trading._cancel_working_orders(A(), "td-xtp")
    assert out["query_failed"] == 0
    assert out["requested"] >= 1
    assert "XTP.555" in called
