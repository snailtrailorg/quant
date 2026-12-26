"""执行计划器（批237）——到期 exec_intent 的 paper/live 执行、对账与过期。

设计要点：
- paper：等到窗口末（now >= execute_by）才按全窗 VWAP/open 基准成交，与批236 回测同口径，
  杜绝窗口未走完的 VWAP 前视；
- live：窗口内按分钟切片投 td:cmd（同一咽喉），窗口结束按 trade_log 异步对账成交量价；
- 进程重启：executing 未过期者按 exec:intent:signals:{id} 游标跳过已投切片；
- 所有 IO 异常隔离（never break EngineLoop），指标与告警可见。
"""
from __future__ import annotations

import json as _json
import logging
import time
import uuid as _uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

from src.data_platform import exec_intent as EI
from src.data_platform.specs import MarketSpec
from src.quant_common.markets import MARKET_EXECUTION_DEFAULTS, market_of_symbol
from src.scheduler.tasks import build_exec_basis_by_day
from src.strategy_framework.backtest import _bar_ts_aware
from src.strategy_framework.execution_gateway import aware_iso
from src.strategy_framework.execution_policy import ExecutionPlan, resolve_execution_plan
from src.strategy_framework.execution_rules import resolve_volume_from_rules
from src.strategy_framework.strategy import Action, Signal

logger = logging.getLogger("exec_planner")
GRACE_S = 30.0
# next_open 竞价窗（09:15-09:25）结束时尚无当日分钟 bar，须等 09:30 首根已收 bar 才得开盘价
OPEN_DELAY = timedelta(minutes=6)
OPEN_GRACE_S = 390.0


def _parse_dt(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str):
        try:
            d = datetime.fromisoformat(v)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _t_plus_of(symbol: str, market: str) -> int:
    try:
        from src.data_platform.specs import InstrumentSpec
        return max(0, int(InstrumentSpec.of(symbol).t_plus))
    except Exception:
        return max(0, int(MARKET_EXECUTION_DEFAULTS.get(market, {}).get("t_plus", 0)))


def _day_key(ts: Any, spec: MarketSpec) -> str | None:
    dt = _bar_ts_aware(ts, spec.tzinfo())
    return spec.day_key(dt) if dt is not None else None


def _frozen_qty(buys: list[tuple[str, float]], anchor: date, tp: int) -> float:
    """与批236 回测同口径：买入日距当前业务日 < tp 日的持仓冻结。"""
    if tp <= 0:
        return 0.0
    total = 0.0
    for d, vol in buys:
        try:
            if (anchor - date.fromisoformat(d)).days < tp:
                total += vol
        except ValueError:
            continue
    return total


def _business_day(day: date, spec: MarketSpec) -> date:
    """非交易日回落至最近交易日（防止周末/节假日 T+1 永不释放）。"""
    cur = day
    for _ in range(10):
        if spec.is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return day


def paper_portfolio(live_task_id: int, initial_capital: float, symbol: str, market: str,
                    *, t_plus: int | None = None, spec: MarketSpec | None = None,
                    rows: list | None = None, today: date | None = None) -> tuple[float, float]:
    """按 paper_trade_log 回放 (cash, sellable)；frozen=截至当前业务日近 t_plus 日买入。"""
    spec = spec or MarketSpec.of(market)
    tp = _t_plus_of(symbol, market) if t_plus is None else max(0, int(t_plus))
    if rows is None:
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT ts, action, volume, price FROM paper_trade_log "
                "WHERE live_task_id=%s ORDER BY ts, id", (live_task_id,)).fetchall()
    anchor = _business_day(today or datetime.now(spec.tzinfo()).date(), spec)
    cash = float(initial_capital or 0)
    buys: list[tuple[str, float]] = []
    held = 0.0
    for r in rows or []:
        ts, action, vol, px = r[0], str(r[1]), float(r[2] or 0), float(r[3] or 0)
        dk = _day_key(ts, spec)
        if action == "BUY":
            cash -= vol * px
            held += vol
            if dk:
                buys.append((dk, vol))
        elif action == "SELL":
            row_day = _business_day(date.fromisoformat(dk), spec) if dk else anchor
            allowed = min(vol, max(0.0, held - _frozen_qty(buys, row_day, tp)))
            cash += allowed * px
            held = max(0.0, held - allowed)
    return cash, max(0.0, held - _frozen_qty(buys, anchor, tp))


