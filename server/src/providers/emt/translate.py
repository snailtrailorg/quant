'''EMT 字段翻译（D32 P4 / 批193a）：vnpy 对象 ↔ 领域模型。

对齐 providers/xtp/translate 的 canonical/vt 口径：OrderData 裸 orderid + vt_orderid=EMT.x，
TradeData tradeid 裸 + vt_tradeid=EMT.x；symbol 经 canonical 归一 vt。通用层零 vnpy 依赖。
'''
from __future__ import annotations

import logging
from typing import Any

from src.quant_common.domain import (
    AccountState, Direction, Order, OrderState, OrderStatus, Position, Trade,
)
from src.quant_common.symbology import canonical
from src.strategy_framework.adapters import Order as AdapterOrder

logger = logging.getLogger(__name__)

_STATUS = {'SUBMITTING': OrderStatus.SUBMITTED, 'NOTTRADED': OrderStatus.NOT_TRADED,
           'PARTTRADED': OrderStatus.PARTIAL, 'ALLTRADED': OrderStatus.ALL_TRADED,
           'CANCELLED': OrderStatus.CANCELLED, 'REJECTED': OrderStatus.REJECTED}
_DIR = {'LONG': Direction.LONG, 'SHORT': Direction.SHORT, 'NET': Direction.NET}
_DIR_STR = {'direction_long': Direction.LONG, 'direction_short': Direction.SHORT,
            'direction_net': Direction.NET}


def _name(v) -> str:
    return getattr(v, 'name', None) or getattr(v, 'value', None) or str(v)


def _value(v) -> str:
    '''枚举取值（StrEnum .value；action/order_type 用值，EmtAdapter 按小写 market 判市价）。'''
    return getattr(v, 'value', None) or str(v)


def _canonical_symbol(obj: Any) -> str:
    s = getattr(obj, 'symbol', '') or ''
    ex = getattr(getattr(obj, 'exchange', None), 'value', '') or ''
    if s and '.' in s:
        vt = s
    elif s and ex:
        vt = f'{s}.{ex}'
    else:
        vt = getattr(obj, 'vt_symbol', '') or s
    if not vt:
        return ''
    try:
        return canonical(vt)
    except ValueError as e:
        logger.warning('EMT translate: symbol 不可归一（保留原值）%s: %s', vt, e)
        return vt


def to_adapter_order(o: Order) -> AdapterOrder:
    return AdapterOrder(symbol=o.symbol, action=_value(o.action).upper(), volume=o.volume,
                        price=o.price, order_type=_value(o.order_type).lower(), client_id=o.client_id)


def status_of(v) -> OrderStatus:
    return _STATUS.get(_name(v).upper(), OrderStatus.SUBMITTED)


def direction_of(v) -> Direction:
    return _DIR.get(_name(v).upper(), Direction.NET)


def order_state_from_vnpy(od, client_id: str = '') -> OrderState:
    return OrderState(orderid=getattr(od, 'orderid', '') or '',
                      vt_orderid=getattr(od, 'vt_orderid', '') or '',
                      symbol=_canonical_symbol(od),
                      direction=direction_of(getattr(od, 'direction', None)),
                      status=status_of(getattr(od, 'status', None)),
                      volume=float(getattr(od, 'volume', 0) or 0),
                      traded=float(getattr(od, 'traded', 0) or 0),
                      price=float(getattr(od, 'price', 0) or 0),
                      datetime=getattr(od, 'datetime', None), client_id=client_id)


def trade_from_vnpy(td, client_id: str = '') -> Trade:
    return Trade(tradeid=getattr(td, 'vt_tradeid', '') or getattr(td, 'tradeid', '') or '',
                 orderid=getattr(td, 'vt_orderid', '') or '',
                 symbol=_canonical_symbol(td),
                 direction=direction_of(getattr(td, 'direction', None)),
                 price=float(getattr(td, 'price', 0) or 0),
                 volume=float(getattr(td, 'volume', 0) or 0),
                 datetime=getattr(td, 'datetime', None), client_id=client_id)


def account_state_from_vnpy(ad) -> AccountState:
    return AccountState(accountid=getattr(ad, 'accountid', 'EMT') or 'EMT',
                        balance=float(getattr(ad, 'balance', 0) or 0),
                        available=float(getattr(ad, 'available', 0) or 0),
                        frozen=float(getattr(ad, 'frozen', 0) or 0),
                        margin=float(getattr(ad, 'margin', 0) or 0))


def to_position(p) -> Position:
    '''adapters.Position（direction_* 字符串）→ domain Position。'''
    d = getattr(p, 'direction', 'direction_long')
    return Position(symbol=getattr(p, 'symbol', ''), volume=int(getattr(p, 'volume', 0) or 0),
                    avg_price=float(getattr(p, 'avg_price', 0) or 0),
                    pnl=float(getattr(p, 'pnl', 0) or 0),
                    direction=_DIR_STR.get(d, Direction.LONG),
                    frozen=int(getattr(p, 'frozen', 0) or 0),
                    yd_volume=int(getattr(p, 'yd_volume', 0) or 0))
