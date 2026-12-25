"""执行计划器（批237）——到期 exec_intent 的 paper/live 执行、对账与过期。

设计要点：
- paper：等到窗口末（now >= execute_by）才按全窗 VWAP/open 基准成交，与批236 回测同口径，
  杜绝窗口未走完的 VWAP 前视；
- live：窗口内按分钟切片投 td:cmd（同一咽喉），窗口结束按 trade_log 异步对账成交量价；
- 进程重启：executing 未过期者按 exec:intent:signals:{id} 游标跳过已投切片；
- 所有 IO 异常隔离（never break EngineLoop），指标与告警可见。
"""
from __future__ import annotations

import logging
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


def window_basis(intent: dict, plan: ExecutionPlan, spec: MarketSpec, ctx: dict) -> dict:
    """执行窗基准：VWAP/open/high/low/suspended + 前一业务日 close。"""
    ctx["exec_basis_fallback"] = False
    sym = intent["symbol"]
    a = _parse_dt(intent["execute_after"]) or datetime.now(timezone.utc)
    b = _parse_dt(intent["execute_by"]) or (a + timedelta(minutes=5))
    min_bars = _fetch_bars(ctx, "bar_1min", sym, a - timedelta(days=1), b + timedelta(days=1))
    first_day, last_day = spec.day_key(a), spec.day_key(b)
    min_bars = [x for x in min_bars
                if (lambda d: d is not None and first_day <= d <= last_day)(
                    _day_key(x.get("ts"), spec))]
    _now_ts = datetime.now(timezone.utc).timestamp()
    _bar_ts = [_bar_ts_aware(x.get("ts"), spec.tzinfo()).timestamp()
               for x in min_bars if _bar_ts_aware(x.get("ts"), spec.tzinfo()) is not None]
    _bar_ts = [t for t in _bar_ts if t <= _now_ts]
    if _bar_ts:
        ctx["exec_last_bar_ts"] = max(_bar_ts)
    basis_map = build_exec_basis_by_day(min_bars, plan, tzinfo=spec.tzinfo())
    day = spec.day_key(a)
    basis = basis_map.get(day)
    daily_bars = _fetch_bars(ctx, "bar_daily", sym, a - timedelta(days=10), b + timedelta(days=1))
    by_day_daily = {_day_key(x.get("ts"), spec): x for x in daily_bars}
    daily = by_day_daily.get(day) or {}
    days_sorted = sorted(d for d in by_day_daily if d and d < str(day))
    prev_close = float(by_day_daily[days_sorted[-1]].get("close") or 0) if days_sorted else 0.0
    if basis is not None and basis.get("suspended"):
        return {"exec_price": None, "basis": "open", "exec_fallback": "",
                "fallback_reason": "suspended", "exec_high": None, "exec_low": None,
                "exec_ref_close": prev_close, "suspended": True}
    if basis is None:
        # 窗口无任何分钟 bar → 降级下一交易日日线 open（§4.1），并非停牌
        price = float(daily.get("open") or 0)
        ctx["exec_basis_fallback"] = True
        return {"exec_price": price or None, "basis": "open",
                "exec_fallback": "open" if intent.get("exec_policy") == "next_vwap" else "",
                "fallback_reason": "no_minute_bars", "exec_high": None, "exec_low": None,
                "exec_ref_close": prev_close, "suspended": False}
    is_vwap = intent.get("exec_policy") == "next_vwap"
    if is_vwap and basis.get("basis") == "vwap" and basis.get("vwap"):
        price, bname, fb = float(basis["vwap"]), "vwap", ""
    else:
        raw = basis.get("open")
        price = float(raw or 0) or float(daily.get("open") or 0)
        bname, fb = "open", ("open" if is_vwap else "")
        if price <= 0:
            return {"exec_price": None, "basis": bname, "exec_fallback": fb,
                    "fallback_reason": basis.get("fallback_reason") or "no_price",
                    "exec_high": None, "exec_low": None, "exec_ref_close": prev_close,
                    "suspended": False}
    return {
        "exec_price": price, "basis": bname, "exec_fallback": fb,
        "fallback_reason": basis.get("fallback_reason") or "",
        "exec_high": basis.get("high"), "exec_low": basis.get("low"),
        "exec_ref_close": prev_close, "suspended": False,
    }


