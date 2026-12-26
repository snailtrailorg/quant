"""tick 策略边界判定（批240 信号触发源与执行参考源分离）。

信号触发源（何时产生信号）与执行参考源（用什么行情成交/择时）是两个正交概念：
- 日线/分钟 bar 触发的信号即便订阅 tick 做盘口择时或限价保护，依然可在收盘后延迟到
  T+1 窗口执行，且允许回测（用分钟窗口基准近似）与 live（受三级开关与风控链约束）；
- 纯 tick 触发信号不允许隔夜延迟执行，实盘需历史 tick 回放；
- 信号计算依赖 tick 因子/tick needs/on_tick 的策略无历史 tick 回放，禁止回测。
"""
from __future__ import annotations

import ast
import json

from src.quant_common.event_sources import (
    EVENT_SOURCES, TICK_SOURCES, normalize_source,
)


def _get(config, key, default=None):
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def _decode(raw, default):
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return default
    return raw


def strategy_sources(config) -> set[str]:
    """从 factors[].source / trigger_on / Python needs / subscribes_tick 推导事件源集合。"""
    out: set[str] = set()
    factors = _decode(_get(config, "factors", []), [])
    for fc in factors or []:
        if not isinstance(fc, dict):
            continue
        src = fc.get("source")
        if src:
            try:
                tok = normalize_source(str(src))
            except ValueError:
                continue
            if tok in EVENT_SOURCES:
                out.add(tok)
    trigger = _get(config, "trigger_on", None)
    if isinstance(trigger, str) and trigger.strip() and trigger.strip() != "any":
        try:
            tok = normalize_source(trigger.strip())
            if tok in EVENT_SOURCES:
                out.add(tok)
        except ValueError:
            pass
    params = _decode(_get(config, "params", {}) or {}, {})
    needs = params.get("needs") if isinstance(params, dict) else None
    if isinstance(needs, dict):
        for k in needs:
            try:
                tok = normalize_source(str(k))
            except ValueError:
                continue
            if tok in EVENT_SOURCES:
                out.add(tok)
    if _get(config, "subscribes_tick", False):
        out.add("tick_orderbook")
    return out


def uses_tick(config) -> bool:
    """广义事件源并集判据（存量兼容入口；三端门禁改用下面两个专一判据）。"""
    return bool(strategy_sources(config) & set(TICK_SOURCES))


def _explicit_trigger(config) -> tuple[bool, str]:
    """返回 (has_explicit_trigger, normalized_token)；非法 token 保守视为已显式声明 tick。"""
    trigger = _get(config, "trigger_on", None)
    if isinstance(trigger, str) and trigger.strip() and trigger.strip() != "any":
        try:
            return True, normalize_source(trigger.strip())
        except ValueError:
            return True, "tick_orderbook"
    return False, ""


def _is_python(config) -> bool:
    return str(_get(config, "type", "") or "").strip().lower() == "python"


def _python_on_tick_emits_signal(config) -> bool:
    """Python 策略订阅 tick 时，on_tick 是否可产交易信号；无代码/语法错保守判 True。

    仅读 tick 作执行参考（如 `return ctx.hold()`）不算 tick 触发信号，
    从而支持「bar 产信号 + tick 执行参考」放开延迟/回测/live（裁定③）。
    """
    params = _decode(_get(config, "params", {}) or {}, {})
    code = params.get("python_code", "") if isinstance(params, dict) else ""
    if not isinstance(code, str) or not code.strip():
        return True
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return True
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef) and n.name == "on_tick"), None)
    if fn is None:
        return False
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr in ("buy", "sell", "order", "place_order", "emit_signal"):
                return True
        if isinstance(n, ast.Return) and n.value is not None:
            v = n.value
            is_hold = (isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute)
                       and v.func.attr == "hold")
            if not is_hold:
                return True
    return False


def _python_has_on_tick(config) -> bool:
    """Python 策略订阅 tick 时是否定义 on_tick（兼容旧调用）。"""
    params = _decode(_get(config, "params", {}) or {}, {})
    code = params.get("python_code", "") if isinstance(params, dict) else ""
    if not isinstance(code, str) or not code.strip():
        return True
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return True
    return any(isinstance(n, ast.FunctionDef) and n.name == "on_tick"
               for n in ast.walk(tree))


def _python_needs_tick(config) -> bool:
    params = _decode(_get(config, "params", {}) or {}, {})
    needs = params.get("needs") if isinstance(params, dict) else None
    if not isinstance(needs, dict):
        return False
    for k in needs:
        try:
            if normalize_source(str(k)) in TICK_SOURCES:
                return True
        except ValueError:
            continue
    return False


def _drive_freq_is_tick(config) -> bool:
    df = str(_get(config, "drive_freq", "") or "").strip()
    if not df:
        return False
    try:
        return normalize_source(df) in TICK_SOURCES
    except ValueError:
        return False


def is_tick_triggered_signal(config) -> bool:
    """信号是否由 tick 事件触发（决定延迟执行与 live 准入）。"""
    if (_is_python(config) and bool(_get(config, "subscribes_tick", False))
            and (_python_on_tick_emits_signal(config) or _python_needs_tick(config))):
        return True
    explicit, tok = _explicit_trigger(config)
    if explicit:
        # 显式触发源胜出：日线/分钟触发时，即使因子/needs 引用 tick，信号也在 bar 时刻确定
        return tok in TICK_SOURCES
    return _drive_freq_is_tick(config)


def uses_tick_factor_for_signal(config) -> bool:
    """信号计算是否依赖 tick 数据（决定回测准入）。"""
    explicit, tok = _explicit_trigger(config)
    if explicit and tok in TICK_SOURCES:
        return True
    if _is_python(config) and bool(_get(config, "subscribes_tick", False)) and _python_on_tick_emits_signal(config):
        return True
    factors = _decode(_get(config, "factors", []), [])
    for fc in factors or []:
        if isinstance(fc, dict) and fc.get("source"):
            try:
                if normalize_source(str(fc["source"])) in TICK_SOURCES:
                    return True
            except ValueError:
                continue
    params = _decode(_get(config, "params", {}) or {}, {})
    needs = params.get("needs") if isinstance(params, dict) else None
    if isinstance(needs, dict):
        for k in needs:
            try:
                if normalize_source(str(k)) in TICK_SOURCES:
                    return True
            except ValueError:
                continue
    if _drive_freq_is_tick(config):
        return True
    if _is_python(config) and bool(_get(config, "subscribes_tick", False)):
        return _python_on_tick_emits_signal(config)
    return False


def assert_backtest_allowed(config) -> None:
    if uses_tick_factor_for_signal(config):
        raise ValueError("TICK_NOT_BACKTESTABLE: 信号依赖 tick 因子或 tick 触发，禁止回测（无历史 tick 回放）")


def assert_live_allowed(config, task_mode: str) -> None:
    mode = str(task_mode or "").lower()
    if mode == "live" and is_tick_triggered_signal(config):
        raise ValueError(
            "TICK_LIVE_REQUIRES_HISTORICAL_REPLAY: 由 tick 触发信号的策略仅支持 paper，实盘需历史 tick 回放")
