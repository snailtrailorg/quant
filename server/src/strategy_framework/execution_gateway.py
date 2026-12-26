"""执行网关（层2）——批237：即时直通 / 延迟落 exec_intent。

统一发单咽喉仍在 Strategy.place_order；本模块只做「即时 vs 延迟」判定与意图持久化，
不直接下券商单，不引入第二风控/下单路径。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from src.data_platform import exec_intent as EI
from src.quant_common.markets import market_of_symbol
from src.strategy_framework.execution_policy import ExecutionPlan, resolve_execution_plan
from src.strategy_framework.tick_policy import is_tick_triggered_signal

if TYPE_CHECKING:
    from src.strategy_framework.strategy import Signal

logger = logging.getLogger("execution_gateway")


def aware_iso(ts: Any, tzinfo=None) -> str:
    """naive ts 按市场 tzinfo 解释（不按 UTC）；aware 转 UTC aware ISO。"""
    if ts is None or ts == "":
        return ""
    dt = ts
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return ""
    if not isinstance(dt, datetime):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tzinfo or timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ExecutionGateway:
    task_id: int
    strategy_id: str
    symbol: str
    market: str = ""
    execution_rules: dict = field(default_factory=dict)
    spec: Any = None
    source_default: str = "bar_1min"

    def __post_init__(self):
        if not self.market:
            self.market = market_of_symbol(self.symbol)
        if self.spec is None:
            from src.data_platform.specs import MarketSpec
            self.spec = MarketSpec.of(self.market)
        self.execution_rules = dict(self.execution_rules or {})

    def resolve_plan(self, source: str, knowledge_ts: str, *, tick_signal: bool = False) -> ExecutionPlan:
        return resolve_execution_plan(
            self.market, source, knowledge_ts,
            exec_timing=self.execution_rules.get("exec_timing", ""),
            exec_vwap_min=int(self.execution_rules.get("exec_vwap_min", 5) or 5),
            spec=self.spec, tick_signal=tick_signal)

    def submit(self, strategy, sig: Signal, *, price: float,
               source: str | None = None, event_ts: str | None = None,
               knowledge_ts: str | None = None,
               trigger_on: str | None = None, seq: int | None = None) -> int | None:
        """即时→同步 place_order；延迟→幂等落 exec_intent。返回 intent_id（即时为 None）。"""
        src = (source or getattr(sig, "origin_source", "")
               or getattr(strategy, "_exec_event_source", "") or self.source_default)
        kts = aware_iso(knowledge_ts or getattr(sig, "origin_knowledge_ts", "")
                        or getattr(strategy, "_exec_knowledge_ts", None),
                        self.spec.tzinfo() if self.spec else None)
        if not kts:
            kts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ets = aware_iso(event_ts or getattr(sig, "origin_event_ts", "")
                        or getattr(strategy, "_exec_event_ts", kts),
                        self.spec.tzinfo() if self.spec else None) or kts
        try:
            plan = self.resolve_plan(
                src, kts, tick_signal=is_tick_triggered_signal(getattr(strategy, "config", None)))
        except ValueError as e:
            logger.error("执行策略解析失败（fail-closed 拒单）task=%s %s %s source=%s kts=%s: %s",
                         self.task_id, self.symbol, sig.action.name, src, kts, e)
            return None
        if plan.policy == "immediate":
            strategy.execute_order_now(sig)
            return None
        action = sig.action.name
        if seq is None:
            fp = "|".join(str(x) for x in (
                getattr(sig, "reason", ""), getattr(sig, "price", 0),
                getattr(sig, "volume", 0), kts, ets, str(trigger_on or "")))
            seq = EI.next_seq(self.task_id, src, ets, action, fingerprint=fp)
        intent_key = EI.make_intent_key(self.task_id, src, ets, action, seq)
        rules = self.execution_rules
        # 仅代码显式传入 volume 才冻结数量；规则派生量（PERCENT/ALL_IN/SHARES 默认）
        # 在执行窗按当时账户口径重算，与批236 回测一致。
        explicit = bool(getattr(sig, "vol_explicit", False))
        row = {
            "intent_key": intent_key,
            "task_id": self.task_id,
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
            "market": self.market,
            "source": src,
            "knowledge_ts": kts,
            "event_ts": ets,
            "signal_ts": kts,
            "trigger_on": trigger_on,
            "seq": int(seq),
            "action": action,
            "volume_explicit": float(sig.volume) if explicit and sig.volume else None,
            "volume_type": rules.get("volume_type", "SHARES"),
            "volume": rules.get("volume", 100),
            "volume_pct": rules.get("volume_pct", 10),
            "planned_volume": None,
            "price_type": getattr(sig, "price_type", None) or rules.get("price_type", "LIMIT"),
            "order_validity": getattr(sig, "order_validity", None) or rules.get("order_validity", "DAY"),
            "reason": str(getattr(sig, "reason", "") or "")[:500],
            "exec_policy": plan.policy,
            "execute_after": plan.execute_after,
            "execute_by": plan.execute_by,
            "vwap_minutes": int(plan.vwap_minutes or 0),
            "status": "pending",
        }
        iid = EI.insert_intent(row)
        if iid is None:
            logger.info("exec_intent 幂等去重 task=%s key=%s", self.task_id, intent_key[:12])
        else:
            logger.info("EXEC_INTENT CREATE id=%s task=%s %s source=%s kts=%s "
                        "policy=%s execute_after=%s execute_by=%s",
                        iid, self.task_id, action, src, kts, plan.policy,
                        plan.execute_after, plan.execute_by)
        return iid
