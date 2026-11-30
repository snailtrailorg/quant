'''EMT 执行端口（D32 P4 / 批193a）：EmtAdapter 收纳进 ports.ExecutionPort。

对齐 XTP 端口：connect(*,force) / logged_in / guard 包装订阅 / vt 口径。不真连（架构完整即可）。
'''
from __future__ import annotations

import logging
from typing import Callable

from src.quant_common.domain import AccountState, Order, OrderReceipt, OrderState, Position, Trade

from . import translate

logger = logging.getLogger(__name__)


class EmtExecutionPort:
    def __init__(self, adapter, guard_factory: Callable | None = None):
        self.adapter = adapter
        self._guard = guard_factory or (lambda name: (lambda fn: fn))

    def _cid_of(self, vt: str) -> str:
        try:
            with self.adapter._lock:
                return self.adapter._vt2cid.get(vt, '')
        except Exception:
            return ''

    # ── 生命周期 ──
    def connect(self, *, force: bool = False) -> None:
        if self.adapter.connect_status and not force:
            return
        setting = getattr(self.adapter, '_last_setting', None)
        if setting:
            self.adapter.connect(setting)

    def close(self) -> None:
        api = getattr(self.adapter, '_api', None)
        sid = getattr(self.adapter, '_session_id', 0)
        if api is not None and sid:
            try:
                api.Logout(sid)
            except Exception as e:  # noqa: BLE001
                logger.warning('EMT close Logout 失败: %s', e)
        self.adapter._session_id = 0

    @property
    def connected(self) -> bool:
        return bool(self.adapter.connect_status)

    @property
    def logged_in(self) -> bool:
        return bool(self.adapter.connect_status)

    # ── 交易 ──
    def send(self, order: Order) -> OrderReceipt:
        ao = translate.to_adapter_order(order)
        cid = self.adapter.send_order(ao)
        s = '' if cid is None else str(cid)
        accepted = bool(cid) and not s.startswith('mock-emt-')
        return OrderReceipt(client_id=s, accepted=accepted, reason='' if accepted else 'send_failed')

    def cancel(self, client_order_id: str) -> None:
        vt = self.adapter.get_vt_orderid(client_order_id) or client_order_id
        pure = str(vt).rsplit('.', 1)[-1]
        if not pure.isdigit():
            raise ValueError(f'EMT 撤单无可解析 order_emt_id: {client_order_id!r}')
        self.adapter.cancel_order(client_order_id)

    # ── 推送 ──
    def _ensure_ee(self):
        ee = getattr(self.adapter, '_event_engine', None)
        if ee is None:
            raise RuntimeError('EmtExecutionPort 订阅需要 event_engine')
        return ee

    def subscribe_order(self, cb: Callable[[OrderState], None]) -> None:
        from vnpy.trader.event import EVENT_ORDER
        ee = self._ensure_ee()

        def _h(event):
            od = event.data
            cb(translate.order_state_from_vnpy(od, self._cid_of(getattr(od, 'vt_orderid', ''))))
        ee.register(EVENT_ORDER, self._guard('emt.on_order')(_h))

    def subscribe_trade(self, cb: Callable[[Trade], None]) -> None:
        from vnpy.trader.event import EVENT_TRADE
        ee = self._ensure_ee()

        def _h(event):
            td = event.data
            cb(translate.trade_from_vnpy(td, self._cid_of(getattr(td, 'vt_orderid', ''))))
        ee.register(EVENT_TRADE, self._guard('emt.on_trade')(_h))

    # ── 查询 ──
    def query_positions(self) -> list[Position]:
        return [translate.to_position(p) for p in (self.adapter.query_position() or [])]

    def query_account(self) -> AccountState | None:
        rows = self.adapter.query_account() or []
        return translate.account_state_from_vnpy(rows[0]) if rows else None

    def query_orders(self) -> list[OrderState]:
        return [translate.order_state_from_vnpy(o, self._cid_of(getattr(o, 'vt_orderid', '')))
                for o in (self.adapter.query_orders() or [])]

    def query_trades(self) -> list[Trade]:
        return [translate.trade_from_vnpy(t, self._cid_of(getattr(t, 'vt_orderid', '')))
                for t in (self.adapter.query_trades() or [])]

    def resolve_vt_order_id(self, client_order_id: str) -> str | None:
        return self.adapter.get_vt_orderid(client_order_id)
