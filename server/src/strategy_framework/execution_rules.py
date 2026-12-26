"""执行规则（任务级）：执行时点 / 数量方式 / 价格类型 / 有效期。

单一校验、市场默认与成交量换算实现——web_api / scheduler / strategy_runner / backtest 共用，
不再从 strategy_config.params 读取。任务创建时固化，回归/实盘测试/实盘同一口径。
"""
from __future__ import annotations

import logging
import math

from src.quant_common.markets import market_of_symbol
from src.strategy_framework.execution_policy import (
    EXEC_TIMINGS, normalize_exec_timing, normalize_exec_vwap_min,
)

logger = logging.getLogger(__name__)

ALLOWED_VOLUME_TYPES = ("SHARES", "PERCENT", "ALL_IN")
ALLOWED_PRICE_TYPES = ("LIMIT", "MARKET")
ALLOWED_ORDER_VALIDITY = ("DAY", "GTC")
ALLOWED_EXEC_TIMINGS = ("",) + EXEC_TIMINGS

_DEFAULT_ASTOCK = {
    "exec_timing": "", "exec_vwap_min": 5,
    "volume_type": "SHARES", "volume": 100, "volume_pct": 10,
    "price_type": "LIMIT", "order_validity": "DAY",
}
_DEFAULT_CRYPTO = {
    "exec_timing": "", "exec_vwap_min": 5,
    "volume_type": "PERCENT", "volume": 100, "volume_pct": 10,
    "price_type": "LIMIT", "order_validity": "GTC",
}
_FIELDS = ("exec_timing", "exec_vwap_min", "volume_type", "volume", "volume_pct",
           "price_type", "order_validity")


def _num(v, name, *, positive=True, allow_zero=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} 必须是数字")
    f = float(v)
    if not math.isfinite(f):
        raise ValueError(f"{name} 必须是有限数字")
    if positive and not (f > 0):
        raise ValueError(f"{name} 必须大于 0")
    if allow_zero is False and positive and f <= 0:
        raise ValueError(f"{name} 必须大于 0")
    return v


def normalize_execution_rules(raw, *, defaults=None, strict=True):
    """规整并校验执行规则，返回只含 7 个标准键的 dict（所有分支恒 7 键）。

    strict=True：非法值抛 ValueError（API 写路径用）；strict=False：非法回退默认值（读旧数据用）。
    """
    base = dict(defaults or _DEFAULT_ASTOCK)
    out = {k: base.get(k) for k in _FIELDS}
    if isinstance(raw, dict):
        for k in _FIELDS:
            if raw.get(k) is not None:
                out[k] = raw.get(k)
    elif raw not in (None, "") and strict:
        raise ValueError("execution_rules 必须是对象")
    try:
        out["exec_timing"] = normalize_exec_timing(out.get("exec_timing"))
        out["exec_vwap_min"] = normalize_exec_vwap_min(out.get("exec_vwap_min"))
        if out.get("volume_type") not in ALLOWED_VOLUME_TYPES:
            raise ValueError(f"volume_type 仅支持 {'/'.join(ALLOWED_VOLUME_TYPES)}")
        out["volume"] = _num(out.get("volume"), "volume")
        out["volume_pct"] = _num(out.get("volume_pct"), "volume_pct")
        if float(out["volume_pct"]) > 100:
            raise ValueError("volume_pct 不能超过 100")
        if out.get("price_type") not in ALLOWED_PRICE_TYPES:
            raise ValueError(f"price_type 仅支持 {'/'.join(ALLOWED_PRICE_TYPES)}")
        if out.get("order_validity") not in ALLOWED_ORDER_VALIDITY:
            raise ValueError(f"order_validity 仅支持 {'/'.join(ALLOWED_ORDER_VALIDITY)}")
    except ValueError:
        if strict:
            raise
        logger.warning("执行规则非法，回退默认值: %r", raw)
        out = dict(_DEFAULT_ASTOCK)
    # 输出规整数值（volume 允许小数——crypto 可拆量）
    out["volume"] = int(out["volume"]) if float(out["volume"]).is_integer() else float(out["volume"])
    out["volume_pct"] = float(out["volume_pct"])
    return out