def _reconstruct_plan(intent: dict, spec: MarketSpec) -> ExecutionPlan:
    kts = _parse_dt(intent.get("knowledge_ts")) or datetime.now(timezone.utc)
    try:
        plan = resolve_execution_plan(
            intent.get("market") or "astock", intent.get("source") or "bar_daily",
            kts.isoformat(), exec_timing=intent.get("exec_policy") or "",
            exec_vwap_min=int(intent.get("vwap_minutes") or 5), spec=spec)
        if plan.policy == intent.get("exec_policy") and plan.sessions:
            # 持久化意图的时间窗是真相源（防止日历漂移/重启导致 plan 与意图错位）
            a, b = _parse_dt(intent.get("execute_after")), _parse_dt(intent.get("execute_by"))
            if a and b and _parse_dt(plan.execute_after) == a:
                return plan
            if a and b:
                return replace(plan, execute_after=a.isoformat(), execute_by=b.isoformat(),
                               sessions=[(a.isoformat(), b.isoformat())])
    except ValueError:
        pass
    a, b = _parse_dt(intent.get("execute_after")), _parse_dt(intent.get("execute_by"))
    a = a or kts
    b = b or (a + timedelta(minutes=int(intent.get("vwap_minutes") or 1)))
    return ExecutionPlan(
        policy=str(intent.get("exec_policy") or "next_vwap"),
        knowledge_ts=kts.isoformat(), execute_after=a.isoformat(), execute_by=b.isoformat(),
        sessions=[(a.isoformat(), b.isoformat())],
        vwap_minutes=int(intent.get("vwap_minutes") or 0),
        price_basis="vwap" if intent.get("exec_policy") == "next_vwap" else "open",
        slices=max(1, int(intent.get("vwap_minutes") or 1)))


def _fetch_bars(ctx: dict, kind: str, symbol: str, start: datetime, end: datetime) -> list[dict]:
    provider = ctx.get("exec_bars_provider")
    if provider is not None:
        return list(provider(kind, symbol, start, end) or [])
    from src.data_platform.databus import DataBus
    from src.quant_common.contract import BAR_COLUMNS, DataRequest
    frame, _ = DataBus().get_bars(DataRequest(
        kind=kind, symbols=(symbol,), temporality="historical",
        freq="1D" if kind == "bar_daily" else "1min", range_=(start, end)))
    return [dict(zip(BAR_COLUMNS, r)) for r in frame.rows]


def _to_epoch(v) -> float:
    dt = _parse_dt(v)
    return dt.timestamp() if dt is not None else 0.0


def _open_anchor_price(day_min_bars_sorted: list[dict], spec: MarketSpec, day: str,
                       anchor_cutoff_dt: datetime, _now: datetime) -> float | None:
    open_hm = None
    for s in (spec.sessions or []):
        if s.get("phase") == "open":
            try:
                parts = str(s.get("start", "")).split(":")
                m = int(parts[0]) * 60 + int(parts[1])
                open_hm = m if open_hm is None else min(open_hm, m)
            except (ValueError, IndexError):
                continue
    if open_hm is None:
        open_hm = 0 if spec.market == "crypto" else 9 * 60 + 30
    cutoff = min(anchor_cutoff_dt, _now)
    for b in day_min_bars_sorted:
        dt = _bar_ts_aware(b.get("ts"), spec.tzinfo())
        if dt is None or dt > cutoff:
            continue
        local = dt.astimezone(spec.tzinfo())
        hm = local.hour * 60 + local.minute
        if open_hm <= hm <= open_hm + 1:
            px = float(b.get("open") or 0)
            if px > 0:
                return px
    return None


