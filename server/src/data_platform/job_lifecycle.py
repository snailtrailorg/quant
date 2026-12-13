"""同步作业生命周期真源（层1，纯函数/键构造，零 IO）。

统一作业 `sync:job:{job_id}` 的状态机：

    queued ──worker 领取──> running ──终态──> success / skipped / error / cancelled
      │                        │
      └─超时未领取→ stale      └─存活锁消失→ stale（观测态，非存储态）

设计铁律（双盲审 E2E 2026-12-13 两 bug 的根治）：
1. **queued ≠ running**：M0 入队只写 queued；M2 真正领取才转 running。
   旧实现入队即写 running + 猜测的 data 锁键 → worker 未领取时被 stale 误判。
2. **存活探针与数据互斥锁解耦**：running 的存活看 `sync:lock:job:{job_id}`
   （M2 全程持有的独立心跳锁），不看任务碰巧持有的 sid/symbol 数据锁——
   auto 策略走逐标的时根本不持 sid 锁，旧实现据此判活恒 stale。
3. **取消即终态**：cancel 写 cancelled；M2 不再用 running 覆盖终态。
   re-entry 守卫据此立刻放行，不再等到 TTL。

本模块只放键构造 + 纯判定，供层3 M0/M2、层4 M1 共用（单一决策源，防漂移）。
"""
from __future__ import annotations

from datetime import datetime, timezone

QUEUED = "queued"
RUNNING = "running"
SUCCESS = "success"
SKIPPED = "skipped"
ERROR = "error"
CANCELLED = "cancelled"
STALE = "stale"

TERMINAL = frozenset({SUCCESS, SKIPPED, ERROR, CANCELLED})
ACTIVE = frozenset({QUEUED, RUNNING})

# queued 超过此时长仍未被 worker 领取 → 视为丢弃（stale），允许同 sid 重新提交
QUEUED_TTL_S = 120


def job_key(job_id: str) -> str:
    return f"sync:job:{job_id}"


def latest_key(sid: str) -> str:
    return f"sync:job:latest:{sid}"


def checkpoint_key(sid: str) -> str:
    return f"sync:checkpoint:{sid}"


def live_lock_key(job_id: str) -> str:
    """存活探针键——与 SyncLock(f"job:{job_id}") 的 key 完全一致。"""
    return f"sync:lock:job:{job_id}"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_terminal(status: str | None) -> bool:
    return status in TERMINAL


def queued_age_s(queued_at: str | None) -> float | None:
    """queued_at 距今秒数；坏值/缺失返回 None（不判超时，安全侧）。"""
    if not queued_at:
        return None
    try:
        t = datetime.fromisoformat(str(queued_at))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds()
    except (ValueError, TypeError):
        return None


def effective_status(status: str | None, live_exists: bool,
                     age_s: float | None) -> str:
    """存储态 + 存活信号 → 对外状态（单一决策源）。

    - running 但存活锁消失 → stale（任务被杀/进程重启）
    - queued 超过 QUEUED_TTL_S 未被领取 → stale（排队丢弃）
    - 其余原样返回（含 terminal）
    """
    if status == RUNNING and not live_exists:
        return STALE
    if status == QUEUED and age_s is not None and age_s > QUEUED_TTL_S:
        return STALE
    return status or "idle"


def should_block_submit(status: str | None, live_exists: bool,
                        age_s: float | None) -> bool:
    """M0 重入判定：最新作业仍有效占据 sid 则拒绝（409）。

    effective_status 归一后仍属 ACTIVE（queued/running）才阻塞；
    terminal 或 stale 一律放行——根治「取消后永久 409」。
    """
    return effective_status(status, live_exists, age_s) in ACTIVE
