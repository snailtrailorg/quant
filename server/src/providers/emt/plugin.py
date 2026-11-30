'''EMT 插件入口（D32 P4）：role 视图构建。导入期零 vnpy/emt SDK——惰导入留 build 内。'''
from __future__ import annotations

from typing import Any, Callable

from src.registry import UnsupportedCapability

from .manifest import Manifest


class EmtPlugin:
    manifest = Manifest()

    def build(self, account: Any, role: str, slot: Any, *,
              event_engine: Any = None, guard_factory: Callable | None = None,
              setting: dict | None = None, order_prefix: str | None = None) -> Any:
        '''role=td -> ExecutionPort(EmtExecutionPort 包装 EmtAdapter)；MD 走 market_bridge（已端口化）。'''
        if role == 'td':
            if event_engine is None:
                raise ValueError('EmtPlugin.build(td) 需要 event_engine')
            from src.strategy_framework.adapters import EmtAdapter
            _tid = int(getattr(slot, 'terminal_id', getattr(slot, 'tid', 1)))
            tcid = (_tid - 1) % 100 + 20
            _prefix = order_prefix if order_prefix is not None else getattr(slot, 'order_prefix', '')
            adapter = EmtAdapter(event_engine=event_engine, order_prefix=_prefix, td_client_id=tcid)
            if setting is not None:
                if getattr(slot, 'window_open', False):
                    adapter.connect(setting)
                else:
                    adapter.remember_login(setting)
            from .td import EmtExecutionPort
            return EmtExecutionPort(adapter, guard_factory)
        raise UnsupportedCapability(f'EMT 暂不支持 role={role!r}（MD 走 market_bridge）')
