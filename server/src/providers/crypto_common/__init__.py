'''加密永续执行端口（D32 P5 / 批194a）：binance_perp/okx_perp 共用，包装 CryptoPerpAdapter。

declared 不激活：注册可见/端口可 pick，但 active_exec_providers 排除（SA4 不拉 td-*-perp）。
不真连：CryptoPerpAdapter 为 stub（无 gateway 返 mock 串），本端口把 mock 判 accepted=False。
复用 EMT/YTP 的 vnpy↔domain 口径（canonical vt / .value / vt_orderid）。
'''
from __future__ import annotations

import logging
from typing import Callable

from src.quant_common.domain import (
    AccountState, Direction, Order, OrderReceipt, OrderState, OrderStatus, Position, Trade,
)
from src.quant_common.symbology import canonical

logger = logging.getLogger(__name__)

_STATUS = {'SUBMITTING': OrderStatus.SUBMITTED, 'NOTTRADED': OrderStatus.NOT_TRADED,
           'PARTTRADED': OrderStatus.PARTIAL, 'ALLTRADED': OrderStatus.ALL_TRADED,
           'CANCELLED': OrderStatus.CANCELLED, 'REJECTED': OrderStatus.REJECTED}
_DIR = {'LONG': Direction.LONG, 'SHORT': Direction.SHORT, 'NET': Direction.NET}
_DIR_STR = {'direction_long': Direction.LONG, 'direction_short': Direction.SHORT, 'direction_net': Direction.NET}


def _name(v) -> str:
    return getattr(v, 'name', None) or getattr(v, 'value', None) or str(v)


def _value(v) -> str:
    return getattr(v, 'value', None) or str(v)


def _canonical(obj) -> str:
    s = getattr(obj, 'symbol', '') or ''
    ex = getattr(getattr(obj, 'exchange', None), 'value', '') or ''
    vt = s if (s and '.' in s) else (f'{s}.{ex}' if (s and ex) else (getattr(obj, 'vt_symbol', '') or s))
    if not vt:
        return ''
    try:
        return canonical(vt)
    except ValueError:
        return vt


def order_state_from_vnpy(od, client_id: str = '') -> OrderState:
    return OrderState(orderid=getattr(od, 'orderid', '') or '',
                      vt_orderid=getattr(od, 'vt_orderid', '') or '', symbol=_canonical(od),
                      direction=_DIR.get(_name(getattr(od, 'direction', None)).upper(), Direction.NET),
                      status=_STATUS.get(_name(getattr(od, 'status', None)).upper(), OrderStatus.SUBMITTED),
                      volume=float(getattr(od, 'volume', 0) or 0),
                      traded=float(getattr(od, 'traded', 0) or 0),
                      price=float(getattr(od, 'price', 0) or 0),
                      datetime=getattr(od, 'datetime', None), client_id=client_id)


def trade_from_vnpy(td, client_id: str = '') -> Trade:
    return Trade(tradeid=getattr(td, 'vt_tradeid', '') or getattr(td, 'tradeid', '') or '',
                 orderid=getattr(td, 'vt_orderid', '') or '', symbol=_canonical(td),
                 direction=_DIR.get(_name(getattr(td, 'direction', None)).upper(), Direction.NET),
                 price=float(getattr(td, 'price', 0) or 0),
                 volume=float(getattr(td, 'volume', 0) or 0),
                 datetime=getattr(td, 'datetime', None), client_id=client_id)


def account_state_from_vnpy(ad) -> AccountState:
    return AccountState(accountid=getattr(ad, 'accountid', 'CRYPTO') or 'CRYPTO',
                        balance=float(getattr(ad, 'balance', 0) or 0),
                        available=float(getattr(ad, 'available', 0) or 0),
                        frozen=float(getattr(ad, 'frozen', 0) or 0),
                        margin=float(getattr(ad, 'margin', 0) or 0))


def to_position(p) -> Position:
    d = getattr(p, 'direction', 'direction_long')
    return Position(symbol=getattr(p, 'symbol', ''), volume=int(getattr(p, 'volume', 0) or 0),
                    avg_price=float(getattr(p, 'avg_price', 0) or 0), pnl=float(getattr(p, 'pnl', 0) or 0),
                    direction=_DIR_STR.get(d, Direction.LONG), frozen=int(getattr(p, 'frozen', 0) or 0),
                    yd_volume=int(getattr(p, 'yd_volume', 0) or 0))


class CryptoExecutionPort:
    '''实现 ports.ExecutionPort；委托 CryptoPerpAdapter（stub 语义保留）。'''

    def __init__(self, adapter, guard_factory: Callable | None = None):
        self.adapter = adapter
        self._guard = guard_factory or (lambda name: (lambda fn: fn))

    # 生命周期
    def connect(self, *, force: bool = False) -> None:
        return

    def close(self) -> None:
        return

    @property
    def connected(self) -> bool:
        return True

    @property
    def logged_in(self) -> bool:
        return True

    # 交易
    def send(self, order: Order) -> OrderReceipt:
        try:
            cid = self.adapter.send_order(order)
        except Exception as e:  # noqa: BLE001
            logger.warning('crypto send 异常: %s', e)
            return OrderReceipt(client_id='', accepted=False, reason='send_failed')
        s = '' if cid is None else str(cid)
        accepted = bool(cid) and not s.startswith('mock-crypto-')
        return OrderReceipt(client_id=s, accepted=accepted, reason='' if accepted else 'send_failed')

    def cancel(self, client_order_id: str) -> None:
        self.adapter.cancel_order(client_order_id)

    # 推送
    def _ensure_ee(self):
        ee = getattr(self.adapter, '_event_engine', None) or getattr(self.adapter, 'event_engine', None)
        if ee is None:
            raise RuntimeError('CryptoExecutionPort 订阅需要 event_engine')
        return ee

    def subscribe_order(self, cb: Callable[[OrderState], None]) -> None:
        from vnpy.trader.event import EVENT_ORDER
        ee = self._ensure_ee()
        ee.register(EVENT_ORDER, self._guard('crypto.on_order')(lambda e: cb(order_state_from_vnpy(e.data))))

    def subscribe_trade(self, cb: Callable[[Trade], None]) -> None:
        from vnpy.trader.event import EVENT_TRADE
        ee = self._ensure_ee()
        ee.register(EVENT_TRADE, self._guard('crypto.on_trade')(lambda e: cb(trade_from_vnpy(e.data))))

    # 查询
    def query_positions(self) -> list[Position]:
        return [to_position(p) for p in (self.adapter.query_position() or [])]

    def query_account(self) -> AccountState | None:
        rows = (getattr(self.adapter, 'query_account', lambda: [])() or [])
        return account_state_from_vnpy(rows[0]) if rows else None

    def query_orders(self) -> list[OrderState]:
        rows = (getattr(self.adapter, 'query_orders', lambda: [])() or [])
        return [order_state_from_vnpy(o) for o in rows]

    def query_trades(self) -> list[Trade]:
        rows = (getattr(self.adapter, 'query_trades', lambda: [])() or [])
        return [trade_from_vnpy(t) for t in rows]

    def resolve_vt_order_id(self, client_order_id: str) -> str | None:
        f = getattr(self.adapter, 'get_vt_orderid', None)
        return f(client_order_id) if f else None
