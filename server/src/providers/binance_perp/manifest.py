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
    session_policy: dict = field(default_factory=lambda: {'mode': 'always'})
    terminal_domains: dict = field(default_factory=lambda: {'md': (1, 1)})
