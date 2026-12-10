"""缺口修复回调注册表（层1 端口）——分层反转的枢纽（数据同步统一规划 §10.1）。

为什么需要：lazy read-repair 的触发点在 `db.get_bars` / `get_kline_records`（层1），
而修复实现在 `engine`（层3 data_sync）。按分层铁律（tests/test_layering.py：
data_platform=1 / data_sync=3，无 (1,3) 反向豁免），层1 **禁止 import 层3**
（lazy import 也计入）。故反转依赖：
  - 本模块（层1）定义回调槽（默认 no-op，零依赖）；
  - data_sync（层3）在启动时把"检测+修复"实现注册进来（组合根）；
  - db 读路径只调本层端口，未注册 = no-op（零行为变化、零上层 import）。

与 `to_source_symbol` / `iface_store.bump` 同款注册机制——端口在下游、实现在上游注入。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import date

logger = logging.getLogger("data_platform.repair_registry")

# 回调签名：
#   on_bars_read(sync_id, symbol, freq, start_ymd, end_ymd) -> None  （data_sync 实现）
#   on_floor_changed(old: date|None, new: date|None) -> None          （data_sync 实现）
#   on_repair_done() -> None   （web_api 入口层注册，清 _AGG_CACHE；分层反转）
# 本模块不持有任何业务逻辑。
_lock = threading.RLock()
_on_bars_read: Callable[..., None] | None = None
_on_floor_changed: Callable[[date | None, date | None], None] | None = None
_on_repair_done: Callable[[], None] | None = None


def register(
    *,
    on_bars_read: Callable[..., None] | None = None,
    on_floor_changed: Callable[[date | None, date | None], None] | None = None,
    on_repair_done: Callable[[], None] | None = None,
) -> None:
    """data_sync / web_api 启动时注册实现（幂等，可重复注册）。"""
    global _on_bars_read, _on_floor_changed, _on_repair_done
    with _lock:
        if on_bars_read is not None:
            _on_bars_read = on_bars_read
        if on_floor_changed is not None:
            _on_floor_changed = on_floor_changed
        if on_repair_done is not None:
            _on_repair_done = on_repair_done


def reset() -> None:
    """清空注册（测试隔离用）。"""
    global _on_bars_read, _on_floor_changed, _on_repair_done
    with _lock:
        _on_bars_read = None
        _on_floor_changed = None
        _on_repair_done = None


def on_bars_read(sync_id: str, symbol: str, freq: str, start: str, end: str) -> None:
    """读 K 线触发点——未注册则 no-op；实现异常不外抛（读路径绝不被修复拖垮）。"""
    cb = _on_bars_read
    if cb is None:
        return
    try:
        cb(sync_id, symbol, freq, start, end)
    except Exception as e:  # noqa: BLE001 — 读路径 fail-open 纪律
        logger.warning("lazy read-repair 回调失败（不影响读取）: %s: %s", type(e).__name__, str(e)[:120])


def on_floor_changed(old: date | None, new: date | None) -> None:
    """sync_floor_default 变更触发点——未注册则 no-op；异常不外抛。"""
    cb = _on_floor_changed
    if cb is None:
        return
    try:
        cb(old, new)
    except Exception as e:  # noqa: BLE001
        logger.warning("floor 变更评估回调失败: %s: %s", type(e).__name__, str(e)[:120])


def on_repair_done() -> None:
    """修复完成触发点——web_api 注册清完整性缓存（分层反转）；异常不外抛。"""
    cb = _on_repair_done
    if cb is None:
        return
    try:
        cb()
    except Exception as e:  # noqa: BLE001
        logger.warning("修复缓存失效回调失败: %s: %s", type(e).__name__, str(e)[:120])
