"""EMT 插件清单（声明式；D32 §9.5 号段：TD 20..119，MD 账号预留号 1）。

批193（D32 P4）：声明 execution 但 exec_activation=declared——注册可见、端口可 pick，
但 SA4/td_exec 不激活（EMT SDK 外部 gate 未开，先做接口保架构完整，不真连）。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Manifest:
    id: str = "emt_emq"
    domain: str = "trade_interface"
    # 声明 execution（端口可 pick）；activation=declared 表示不激活常驻进程。
    port_caps: frozenset[str] = frozenset({"execution"})
    exec_activation: str = "declared"
    markets: tuple[str, ...] = ("astock",)
    event_sources: tuple[str, ...] = ("bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h", "bar_daily", "tick_orderbook", "tick_trade")
    data_kinds: tuple[str, ...] = ("hist_quote", "rt_quote")
    transport: str = "emt"
    # 连接窗复用 A 股（system:xtp_session）——与 XTP 双 provider 共用（知情接受）。
    session_policy: dict = field(default_factory=lambda: {"mode": "window", "window_ref": "system:xtp_session"})
    terminal_domains: dict = field(default_factory=lambda: {"td": (20, 119), "md": (1, 1)})