def window_basis(intent: dict, plan: ExecutionPlan, spec: MarketSpec, ctx: dict,
                 *, now: datetime | None = None) -> dict:
    """执行窗基准：VWAP/open/high/low/suspended + 前一业务日 close（先过滤窗口再统计）。"""
    ctx["exec_basis_fallback"] = False
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    _now_ts = now_dt.timestamp()
    sym = intent["symbol"]
    a = _parse_dt(intent["execute_after"]) or now_dt
    b = _parse_dt(intent["execute_by"]) or (a + timedelta(minutes=5))
    min_bars = _fetch_bars(ctx, "bar_1min", sym, a - timedelta(days=1), b + timedelta(days=1))
    day = spec.day_key(a)
    tz = spec.tzinfo()
    day_min_bars = sorted(
        [x for x in min_bars if _day_key(x.get("ts"), spec) == day],
        key=lambda x: (_bar_ts_aware(x.get("ts"), tz) or now_dt))
    _bar_ts = [t for x in day_min_bars
               for t in [_bar_ts_aware(x.get("ts"), tz)]
               if t is not None and t.timestamp() <= _now_ts]
    if _bar_ts:
        ctx["exec_last_bar_ts"] = max(t.timestamp() for t in _bar_ts)

    basis_map = build_exec_basis_by_day(day_min_bars, plan, tzinfo=tz)
    basis = basis_map.get(day)
    daily_bars = _fetch_bars(ctx, "bar_daily", sym, a - timedelta(days=10), b + timedelta(days=1))
    by_day_daily = {_day_key(x.get("ts"), spec): x for x in daily_bars}
    daily = by_day_daily.get(day) or {}
    days_sorted = sorted(d for d in by_day_daily if d and d < str(day))
    prev_close = float(by_day_daily[days_sorted[-1]].get("close") or 0) if days_sorted else 0.0

    is_vwap = intent.get("exec_policy") == "next_vwap"
    is_next_open = intent.get("exec_policy") == "next_open"
    anchor_cutoff = (b + OPEN_DELAY) if is_next_open else b
    anchor_px = _open_anchor_price(day_min_bars, spec, day, anchor_cutoff, now_dt)
    daily_open = float(daily.get("open") or 0)
    day_open = anchor_px or (daily_open if daily_open > 0 else None)

    if basis is not None and basis.get("suspended") and not is_next_open:
        return {"exec_price": None, "basis": "open", "exec_fallback": "",
                "fallback_reason": "suspended", "exec_high": None, "exec_low": None,
                "exec_ref_close": prev_close, "suspended": True}
    if is_vwap and basis is not None and basis.get("basis") == "vwap" and basis.get("vwap"):
        return {"exec_price": float(basis["vwap"]), "basis": "vwap", "exec_fallback": "",
                "fallback_reason": basis.get("fallback_reason") or "",
                "exec_high": basis.get("high"), "exec_low": basis.get("low"),
                "exec_ref_close": prev_close, "suspended": False}

    ctx["exec_basis_fallback"] = True
    if is_next_open:
        price = day_open
    else:
        price = float((basis or {}).get("open") or 0) or day_open
    fb = "open" if is_vwap else ""
    fb_reason = (basis or {}).get("fallback_reason") or (
        "no_minute_bars" if basis is None else "open_basis")
    if not price or price <= 0:
        return {"exec_price": None, "basis": "open", "exec_fallback": fb,
                "fallback_reason": fb_reason, "exec_high": None, "exec_low": None,
                "exec_ref_close": prev_close, "suspended": False}
    return {"exec_price": float(price), "basis": "open", "exec_fallback": fb,
            "fallback_reason": fb_reason,
            "exec_high": (basis or {}).get("high"), "exec_low": (basis or {}).get("low"),
            "exec_ref_close": prev_close, "suspended": False}


def _limit_locked(action: str, price: float, high, low, ref_close: float) -> bool:
    if not ref_close or high is None or low is None or float(high) != float(low) or float(high) <= 0:
        return False
    one_word = float(high)
    return (action == "BUY" and one_word > ref_close and price >= one_word) or (
        action == "SELL" and one_word < ref_close and price <= one_word)


CMD_VALID_S = 20.0
ABORT_SAFETY_S = 5.0
CANCEL_THROTTLE_S = 5.0
SETTLE_QUIET_S = 5.0
SEND_TICK_BUDGET_S = 8.0
CANCEL_ALERT_AGE_S = 300.0
CANCEL_ALERT_INTERVAL_S = 60.0


def _lot_size_of(symbol: str, market: str) -> int:
    from src.data_platform.specs import lot_size_of
    return lot_size_of(symbol, market)


def _account_cash_held(strategy) -> tuple[float, float]:
    provider = getattr(strategy, "_bt_portfolio_provider", None)
    if callable(provider):
        try:
            vals = provider()
            return float(vals[0]), float(vals[1])
        except Exception as e:
            logger.warning("组合 provider 读取失败回退快照: %s", e)
    try:
        held = float(strategy._held_volume() or 0)
        avail = strategy._available_cash()
        if avail is not None and float(avail) >= 0:
            return float(avail), held
        total = float(strategy._latest_total_value() or 0)
        hv = float(strategy._held_value() or 0)
        return max(0.0, total - hv), held
    except Exception as e:
        logger.warning("账户 cash/held 读取失败（fail-closed 0）: %s", e)
        return 0.0, 0.0


def _resolve_volume(strategy, intent: dict, exec_price: float, *, market: str,
                    lot_size: float = 100, cash: float | None = None,
                    held: float | None = None) -> float:
    """纯数量计算：不改 strategy._execution_rules，不调 strategy._resolve_volume，异常 fail-closed 0。"""
    try:
        vt = intent.get("volume_type") or "SHARES"
        if vt == "SHARES" and intent.get("volume_explicit"):
            return float(intent["volume_explicit"])
        rules = {
            "volume_type": vt,
            "volume": intent["volume"] if intent.get("volume") is not None else 100,
            "volume_pct": intent["volume_pct"] if intent.get("volume_pct") is not None else 10,
        }
        if vt != "SHARES" or cash is None or held is None:
            if vt == "SHARES" and cash is None and held is None:
                cash, held = 0.0, 0.0
            else:
                c0, h0 = _account_cash_held(strategy)
                cash = c0 if cash is None else cash
                held = h0 if held is None else held
        return float(resolve_volume_from_rules(
            rules, intent["action"], float(exec_price), float(cash or 0.0), float(held or 0.0),
            market == "crypto", lot_size=max(1, int(lot_size or 100))))
    except Exception as e:
        logger.warning("意图数量解析失败（fail-closed 0）: %s", e)
        return 0.0


