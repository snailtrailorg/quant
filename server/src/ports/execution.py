"""D32 端口 · 执行（batch 172a）。

端口只描述能力，不描述连接装配——装配在 `ProviderPlugin.build(account, role, slot)`。

与现行 `ExecutionAdapter` 的对应关系：语义对应、签名不等价（P3 增设适配层）。
"""

from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from ..quant_common.domain import AccountState, Order, OrderReceipt, OrderState, Position, Trade


class AccountSnapshotCapability:
    """账户快照能力唯一派生源（批249）：由模式声明 paper_mode 派生，不独立声明。

    paper 任务不建券商网关、持仓/资金真源=paper_trade_log，故不写
    account_snapshot/position_snapshot；真实适配器即使断线返回空仍须按 SB1 告警。
    所有进入 trading.snapshot_cycle 的适配器形状共同混入本类（ExecutionAdapter、
    providers/xtp/td.py:_LegacyCompat），装配期 fail-fast 校验。
    """

    @property
    def supports_account_snapshot(self) -> bool:
        return not self.paper_mode


@runtime_checkable
class ExecutionPort(Protocol):
    # ── 生命周期 ──────────────────────────────────────────────
    def connect(self) -> None: ...
    def close(self) -> None: ...
    @property
    def connected(self) -> bool: ...

    # ── 交易 ──────────────────────────────────────────────────
    def send(self, order: Order) -> OrderReceipt: ...
    def cancel(self, client_order_id: str) -> None: ...

    # ── 推送（主路径；查询只作对账/恢复） ─────────────────────
    def subscribe_order(self, cb: Callable[[OrderState], None]) -> None: ...
    def subscribe_trade(self, cb: Callable[[Trade], None]) -> None: ...

    # ── 查询（同步返回；插件内部完成异步→同步） ───────────────
    def query_positions(self) -> list[Position]: ...
    def query_account(self) -> AccountState | None: ...
    def query_orders(self) -> list[OrderState]: ...
    def query_trades(self) -> list[Trade]: ...

    def resolve_vt_order_id(self, client_order_id: str) -> str | None: ...