def _limit_locked(action: str, price: float, high, low, ref_close: float) -> bool:
    if not ref_close or high is None or low is None or float(high) != float(low) or float(high) <= 0:
        return False
    one_word = float(high)
    return (action == "BUY" and one_word > ref_close and price >= one_word) or (
        action == "SELL" and one_word < ref_close and price <= one_word)


def _resolve_volume(strategy, intent: dict, exec_price: float) -> float:
    rules = {
        "volume_type": intent.get("volume_type") or "SHARES",
        "volume": intent.get("volume") or 100,
        "volume_pct": intent.get("volume_pct") or 10,
    }
    old = getattr(strategy, "_execution_rules", None)
    strategy._execution_rules = rules
    try:
        if rules["volume_type"] == "SHARES" and intent.get("volume_explicit"):
            return float(intent["volume_explicit"])
        return float(strategy._resolve_volume(
            Signal(action=Action[intent["action"]], volume=0), exec_price))
    finally:
        strategy._execution_rules = old


def _signal_from_intent(intent: dict, *, action=None, volume: float = 0,
                        price: float = 0, audit: str = ""):
    sig = Signal(action=Action[action or intent["action"]], volume=volume, price=price,
                 reason=str(intent.get("reason") or "")[:400])
    sig.price_type = intent.get("price_type") or "LIMIT"
    sig.order_validity = intent.get("order_validity") or "DAY"
    sig._exec_audit = audit
    sig._ctx_explicit = True
    return sig


def _execute_paper(ctx: dict, intent: dict, plan: ExecutionPlan, spec: MarketSpec,
                   now: datetime, info: dict) -> bool:
    strategy = ctx["strategy"]
    price = info["exec_price"]
    if price is None or price <= 0:
        EI.transition(intent["id"], status="expired", expire_reason="no_price")
        logger.warning("EXEC_INTENT EXPIRE id=%s reason=no_price", intent["id"])
        return False
    if _limit_locked(intent["action"], price, info["exec_high"], info["exec_low"],
                     info["exec_ref_close"]):
        EI.transition(intent["id"], status="expired", expire_reason="limit_lock")
        logger.warning("EXEC_INTENT EXPIRE id=%s reason=limit_lock", intent["id"])
        return False
    vol = _resolve_volume(strategy, intent, price)
    if intent["action"] == "SELL":
        provider = getattr(strategy, "_bt_portfolio_provider", None)
        sellable = provider()[1] if provider is not None else strategy._held_volume()
        if not strategy._is_crypto():
            sellable = int(sellable)
        if vol > sellable:
            logger.info("EXEC_INTENT SELL 截断到可卖仓 %s（请求 %s，T+1 冻结）", sellable, vol)
            vol = float(sellable)
    if vol <= 0:
        EI.transition(intent["id"], status="expired", expire_reason="no_volume_or_sellable")
        logger.warning("EXEC_INTENT EXPIRE id=%s reason=no_volume_or_sellable", intent["id"])
        return False
    if not strategy._is_crypto():
        vol = int(vol)
    exec_ts = aware_iso(now, spec.tzinfo())
    audit = EI.reason_tag(intent["id"], exec_ts=exec_ts, basis=info["basis"],
                          exec_fallback=info["exec_fallback"],
                          signal_ts=str(intent.get("knowledge_ts") or ""))
    sig = _signal_from_intent(intent, volume=vol, price=price, audit=audit)
    try:
        order_id = strategy.place_order(sig, _exec_gateway_bypass=True)
    except Exception as e:
        logger.warning("EXEC_INTENT paper 下单异常 id=%s: %s", intent["id"], e)
        EI.transition(intent["id"], status="expired", expire_reason="risk_rejected",
                      expected_states=("executing",))
        _alert(ctx, f"执行意图拒单 task={intent['task_id']} intent={intent['id']}",
               f"paper 下单异常: {str(e)[:200]}", code="intent.rejected")
        return False
    if not order_id:
        # 风控/WAL/合规拒绝 → 绝不可伪报成交
        EI.transition(intent["id"], status="expired", expire_reason="risk_rejected",
                      expected_states=("executing",))
        logger.warning("EXEC_INTENT EXPIRE id=%s reason=risk_rejected（place_order 未成交）",
                       intent["id"])
        _alert(ctx, f"执行意图拒单 task={intent['task_id']} intent={intent['id']}",
               "paper 风控或 WAL 拒绝，未产生成交", code="intent.rejected")
        return False
    if not EI.transition(intent["id"], status="done", planned_volume=float(vol),
                         filled_volume=float(vol), avg_fill_price=float(price),
                         expected_states=("executing",)):
        return False
    logger.info("EXEC_INTENT FILL id=%s task=%s %s volume=%s price=%.4f basis=%s "
                "exec_fallback=%s signal_ts=%s exec_ts=%s",
                intent["id"], intent["task_id"], intent["action"], vol, price,
                info["basis"], info["exec_fallback"], intent.get("knowledge_ts"), exec_ts)
    return True


