"""XTP TD 插件：XtpTdApi + ThinTdGateway → ExecutionPort（D32 §9.2/§9.4）。

- 传输（vnpy_xtp/vnpy 常量与对象）全部经 `_transport` **懒导入**；本模块导入期零 vnpy。
- 号段/连接窗/订单前缀由编排层经 `slot` 传入，插件照用不改。
- 同 client_id 单 TD 会话由 DB 租约保证（session_slot）；本模块只负责会话内行为。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from src.ports.execution import AccountSnapshotCapability
from src.quant_common.domain import (
    AccountState, Order, OrderReceipt, OrderState, Position, Trade,
)

from . import _transport, translate

logger = logging.getLogger(__name__)

# 批206：券商登录瞬间回放的历史委托错误（11000305=原单已不在柜台）计数——
# 无害但曾以 ERROR 刷屏，按错误码分类降噪（首条 INFO 留痕，后续 DEBUG）。
_STALE_ORDER_ERR = {"count": 0, "lock": threading.Lock()}
_STALE_ORDER_ERR_ID = "11000305"
_STALE_ORDER_ERR_INFO_EVERY = 20   # 首条 + 每 20 条 INFO 聚合，防持续风暴不可见

# 批174：最近一次「交易委托失败」详情（兜底；无法按键时按 2s 窗配对）。
_LAST_REJECT: dict = {"ts": 0.0, "detail": ""}
# 2026-11-23：按 vt/orderid 键存的拒因，解决并发拒单错配（onOrderEvent 拦截层写入）。
_REJECT_BY_VT: dict[str, tuple[float, str]] = {}


def _norm_oid(v) -> str:
    s = str(v or "")
    return s.rsplit(".", 1)[-1] if "." in s else s


def _put_reject(oid, detail: str) -> None:
    key = _norm_oid(oid)
    if not key or not detail:
        return
    try:
        _REJECT_BY_VT[key] = (time.time(), detail)
        if len(_REJECT_BY_VT) > 500:   # 容量上限：清 1h 前的旧键
            cutoff = time.time() - 3600
            for k in [k for k, (t, _) in _REJECT_BY_VT.items() if t < cutoff]:
                _REJECT_BY_VT.pop(k, None)
    except Exception:   # noqa: BLE001
        pass


def _pop_reject(vt, window_s: float = 120.0) -> str:
    try:
        item = _REJECT_BY_VT.pop(_norm_oid(vt), None)
        if item and time.time() - item[0] <= window_s:
            return item[1]
    except Exception:   # noqa: BLE001
        pass
    return ""


def _fmt_error(msg: str, error) -> str:
    """批174：完整错误文案。原实现 error_msg 为空时只剩数字（如 10000），拒因不可读。"""
    if not isinstance(error, dict):
        return msg
    eid, emsg = error.get("error_id"), error.get("error_msg")
    if not eid and not emsg:
        return msg
    return f"{msg}，代码：{eid}，信息：{emsg}"


def pop_last_reject(window_s: float = 2.0) -> str:
    """批174：取出最近一次「交易委托失败」详情并清空（2s 窗内有效）。

    分层纪律：插件只做 provider 特定错误捕获/格式化；`order_log.error` 落库在编排层
    （`trading.write_order_status`），不在此处写业务表。
    """
    try:
        if time.time() - _LAST_REJECT["ts"] <= window_s and _LAST_REJECT["detail"]:
            detail = _LAST_REJECT["detail"]
            _LAST_REJECT["ts"] = 0.0
            _LAST_REJECT["detail"] = ""
            return detail
    except Exception:   # noqa: BLE001
        pass
    return ""


POSITION_STABLE_WINDOW_S = 3.0
ACCOUNT_WAIT_S = 2.0


def _split_symbol(vt: str) -> tuple[str, str]:
    if "." not in vt:
        return vt, ""
    sym, ex = vt.rsplit(".", 1)
    return sym, ex.upper()


class XtpExecutionPort:
    def __init__(self, event_engine, gateway, td_api, slot,
                 guard_factory: Callable[[str], Callable[[Callable], Callable]],
                 setting: dict | None = None) -> None:
        self._ee = event_engine
        self._gw = gateway
        self._api = td_api
        self._install_reject_hook()
        self.slot = slot
        self._setting = setting or {}
        self._guard = guard_factory
        self._orders: dict[str, Any] = {}
        self._trades: dict[str, Any] = {}
        self._positions: dict[str, Any] = {}
        self._accounts: dict[str, Any] = {}
        self._cid2vt: dict[str, str] = {}
        self._vt2cid: dict[str, str] = {}
        self._seq = 0
        self._lock = threading.Lock()
        ev = _transport.events()
        self._ee.register(ev["order"], self._on_order)
        self._ee.register(ev["trade"], self._on_trade)
        self._ee.register(ev["position"], self._on_position)
        self._ee.register(ev["account"], self._on_account)

    def _install_reject_hook(self) -> None:
        """包装 td_api.onOrderEvent，在 error 到达时按 order_xtp_id 存拒因。

        vnpy 的 XtpTdApi.onOrderEvent(data, error, session) 同时拿到 data(含 order_xtp_id)
        与 error；而 write_error 只收到 error（无单号）⇒ 原全局 _LAST_REJECT 在并发拒单时
        会错配。此处拦截层按键写，编排层 pop_order_error(vt) 精确取；失败不影响原回调。
        """
        api = self._api
        if api is None or getattr(api, "_reject_hooked", False):
            return
        orig = getattr(api, "onOrderEvent", None)
        if not callable(orig):
            return

        def _wrapped(data, error, session):
            try:
                if isinstance(error, dict) and error.get("error_id"):
                    oid = data.get("order_xtp_id", "") if isinstance(data, dict) else ""
                    _put_reject(oid, _fmt_error("交易委托失败", error))
            except Exception:   # noqa: BLE001 —— 回调链禁抛
                pass
            return orig(data, error, session)

        try:
            api.onOrderEvent = _wrapped
            api._reject_hooked = True
        except Exception:   # noqa: BLE001 —— 不可写则退回全局兜底
            pass

    # ── 事件缓存 ──────────────────────────────────────────
    def _on_order(self, event: Any) -> None:
        d = event.data
        with self._lock:
            self._orders[d.vt_orderid] = d

    def pop_order_error(self, vt_orderid: str = "") -> str:
        """拒因查询：先按键精确取（并发安全），无键命中再退回 2s 全局兜底。"""
        if vt_orderid:
            detail = _pop_reject(vt_orderid)
            if detail:
                return detail
        return pop_last_reject()

    def _on_trade(self, event: Any) -> None:
        d = event.data
        with self._lock:
            self._trades[d.vt_tradeid] = d

    def _on_position(self, event: Any) -> None:
        d = event.data
        with self._lock:
            self._positions[d.vt_positionid] = d

    def _on_account(self, event: Any) -> None:
        d = event.data
        with self._lock:
            self._accounts[d.accountid] = d

    # ── 生命周期 ──────────────────────────────────────────
    def connect(self, *, force: bool = False) -> None:
        """建连。force=True 跳过槽内窗快照。

        slot.window_open 是**建槽时刻**的布尔快照（frozen dataclass 字段）——常驻进程在窗关
        时启动后它永久为 False，靠快照永远连不上。窗开沿补连由调用方按实时窗口判定后 force。
        """
        if not (force or self.slot.window_open):
            logger.info("XTP TD 窗关：跳过建连（等窗开沿）")
            return
        self._gw.connect(self._setting)

    def close(self) -> None:
        try:
            if getattr(self._api, "connect_status", False):
                self._api.exit()
        except Exception:   # noqa: BLE001 —— 退出路径禁抛
            pass

    @property
    def connected(self) -> bool:
        return bool(getattr(self._api, "connect_status", False))

    @property
    def logged_in(self) -> bool:
        """登录完成（session_id>0）——查询/下单前必须满足；connect_status 只是 TCP。"""
        return bool(getattr(self._api, "login_status", False)) and \
            int(getattr(self._api, "session_id", 0) or 0) > 0

    # ── 交易 ──────────────────────────────────────────────
    def send(self, order: Order) -> OrderReceipt:
        obj = _transport.objects()
        c = _transport.constants()
        sym, ex = _split_symbol(order.symbol)
        self._seq += 1
        client_id = order.client_id or f"{self.slot.order_prefix}c{self._seq}"
        req = obj.OrderRequest(
            symbol=sym, exchange=_transport.exchange_of(ex),
            direction=c.Direction.LONG if str(order.action).upper().endswith("BUY") else c.Direction.SHORT,
            type=c.OrderType.MARKET if str(order.order_type).lower().endswith("market") else c.OrderType.LIMIT,
            volume=order.volume, price=order.price, offset=c.Offset.NONE, reference=client_id,
        )
        # 诊断：记录实际发出的报文（方向/价格类型/标度）——排查“有 vt 无成交/无回报”
        logger.info("XTP 发单报文 symbol=%s ex=%s dir=%s type=%s vol=%s price=%s cid=%s",
                    order.symbol, ex, getattr(req.direction, "name", req.direction),
                    getattr(req.type, "name", req.type), order.volume, order.price, client_id)
        vt = self._gw.send_order(req)
        orderid_part = vt.rsplit(".", 1)[-1] if vt else ""
        if not vt or orderid_part == "0":
            logger.error("网关拒绝/未发出委托（vt=%r symbol=%s）", vt, order.symbol)
            return OrderReceipt(client_id="", accepted=False, reason="网关未受理（空委托号）")
        with self._lock:
            self._cid2vt[client_id] = vt
            self._vt2cid[vt] = client_id
        return OrderReceipt(client_id=client_id, accepted=True)

    def cancel(self, client_order_id: str) -> None:
        obj = _transport.objects()
        with self._lock:
            vt = self._cid2vt.get(client_order_id, client_order_id)
            od = self._orders.get(vt)
        if od is not None:
            req = obj.CancelRequest(orderid=od.orderid, symbol=od.symbol, exchange=od.exchange)
        else:
            pure = client_order_id.rsplit(".", 1)[-1] if "." in client_order_id else client_order_id
            if not pure.isdigit():
                raise LookupError(f"撤单无法解析 orderid: {client_order_id!r}")
            logger.warning("撤单退化：无缓存，纯 orderid %s 盲撤", pure)
            req = obj.CancelRequest(orderid=pure, symbol="", exchange=_transport.exchange_of(""))
        self._gw.cancel_order(req)

    def resolve_vt_order_id(self, client_order_id: str) -> str | None:
        with self._lock:
            return self._cid2vt.get(client_order_id)

    # ── 推送 ──────────────────────────────────────────────
    def subscribe_order(self, cb: Callable[[OrderState], None]) -> None:
        def fn(event: Any) -> None:
            d = event.data
            with self._lock:
                cid = self._vt2cid.get(getattr(d, "vt_orderid", ""), "")
            cb(translate.to_order_state(d, cid))
        self._ee.register(_transport.events()["order"], self._guard("xtp.on_order")(fn))

    def subscribe_trade(self, cb: Callable[[Trade], None]) -> None:
        def fn(event: Any) -> None:
            d = event.data
            with self._lock:
                cid = self._vt2cid.get(getattr(d, "vt_orderid", ""), "")
            cb(translate.to_trade(d, cid))
        self._ee.register(_transport.events()["trade"], self._guard("xtp.on_trade")(fn))

    # ── 查询 ──────────────────────────────────────────────
    def query_positions(self) -> list[Position]:
        with self._lock:
            self._positions.clear()
        self._gw.query_position()
        deadline = time.time() + POSITION_STABLE_WINDOW_S
        prev = None
        keys = frozenset()
        while time.time() < deadline:
            time.sleep(0.1)
            with self._lock:
                keys = frozenset(self._positions.keys())
            if keys and keys == prev:
                break
            prev = keys
        with self._lock:
            return [translate.to_position(p) for p in self._positions.values()]

    def query_account(self) -> AccountState | None:
        with self._lock:
            self._accounts.clear()
            before = set(self._accounts)
        self._gw.query_account()
        deadline = time.time() + ACCOUNT_WAIT_S
        while time.time() < deadline:
            time.sleep(0.1)
            with self._lock:
                if set(self._accounts) != before:
                    break
        with self._lock:
            rows = list(self._accounts.values())
        return translate.to_account(rows[0]) if rows else None

    def query_orders(self) -> list[OrderState]:
        with self._lock:
            items = list(self._orders.items())
        with self._lock:
            cids = {vt: self._vt2cid.get(vt, "") for vt, _ in items}
        return [translate.to_order_state(d, cids.get(vt, "")) for vt, d in items]

    def query_trades(self) -> list[Trade]:
        with self._lock:
            items = list(self._trades.items())
        return [translate.to_trade(d, self._vt2cid.get(getattr(d, "vt_orderid", ""), ""))
                for _vt, d in items]

# ── 构建（供 plugin.build 调用；此处集中所有 SDK 类装配）────────────

def make_gateway(event_engine, name: str = "XTP"):
    """ThinTdGateway：TD-only 壳（零 MD/零合约表；事件转发 + 抽象方法转发 td_api）。"""
    Base = _transport.base_gateway_cls()
    obj = _transport.objects()

    class ThinTdGateway(Base):
        def connect(self, s: dict) -> None:
            self.td_api.connect(s["账号"], s["密码"], int(s["客户号"]), s["交易地址"],
                                int(s["交易端口"]), s.get("授权码", ""), 3)

        def subscribe(self, req) -> None:
            pass

        def write_error(self, msg: str, error: dict | None = None) -> None:
            try:
                text = _fmt_error(msg, error)   # 批174：保留完整「代码+信息」
                if "交易委托失败" in msg:
                    _LAST_REJECT["ts"] = time.time()
                    _LAST_REJECT["detail"] = text
                eid = (error or {}).get("error_id") if isinstance(error, dict) else None
                _stale = (str(eid) == _STALE_ORDER_ERR_ID or
                          (isinstance(eid, (int, float)) and not isinstance(eid, bool)
                           and float(eid) == 11000305.0))
                if _stale:
                    # 原单不存在＝无需再撤（券商回放或我方撤单均无害）；降噪但不丢可观测性。
                    # 进程内计数加锁（C++ 回调线程可能并发）；每 20 条重发 INFO 聚合，
                    # 防持续 11000305 风暴被永久 DEBUG 掩盖（双盲审 P1-2/P1-3）。
                    with _STALE_ORDER_ERR["lock"]:
                        _STALE_ORDER_ERR["count"] += 1
                        _n = _STALE_ORDER_ERR["count"]
                    if _n == 1 or (_n - 1) % _STALE_ORDER_ERR_INFO_EVERY == 0:
                        logger.info("TD 历史委托回报降噪（原单已不在柜台，code=%s，累计 %d）: %s",
                                    _STALE_ORDER_ERR_ID, _n, text)
                    else:
                        logger.debug("TD 历史委托回报（降噪 #%d）: %s", _n, text)
                    return
                logger.error("TD 报错: %s", text)
                self.on_log(obj.LogData(msg=text, gateway_name=self.gateway_name))
            except Exception:   # noqa: BLE001 —— 回调链路禁抛
                pass

        def send_order(self, req):
            return self.td_api.send_order(req)

        def cancel_order(self, req) -> None:
            self.td_api.cancel_order(req)

        def query_account(self) -> None:
            self.td_api.query_account()

        def query_position(self) -> None:
            self.td_api.query_position()

        def close(self) -> None:
            try:
                if getattr(self.td_api, "connect_status", False):
                    self.td_api.exit()
            except Exception:   # noqa: BLE001
                pass

    return ThinTdGateway(event_engine, name)


def build_td(event_engine, slot, setting: dict,
             guard_factory: Callable[[str], Callable[[Callable], Callable]]):
    """组装 TD 运行时：gateway + api + ExecutionPort（窗关时不建连）。"""
    gw = make_gateway(event_engine)
    api = _transport.td_api_cls()(gw)
    gw.td_api = api
    port = XtpExecutionPort(event_engine, gw, api, slot, guard_factory, setting)
    port.connect()
    return port


def build_td_compat(event_engine, slot, setting: dict,
                    guard_factory: Callable[[str], Callable[[Callable], Callable]],
                    account_id: int | None = None):
    """过渡装配：返回 worker 现行 adapter 形状（内部仍是插件端口）。"""
    port = build_td(event_engine, slot, setting, guard_factory)
    return _LegacyCompat(port, account_id)

# ── 兼容面（worker/strategy 现行调用形状；P3 出口由端口直连替代）────
# 说明：调用点仍用 legacy 形状，但传输/会话/映射已全在本插件；P4 前收敛为纯端口。

def _ruleset(port, sym: str = ""):
    from src.data_platform.rules import rules_for
    return rules_for(getattr(port, "account_id", None), sym or "",
                     provider="xtp")


class _LegacyCompat(AccountSnapshotCapability):
    """把 ExecutionPort 的域接口映射为 worker 现行 adapter 形状（零 vnpy import）。"""

    close_policy_provider = "xtp"
    paper_mode = False

    def __init__(self, port: "XtpExecutionPort", account_id: int | None = None):
        self._port = port
        self.account_id = account_id

    # 交易
    def send_order(self, order) -> str | None:
        from src.quant_common.domain import Action, Order as DOrder, OrderType

        act = Action.BUY if str(order.action).upper() == "BUY" else Action.SELL
        otype = OrderType.MARKET if str(getattr(order, "order_type", "limit")).lower() == "market" else OrderType.LIMIT
        r = self._port.send(DOrder(order.symbol, act, order.volume, order.price, otype,
                                   getattr(order, "client_id", "") or ""))
        return r.client_id if r.accepted else None

    def cancel_order(self, order_id: str) -> None:
        cid = order_id
        with self._port._lock:
            if order_id in self._port._vt2cid:
                cid = self._port._vt2cid[order_id]
        self._port.cancel(cid)

    def get_vt_orderid(self, client_id: str):
        return self._port.resolve_vt_order_id(client_id)

    def query_position(self):
        return self._port.query_positions()

    def query_account(self):
        st = self._port.query_account()
        return [st] if st is not None else []

    def query_orders(self):
        return self._port.query_orders()

    def query_unfinished(self):
        """券商在途委托（queryUnfinishedOrdersEx；失败/空返回 {}）。"""
        from .query import query_unfinished_orders
        return query_unfinished_orders(getattr(self._port, "_api", None))

    def query_trades(self):
        return self._port.query_trades()

    # 规则面（与 adapters 同源：RuleSet）
    def close_policy(self) -> dict:
        rs = _ruleset(self._port)
        return {**rs.close_policy, "has_limit_band": rs.has_limit_band,
                "price_tick": float(rs.ins.tick_size or 0)}

    def close_action(self, pos) -> str:
        return "BUY" if getattr(pos, "direction", "") == "direction_short" else "SELL"

    def close_reference_price(self, tick: dict, pos, action: str) -> float:
        rs = _ruleset(self._port, getattr(pos, "symbol", ""))
        return rs.reference_price(tick, pos, action)

    def max_close_order_qty(self, sym: str) -> int:
        return _ruleset(self._port, sym).max_close_qty()

    def round_close_price(self, px: float, tick: dict, sym: str = "") -> float:
        return _ruleset(self._port, sym or (tick or {}).get("symbol", "")).round_price(px)
