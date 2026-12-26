"""纯执行内核（批240，层2）：三端共用的窗口基准、数量、切片、状态机与审计元数据。

纯函数/纯数据模块：禁止 import DB/Redis/Celery/DataBus/scheduler/strategy_runner/backtest，
市场差异只通过入参（tzinfo/is_crypto/lot_size/sessions）表达，无市场名称分支。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from src.quant_common.markets import BAR_TS_CONVENTION, MARKETS
from .execution_policy import INTRADAY_BAR_PERIOD_MIN, ExecutionPlan
from .execution_rules import resolve_volume_from_rules

INTENT_STATUSES: frozenset[str] = frozenset(
    {"pending", "executing", "done", "expired", "cancelled", "failed"})
INTENT_TERMINAL_STATES: frozenset[str] = frozenset(
    {"done", "expired", "cancelled", "failed"})
# 与 data_platform.exec_intent.EXPIRE_REASONS / ALLOWED_TRANSITIONS 逐字同构（层2 纯常量，不 import 层1）
EXPIRE_REASONS: frozenset[str] = frozenset({
    "window_missed", "suspended", "no_price", "no_volume_or_sellable",
    "risk_rejected", "limit_lock", "no_session", "insufficient_funds_or_position",
})

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"pending", "executing", "done", "expired", "cancelled", "failed"}),
    "executing": frozenset({"executing", "done", "expired", "cancelled", "failed"}),
}


@dataclass
class Intent:
    """回测内存与 PG 持久化共用的意图领域模型。"""
    intent_key: str
    plan: ExecutionPlan
    action: str
    task_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    market: str = ""
    source: str = ""
    event_ts: str = ""
    knowledge_ts: str = ""
    signal_ts: str = ""
    seq: int = 0
    volume_explicit: float | None = None
    rules: dict = field(default_factory=dict)
    reason: str = ""
    exec_meta: dict = field(default_factory=dict)
    status: str = "pending"
    expire_reason: str = ""
    planned_volume: float | None = None
    filled_volume: float = 0.0
    avg_fill_price: float | None = None

    def __post_init__(self) -> None:
        if self.status not in INTENT_STATUSES:
            raise ValueError(f"非法 Intent.status: {self.status}")

    @property
    def exec_policy(self) -> str:
        return self.plan.policy

    def transition(self, new_status: str, *, expire_reason: str = "") -> None:
        if new_status not in INTENT_STATUSES:
            raise ValueError(f"非法 Intent.status: {new_status}")
        if new_status not in _ALLOWED_TRANSITIONS.get(self.status, frozenset()):
            raise ValueError(f"非法 Intent 状态迁移 {self.status} -> {new_status}")
        self.status = new_status
        if new_status in INTENT_TERMINAL_STATES and expire_reason:
            self.expire_reason = expire_reason


def to_aware_dt(ts, tzinfo) -> datetime | None:
    """bar 事件 ts → 市场时区 aware datetime；naive 按市场时区解释（非 UTC）。"""
    if isinstance(ts, datetime):
        dt = ts
    else:
        s = str(ts or "").strip().replace("Z", "+00:00")
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tzinfo)
    return dt.astimezone(tzinfo)


def bar_close_ts(ts, source: str, tzinfo) -> datetime | None:
    """分钟 bar 收盘知识时刻：由 BAR_TS_CONVENTION 声明推导，end-slot 恒等，其余周期不变。"""
    dt = to_aware_dt(ts, tzinfo)
    if dt is None:
        return None
    s = str(source or "").strip()
    if s == "bar_minute":
        s = "bar_1min"
    if BAR_TS_CONVENTION.get(s) == "end":
        return dt
    mins = INTRADAY_BAR_PERIOD_MIN.get(s)
    return dt + timedelta(minutes=mins) if mins else dt


def build_window_basis_by_day(
    minute_bars: list[dict], sessions: list[tuple[str, str]], tzinfo,
) -> dict[str, dict]:
    """bar_1min → 窗口内执行基准（VWAP/open/high/low/suspended）。

    批242 U-4：canonical end-slot（分钟末标注），sessions 窗口过滤为 (s, e]，
    与 A03/MARKETS.sessions_skeleton 同推导；先过滤再按 ts 升序统计，
    逐 bar 补算缺失 amount（amount<=0 用 close*vol）。
    """
    windows: list[tuple[int, int]] = []
    for s, e in (sessions or []):
        ds, de = to_aware_dt(s, tzinfo), to_aware_dt(e, tzinfo)
        if ds is not None and de is not None:
            windows.append((ds.hour * 60 + ds.minute, de.hour * 60 + de.minute))
    prepared = []
    for b in minute_bars or []:
        dt = to_aware_dt(b.get("ts"), tzinfo)
        if dt is not None:
            prepared.append((dt, b))
    prepared.sort(key=lambda x: x[0])
    grouped: dict[str, list[dict]] = {}
    for dt, b in prepared:
        hm = dt.hour * 60 + dt.minute
        if windows and not any(o < hm <= c for o, c in windows):
            continue
        day = dt.astimezone(tzinfo).strftime("%Y-%m-%d")
        grouped.setdefault(day, []).append(b)
    out: dict[str, dict] = {}
    for day, bars in grouped.items():
        first_px = next((float(b.get("open") or b.get("close") or 0) for b in bars
                         if float(b.get("open") or b.get("close") or 0) > 0), 0.0)
        pos_bars = [b for b in bars
                    if float(b.get("volume") or 0) > 0 and float(b.get("close") or 0) > 0]
        v = sum(float(b.get("volume") or 0) for b in pos_bars)
        amt = sum((float(b.get("amount") or 0) if float(b.get("amount") or 0) > 0
                   else float(b.get("close") or 0) * float(b.get("volume") or 0)) for b in pos_bars)
        highs = [float(b.get("high") or b.get("close") or 0) for b in pos_bars]
        lows = [float(b.get("low") or b.get("close") or 0) for b in pos_bars]
        if first_px <= 0:
            out[day] = {"open": None, "vwap": None, "basis": "open",
                        "fallback_reason": "no_minute_bars", "high": None, "low": None,
                        "suspended": True}
            continue
        if not pos_bars or v <= 0:
            out[day] = {"open": first_px, "vwap": None, "basis": "open",
                        "fallback_reason": "no_volume", "high": None, "low": None,
                        "suspended": False}
            continue
        out[day] = {"open": first_px, "vwap": amt / v, "basis": "vwap",
                    "fallback_reason": "", "high": max(highs), "low": min(lows),
                    "suspended": False}
    return out


def minute_window_for_plan(plan, tzinfo, first_day=None, last_day=None):
    """把 plan.sessions 日内会话模板展开为多日绝对拉取区间（批241 §11.3 C）。

    `plan.sessions` 存 ISO 会话起止串（亦兼容 HH:MM），仍是 `build_window_basis_by_day`
    的窗口过滤模板（跨午休不混，end-slot 谓词 (s, e]）；本函数只声明 DataBus/DB 一次
    批量预取的 [start, end)，按 canonical end-slot 覆盖 [最左会话起, 最右会话止+1min)。
    """
    if first_day is None or last_day is None:
        return None, None
    hms = []
    for s, e in (getattr(plan, "sessions", None) or []):
        for t in (s, e):
            try:
                dt = datetime.fromisoformat(str(t))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(tzinfo)
                hms.append(dt.hour * 60 + dt.minute)
            except ValueError:
                try:
                    hh, mm = str(t).split(":")[:2]
                    hms.append(int(hh) * 60 + int(mm))
                except (ValueError, IndexError):
                    continue
    from datetime import time as _time
    if not hms:
        return (datetime.combine(first_day, _time(0, 0), tzinfo=tzinfo) - timedelta(days=1),
                datetime.combine(last_day, _time(0, 0), tzinfo=tzinfo) + timedelta(days=1))
    lo = min(hms)
    hi = max(hms) + 1   # 含窗口末根 bar（其 ts 为 e-1min，收盘时刻为 e）
    start = datetime.combine(first_day, _time(lo // 60, lo % 60), tzinfo=tzinfo)
    if hi >= 24 * 60:
        end = datetime.combine(last_day, _time(0, 0), tzinfo=tzinfo) + timedelta(days=1)
    else:
        end = datetime.combine(last_day, _time(hi // 60, hi % 60), tzinfo=tzinfo)
    return start, end


def basis_from_aggregates(
    *, policy: str, agg: dict | None, anchor_open: float | None,
    daily_open: float | None, prev_close: float | None,
) -> dict:
    """三端唯一基准取值/回退函数：恒返回原 8 键 dict。"""
    is_vwap = policy == "next_vwap"
    is_next_open = policy == "next_open"
    agg = agg or {}
    ref_close = float(prev_close or 0)
    anchor = float(anchor_open or 0) or None
    daily = float(daily_open or 0) or None
    agg_open = float(agg.get("open") or 0) or None
    day_open = anchor or agg_open or daily
    high, low = agg.get("high"), agg.get("low")
    fb_reason = agg.get("fallback_reason") or ("no_minute_bars" if not agg else "open_basis")

    def _res(price, basis: str, exec_fallback: str, reason: str,
             hi=None, lo=None, suspended: bool = False) -> dict:
        return {"exec_price": (float(price) if price is not None and float(price) > 0 else None),
                "basis": basis, "exec_fallback": exec_fallback,
                "fallback_reason": reason, "exec_high": hi, "exec_low": lo,
                "exec_ref_close": ref_close, "suspended": suspended}

    if agg.get("suspended") and not is_next_open:
        return _res(None, "open", "", "suspended", None, None, suspended=True)

    if is_vwap and agg.get("basis") == "vwap" and agg.get("vwap"):
        return _res(agg["vwap"], "vwap", "", agg.get("fallback_reason") or "", high, low)

    price = day_open if is_next_open else (agg_open or day_open)
    return _res(price, "open", "open" if is_vwap else "", fb_reason, high, low)


def compute_window_basis(
    *, policy: str, minute_bars: list[dict], day: str,
    daily_bars: list[dict] | None, execute_by: str,
    sessions: list[tuple[str, str]], vwap_minutes: int,
    tzinfo, now: datetime | None = None, day_key_fn=None,
    open_sessions: list[dict] | None = None, market: str = "",
) -> dict:
    """planner/paper 侧纯包装：窗口 open anchor + 聚合统计 → basis_from_aggregates。"""
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    b_dt = to_aware_dt(execute_by, tzinfo)

    def _day_key(ts) -> str:
        dt = to_aware_dt(ts, tzinfo)
        if dt is None:
            return ""
        if day_key_fn is not None:
            return str(day_key_fn(ts) or "")
        return dt.astimezone(tzinfo).strftime("%Y-%m-%d")

    day_min_bars = sorted(
        [x for x in (minute_bars or []) if _day_key(x.get("ts")) == day],
        key=lambda x: (to_aware_dt(x.get("ts"), tzinfo) or now_dt))
    cutoff = min(b_dt, now_dt) if b_dt is not None else now_dt
    # 批242 U-4：canonical end-slot 开盘首根锚，由 MARKETS.sessions_skeleton 声明推导；
    # 无声明市场时由 open_sessions/sessions 起点 +1min 派生（不写死 09:31）。
    open_hm = None
    skel = (MARKETS.get(market) or {}).get("sessions_skeleton")
    if isinstance(skel, list) and skel:
        sh, sm = str(skel[0][0]).split(":")[:2]
        open_hm = int(sh) * 60 + int(sm)
    if open_hm is None:
        for s in (open_sessions or []):
            if s.get("phase") == "open":
                try:
                    parts = str(s.get("start", "")).split(":")
                    m = int(parts[0]) * 60 + int(parts[1]) + 1
                    open_hm = m if open_hm is None else min(open_hm, m)
                except (ValueError, IndexError):
                    continue
    if open_hm is None and sessions:
        s_dt = to_aware_dt(sessions[0][0], tzinfo)
        if s_dt is not None:
            s_local = s_dt.astimezone(tzinfo)
            open_hm = s_local.hour * 60 + s_local.minute + 1
    if open_hm is None:
        open_hm = 0
    anchor_px = None
    for b in day_min_bars:
        dt = to_aware_dt(b.get("ts"), tzinfo)
        if dt is None:
            continue
        local = dt.astimezone(tzinfo)
        hm = local.hour * 60 + local.minute
        # 只认开盘第一根分钟 bar 且已收盘（bar_close_ts <= cutoff），杜绝窗口外/盘中未收盘前视
        if hm == open_hm and (bar_close_ts(dt, "bar_1min", tzinfo) or dt) <= cutoff:
            px = float(b.get("open") or 0)
            if px > 0:
                anchor_px = px
                break
    agg = build_window_basis_by_day(day_min_bars, sessions, tzinfo).get(day)
    daily_open = None
    prev_close = None
    prev_days: list[str] = []
    for d in daily_bars or []:
        dk = _day_key(d.get("ts"))
        if dk == day:
            daily_open = float(d.get("open") or 0) or daily_open
        elif dk and dk < str(day):
            prev_days.append(dk)
    if prev_days:
        last_day = max(prev_days)
        for d in daily_bars or []:
            if _day_key(d.get("ts")) == last_day and d.get("close") is not None:
                prev_close = float(d["close"])
                break
    return basis_from_aggregates(
        policy=policy, agg=agg, anchor_open=anchor_px,
        daily_open=daily_open, prev_close=prev_close)


def is_limit_locked(action: str, price: float, high, low, ref_close) -> bool:
    """方向敏感一字板不可成交判定。"""
    if not ref_close or high is None or low is None or float(high) != float(low) or float(high) <= 0:
        return False
    one_word = float(high)
    return ((action == "BUY" and one_word > ref_close and price >= one_word)
            or (action == "SELL" and one_word < ref_close and price <= one_word))


def resolve_intent_volume(
    *, volume_explicit: float | None, rules: dict, action: str, price: float,
    cash: float, sellable: float, is_crypto: bool, lot_size: int,
) -> float:
    """三端统一意图数量解析：显式股数冻结，其余按规则在执行窗重算；SELL 截断到可卖量。"""
    vt = str((rules or {}).get("volume_type", "SHARES") or "SHARES").upper()
    if vt == "SHARES" and volume_explicit is not None and float(volume_explicit) > 0:
        v = float(volume_explicit)
    else:
        v = float(resolve_volume_from_rules(
            rules, action, price, cash, sellable, is_crypto, lot_size=lot_size))
    if str(action).upper() == "SELL":
        v = min(v, max(0.0, sellable))
    if not is_crypto:
        v = float(int(v))
    return v


def slice_volumes(total: float, slices: int, *, is_crypto: bool,
                  lot_size: float = 100) -> list[float]:
    """整手商余切片：每片 >=lot 且 sum==整手对齐总量（杜绝四舍五入负尾片超买）。"""
    if slices <= 0 or total <= 0:
        return []
    n_in = int(slices)
    if is_crypto:
        v = total / n_in
        return [v] * (n_in - 1) + [total - v * (n_in - 1)]
    lot = max(1, int(lot_size or 100))
    aligned = int(total // lot) * lot
    if aligned <= 0:
        return []
    total_lots = aligned // lot
    n = min(n_in, total_lots)
    base, rem = divmod(total_lots, n)
    return [float((base + 1) * lot if i < rem else base * lot) for i in range(n)]


def make_intent_metrics(
    *, created: int = 0, pending: int = 0, expired: int = 0, done: int = 0,
    partial: int = 0, failed: int = 0, oldest_pending_age_s: float = 0.0,
) -> dict:
    """三端统一的 execution_intents 指标 6 键口径（与 data_platform.exec_intent.intent_metrics 同构）。"""
    return {
        "pending_count": int(pending),
        "oldest_pending_age_s": round(float(oldest_pending_age_s), 1),
        "expired_count": int(expired),
        "done_count": int(done),
        "partial_count": int(partial),
        "failed_count": int(failed),
    }


def make_exec_meta(
    *, intent_id=None, policy: str, basis: str, exec_fallback: str = "",
    knowledge_ts: str = "", signal_ts: str = "", exec_ts: str = "",
    slice_index: int | None = None, fallback_reason: str = "",
) -> dict:
    """三端唯一结构化审计元数据工厂（替代 reason 字符串拼串）。"""
    meta = {"intent_id": intent_id, "policy": policy, "basis": basis,
            "exec_fallback": exec_fallback, "knowledge_ts": knowledge_ts,
            "signal_ts": signal_ts, "exec_ts": exec_ts}
    if slice_index is not None:
        meta["slice_index"] = slice_index
    if fallback_reason:
        meta["fallback_reason"] = fallback_reason
    return meta