def _signal_from_intent(intent: dict, *, action=None, volume: float = 0,
                        price: float = 0, audit: str = ""):
    sig = Signal(action=Action[action or intent["action"]], volume=volume, price=price,
                 reason=str(intent.get("reason") or "")[:400])
    sig.price_type = intent.get("price_type") or "LIMIT"
    sig.order_validity = intent.get("order_validity") or "DAY"
    sig._exec_audit = audit
    sig.intent_id = int(intent["id"]) if intent.get("id") is not None else None
    sig.slice_index = intent.get("slice_index")
    return sig


def _execute_paper(ctx: dict, intent: dict, plan: ExecutionPlan, spec: MarketSpec,
                   now: datetime, info: dict | None = None) -> str:
    """在 run_once 持有的 paper_intent_lock 内执行；返回 'done' | '' | 'expired:<reason>'。"""
    iid = int(intent["id"])

    def _exp(reason: str, planned=None) -> str:
        out = EI.finish_paper_expired(iid, reason, planned_volume=planned)
        return ("expired:" + reason) if out == "expired" else ("done" if out == "done" else "")

    fill = EI.get_paper_fill(iid)
    if fill:
        ok = EI.finish_paper_done(iid)
        if ok:
            logger.info("EXEC_INTENT PAPER RECONCILE DONE id=%s vol=%s price=%s",
                        iid, fill["volume"], fill["price"])
            return "done"
        return ""
    is_open = intent.get("exec_policy") == "next_open"
    b = _parse_dt(intent["execute_by"])
    if b is None:
        return ""
    deadline = b + timedelta(seconds=(OPEN_GRACE_S if is_open else GRACE_S))
    if now > deadline:
        return _exp("window_missed")
    a = _parse_dt(intent["execute_after"]) or b
    sess0 = _parse_dt(plan.sessions[0][0]) if plan.sessions else a
    ready_at = (b + OPEN_DELAY) if is_open else max(b, sess0)
    if now < ready_at:
        return ""
    if info is None:
        info = window_basis(intent, plan, spec, ctx, now=now)
    if info.get("suspended") and not is_open:
        return _exp("suspended")
    price = info.get("exec_price")
    if price is None or float(price) <= 0:
        return _exp("no_price")
    price = float(price)
    if _limit_locked(intent["action"], price, info.get("exec_high"),
                     info.get("exec_low"), info.get("exec_ref_close")):
        return _exp("limit_lock")

    is_crypto = (spec.market == "crypto")
    lot = _lot_size_of(intent["symbol"], spec.market)
    cash, held = _account_cash_held(strategy := ctx["strategy"])
    requested_vol = _resolve_volume(strategy, intent, price, market=spec.market,
                                    lot_size=lot, cash=cash, held=held)
    vol = requested_vol
    if intent["action"] == "SELL":
        sellable = held if held is not None else 0.0
        vol = min(vol, sellable)
        if requested_vol > vol:
            logger.info("EXEC_INTENT SELL 截断到可卖仓 %s（请求 %s）", sellable, requested_vol)
    if not is_crypto:
        vol = float(int(vol))
    if requested_vol <= 0 or vol <= 0:
        return _exp("no_volume_or_sellable")

    need_cas = (intent.get("status") == "pending" or intent.get("planned_volume") is None)
    if need_cas:
        ok_cas = EI.transition(
            iid, status="executing",
            planned_volume=(float(requested_vol) if intent.get("planned_volume") is None else None),
            expected_states=("pending", "executing"))
        if not ok_cas:
            return ""
        intent["status"] = "executing"
        if intent.get("planned_volume") is None:
            intent["planned_volume"] = float(requested_vol)

    if not EI.claim_paper_attempt(iid):
        return ""

    exec_ts = aware_iso(now, spec.tzinfo())
    audit = EI.reason_tag(iid, exec_ts=exec_ts, basis=info["basis"],
                          exec_fallback=info["exec_fallback"],
                          signal_ts=str(intent.get("knowledge_ts") or ""))
    sig = _signal_from_intent(intent, volume=vol, price=price, audit=audit)
    sig.slice_index = None
    err = None
    ret = None
    try:
        ret = strategy.place_order(sig, _exec_gateway_bypass=True)
    except Exception as e:
        err = e
        logger.warning("EXEC_INTENT paper 下单异常 id=%s: %s", iid, e)
    fill_after = EI.get_paper_fill(iid)
    if fill_after:
        ok = EI.finish_paper_done(iid, planned_volume=float(requested_vol))
        if ok:
            logger.info("EXEC_INTENT PAPER FILL id=%s task=%s vol=%s price=%s basis=%s",
                        iid, intent.get("task_id"), fill_after["volume"],
                        fill_after["price"], info["basis"])
            return "done"
        return ""
    if ret is None and err is None:
        return _exp("risk_rejected", planned=float(requested_vol))

    # 异常或非空 order_id 但无 fill 行：place_attempted_at 已防重下单，限频告警后留 executing 等 deadline
    ats = ctx.setdefault("_paper_alert_ts", {})
    now_ts = now.timestamp()
    if now_ts - float(ats.get(iid, 0.0)) >= CANCEL_ALERT_INTERVAL_S:
        ats[iid] = now_ts
        _alert(ctx, f"执行意图 paper 落账异常 task={intent.get('task_id')} intent={iid}",
               f"已尝试一次下单但未查到 paper_trade_log（防重不补单）err={err or ret}",
               code="intent.planner_error")
    return ""


