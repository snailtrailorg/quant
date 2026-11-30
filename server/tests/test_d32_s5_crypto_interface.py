'''批194 D32-P5 加密接口守门（declared 不激活，不真连）。'''
from __future__ import annotations

from src.registry import DOMAIN_MARKET, DOMAIN_TRADING, active_exec_providers, exec_capable_providers, pick
from src.quant_common.domain import Action, Order, OrderType
from src.providers.crypto_common import CryptoExecutionPort


def _reg():
    import src.providers as p
    p.ensure_registered()


def test_crypto_declared_not_active():
    _reg()
    cap = exec_capable_providers()
    act = active_exec_providers()
    for prov in ('binance_perp', 'okx_perp'):
        assert prov in cap, prov
        assert prov not in act, prov
    assert 'xtp' in act


def test_crypto_build_returns_execution_port():
    _reg()
    for prov in ('binance_perp', 'okx_perp'):
        plugin = pick(DOMAIN_TRADING, prov, {'execution'}, 'plugin')
        port = plugin.build(None, 'td', None, event_engine=None)
        assert isinstance(port, CryptoExecutionPort)
        assert hasattr(port, 'logged_in') and port.connected is True


def test_crypto_mock_send_not_accepted():
    _reg()
    plugin = pick(DOMAIN_TRADING, 'binance_perp', {'execution'}, 'plugin')
    port = plugin.build(None, 'td', None)
    o = Order(symbol='BTCUSDT.XBIN', action=Action.BUY, volume=0.001, price=100.0,
              order_type=OrderType.LIMIT, client_id='c1')
    rc = port.send(o)
    assert rc.accepted is False   # 无 gateway → mock 串 → 不伪造成交


def test_crypto_md_still_bridged():
    _reg()
    # 行情实体仍由 market_bridge 提供（MD 不动）；不因交易实体注册而改变
    for prov in ('binance_perp', 'okx_perp'):
        p = pick(DOMAIN_MARKET, prov, {'market_data'}, 'plugin')
        assert p is not None
