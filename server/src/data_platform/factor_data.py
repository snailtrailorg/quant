"""用户因子的受限数据能力门面（批197）。

用户因子代码**不 import、不查库**，只能经 ctx.data.get() 拿预取好的点时间数据。
本模块是平台侧实现：预取走 DataBus / SecurityMaster / convertible_terms，
门面只返回纯 list[dict]，不暴露连接、cursor、Row。

契约见 flow/方案/批197-因子能力化与预装模板-方案.md §3。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

logger = logging.getLogger("factor_data")

# kinds 与 needs 白名单同一真源——不新增 DataKind，复用现有两种
KINDS = frozenset({"static_list", "bar_daily"})
TICK_EVENT_KINDS: tuple[str, ...] = ("tick_orderbook", "tick_trade")
SCOPES = frozenset({"self", "underlying"})

_BAR_FIELDS = frozenset({"ts", "open", "high", "low", "close", "volume"})
_STATIC_FIELDS = frozenset({"vt_symbol", "category", "board", "name",
                            "industry", "multiplier", "tick_size",
                            "session_id", "terms"})
_MAX_ROWS = 5000


class FactorDataStore:
    """预取结果容器 + 门面。一次构造，跨 bar 复用；get 只读内存。"""

    def __init__(self, *, symbol: str = "", static_rows: list[dict] | None = None,
                 own_daily: list[dict] | None = None,
                 underlying_daily: list[dict] | None = None,
                 bar_ts: datetime | None = None, degraded: bool = False,
                 own_minute: list[dict] | None = None):
        self.symbol = symbol
        self._static = list(static_rows or [])
        self._own = list(own_daily or [])
        self._own_minute = list(own_minute or [])   # 批200：分钟槽（on_bar 分钟窗）
        self._underlying = list(underlying_daily or [])
        self._by_freq: dict[str, list[dict]] = {}    # 批203：按 freq 索引的序列视图
        self._tick_events: dict[str, list[dict]] = {}  # 批203：tick 事件流（name -> events）
        self.bar_ts = bar_ts
        self.degraded = bool(degraded)
        self._calc = None          # 批199：memoized 计算门面，恒等

    def set_tick_events(self, name: str, events: list[dict] | None) -> None:
        """写入 tick 事件流（仅允许 tick_orderbook/tick_trade 两种独立源）。"""
        if name not in TICK_EVENT_KINDS:
            raise ValueError(f"未知 tick 事件源: {name!r}（可选 {TICK_EVENT_KINDS}）")
        self._tick_events[name] = list(events or [])

    def load_tick_events(self, symbol: str, account_id: str, n: int = 500,
                         kinds: tuple[str, ...] | None = None) -> None:
        """从 hub 分种事件流装载（tick_orderbook / tick_trade 独立键，互不串源）。"""
        import json
        from src.quant_common.redis_client import business_redis
        _kinds = tuple(kinds) if kinds is not None else TICK_EVENT_KINDS
        for kind in _kinds:
            if kind not in TICK_EVENT_KINDS:
                raise ValueError(f"未知 tick 事件源: {kind!r}（可选 {TICK_EVENT_KINDS}）")
        try:
            r = business_redis(socket_timeout=2, socket_connect_timeout=2)
            for kind in _kinds:
                raw = r.lrange(f"tick:events:{kind}:{account_id}:{symbol}", 0, n - 1)
                events = [json.loads(x) for x in (raw or []) if x]
                self._tick_events[kind] = list(reversed(events))  # LPUSH 倒序还原
        except Exception as e:  # noqa: BLE001
            logger.warning("tick 事件装载失败 %s: %s", symbol, e)

    def tick_series(self, name: str, n: int) -> list[dict]:
        """取指定 tick 源最近 n 条事件（只读内存副本；不跨源）。"""
        if name not in TICK_EVENT_KINDS:
            raise ValueError(f"未知 tick 事件源: {name!r}（可选 {TICK_EVENT_KINDS}）")
        return list((self._tick_events.get(name) or [])[-n:])

    def set_freq_rows(self, freq: str, rows: list[dict] | None) -> None:
        """批203：写入某 freq 的序列视图（编排层/预取调用）。"""
        self._by_freq[freq] = list(rows or [])

    @property
    def calc(self):
        """批199：同一 store 恒返回同一 FactorCalcFacade（预算/缓存唯一）。"""
        if self._calc is None:
            from .factor_calc import FactorCalcFacade
            self._calc = FactorCalcFacade(self)
        return self._calc

    def get(self, kind: str, *, scope: str = "self", window: int = 0,
            as_of: datetime | None = None, fields: list[str] | None = None) -> list[dict]:
        """取点时间数据。as_of 缺省=注入的当前 bar 时间，且不得晚于它。"""
        if as_of is not None:
            as_of = _to_datetime(as_of)
        if self.bar_ts is not None:
            self.bar_ts = _to_datetime(self.bar_ts)
        if kind not in KINDS:
            raise ValueError(f"data.get 不支持的 kind={kind!r}（可选 {sorted(KINDS)}）")
        if scope not in SCOPES:
            raise ValueError(f"data.get 不支持的 scope={scope!r}（可选 {sorted(SCOPES)}）")
        if scope == "underlying" and kind != "bar_daily":
            raise ValueError("scope=underlying 只支持 bar_daily")
        if not isinstance(window, int) or window < 0 or window > _MAX_ROWS:
            raise ValueError(f"window 非法: {window!r}（0..{_MAX_ROWS}）")
        bar_ts = getattr(self, "bar_ts", None)
        if as_of is not None and bar_ts is not None and _gt(as_of, bar_ts):
            raise ValueError("as_of 不得晚于当前 bar 时点（防前视 fail-closed）")
        ts = as_of or bar_ts or _utcnow()
        if not isinstance(ts, datetime):
            raise ValueError("as_of 必须是 datetime（或注入 bar_ts）")

        if kind == "static_list":
            rows = self._static
            allowed = _STATIC_FIELDS
            for row in rows:
                terms = row.get("terms") or {}
                updated = terms.get("updated_at")
                if updated is not None and _gt(_to_datetime(updated), ts):
                    logger.warning("可转债条款非时点数据（updated_at=%s > bar_ts=%s）——回测可能前视",
                                   updated, ts)
        else:
            rows = self._underlying if scope == "underlying" else self._own
            allowed = _BAR_FIELDS
        out = []
        for row in rows:
            rts = row.get("ts")
            if rts is not None and _gt(rts, ts):   # 点时间：绝不返回未来行
                continue
            proj = {k: v for k, v in row.items() if k in allowed}
            if fields:
                bad = [k for k in fields if k not in allowed]
                if bad:
                    raise ValueError(f"fields 不在 {kind} 白名单: {bad}")
                proj = {k: v for k, v in proj.items() if k in fields}
            out.append(proj)
            if len(out) >= _MAX_ROWS:
                break
        if window > 0:
            out = out[-window:]
        if not out:
            logger.warning("factor data 预取为空（kind=%s scope=%s as_of=%s）——因子应降级，不填 0",
                           kind, scope, ts)
        return out


def _utcnow():
    from datetime import timezone
    return datetime.now(timezone.utc)


def _to_datetime(value):
    """实盘 bar ts 常为 ISO 字符串，统一归一为 datetime（防门面类型假设错配）。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"无法解析 bar/as_of 时间: {value!r}")
    raise ValueError(f"bar/as_of 时间类型非法: {type(value).__name__}")


