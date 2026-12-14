"""标的级写互斥围栏（数据同步 V2 六铁律之⑤：互斥按主键粒度，层3）。

设计真源：`flow/方案/数据同步统一作业契约V2-设计层重构-20261213.md` §1/§7。

## V2-2 收敛（纠正 V2-1 的 key 定义错误）
V2-1 把 fence 定为 (table,symbol)、key=`write:{table}:{symbol}`——与现有标的锁
`SyncLock(symbol:{sid}:{code})` **异键**；若叠加会形成"异键双锁不互斥"（D5 根因之一），
且锁序无全局约束会死锁。V2-2 改为**收敛真源**：
- key = `symbol:{sync_id}:{symbol}`（SyncLock 拼成 `sync:lock:symbol:{sid}:{code}`），
  **与 submit.py 重入守卫完全同键**——替换（非叠加）sync_symbol/backfill_symbol/lazy
  三处散落的 SyncLock 构造，使标的级写互斥只有一个真源。
- D5 的另一根因（DO NOTHING/覆盖混写）已由全仓统一 save_bars_overwrite 消除。

## 语义（non-blocking try-lock + fail-closed）
- enabled=False（测试/迁移期）：no-op yield，零锁。
- enabled=True：acquire，**抢到才 yield**；抢不到抛 WriteFenceBusy（绝不静默放行）。
- 退出（含异常）释放；沿用全仓非阻塞锁惯例，不引入阻塞自旋新原语。

用法：
    try:
        with write_fence(sync_id, ts_code, enabled=True):
            return _sync_symbol_locked(...)
    except WriteFenceBusy:
        return {"status": "skipped", "reason": "该标的正在同步/回补"}
"""
from __future__ import annotations

from contextlib import contextmanager

from .sync_lock import SyncLock


class WriteFenceBusy(RuntimeError):
    """标的已被其他 writer 持有——fail-closed，拒绝裸写。"""


@contextmanager
def write_fence(sync_id: str, symbol: str, *, enabled: bool = False):
    """标的级写围栏，key=`symbol:{sync_id}:{symbol}`（与重入守卫同键）。

    enabled=True 抢不到锁抛 WriteFenceBusy（fail-closed），抢到才 yield，退出必释放。
    """
    if not enabled:
        yield
        return
    # 形态归一（P1-2）：调用方可能传 TS(600000.SH) 或 VT(600000.XSHG)——
    # to_vt_symbol 幂等，统一到内部 canonical，确保同标的不同形态落同一把锁。
    from src.data_platform.schema import to_vt_symbol
    canon = to_vt_symbol(symbol)
    lock = SyncLock(f"symbol:{sync_id}:{canon}")
    lock.acquire()
    if not lock.acquired:
        raise WriteFenceBusy(f"标的写围栏被占用: symbol:{sync_id}:{canon}")
    try:
        yield
    finally:
        lock.release()
