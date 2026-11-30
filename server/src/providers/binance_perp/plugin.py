'"""加密永续（"+id_+"）插件入口（D32 P5）：build(td)->CryptoExecutionPort（declared 不激活）。"""'
from __future__ import annotations

from typing import Any, Callable

from src.registry import UnsupportedCapability

from .manifest import Manifest


class Plugin:
    manifest = Manifest()

    def build(self, account: Any, role: str, slot: Any, *,
              event_engine: Any = None, guard_factory: Callable | None = None,
              setting: dict | None = None, order_prefix: str | None = None) -> Any:
        if role != 'td':
            raise UnsupportedCapability(f'binance_perp 仅支持 role=td（MD 走 market_bridge）')
        from src.strategy_framework.adapters import CryptoPerpAdapter
        from src.providers.crypto_common import CryptoExecutionPort
        adapter = CryptoPerpAdapter(gateway=None)
        if event_engine is not None:
            adapter._event_engine = event_engine
        return CryptoExecutionPort(adapter, guard_factory)
