"""写围栏（数据同步 V2 六铁律之⑤：互斥按主键粒度，层3）。

设计真源：`flow/方案/数据同步统一作业契约V2-设计层重构-20261213.md` §1/§7。
V2 前史：D5 污染根因是 DO NOTHING/覆盖两种写口径混写同一 bar 主键（db.py:185/212），
叠加 dataset 持 sid 锁、lazy 持 symbol 锁异键不互斥。本模块提供 (table,symbol)
短临界区写围栏；写口径统一为 save_bars_overwrite 由 V2-2 在 31 处调用点收编。

V2-1 只建围栏本身，enabled=False（默认）no-op——零生产调用点、零行为切换。
锁序（V2-2 落地）：调用方先 acquire 本 fence（write:{table}:{symbol}），再 acquire
symbol 业务锁；全局锁序 fence→symbol，避免与 sid/作业锁互锁。
"""
from __future__ import annotations

from contextlib import contextmanager

from .sync_lock import SyncLock


class WriteFenceBusy(RuntimeError):
    """(table,symbol) 已被其他 writer 持有——fail-closed，拒绝裸写。"""


@contextmanager
def write_fence(table: str, symbol: str, *, enabled: bool = False):
    """(table,symbol) 短临界区写围栏（non-blocking try-lock + fail-closed）。

    enabled=False（默认）：no-op yield，零锁、零行为变化。
    enabled=True：acquire 分布式锁，**只有抢到锁才 yield**；抢不到抛 WriteFenceBusy
    （绝不静默放行——否则两 writer 同 (table,symbol) 裸写，D5 污染根因复现）。
    退出（含异常）释放。沿用全仓非阻塞锁惯例（send/sync/pool lock 皆 `if not acquired`），
    不引入阻塞自旋锁新原语；重试策略由调用方（V2-2）决定。

    用法（V2-2）：
        with write_fence("bar_1D", "600000.XSHG", enabled=True):
            save_bars_overwrite(...)
    """
    if not enabled:
        yield
        return
    lock = SyncLock(f"write:{table}:{symbol}")
    lock.acquire()
    if not lock.acquired:
        raise WriteFenceBusy(f"写围栏被占用: write:{table}:{symbol}")
    try:
        yield
    finally:
        lock.release()