def default_execution_rules(symbol=None):
    """按市场返回默认执行规则（A股/ETF/转债=SHARES 100 LIMIT DAY；加密=PERCENT 10 LIMIT GTC）。"""
    sym = ""
    if isinstance(symbol, (list, tuple)):
        sym = next((str(s) for s in symbol if s), "")
    else:
        sym = str(symbol or "")
    market = market_of_symbol(sym) if sym else "astock"
    base = _DEFAULT_CRYPTO if market == "crypto" else _DEFAULT_ASTOCK
    return normalize_execution_rules(base)


def default_execution_rules_for_symbols(symbols):
    """多标的回测默认：全为加密→加密默认；否则按 A 股默认（混合时取首个非空标的）。"""
    syms = [str(s) for s in (symbols or []) if s]
    if syms and all(market_of_symbol(s) == "crypto" for s in syms):
        return default_execution_rules(syms[0])
    return default_execution_rules(syms[0] if syms else None)


def _strategy_exec_cfg(strategy_cfg) -> dict:
    if isinstance(strategy_cfg, dict):
        cfg = strategy_cfg
    else:
        cfg = {k: getattr(strategy_cfg, k, None)
               for k in ("exec_timing", "exec_vwap_min")}
    out: dict = {}
    if cfg.get("exec_timing") is not None:
        out["exec_timing"] = cfg.get("exec_timing")
    if cfg.get("exec_vwap_min") is not None:
        out["exec_vwap_min"] = cfg.get("exec_vwap_min")
    return out


def effective_execution_rules(raw, *, strategy_cfg=None, symbol=None, defaults=None) -> dict:
    """逐键叠加：市场默认 < 策略配置 < 请求中显式出现的键（杜绝 5 键请求吞掉策略覆写）。"""
    if raw not in (None, "") and not isinstance(raw, dict):
        raise ValueError("execution_rules 必须是对象")
    base = normalize_execution_rules(defaults if defaults is not None else default_execution_rules(symbol))
    base.update(_strategy_exec_cfg(strategy_cfg))
    base = normalize_execution_rules(base)
    explicit = {k: v for k, v in (raw or {}).items() if k in _FIELDS and v is not None} \
        if isinstance(raw, dict) else {}
    return normalize_execution_rules(explicit, defaults=base)


def legacy_execution_rules(params):
    """从旧 strategy_config.params（或快照 params）读旧执行规则；缺省 7 键。"""
    params = params if isinstance(params, dict) else {}
    raw = {k: params.get(k) for k in _FIELDS if params.get(k) is not None}
    if not raw:
        return dict(_DEFAULT_ASTOCK)
    return normalize_execution_rules(raw, defaults=_DEFAULT_ASTOCK, strict=False)


def resolve_volume_from_rules(rules, action, price, cash, held, is_crypto=False, lot_size: int = 100):
    """执行规则 → 下单数量（live Strategy 与 BacktestEngine 唯一同口径实现）。

    action: "BUY"/"SELL" 或带 name 的对象；
    cash: 可用资金；held: 可卖持仓；is_crypto: 无 A 股整百约束（浮点数量）。
    """
    act = getattr(action, "name", action)
    is_sell = str(act).upper() == "SELL"
    lot = max(1, int(lot_size or 100))
    r = normalize_execution_rules(rules, strict=False)
    vt = r["volume_type"]
    if vt == "SHARES":
        return float(r["volume"])
    try:
        pct = float(r["volume_pct"]) / 100.0
        if is_sell:
            if held <= 0:
                return 0
            if vt == "ALL_IN":
                return held
            if is_crypto:
                return max(0.0, held * pct)
            return max(0, int(held * pct / lot) * lot)
        if price <= 0:
            return 0
        if vt == "ALL_IN":
            base = cash
        else:
            base = cash * pct
        if is_crypto:
            return max(0.0, base / price)
        return max(0, int(base / price / lot) * lot)
    except Exception:
        raise