def _slice_due_times(plan: ExecutionPlan, slices: int) -> list[datetime]:
    """按 plan.sessions 展开前 slices 个分钟切片起点（跨午休逐时钟段展开）。"""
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


def _slice_volumes(total: float, slices: int, *, is_crypto: bool) -> list[float]:
    """整手对齐切片量，尾片吃余量（A 股不足 N 手时自动减少片数）。"""
    if is_crypto:
        return [total / slices] * slices
    lot = 100
    aligned = int(total // lot) * lot   # 向下取整，绝不超计划量（防超卖/超买）
    if aligned <= 0:
        return []
    n = max(1, min(slices, int(aligned // lot)))
    base = int(round((aligned / n) / lot)) * lot
    vols = [float(base)] * n
    vols[-1] = float(aligned - base * (n - 1))
    return vols


def _elapsed_basis(intent: dict, plan: ExecutionPlan, spec: MarketSpec,
                   ctx: dict, now: datetime) -> tuple[float, float | None, float | None]:
    """实时切片价/高低：仅用已走过分钟 bar / 当前 tick，严禁全窗未来 VWAP/high/low。"""
    a = _parse_dt(intent.get("execute_after")) or now
    bars = _fetch_bars(ctx, "bar_1min", intent["symbol"],
                       a - timedelta(days=1), now + timedelta(minutes=1))
    elapsed = []
    for b in bars:
        dt = _bar_ts_aware(b.get("ts"), spec.tzinfo())
        if dt is not None and a <= dt <= now:
            elapsed.append(b)
    if not elapsed:
        return float((ctx.get("latest_tick") or {}).get("last_price") or 0), None, None
    vol = sum(float(b.get("volume") or 0) for b in elapsed)
    if vol > 0:
        amt = sum(float(b.get("amount") or 0) for b in elapsed)
        px = (amt if amt > 0 else
              sum(float(b.get("close") or 0) * float(b.get("volume") or 0) for b in elapsed)) / vol
    else:
        px = float(elapsed[-1].get("close") or 0)
    highs = [float(b.get("high") or 0) for b in elapsed if float(b.get("high") or 0) > 0]
    lows = [float(b.get("low") or 0) for b in elapsed if float(b.get("low") or 0) > 0]
    return px, (max(highs) if highs else None), (min(lows) if lows else None)


def _execute_live(ctx: dict, intent: dict, plan: ExecutionPlan, spec: MarketSpec,
                  now: datetime, info: dict) -> bool:
    strategy = ctx["strategy"]
    iid = int(intent["id"])
    sent = EI.get_signal_ids(iid)
    if sent is None:
        # 游标不可读=无法判定已投切片，fail-closed 终态化（防重启重复发单）
        EI.transition(iid, status="failed", expected_states=("pending", "executing"))
        _alert(ctx, f"执行意图游标异常 task={intent['task_id']} intent={iid}",
               "signal_id 游标读取失败，终止切片防重启重复", code="intent.planner_error")
        return False
    done_slices = len(sent)
    ref_close = float(info.get("exec_ref_close") or 0)
    planned = float(intent.get("planned_volume") or 0) or float(intent.get("volume_explicit") or 0)
    if planned <= 0:
        e_px, _, _ = _elapsed_basis(intent, plan, spec, ctx, now)
        # 只用已走价/前一业务日收盘定计划量，绝不用全窗 VWAP 前视
        planned = _resolve_volume(strategy, intent, e_px or ref_close)
    if planned <= 0:
        EI.transition(iid, status="expired", expire_reason="no_volume_or_sellable",
                      expected_states=("pending", "executing"))
        return False
    is_crypto = bool(strategy._is_crypto())
    is_open = intent.get("exec_policy") == "next_open"
    if is_open:
        # 竞价窗结束后等首根已收分钟 bar（09:30）取开盘基准 1 片投出（不猜价、不空转过期）
        b = _parse_dt(intent.get("execute_by"))
        if b is None or now < b + OPEN_DELAY:
            return True
        due = [b + OPEN_DELAY]
        vols = _slice_volumes(planned, 1, is_crypto=is_crypto)
    else:
        slices = max(1, min(int(plan.slices or 1),
                            int(planned // 100) if not is_crypto else int(plan.slices or 1)))
        due = _slice_due_times(plan, slices)
        vols = _slice_volumes(planned, slices, is_crypto=is_crypto)
    if intent.get("status") == "pending":
        if not EI.transition(iid, status="executing", planned_volume=planned,
                             expected_states=("pending",)):
            return False
    for k, (when, v) in enumerate(zip(due, vols)):
        if k < done_slices or now < when or v <= 0:
            continue
        if ctx.get("closing") and ctx["closing"].is_set():
            break
        if ctx.get("stop_check") and ctx["stop_check"]():
            break
        px, hi, lo = _elapsed_basis(intent, plan, spec, ctx, now)
        if px <= 0:
            logger.warning("EXEC_INTENT live 切片无有效价 id=%s k=%s（等待下一秒）", iid, k)
            continue
        if _limit_locked(intent["action"], px, hi, lo, ref_close):
            EI.transition(iid, status="expired", expire_reason="limit_lock",
                          expected_states=("executing",))
            logger.warning("EXEC_INTENT EXPIRE id=%s reason=limit_lock（live 已走 bar）", iid)
            return False
        tag = f" slice={k+1}/{len(vols)}"
        audit = EI.reason_tag(iid, exec_ts=aware_iso(now, spec.tzinfo()),
                              basis=info["basis"], exec_fallback=info["exec_fallback"],
                              signal_ts=str(intent.get("knowledge_ts") or "")) + tag
        sig = _signal_from_intent(intent, volume=v, price=px, audit=audit)
        sig.reason = (sig.reason + f" | intent_id={iid}{tag}").strip()
        try:
            sid = strategy.place_order(sig, _exec_gateway_bypass=True)
        except Exception as e:
            logger.warning("EXEC_INTENT live 切片异常 id=%s k=%s: %s", iid, k, e)
            continue
        if sid is None:
            logger.warning("EXEC_INTENT live 切片未返回 signal_id id=%s k=%s（停本轮防重复）", iid, k)
            continue
        if not EI.record_signal_id(iid, sid):
            logger.error("EXEC_INTENT 切片游标写入失败 id=%s k=%s，终态 failed 防重复", iid, k)
            EI.transition(iid, status="failed", expected_states=("pending", "executing"))
            _alert(ctx, f"执行意图游标异常 task={intent['task_id']} intent={iid}",
                   "signal_id 游标写入失败，已终止后续切片", code="intent.planner_error")
            return False
    return True


def _finalize_live(ctx: dict, intent: dict, *, now: datetime,
                   reason: str = "window_missed") -> str:
    """返回终态：'done' / 'expired' / ''（游标不可用或 CAS 失败）。"""
    sig_ids = EI.get_signal_ids(int(intent["id"]))
    if sig_ids is None:
        EI.transition(int(intent["id"]), status="failed",
                      expected_states=("pending", "executing"))
        _alert(ctx, f"执行意图对账异常 task={intent['task_id']} intent={intent['id']}",
               "signal_id 游标不可读，无法对账", code="intent.planner_error")
        return ""
    filled, avg = EI.reconcile_live_fills(sig_ids)
    if filled > 0:
        ok = EI.transition(int(intent["id"]), status="done", filled_volume=filled,
                           avg_fill_price=avg, expected_states=("pending", "executing"))
        logger.info("EXEC_INTENT LIVE DONE id=%s filled=%s avg=%.4f planned=%s",
                    intent["id"], filled, avg, intent.get("planned_volume"))
        return "done" if ok else ""
    b = _parse_dt(intent.get("execute_by"))
    if sig_ids and b and now <= b + timedelta(minutes=5) and EI.has_open_orders(sig_ids):
        # 已投切片仍在场未决：成交回报可能迟到，延后终态化（防误报 expired）
        return ""
    ok = EI.transition(int(intent["id"]), status="expired", expire_reason=reason,
                       expected_states=("pending", "executing"))
    logger.warning("EXEC_INTENT EXPIRE id=%s reason=%s filled=0", intent["id"], reason)
    return "expired" if ok else ""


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
        for intent in rows:
            iid = int(intent["id"])
            try:
                plan = _reconstruct_plan(intent, spec)
                a, b = _parse_dt(intent["execute_after"]), _parse_dt(intent["execute_by"])
                if a is None or b is None:
                    continue
                is_open = intent.get("exec_policy") == "next_open"
                deadline_delta = timedelta(seconds=OPEN_GRACE_S if is_open else GRACE_S)
                if now > b + deadline_delta:
                    if is_paper:
                        if EI.transition(iid, status="expired", expire_reason="window_missed",
                                         expected_states=("pending", "executing")):
                            stats["expired"] += 1
                            logger.warning("EXEC_INTENT EXPIRE id=%s reason=window_missed", iid)
                            _alert(ctx, f"执行意图过期 task={tid} intent={iid}",
                                   "超过窗口截止未成交，不隔日补单", code="intent.expired")
                    else:
                        final = _finalize_live(ctx, intent, now=now)
                        if final == "done":
                            stats["filled"] += 1
                        elif final == "expired":
                            stats["expired"] += 1
                            _alert(ctx, f"执行意图过期 task={tid} intent={iid}",
                                   "窗口结束且无成交回报，不隔日补单", code="intent.expired")
                    continue
                if is_paper:
                    # paper 等整窗走完再按全窗 VWAP/open 基准成交（防前视，对齐批236）
                    sess0 = _parse_dt(plan.sessions[0][0]) if plan.sessions else a
                    ready_at = (b + OPEN_DELAY if is_open else max(b, sess0 or b))
                    if now < ready_at:
                        continue
                    if intent.get("status") == "pending":
                        if not EI.transition(iid, status="executing",
                                             expected_states=("pending",)):
                            continue
                    info = window_basis(intent, plan, spec, ctx)
                    if info["suspended"]:
                        EI.transition(iid, status="expired", expire_reason="suspended",
                                      expected_states=("executing",))
                        stats["expired"] += 1
                        logger.warning("EXEC_INTENT EXPIRE id=%s reason=suspended", iid)
                        continue
                    if _execute_paper(ctx, intent, plan, spec, now, info):
                        stats["filled"] += 1
                else:
                    if now < a:
                        continue
                    info = window_basis(intent, plan, spec, ctx)
                    if info["suspended"]:
                        EI.transition(iid, status="expired", expire_reason="suspended",
                                      expected_states=("pending", "executing"))
                        stats["expired"] += 1
                        continue
                    if _execute_live(ctx, intent, plan, spec, now, info):
                        stats["filled"] += 1
            except Exception as e:
                logger.warning("EXEC_INTENT 单条处理异常（隔离）task=%s intent=%s: %s", tid, iid, e)
                _alert(ctx, f"执行意图异常 task={tid} intent={iid}", str(e)[:300],
                       code="intent.planner_error")
        m = EI.intent_metrics(tid, now=now)
        if m["expired_count"] > 0 and m["pending_count"] == 0:
            logger.info("EXEC_INTENT metrics task=%s %s", tid, m)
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
