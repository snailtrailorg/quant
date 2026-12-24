"""执行策略声明层（批235 / 方案 §2.3）：纯函数解析 ExecutionPlan，无业务写库/无调度副作用。

市场差异只从 MarketSpec 声明读取（tz/calendar/sessions/deferred_exec_policy/default_vwap_minutes），
本模块不按市场名分支；回测/paper/live 后续批共用同一解析入口。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.data_platform.specs import MarketSpec
from src.quant_common.event_sources import is_tick_source, normalize_source
from src.strategy_framework.tick_policy import uses_tick

EXEC_TIMINGS: tuple[str, ...] = ("immediate", "next_open", "next_vwap")
AUTO: str = ""
NO_SESSION_ERROR: str = "EXEC_POLICY_NO_SESSION"
INVALID_ERROR: str = "EXEC_POLICY_INVALID"
UNSUPPORTED_ERROR: str = "EXEC_POLICY_UNSUPPORTED"

__all__ = [
    "EXEC_TIMINGS", "AUTO", "NO_SESSION_ERROR", "INVALID_ERROR", "UNSUPPORTED_ERROR",
    "ExecPolicy", "ExecutionPlan", "normalize_exec_timing", "normalize_exec_vwap_min",
    "is_tick_source", "uses_tick", "resolve_execution_plan",
]


@dataclass(frozen=True)
class ExecPolicy:
    mode: str
    vwap_minutes: int


@dataclass(frozen=True)
class ExecutionPlan:
    policy: str
    knowledge_ts: str
    execute_after: str
    execute_by: str
    sessions: list[tuple[str, str]]
    vwap_minutes: int
    price_basis: str
    slices: int


def normalize_exec_timing(raw) -> str:
    """配置持久化值：''/auto/None → ''（auto）；三枚举合法；其余 EXEC_POLICY_INVALID。"""
    if raw is None:
        return AUTO
    s = str(raw).strip()
    if s == "" or s.lower() == "auto":
        return AUTO
    if s in EXEC_TIMINGS:
        return s
    raise ValueError(f"{INVALID_ERROR}: exec_timing 仅支持 auto/{'/'.join(EXEC_TIMINGS)}，收到 {raw!r}")


def normalize_exec_vwap_min(raw) -> int:
    """配置持久化值恒在 1..60（默认 5），与 exec_timing 无关；非整数/越界 → EXEC_POLICY_INVALID。"""
    if raw is None or raw == "":
        return 5
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{INVALID_ERROR}: exec_vwap_min 必须是 1..60 的整数，收到 {raw!r}")
    if isinstance(raw, float) and not raw.is_integer():
        raise ValueError(f"{INVALID_ERROR}: exec_vwap_min 必须是 1..60 的整数，收到 {raw!r}")
    n = int(raw)
    if not 1 <= n <= 60:
        raise ValueError(f"{INVALID_ERROR}: exec_vwap_min 必须在 1..60，收到 {raw!r}")
    return n


def _iso(ts) -> str:
    return ts.isoformat(timespec="seconds") if hasattr(ts, "isoformat") else str(ts)


def resolve_execution_plan(
    market: str,
    source: str,
    knowledge_ts: str,
    *,
    exec_timing: str = "",
    exec_vwap_min: int | None = None,
    spec: MarketSpec | None = None,
) -> ExecutionPlan:
    """按市场声明与策略覆写解析统一 ExecutionPlan。

    - auto：knowledge_ts 处于连续竞价可成交时段 → immediate（同 bar/tick 即时，execute_after=knowledge_ts）；
      否则用 MarketSpec.deferred_exec_policy（astock=next_vwap/N=5，crypto=immediate）。
    - 显式 immediate：开市同上；闭市归一为 next_open（绝不以收盘价成交）。
    - 延迟策略窗口起点严格晚于 knowledge_ts；无法确定窗口 → EXEC_POLICY_NO_SESSION（fail-closed）。
    """
    timing = normalize_exec_timing(exec_timing)
    try:
        normalize_source(str(source or ""))
    except ValueError as e:
        raise ValueError(f"{INVALID_ERROR}: {e}") from e
    m = spec if spec is not None else MarketSpec.of(market)
    n = normalize_exec_vwap_min(
        exec_vwap_min if exec_vwap_min is not None else (m.default_exec_vwap_minutes() or 5))
    kts = _iso(knowledge_ts)
    executable_now = m.is_executable_at(knowledge_ts)

    if timing == AUTO:
        timing = "immediate" if executable_now else str(m.deferred_exec_policy or "immediate")
    if timing == "immediate" and not executable_now:
        timing = "next_open"

    if timing == "immediate":
        return ExecutionPlan(
            policy="immediate", knowledge_ts=kts, execute_after=kts, execute_by=kts,
            sessions=[(kts, kts)], vwap_minutes=0, price_basis="current", slices=1,
        )

    if timing == "next_open":
        win = m.next_open_window(knowledge_ts)
        if not win:
            raise ValueError(f"{NO_SESSION_ERROR}: {market} 无法确定 next_open 窗口")
        return ExecutionPlan(
            policy="next_open", knowledge_ts=kts, execute_after=win[0], execute_by=win[1],
            sessions=[win], vwap_minutes=0, price_basis="open", slices=1,
        )

    # next_vwap
    sessions = m.next_session_windows(knowledge_ts, n)
    if not sessions:
        raise ValueError(f"{NO_SESSION_ERROR}: {market} 无法确定 next_vwap 窗口")
    return ExecutionPlan(
        policy="next_vwap", knowledge_ts=kts,
        execute_after=sessions[0][0], execute_by=sessions[-1][1],
        sessions=sessions, vwap_minutes=n, price_basis="vwap", slices=n,
    )
