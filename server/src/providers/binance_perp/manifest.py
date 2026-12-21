'"""加密永续（"+id_+"）插件清单（D32 P5；declared 不激活、不真连）。"""'
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Manifest:
    id: str = 'binance_perp'
    domain: str = 'trade_interface'
    port_caps: frozenset[str] = frozenset({'execution'})
    exec_activation: str = 'declared'   # 加密 API 外部 gate 未开：注册可见、不激活
    markets: tuple[str, ...] = ('crypto',)
    event_sources: tuple[str, ...] = ("bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h", "bar_daily", "tick_orderbook", "tick_trade")
    session_policy: dict = field(default_factory=lambda: {'mode': 'always'})
    terminal_domains: dict = field(default_factory=lambda: {'md': (1, 1)})
