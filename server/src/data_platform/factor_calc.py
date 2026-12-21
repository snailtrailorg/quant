"""用户因子的受限计算能力门面（批199）。

沙箱因子通过 ``ctx.calc.<func>(...)`` 调用平台预定义函数；函数只读
``FactorDataStore`` 的预取日线，不查库、不开文件、不接受用户代码，
有窗口/行数预算、点时间裁剪、缓存与审计。只返回 float 或抛 CalcUnavailable。

契约见 flow/方案/批199-因子受控计算能力-方案.md §2。
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Callable

from .factor_data import _MAX_ROWS, _to_datetime

logger = logging.getLogger("factor_calc")


class CalcUnavailable(ValueError):
    """数据不足或数学退化（std=0/前值=0）——不可用，绝不近似成 0。"""


FUNCS = frozenset({"zscore", "rolling_corr", "rank_pct", "pct_change"})
FIELDS = frozenset({"close", "high", "low", "open", "volume"})
SCOPES = frozenset({"self", "underlying"})
_CACHE_LIMIT = 4096


def _date_of(ts) -> date:
    if isinstance(ts, datetime):
        return ts.date()
    if isinstance(ts, date):
        return ts
    return _to_datetime(ts).date()


class FactorCalcFacade:
    """与 FactorDataStore 同源的计算门面；同一 store 恒返回同一实例。"""

    def __init__(self, store=None, *, bound_rows=None, bound_current=None, bound_window=None):
        self._store = store
        self._bound_rows = list(bound_rows) if bound_rows is not None else None
        self._bound_current = dict(bound_current or {})
        self._bound_window = bound_window
        self._consumer = "unknown"
        self._current: dict = {}
        self._cache: dict = {}

    def _set_current_bar(self, bar: dict) -> None:
        self._current = dict(bar or {})

    def _tag(self) -> str:
        return f"factor:{self._consumer or 'unknown'}"

    @staticmethod
    def _validate_field(scope: str, *fields: str) -> None:
        if scope not in SCOPES:
            raise CalcUnavailable(f"scope 非法: {scope!r}（可选 {sorted(SCOPES)}）")
        for f in fields:
            if not isinstance(f, str) or f not in FIELDS:
                raise CalcUnavailable(f"field 非法: {f!r}（可选 {sorted(FIELDS)}）")

    @staticmethod
    def _validate_window(window: int) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or not 2 <= window <= _MAX_ROWS:
            raise CalcUnavailable(f"window 非法: {window!r}（整数 2..{_MAX_ROWS}）")

    @staticmethod
    def _validate_lag(lag: int) -> None:
        if isinstance(lag, bool) or not isinstance(lag, int) or not 1 <= lag <= _MAX_ROWS - 1:
            raise CalcUnavailable(f"lag 非法: {lag!r}（整数 1..{_MAX_ROWS - 1}）")

    def _series(self, field: str, scope: str, n: int) -> list[float]:
        """严格早于 bar 日期的日线 + 当前 bar 合成行（self 专属）；underlying 无合成行。

        绑定模式（bound_rows 非空）：只读绑定源历史窗 + 当前事件；scope 必须 self。
        """
        if self._bound_rows is not None:
            if scope != "self":
                raise CalcUnavailable("FACTOR_SOURCE_VIOLATION: 绑定因子 ctx.calc 只允许 scope=self")
            if self._bound_window is not None and n > self._bound_window:
                raise CalcUnavailable(f"FACTOR_WINDOW_INVALID: calc 窗口 {n} > {self._bound_window}")
            key = "open" if field == "open" else field
            hist = [float(r.get(key) or 0) for r in self._bound_rows[-(n - 1):]] if n > 1 else []
            vals = hist + [float(self._bound_current.get(field) or 0)]
            if len(vals) < n:
                raise CalcUnavailable(f"序列不足: {len(vals)} < {n}（bound/{field}）")
            return vals
        rows = self._store._underlying if scope == "underlying" else self._store._own
        bar_ts = self._store.bar_ts
        if bar_ts is None:
            raise CalcUnavailable("bar_ts 未注入，无法做点时间裁剪")
        bar_date = _date_of(bar_ts)
        vals: list[float] = []
        key = "open" if field == "open" else field
        for row in rows:
            ts = row.get("ts")
            if ts is None or _date_of(ts) >= bar_date:   # 严格日界沿：当日未收盘不可见
                continue
            vals.append(float(row.get(key) or 0))
        if scope == "self":
            cur = self._current.get(field, 0)
            vals = vals[-(n - 1):] + [float(cur or 0)]
        else:
            vals = vals[-n:]
        if len(vals) < n:
            logger.warning("factor calc 序列不足 %d < %d（%s/%s tag=%s）",
                           len(vals), n, scope, field, self._tag())
            raise CalcUnavailable(f"序列不足: {len(vals)} < {n}（{scope}/{field}）")
        return vals

    def _norm_bar_ts(self):
        if self._store is None:
            return None
        try:
            return _to_datetime(self._store.bar_ts).isoformat()
        except (TypeError, ValueError):
            return None   # bar_ts 不可用 ⇒ 禁缓存，防跨 bar 串值

    def _cached(self, func: str, fields: tuple, scope: str, window: int, lag: int,
                compute: Callable[[], float]) -> float:
        key = None
        norm = self._norm_bar_ts()
        if norm is not None:
            key = (norm, func, fields, scope, window, lag)
            if key in self._cache:
                return self._cache[key]
        logger.info("factor calc func=%s fields=%s scope=%s window=%s lag=%s tag=%s",
                    func, fields, scope, window, lag, self._tag())
        value = compute()
        if key is not None:
            if len(self._cache) >= _CACHE_LIMIT:
                self._cache.clear()
            self._cache[key] = value
        return value

    def zscore(self, field: str, window: int, *, scope: str = "self") -> float:
        self._validate_field(scope, field)
        self._validate_window(window)

        def _compute():
            vals = self._series(field, scope, window)
            mean = sum(vals) / len(vals)
            var = sum((x - mean) ** 2 for x in vals) / len(vals)
            if var <= 0:
                logger.warning("factor calc zscore 方差为 0（tag=%s）", self._tag())
                raise CalcUnavailable("zscore: 常数序列，方差为 0")
            return (vals[-1] - mean) / (var ** 0.5)

        return self._cached("zscore", (field,), scope, window, 0, _compute)

    def rolling_corr(self, field_a: str, field_b: str, window: int, *, scope: str = "self") -> float:
        self._validate_field(scope, field_a, field_b)
        self._validate_window(window)

        def _compute():
            a = self._series(field_a, scope, window)
            b = self._series(field_b, scope, window)
            ma, mb = sum(a) / len(a), sum(b) / len(b)
            cov = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / len(a)
            va = sum((x - ma) ** 2 for x in a) / len(a)
            vb = sum((y - mb) ** 2 for y in b) / len(b)
            if va <= 0 or vb <= 0:
                logger.warning("factor calc rolling_corr 方差为 0（tag=%s）", self._tag())
                raise CalcUnavailable("rolling_corr: 常数序列，方差为 0")
            return cov / ((va * vb) ** 0.5)

        return self._cached("rolling_corr", (field_a, field_b), scope, window, 0, _compute)

    def rank_pct(self, field: str, window: int, *, scope: str = "self") -> float:
        self._validate_field(scope, field)
        self._validate_window(window)

        def _compute():
            vals = self._series(field, scope, window)
            cur = vals[-1]
            return sum(1 for v in vals if v <= cur) / len(vals)

        return self._cached("rank_pct", (field,), scope, window, 0, _compute)

    def pct_change(self, field: str, lag: int, *, scope: str = "self") -> float:
        self._validate_field(scope, field)
        self._validate_lag(lag)

        def _compute():
            vals = self._series(field, scope, lag + 1)
            prev = vals[-1 - lag]
            if prev == 0:
                logger.warning("factor calc pct_change 前值为 0（tag=%s）", self._tag())
                raise CalcUnavailable("pct_change: 前值为 0")
            return (vals[-1] - prev) / prev

        return self._cached("pct_change", (field,), scope, lag + 1, lag, _compute)
