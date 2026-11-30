'''批193 D32-P4 EMT 执行端口接口/激活守门（行为级，不真连）。'''
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.providers.emt import translate
from src.providers.emt.td import EmtExecutionPort
from src.quant_common.domain import Action, Direction, Order, OrderStatus, OrderType, Position


class _Enum:
    def __init__(self, name):
        self.name = name


class _FakeAdapter:
    def __init__(self, send_ret='cid-1'):
        import threading
        self._send_ret = send_ret
        self._api = None
        self._session_id = 1
        self._lock = threading.Lock()
        self._vt2cid = {'EMT.9': 'c1'}
        self._cid2vt = {'c1': 'EMT.9'}
        self.cancelled = []
        self.connects = []
        self._last_setting = {'account': 'a'}
        self.handlers = {}
        self._event_engine = SimpleNamespace(register=lambda et, h: self.handlers.__setitem__(et, h))

    @property
    def connect_status(self):
        return True

    def connect(self, setting):
        self.connects.append(setting)

    def send_order(self, o):
        return self._send_ret

    def cancel_order(self, cid):
        self.cancelled.append(cid)

    def get_vt_orderid(self, cid):
        return self._cid2vt.get(cid)

    def query_position(self):
        from src.strategy_framework.adapters import Position as AP
        return [AP(symbol='600000.XSHG', volume=100, avg_price=10.0, direction='direction_long')]

    def query_account(self):
        return [SimpleNamespace(accountid='EMT', balance=1000.0, available=900.0, frozen=100.0, margin=0.0)]

    def query_orders(self):
        return [SimpleNamespace(orderid='9', vt_orderid='EMT.9', symbol='600000',
                                 exchange=SimpleNamespace(value='XSHG'), direction=_Enum('NET'),
                                 status=_Enum('ALLTRADED'), volume=100, traded=100, price=10.0, datetime=None)]

    def query_trades(self):
        return [SimpleNamespace(orderid='9', vt_orderid='EMT.9', tradeid='T1', vt_tradeid='EMT.T1',
                                 symbol='600000', exchange=SimpleNamespace(value='XSHG'),
                                 direction=_Enum('NET'), price=10.0, volume=100, datetime=None)]


def _order(ot=OrderType.LIMIT):
    return Order(symbol='600000.XSHG', action=Action.BUY, volume=100, price=10.0, order_type=ot, client_id='c1')


def test_send_accepted_on_real_cid():
    rc = EmtExecutionPort(_FakeAdapter('c1')).send(_order())
    assert rc.accepted is True and rc.client_id == 'c1'


def test_send_mock_and_none_not_accepted():
    assert EmtExecutionPort(_FakeAdapter('mock-emt-x')).send(_order()).accepted is False
    assert EmtExecutionPort(_FakeAdapter(None)).send(_order()).accepted is False


def test_translate_market_order_type_is_lowercase_value():
    assert translate.to_adapter_order(_order(OrderType.MARKET)).order_type == 'market'
    assert translate.to_adapter_order(_order(OrderType.LIMIT)).order_type == 'limit'
    assert translate.to_adapter_order(_order()).action == 'BUY'


def test_cancel_raises_on_unparseable():
    a = _FakeAdapter()
    with pytest.raises(ValueError):
        EmtExecutionPort(a).cancel('no-digit')
    assert a.cancelled == []


def test_cancel_ok_with_vt_mapping():
    a = _FakeAdapter()
    EmtExecutionPort(a).cancel('c1')
    assert a.cancelled == ['c1']


def test_connect_force_semantics():
    a = _FakeAdapter()
    port = EmtExecutionPort(a)
    port.connect()            # 已连接 → 不重连
    assert a.connects == []
    port.connect(force=True)  # 强制 → 重连
    assert a.connects == [{'account': 'a'}]
    assert port.connected is True and port.logged_in is True


def test_query_translate_canonical_and_vt():
    port = EmtExecutionPort(_FakeAdapter())
    pos = port.query_positions()[0]
    assert isinstance(pos, Position) and pos.direction == Direction.LONG and pos.symbol == '600000.XSHG'
    acct = port.query_account()
    assert acct.balance == 1000.0 and acct.available == 900.0
    od = port.query_orders()[0]
    assert od.status == OrderStatus.ALL_TRADED and od.vt_orderid == 'EMT.9' and od.client_id == 'c1'
    tr = port.query_trades()[0]
    assert tr.tradeid == 'EMT.T1' and tr.orderid == 'EMT.9'


def test_subscribe_fires_with_translated_state():
    a = _FakeAdapter()
    got = []
    EmtExecutionPort(a).subscribe_order(lambda s: got.append(s))
    from vnpy.trader.event import EVENT_ORDER
    od = SimpleNamespace(orderid='9', vt_orderid='EMT.9', symbol='600000',
                         exchange=SimpleNamespace(value='XSHG'), direction=_Enum('NET'),
                         status=_Enum('ALLTRADED'), volume=100, traded=100, price=10.0, datetime=None)
    a.handlers[EVENT_ORDER](SimpleNamespace(data=od))
    assert got and got[0].client_id == 'c1' and got[0].vt_orderid == 'EMT.9'


def test_emt_declared_not_active():
    import src.providers as p
    p.ensure_registered()
    from src.registry import active_exec_providers, exec_capable_providers
    assert 'emt_emq' in exec_capable_providers()
    assert 'emt_emq' not in active_exec_providers()
    assert 'xtp' in active_exec_providers()


def test_bad_exec_activation_rejected():
    import src.providers as p
    p.ensure_registered()
    from src.registry import DOMAIN_TRADING, register
   
    class _Bad:
        class manifest:
            id = 'x_bad_act'
            domain = 'trade_interface'
            port_caps = frozenset({'execution'})
            exec_activation = 'bogus'
        def build(self, *a, **k):
            return None

    with pytest.raises(ValueError, match='exec_activation'):
        register(DOMAIN_TRADING, 'x_bad_act', _Bad())



def test_probe_blocks_declared_trade_enable():
    import src.providers as p
    p.ensure_registered()
    from src.web_api.routes.interfaces_api import _probe
    assert _probe('td', 'emt_emq') is False   # declared：可存草稿不可启用
    assert _probe('td', 'xtp') is True