def _slice_due_times(plan: ExecutionPlan, slices: int) -> list[datetime]:
    out: list[datetime] = []
    step = timedelta(minutes=1)
    for s, e in (getattr(plan, "sessions", None) or []):
        cur, end = _parse_dt(s), _parse_dt(e)
        if cur is None or end is None:
            continue
        while cur < end and len(out) < slices:
            out.append(cur)
            cur += step
    if not out:
        cur = _parse_dt(plan.execute_after)
        for _ in range(max(1, int(slices))):
            if cur is None:
                break
            out.append(cur)
            cur += step
    return out


def _slice_volumes(total: float, slices: int, *, is_crypto: bool,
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


def _elapsed_basis(intent: dict, plan: ExecutionPlan, spec: MarketSpec,
                   ctx: dict, now: datetime) -> tuple[float, float | None, float | None]:
    """实时切片价/高低：仅用已走过分钟 bar / 实时 latest_tick，严禁全窗未来 VWAP。"""
    a = _parse_dt(intent.get("execute_after")) or now
    bars = _fetch_bars(ctx, "bar_1min", intent["symbol"],
                       a - timedelta(days=1), now + timedelta(minutes=1))
    tz = spec.tzinfo()
    elapsed = []
    for b in bars:
        dt = _bar_ts_aware(b.get("ts"), tz)
        if dt is not None and a <= dt <= now:
            elapsed.append(b)
    elapsed.sort(key=lambda b: _bar_ts_aware(b.get("ts"), tz))
    pos_bars = [b for b in elapsed
                if float(b.get("volume") or 0) > 0 and float(b.get("close") or 0) > 0]
    if pos_bars:
        vol = sum(float(b.get("volume") or 0) for b in pos_bars)
        amt = sum((float(b.get("amount") or 0) if float(b.get("amount") or 0) > 0
                   else float(b.get("close") or 0) * float(b.get("volume") or 0))
                  for b in pos_bars)
        px = (amt / vol) if vol > 0 else 0.0
    elif elapsed:
        px = float(elapsed[-1].get("close") or 0)
    else:
        px = 0.0
    if px <= 0:
        px = float((ctx.get("latest_tick") or {}).get("last_price") or 0)
    if px <= 0:
        try:
            from src.strategy_runner.tick_dispatch import _load_latest_tick
            tk = _load_latest_tick(ctx.get("md_code") or "", intent["symbol"])
            if tk:
                px = float(tk.get("last_price") or 0)
        except Exception as e:
            logger.debug("latest_tick 兜底读取失败: %s", e)
    highs = [float(b.get("high") or 0) for b in elapsed if float(b.get("high") or 0) > 0]
    lows = [float(b.get("low") or 0) for b in elapsed if float(b.get("low") or 0) > 0]
    return px, (max(highs) if highs else None), (min(lows) if lows else None)


def _planned_price_and_total(strategy, intent, spec, ctx, ref_close, now=None) -> tuple[float, float]:
    e_px, _, _ = _elapsed_basis(intent, None, spec, ctx, now or datetime.now(timezone.utc))
    p = e_px if e_px > 0 else float(ref_close or 0)
    lot = _lot_size_of(intent["symbol"], spec.market)
    total = _resolve_volume(strategy, intent, p, market=spec.market, lot_size=lot)
    return p, total


def _recover_slices(ctx: dict, iid: int, slices_rows: list[dict], *, now_ts: float) -> list[dict]:
    for r in slices_rows or []:
        if r.get("status") != "claiming":
            continue
        k = int(r["slice_index"])
        o = EI.get_order_for_slice(iid, k)
        if o and o.get("status") == "rejected":
            EI.update_slice(iid, k, status="rejected", order_row_id=o.get("id"),
                            reject_reason=(o.get("error") or "rejected"), expected=("claiming",))
            continue
        na = _to_epoch(r.get("not_after"))
        if na and now_ts > na + ABORT_SAFETY_S:
            ok = EI.update_slice(iid, k, status="aborted",
                                 reject_reason="claim_not_wal", expected=("claiming",))
            if ok:
                logger.warning("EXEC_INTENT slice 悬挂 claim 转 aborted task_iid=%s slice=%s",
                               iid, k)
                _alert(ctx, f"执行切片认领未落单 task_iid={iid} slice={k}",
                       "claim 超时无 order_log，已置 aborted 防重发", code="intent.planner_error")
    return EI.list_slices(iid)


def _execute_live(ctx: dict, intent: dict, plan: ExecutionPlan, spec: MarketSpec,
                  now: datetime, info: dict, *, slices_rows: list[dict] | None = None) -> bool:
    """投递本轮到期切片；从不直接写 exec_intent 终态（停机走 stop_reason → _settle_live_intent）。"""
    if intent.get("stop_reason"):
        return True
    iid = int(intent["id"])
    rows = slices_rows if slices_rows is not None else EI.list_slices(iid)
    by_k = {int(r["slice_index"]): r for r in rows}
    lot = _lot_size_of(intent["symbol"], spec.market)
    is_crypto = (spec.market == "crypto")
    ref_close = float(info.get("exec_ref_close") or 0)

    planned = float(intent.get("planned_volume") or 0)
    if planned <= 0:
        e_px, _, _ = _elapsed_basis(intent, plan, spec, ctx, now)
        p = e_px if e_px > 0 else ref_close
        planned = _resolve_volume(ctx["strategy"], intent, p, market=spec.market,
                                  lot_size=lot)
    is_open = intent.get("exec_policy") == "next_open"
    b = _parse_dt(intent["execute_by"])
    if is_open and b is not None:
        vols = _slice_volumes(planned, 1, is_crypto=is_crypto, lot_size=lot)
        due = [b + OPEN_DELAY]
    else:
        vols = _slice_volumes(planned, max(1, int(plan.slices or 1)),
                              is_crypto=is_crypto, lot_size=lot)
        due = _slice_due_times(plan, len(vols)) if vols else []
        if due:
            while len(due) < len(vols):
                due.append(due[-1] + timedelta(minutes=1))
    if planned <= 0 or not vols or not due:
        EI.mark_intent_stopping(iid, "no_volume_or_sellable", planned_volume=None)
        intent["stop_reason"] = "no_volume_or_sellable"
        return True

    if intent.get("status") == "pending":
        ok = EI.transition(iid, status="executing", planned_volume=float(planned),
                           expected_states=("pending",))
        if not ok:
            return True
        intent["status"] = "executing"
        intent["planned_volume"] = float(planned)

    strategy = ctx["strategy"]
    submit_t0 = time.monotonic()
    for k, (when, v) in enumerate(zip(due, vols)):
        if k in by_k or now < when or v <= 0:
            continue
        if time.monotonic() - submit_t0 > SEND_TICK_BUDGET_S:
            break
        if (ctx.get("closing") and ctx["closing"].is_set()) or (
                ctx.get("stop_check") and ctx["stop_check"]()):
            break
        px, hi, lo = _elapsed_basis(intent, plan, spec, ctx, now)
        if px <= 0:
            logger.warning("EXEC_INTENT live 切片无有效价 id=%s k=%s（下轮再试）", iid, k)
            continue
        if _limit_locked(intent["action"], px, hi, lo, ref_close):
            EI.mark_intent_stopping(iid, "limit_lock", planned_volume=float(planned))
            intent["stop_reason"] = "limit_lock"
            return True

        not_after_dt = now + timedelta(seconds=CMD_VALID_S)
        try:
            audit = EI.reason_tag(
                iid, exec_ts=aware_iso(now, spec.tzinfo()), basis="elapsed",
                exec_fallback=(info or {}).get("exec_fallback") or "",
                signal_ts=str(intent.get("knowledge_ts") or "")) + f" slice={k+1}/{len(vols)}"
            sig = _signal_from_intent(intent, volume=float(v), price=float(px), audit=audit)
            sig.intent_id = iid
            sig.slice_index = k
            sig.not_after_ts = not_after_dt.timestamp()
            sig.reason = (sig.reason + f" | intent_id={iid} slice={k+1}/{len(vols)}").strip()
        except Exception as e:
            logger.warning("EXEC_INTENT 构造切片信号失败 id=%s k=%s: %s", iid, k, e)
            continue

        if not EI.claim_slice(iid, k, volume=float(v), req_id=EI.slice_req_id(iid, k),
                              not_after=not_after_dt):
            continue
        sid = None
        try:
            sid = strategy.place_order(sig, _exec_gateway_bypass=True)
        except Exception as e:
            logger.warning("EXEC_INTENT live 切片异常 id=%s k=%s: %s", iid, k, e)
        if sid is not None:
            try:
                EI.update_slice(iid, k, status="submitted", signal_id=int(sid),
                                expected=("claiming", "submitted"))
            except Exception as ue:
                logger.warning("update_slice submitted 回填异常（order_log 桥已对账）iid=%s k=%s: %s", iid, k, ue)
        else:
            o = EI.get_order_for_slice(iid, k)
            if o:
                if o.get("status") == "rejected":
                    EI.update_slice(iid, k, status="rejected", order_row_id=o.get("id"),
                                    reject_reason=o.get("error") or "rejected",
                                    expected=("claiming", "submitted"))
                else:
                    EI.update_slice(iid, k, status="submitted",
                                    signal_id=o.get("signal_id"), order_row_id=o.get("id"),
                                    expected=("claiming", "submitted"))
            # 无 o：保持 claiming 交恢复器按 not_after 裁决，绝不盲重发
    return True


def _send_cancel_command(ctx: dict, order_row_ids: list[int]) -> None:
    aid = ctx.get("account_id")
    if not aid:
        logger.warning("撤单下发缺少 ctx.account_id，暂不发送保持 executing")
        return
    try:
        from src.quant_common.redis_client import business_redis
        req_id = _uuid.uuid4().hex[:12]
        payload = {
            "id": req_id, "req_id": req_id, "verb": "cancel-order",
            "order": {"order_row_ids": [int(x) for x in order_row_ids]},
            "operator": str(getattr(ctx.get("strategy"), "operator", "") or "exec-planner"),
            "ts": time.time(),
        }
        r = business_redis(socket_timeout=2)
        r.lpush(f"td:cmd:{aid}", _json.dumps(payload, ensure_ascii=False))
        r.expire(f"td:cmd:{aid}", 600)
    except Exception as e:
        logger.warning("撤单命令下发异常（保持 executing 下轮重试）: %s", e)


def _settle_live_intent(ctx: dict, intent: dict, *, now: datetime,
                        planned_fallback) -> str:
    iid = int(intent["id"])
    now_ts = now.timestamp()
    cancel_ts_map = ctx.setdefault("_slice_cancel_ts", {})
    ok_since_map = ctx.setdefault("_settle_ok_since", {})
    alert_ts_map = ctx.setdefault("_cancel_alert_ts", {})
    first_map = ctx.setdefault("_cancel_first_ts", {})
    pf = (planned_fallback if planned_fallback and planned_fallback > 0 else None)

    unsettled = EI.list_unsettled_intent_orders(iid)
    if unsettled:
        ok_since_map.pop(iid, None)
        if intent.get("status") == "pending":
            ok = EI.transition(iid, status="executing", planned_volume=pf,
                               expected_states=("pending",))
            if ok:
                intent["status"] = "executing"
        if now_ts - float(cancel_ts_map.get(iid, 0.0)) >= CANCEL_THROTTLE_S:
            _send_cancel_command(ctx, [o["id"] for o in unsettled])
            cancel_ts_map[iid] = now_ts
        first = first_map.setdefault(iid, now_ts)
        if (now_ts - first >= CANCEL_ALERT_AGE_S and
                now_ts - float(alert_ts_map.get(iid, 0.0)) >= CANCEL_ALERT_INTERVAL_S):
            alert_ts_map[iid] = now_ts
            _alert(ctx, f"执行意图撤单超时未平账 task={intent.get('task_id')} intent={iid}",
                   f"仍有 {len(unsettled)} 笔在途/未终结切片单，持续撤单并等待券商确认",
                   code="intent.planner_error")
        return ""

    first_map.pop(iid, None)
    since = ok_since_map.setdefault(iid, now_ts)
    if now_ts - since < SETTLE_QUIET_S:
        return ""
    outcome, filled, avg = EI.finish_live_intent(
        iid, expire_reason=(intent.get("stop_reason") or "window_missed"), planned_volume=pf)
    if outcome in ("done", "expired"):
        ok_since_map.pop(iid, None)
        cancel_ts_map.pop(iid, None)
        if outcome == "done":
            logger.info("EXEC_INTENT LIVE DONE id=%s filled=%s avg=%.4f planned=%s",
                        iid, filled, avg, intent.get("planned_volume"))
        else:
            rsn = intent.get("stop_reason") or "window_missed"
            logger.warning("EXEC_INTENT EXPIRE id=%s reason=%s", iid, rsn)
            _alert(ctx, f"执行意图过期 task={intent.get('task_id')} intent={iid}",
                   f"窗口结束无成交 reason={rsn}", code="intent.expired")
        return outcome
    ok_since_map.pop(iid, None)
    return ""


def run_once(ctx: dict, *, now: datetime | None = None) -> dict:
    """EngineLoop 钩子：每 1s 扫描本任务到期意图。异常隔离，不中断主循环。"""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    tid = ctx.get("tid")
    strategy = ctx.get("strategy")
    if tid is None or strategy is None:
        return {"scanned": 0, "filled": 0, "expired": 0}
    market = ctx.get("market") or market_of_symbol(ctx.get("symbol") or "")
    spec = ctx.get("market_spec") or MarketSpec.of(market)
    is_paper = bool(ctx.get("exec_is_paper"))
    stats = {"scanned": 0, "filled": 0, "expired": 0}
    try:
        strategy._exec_intent_metrics = lambda: EI.intent_metrics(tid, now=datetime.now(timezone.utc))
        rows = EI.get_pending_intents(tid)
        stats["scanned"] = len(rows)
        now_ts = now.timestamp()
        for row0 in rows:
            iid = int(row0["id"])
            try:
                if is_paper:
                    outcome = ""
                    with EI.paper_intent_lock(iid):
                        cur = EI.get_intent(iid)
                        if cur and cur["status"] not in EI.STATUS_TERMINAL:
                            plan = _reconstruct_plan(cur, spec)
                            outcome = _execute_paper(ctx, cur, plan, spec, now, None)
                    if outcome == "done":
                        stats["filled"] += 1
                    elif outcome.startswith("expired:"):
                        stats["expired"] += 1
                        rsn = outcome.split(":", 1)[1]
                        if rsn == "risk_rejected":
                            _alert(ctx, f"执行意图拒单 task={tid} intent={iid}",
                                   "风控/合规拒或未发出，未产生成交", code="intent.rejected")
                        else:
                            _alert(ctx, f"执行意图过期 task={tid} intent={iid}",
                                   f"原因={rsn}，不隔日补单", code="intent.expired")
                    continue

                # live 分支：先恢复（含结算/停机态）再分流
                recovered_rows = _recover_slices(ctx, iid, EI.list_slices(iid), now_ts=now_ts)
                cur = EI.get_intent(iid)
                if not cur or cur["status"] in EI.STATUS_TERMINAL:
                    continue
                intent = cur
                plan = _reconstruct_plan(intent, spec)
                a, b = _parse_dt(intent.get("execute_after")), _parse_dt(intent.get("execute_by"))
                if a is None or b is None:
                    continue
                is_open = intent.get("exec_policy") == "next_open"
                eff_b = b + OPEN_DELAY if is_open else b
                settle_from = (eff_b + timedelta(seconds=15.0)) if is_open else b
                cache = ctx.setdefault("_win_basis_cache", {})
                info = None

                if now < settle_from and not intent.get("stop_reason"):
                    if now < a:
                        continue
                    if iid not in cache or now_ts - float(cache[iid][0]) >= 15.0:
                        info = window_basis(intent, plan, spec, ctx, now=now)
                        cache[iid] = (now_ts, info)
                    else:
                        info = cache[iid][1]
                    if info.get("suspended") and not is_open:
                        pl = (float(intent["planned_volume"])
                              if intent.get("planned_volume") and float(intent["planned_volume"]) > 0
                              else None)
                        EI.mark_intent_stopping(iid, "suspended", planned_volume=pl)
                        intent["stop_reason"] = "suspended"
                    else:
                        _execute_live(ctx, intent, plan, spec, now, info,
                                      slices_rows=recovered_rows)
                        if not intent.get("stop_reason"):
                            continue

                # 结算分支
                pf = float(intent.get("planned_volume") or 0)
                if pf <= 0:
                    ref_c = float((info or (cache.get(iid, (0, {}))[1] or {})).get("exec_ref_close") or 0)
                    _, pf = _planned_price_and_total(strategy, intent, spec, ctx, ref_c, now=now)
                outcome = _settle_live_intent(ctx, intent, now=now,
                                              planned_fallback=(pf if pf > 0 else None))
                if outcome == "done":
                    stats["filled"] += 1
                elif outcome == "expired":
                    stats["expired"] += 1
            except Exception as e:
                logger.warning("EXEC_INTENT 单条处理异常（隔离）task=%s intent=%s: %s",
                               tid, iid, e)
                _alert(ctx, f"执行意图异常 task={tid} intent={iid}", str(e)[:300],
                       code="intent.planner_error")
    except Exception as e:
        logger.warning("exec-planner 本轮异常（隔离）task=%s: %s", tid, e)
        _alert(ctx, f"执行计划器异常 task={tid}", str(e)[:300], code="intent.planner_error")
    return stats


def _alert(ctx: dict, title: str, body: str, *, code: str) -> None:
    fn = ctx.get("alert")
    if callable(fn):
        try:
            fn(title, body, code=code)
        except Exception as e:
            logger.warning("exec-planner 告警发送失败: %s", e)
