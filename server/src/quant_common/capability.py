'''A03/D32 能力声明（纯类型，层 0；批195 P7 产出①）。

仅类型骨架：`CapabilityDecl` 描述 (kind, scope, sub_kinds)；`PullCapability`/`StreamCapability`
为端口结构契约（Protocol）。**不 import registry、无运行逻辑**——@adapter 落地归
`data_platform/`（能 import registry 的层），避免 quant_common→registry 层倒置。
真实消费者出现（A03 DataBus）前，本模块只作契约骨架，不接线。
'''
from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Protocol, runtime_checkable


@dataclass(frozen=True)
class CapabilityDecl:
    '''能力声明：kind=DataKind；scope=市场/范围；sub_kinds=同族子类（可空）。'''

    kind: str
    scope: str = ''
    sub_kinds: tuple[str, ...] = ()


@runtime_checkable
class PullCapability(Protocol):
    kind: ClassVar[str]

    def fetch(self, req, acct) -> object:
        ...


@runtime_checkable
class StreamCapability(Protocol):
    kind: ClassVar[str]

    def subscribe(self, sub, sink, acct) -> object:
        ...