def _gt(a, b) -> bool:
    """时间比较：一边 naive 一边 aware 时去掉 tzinfo，避免 TypeError 被误判为未来行。"""
    if a is None:
        return False
    if getattr(a, "tzinfo", None) is not None and getattr(b, "tzinfo", None) is None:
        a = a.replace(tzinfo=None)
    if getattr(b, "tzinfo", None) is not None and getattr(a, "tzinfo", None) is None:
        b = b.replace(tzinfo=None)
    return a > b


def prefetch_factor_data(symbol: str, needs: dict[str, int], *,
                         as_of: datetime | None = None,
                         own_daily: list[dict] | None = None,
                         underlying_daily: list[dict] | None = None) -> FactorDataStore:
    """按 needs 预取一次；回测可显式传 own/underlying 日线，实盘走 DataBus。

    不抛异常：缺数返回 degraded store + warning（调用方注入 supply_degraded）。
    """
    as_of = as_of or _utcnow()
    degraded = False
    static_rows: list[dict] = []
    own = list(own_daily or [])
    under = list(underlying_daily or [])
    # underlying 不是新 needs kind：声明了 static_list（条款）且要日线窗时预取正股日线
    underlying_n = int(needs.get("bar_daily", 0)) or 20 if "static_list" in needs else 0

    # 静态属性 + 可转债条款（条款表无 ts——非 PIT，compute 里带 as_of warning）
    if "static_list" in needs:
        try:
            from src.data_platform.security_master import SMClient
            attr = SMClient().get(symbol)
            if attr:
                from dataclasses import asdict
                static_rows.append(asdict(attr))
            terms = _terms(symbol)
            if terms:
                if not static_rows:
                    static_rows.append({"vt_symbol": symbol})
                static_rows[0]["terms"] = terms
            if not static_rows:
                degraded = True
        except Exception as e:  # noqa: BLE001 —— fail-open，降级
            logger.warning("因子静态属性预取失败 %s: %s", symbol, e)
            degraded = True

    if underlying_n > 0 and not under:
        try:
            from src.data_platform.schema import to_vt_symbol
            # 正股由条款解析；条款需先取到
            stk = _underlying_symbol(symbol)
            if stk:
                under = _fetch_daily(to_vt_symbol(stk), underlying_n, as_of)
            if not under:
                degraded = True
        except Exception as e:  # noqa: BLE001 —— 缺数降级
            logger.warning("因子正股日线预取失败 %s: %s", symbol, e)
            degraded = True

    if "bar_daily" in needs and not own:
        own = _fetch_daily(symbol, int(needs.get("bar_daily", 0)), as_of)
    if "bar_daily" in needs and len(own) < int(needs.get("bar_daily", 0)):
        degraded = True      # 批199：供给不足必须标 degraded，防 CalcUnavailable 落 0.0

    store = FactorDataStore(symbol=symbol, static_rows=static_rows,
                            own_daily=own, underlying_daily=under,
                            bar_ts=as_of, degraded=degraded)
    if not static_rows and "static_list" in needs:
        store.degraded = True
    return store


def _terms(symbol: str) -> dict:
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        row = conn.execute("SELECT terms, updated_at FROM convertible_terms WHERE ts_code=%s", (symbol,)).fetchone()
    if not row or not row[0]:
        return {}
    import json
    terms = json.loads(row[0]) if isinstance(row[0], str) else (row[0] or {})
    terms["updated_at"] = row[1]
    return terms


def _underlying_symbol(symbol: str) -> str | None:
    return _terms(symbol).get("stk_code") or None


def _fetch_daily(symbol: str, n: int, as_of: datetime) -> list[dict]:
    from src.data_platform.databus import DataBus
    from src.quant_common.contract import BAR_COLUMNS, DataRequest
    start = as_of - timedelta(days=max(n, 1) * 2 + 20)
    req = DataRequest(kind="bar_daily", symbols=(symbol,), temporality="historical",
                      freq="1D", range_=(start, as_of))
    frame, _wm = DataBus().get_bars(req)
    rows = [dict(zip(BAR_COLUMNS, r)) for r in frame.rows]
    return rows[-min(n, _MAX_ROWS):] if n > 0 else rows[-_MAX_ROWS:]
