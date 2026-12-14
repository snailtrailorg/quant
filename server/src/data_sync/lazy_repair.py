"""lazy read-repair：symbol 被读取时检测缺口并按系统策略修复（统一规划 §3.1）。

由 data_sync 启动时注册进 `data_platform.repair_registry`（层1端口）——db 读路径只调端口，
零上层 import（分层反转）。本模块是层3 实现，可 import engine / data_platform 两下层。

成本闸（§5/审稿 P1）：
  - TTL 记忆化：同 (sid,symbol,freq) 每 60s 只检测一次（回测热路径不 N+1）。
  - 每 symbol 冷却：自动修复后 1h 内不再自动修同一 symbol。
  - 日级 API 预算：进程级计数器，超出当日预算不再自动修复（转建议落 sync_gap）。
  - 自动仅限逐标的 ≤6000 条 + 成本不超预算；批量/全量只出建议不自动。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date

from src.data_platform.gap_profile import GapProfile, select_repair_strategy

logger = logging.getLogger("data_sync.lazy_repair")

_TTL = 60.0              # 检测记忆化（秒）
_COOLDOWN = 3600.0       # 自动修复冷却（秒/同 symbol）
_DAILY_BUDGET = 2000     # 日级自动修复 API 上界（fallback；可调 repair_api_budget）


def read_threshold():
    """从 system_config 读修复阈值（统一规划 §10.2，非死值）；坏值回落默认值 + warning。"""
    from src.data_platform.gap_profile import Threshold
    try:
        from src.data_platform.db import get_conn
        vals: dict[str, str] = {}
        with get_conn() as conn:
            for key in ("repair_sparse_max_symbols", "repair_cluster_min_ratio",
                        "repair_api_budget", "repair_cost_weight_rows", "repair_lazy_enabled"):
                row = conn.execute("SELECT value FROM system_config WHERE key=%s", (key,)).fetchone()
                if row:
                    vals[key] = str(row[0])
        def _int(k, d):
            try: return int(vals.get(k, d))
            except (ValueError, TypeError): return d
        def _float(k, d):
            try: return float(vals.get(k, d))
            except (ValueError, TypeError): return d
        return Threshold(sparse_max_symbols=_int("repair_sparse_max_symbols", 50),
                         cluster_min_ratio=_float("repair_cluster_min_ratio", 0.3),
                         api_budget=_int("repair_api_budget", 2000),
                         rows_weight=_float("repair_cost_weight_rows", 1.0))
    except Exception as e:  # noqa: BLE001
        logger.warning("修复阈值读取失败，用默认值: %s", e)
        return Threshold()

_lock = threading.RLock()
_seen: dict[tuple[str, str, str], float] = {}       # 上次检测时间
_cooldown: dict[tuple[str, str, str], float] = {}   # 上次自动修复时间
_day_key: str = ""
_day_count: int = 0


def _budget_ok(n: int, budget: int | None = None) -> bool:
    global _day_key, _day_count
    budget = budget if budget is not None else read_threshold().api_budget
    today = date.today().isoformat()
    with _lock:
        if today != _day_key:
            _day_key, _day_count = today, 0
        if _day_count + n > budget:
            return False
        _day_count += n
        return True


def _remember(key: tuple[str, str, str]) -> bool:
    """TTL 内返回 False（跳过本次检测）。"""
    now = time.monotonic()
    with _lock:
        last = _seen.get(key)
        if last is not None and now - last < _TTL:
            return False
        _seen[key] = now
        return True


def _cooled(key: tuple[str, str, str]) -> bool:
    now = time.monotonic()
    with _lock:
        last = _cooldown.get(key)
        return last is None or now - last >= _COOLDOWN


def _mark_repaired(key: tuple[str, str, str]) -> None:
    with _lock:
        _cooldown[key] = time.monotonic()


def reset_state() -> None:
    """测试隔离。"""
    global _day_key, _day_count
    with _lock:
        _seen.clear()
        _cooldown.clear()
        _day_key, _day_count = "", 0


def _profile_for(sync_id: str, vt: str, freq: str, start: str, end: str) -> tuple[GapProfile, str, str] | None:
    """从引擎口径构造画像 + 缺口区间（零额外 API，只读本地 + 日历）。"""
    from src.data_sync.engine import (_find_gaps, _local_bar_range, _local_trade_dates,
                                      _expected_trade_dates)
    table = "bar_1D" if freq == "1D" else f"bar_{freq}"
    first, last, cnt = _local_bar_range(vt, table)
    if first is None:
        return None  # 空标的：auto 全量由定时任务负责，lazy 不管
    gaps = _find_gaps("astock", vt, first, last)  # kind 参数未使用（engine.py:4188）
    if not gaps:
        return None
    expected = _expected_trade_dates(first, end)
    local = set(_local_trade_dates(vt, table))
    missing = [d for d in expected if d not in local]
    span = len(missing)
    if span == 0:
        return None
    # 聚集度：最大缺口段 / 总缺口日数
    sizes = [max(1, expected.index(g[1]) - expected.index(g[0]) + 1) for g in gaps
             if g[0] in expected and g[1] in expected]
    cluster = (max(sizes) / span) if sizes and span else 0.0
    # 早期缺口：上市日早于本地首根（_find_gaps 只扫 first~today，早期段要靠 full）
    from src.data_platform.security_master import sm_inception
    inc = sm_inception(vt)  # 签名要 vt_symbol（带后缀），非裸码
    early = bool(inc and str(inc).replace("-", "") < first)
    # 缺口区间 = 首个缺口起点 ~ 末个缺口终点（精确，不用读取窗口 start）
    gap_start, gap_end = gaps[0][0], gaps[-1][1]
    profile = GapProfile(
        n_symbols=1, cluster_ratio=min(1.0, cluster), span_days=span,
        in_source_range=True, policy_discard=False, early_gap=early,
        single_symbol=True, per_symbol_rows=span, retry_no_growth=False,
    )
    return profile, gap_start, gap_end


def on_bars_read(sync_id: str, symbol: str, freq: str, start: str, end: str) -> None:
    """注册给 repair_registry 的回调——异常由 registry 吞，这里不抛。"""
    from src.data_platform.schema import to_vt_symbol
    from src.data_platform.db import get_conn

    key = (sync_id, symbol, freq)
    if not _remember(key):
        return
    # 总闸：system_config.repair_lazy_enabled=false ⇒ 只读不自动修（也不做缺口检测写库）
    try:
        from src.data_platform.db import get_conn as _gc
        with _gc() as _c:
            _row = _c.execute("SELECT value FROM system_config WHERE key='repair_lazy_enabled'").fetchone()
        if _row and str(_row[0]).lower() in ("false", "0", "off", "no"):
            return
    except Exception:  # noqa: BLE001 — 读失败 fail-open 继续（不阻断默认行为）
        pass
    vt = to_vt_symbol(symbol)
    got = _profile_for(sync_id, vt, freq, start, end)
    if got is None:
        return
    profile, gap_start, gap_end = got
    th = read_threshold()
    plan = select_repair_strategy(profile, th)
    # 落画像与建议到 sync_gap（可观测，即使不自动修）
    _record_gap(sync_id, vt, plan, profile)

    # V2 自动闸单源：can_auto（唯一自动决策源）+ lazy 阶段态冷却。
    # budget_ok 即 _budget_ok（一次调用，避免重复扣减预算）。
    from src.data_platform.repair_policy import can_auto
    if not (can_auto(plan, th, budget_ok=_budget_ok(plan.api_calls, th.api_budget))
            and _cooled(key)):
        return
    from src.data_sync.engine import backfill_symbol
    r = backfill_symbol(sync_id, vt, gap_start, gap_end)
    if r.get("status") == "success":
        _mark_repaired(key)
        # 失效完整性缓存（web_api 注册的回调，分层反转——层3 不 import 层4）
        from src.data_platform.repair_registry import on_repair_done
        on_repair_done()


def _record_gap(sync_id: str, vt: str, plan, profile: GapProfile) -> None:
    """写 sync_gap 建议（走 engine 公开包装，缺口层符号守门仅在 engine 内）。"""
    from dataclasses import asdict
    from src.data_sync.engine import record_repair_gap
    try:
        record_repair_gap(sync_id, vt, plan.strategy, plan.reason,
                          profile={"gap": asdict(profile), "plan": asdict(plan)})
    except Exception:  # noqa: BLE001 — 记录失败不阻断读取
        logger.warning("lazy 缺口建议落库失败（不影响读取）: %s", sync_id)


def on_floor_changed(old: date | None, new: date | None) -> None:
    """floor 变更触发（方案 §4.3，用户裁定：改小即回补、改大转终态）。

    本函数**只提交 Celery 任务**（毫秒级，不阻塞 HTTP）——真源现算/范围/限频/分段
    全在后台任务链里；重活不进同步请求（2026-12-11 三次 500 教训）。
    """
    if old is None or new is None:
        return
    try:
        from src.scheduler.tasks import floor_reconcile_step, floor_reconcile_discard
        if new < old:
            # 改小＝用户授权回补；起点传新 floor，engine 四地板夹断兜底（夹到哪补哪）
            origin = new.strftime("%Y%m%d")
            floor_reconcile_step.delay(_first_floor_sid(), origin, 0, origin)
            logger.info("floor 改小 %s→%s：已提交按日批回补链（起点 %s）", old, new, origin)
        elif new > old:
            floor_reconcile_discard.delay(new.isoformat())
            logger.info("floor 改大 %s→%s：已提交地板前 open→policy_discard", old, new)
    except Exception as e:  # noqa: BLE001 — 提交失败不阻断配置保存（fail-open）
        logger.warning("floor 回补任务提交失败: %s: %s", type(e).__name__, str(e)[:120])


def _first_floor_sid() -> str:
    """任务链首个 sid（动态读，避免与 tasks._floor_reconcile_sids 两真源——任务内会重读全表校正）。"""
    from src.data_platform.integrity_freq_map import SYNC_ID_TO_FREQ
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM sync_config WHERE enabled AND supports_backfill ORDER BY id").fetchall()
    for r in rows:
        if SYNC_ID_TO_FREQ.get(r[0]):
            return r[0]
    return "astock_daily"

