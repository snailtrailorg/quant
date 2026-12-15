"""完整性扫描快照表的 SQL 访问（层1——只做 SQL，不碰计算链/编排）。

方案《完整性扫描持久化和策略回补UI》§3/§4：
- 快照表是缓存不是事实真源；计算链编排落 web_api 层4（层4→层3 缺口视图重同步入口→本模块单向）。
- `get_open_gaps` 是 sync_gap 的**只读消费**（合法先例 integrity.py:206
  repair_suggestions_bulk）——禁读闸钉的是 engine.py 内"窗口/期望集计算禁读 sync_gap"，
  只读展示端点不触闸。
"""
from __future__ import annotations

import logging

from src.data_platform.db import get_conn, get_conn_for_heavy_read
from src.data_platform.integrity import (
    expected_bars, sync_floor, delist_map_bulk, is_crypto,
    suspend_days_bulk, repair_suggestions_bulk,
)

logger = logging.getLogger(__name__)


def replace_all(freq: str, sid: str, rows: list[dict]) -> None:
    """V2-6：单事务 full refresh——扫描前 truncate 目标 sid + 清 symbol 漂移旧行 + 插入。

    两个 DELETE：①按 sid 清该类别全部旧行（full refresh：源数据删了重扫自然消失）；
    ②按本次 symbol 集清 sid 漂移旧行（sid=NULL 未分类行补登记后归位，防 INSERT 撞 UNIQUE
    ——审稿 P1 历史坑）。两者都只删不插、并集相同；INSERT 在后，孤儿不冲突。
    sid=NULL 孤例两刀都碰不到（三值逻辑+symbol 不在本次集），机制上接受滞留，由迁移清。
    """
    if not rows:
        # 空集保护（审稿 B P1）：symbol 集为空时不清空该 sid 快照（保留旧数据+告警）
        import logging
        logging.getLogger(__name__).warning(
            "replace_all 空 rows：freq=%s sid=%s 跳过 full refresh（不清空快照）", freq, sid)
        return
    syms = [r["symbol"] for r in rows]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM integrity_snapshot WHERE freq=%s AND sid=%s", (freq, sid))
            cur.execute("DELETE FROM integrity_snapshot WHERE freq=%s AND symbol=ANY(%s)",
                        (freq, syms))
            cur.executemany(
                    "INSERT INTO integrity_snapshot "
                    "(freq, sid, symbol, local_count, first, last, expected, suspended_days, "
                    " pct, status, gap_segments, gap_days, suggested_strategy, scanned_at) "
                    "VALUES (%(freq)s, %(sid)s, %(symbol)s, %(local_count)s, %(first)s, %(last)s, "
                    "%(expected)s, %(suspended_days)s, %(pct)s, %(status)s, "
                    "%(gap_segments)s, %(gap_days)s, %(suggested_strategy)s, %(scanned_at)s)",
                    rows)
        conn.commit()


def upsert_one(row: dict) -> None:
    """单行 upsert（回补后局部刷新用；ON CONFLICT 键 (freq, symbol)）。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO integrity_snapshot "
                "(freq, sid, symbol, local_count, first, last, expected, suspended_days, "
                " pct, status, gap_segments, gap_days, suggested_strategy, scanned_at) "
                "VALUES (%(freq)s, %(sid)s, %(symbol)s, %(local_count)s, %(first)s, %(last)s, "
                "%(expected)s, %(suspended_days)s, %(pct)s, %(status)s, "
                "%(gap_segments)s, %(gap_days)s, %(suggested_strategy)s, %(scanned_at)s) "
                "ON CONFLICT (freq, symbol) DO UPDATE SET "
                "sid=EXCLUDED.sid, "
                "local_count=EXCLUDED.local_count, first=EXCLUDED.first, last=EXCLUDED.last, "
                "expected=EXCLUDED.expected, suspended_days=EXCLUDED.suspended_days, "
                "pct=EXCLUDED.pct, status=EXCLUDED.status, "
                "gap_segments=EXCLUDED.gap_segments, gap_days=EXCLUDED.gap_days, "
                "suggested_strategy=EXCLUDED.suggested_strategy, scanned_at=EXCLUDED.scanned_at",
                row)
        conn.commit()


def read_all(freq: str, sid: str | None = None) -> list[dict]:
    """读快照（GET /data-integrity、gaps、plan_repair 用；空表=未扫描）。
    sid 可选收窄（V2-5）；sid=None 保持原语义。返回行带 sid 字段。"""
    sql = (
        "SELECT symbol, sid, local_count, first, last, expected, suspended_days, pct, status, "
        "gap_segments, gap_days, suggested_strategy, scanned_at "
        "FROM integrity_snapshot WHERE freq=%s")
    args: tuple = (freq,)
    if sid is not None:
        sql += " AND sid=%s"
        args = (freq, sid)
    sql += " ORDER BY symbol"
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [{"symbol": r[0], "sid": r[1], "local_count": r[2],
             "first": str(r[3]) if r[3] else None, "last": str(r[4]) if r[4] else None,
             "expected": r[5], "suspended_days": r[6], "pct": float(r[7]), "status": r[8],
             "gap_segments": r[9], "gap_days": r[10], "suggested_strategy": r[11],
             "scanned_at": str(r[12]) if r[12] else None} for r in rows]


def _to_ymd(value) -> str | None:
    """日期归一成 YYYYMMDD 字符串：兼容 date/datetime 与 str（YYYYMMDD 或 YYYY-MM-DD）。

    market_meta.inception 来自 _get_list_date（返回 str），source_earliest 来自
    adapter.available_range（可能是 str 或 date）——统一此处，杜绝 strftime 类型事故。
    """
    if value is None or value == "":
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y%m%d")
    s = str(value)[:10].replace("-", "")
    return s if len(s) == 8 and s.isdigit() else None


def plan_repair(freq: str, th=None, market_meta: dict | None = None,
                sid: str | None = None) -> dict:
    """从快照构造画像→策略选择器→执行计划（零重活：读快照 <0.1s，禁 _compute_integrity 全量）。

    重构 I7：market_meta 由层3 M2 构造注入（inception/source_earliest）——画像字段
    early_gap/in_source_range 从真源算而非硬编码 False，选择器判据 2/5 全可达。
    V2-5：sid 给定时只读该数据集的快照行（与其 retention 边界一致，消除"全 freq 算单 sid 裁"错配）。
    th 由调用方（层3/4）传入（层1 不 import 层3 lazy_repair）。
    """
    from src.data_platform.gap_profile import RawGap, profile_gaps, select_repair_strategy
    from src.data_platform.integrity import sync_floor
    from src.data_platform.sync_constraints import check_retention
    market_meta = market_meta or {}
    sid_for_retention = market_meta.get("_sid")
    rows = read_all(freq, sid=sid)
    floor = sync_floor()
    gaps: list[RawGap] = []
    policy_discarded = 0
    discard_reasons: list[str] = []
    for r in rows:
        if float(r.get("pct") or 0) >= 100 or not r.get("first") or not r.get("last"):
            continue
        sym = r["symbol"]
        start = str(r["first"])[:10].replace("-", "")
        meta = market_meta.get(sym) or {}
        inception = _to_ymd(meta.get("inception"))
        source_earliest = _to_ymd(meta.get("source_earliest"))
        # 画像字段从真源算（I7）：_build_market_meta 注入的 inception/source_earliest
        # 可能是 str(YYYYMMDD，_get_list_date 返回)或 date——统一成 YYYYMMDD 再比。
        early_gap = bool(inception and start <= inception)
        in_source_range = bool(source_earliest is None or start >= source_earliest)
        # policy_discard（I10 全路径一致）：全局地板前 或 落在 per-sid retention 裁剪窗内。
        # sid 由层3 M2 经 market_meta._sid 注入（层1 不 import 层3）；M10.check_retention 唯一判定源。
        rc = check_retention(sid_for_retention, start) if sid_for_retention else None
        policy_discard = (bool(floor and start < floor.strftime("%Y%m%d"))
                          or bool(rc and not rc.ok))
        if policy_discard:
            policy_discarded += 1
            # 裁剪原因取自唯一判定源 M10.check_retention（I9），回填进度 note 让用户可见
            if rc and getattr(rc, "reason", None) and rc.reason not in discard_reasons:
                discard_reasons.append(rc.reason)
            continue   # 地板前/裁剪窗内=主动不保留，不进回补清单（防复活已裁数据，I10）
        gaps.append(RawGap(
            symbol=sym, start=start,
            end=str(r["last"])[:10].replace("-", ""),
            trading_days=max(1, int(r.get("expected") or 0) - int(r.get("local_count") or 0)),
            in_source_range=in_source_range, policy_discard=policy_discard, early_gap=early_gap))
    detail = f"（{'；'.join(discard_reasons)}）" if discard_reasons else ""
    profile = profile_gaps(gaps)
    if profile is None:
        reason = (f"全部 {policy_discarded} 段受地板/retention 限制（主动不保留），无需回补{detail}"
                  if policy_discarded else "无缺口（快照真源）")
        return {"strategy": "不补", "reason": reason, "affected_symbols": [],
                "policy_discarded": policy_discarded, "note": reason}
    plan = select_repair_strategy(profile, th)
    starts = sorted(g.start for g in gaps)
    return {"strategy": plan.strategy, "reason": plan.reason,
            "api_calls": plan.api_calls, "rows": plan.rows,
            "affected_symbols": sorted({g.symbol for g in gaps}),
            "backfill_from": starts[0] if starts else None,
            "policy_discarded": policy_discarded,
            "note": (f"受地板/retention 限制跳过 {policy_discarded} 段（主动不保留）{detail}"
                     if policy_discarded else "")}


def sid_for_symbol(symbol: str, fallback: str) -> str:
    """按 SM category 真源判定该标的的 daily sid（新品类归一，禁前端后缀猜）。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        r = conn.execute("SELECT category FROM security_master WHERE vt_symbol=%s", (symbol,)).fetchone()
    cat = r[0] if r else ""
    mapping = {"stock": "astock_daily", "convertible": "cb_daily",
               "listed_fund": "listed_fund_daily", "fund": "listed_fund_daily",
               "reits": "listed_fund_daily"}
    if symbol.endswith(".XBIN"):
        return "binance_perp_daily"
    if symbol.endswith(".XOKX"):
        return "okx_perp_daily"
    return mapping.get(cat, fallback)


def _sid_from_cat_freq(symbol: str, cat: str, freq: str) -> str | None:
    """纯派生（不查 DB）：category + 后缀 + freq → sid。单行/批量共用唯一口径（防漂移）。"""
    if not symbol:
        return None
    crypto = symbol.endswith(".XBIN") or symbol.endswith(".XOKX")
    daily_map = {"stock": "astock_daily", "convertible": "cb_daily",
                 "listed_fund": "listed_fund_daily", "fund": "listed_fund_daily",
                 "reits": "listed_fund_daily"}
    if freq == "1D":
        if symbol.endswith(".XBIN"):
            return "binance_perp_daily"
        if symbol.endswith(".XOKX"):
            return "okx_perp_daily"
        return daily_map.get(cat)
    if freq == "1min":
        return "binance_perp_1min" if symbol.endswith(".XBIN") else (
            "okx_perp_1min" if symbol.endswith(".XOKX") else "astock_minute")
    if freq == "5min":
        return "astock_minute_5min" if not crypto else None
    return None


def sid_for_integrity_row(symbol: str, freq: str) -> str | None:
    """按 SM category + freq 真源判定完整性某行的 daily/minute sid（禁前端后缀猜）。

    双盲审 P0：DataIntegrity 行级修复曾前端按后缀猜 sid，convertible/fund 全误投
    astock_daily。统一按 category 归一、freq 决定 daily/分钟族，未登记=None（fail-safe）。
    """
    if not symbol:
        return None
    # crypto 不依赖 SM（后缀即真源），避免无谓 DB 查询
    if symbol.endswith(".XBIN") or symbol.endswith(".XOKX"):
        return _sid_from_cat_freq(symbol, "", freq)
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        r = conn.execute("SELECT category FROM security_master WHERE vt_symbol=%s", (symbol,)).fetchone()
    return _sid_from_cat_freq(symbol, r[0] if r else "", freq)


def symbols_for_sid(sid: str, freq: str) -> list[str]:
    """V2-5：sid→symbol 集合（D1 按 sid 扫描所需，sid_for_integrity_row 的反方向）。

    层1：日历系 sid 从 security_master 按 category 查 vt_symbol（零 N+1，一次 ANY 查询）；
    加密 sid 按后缀查。SM 未登记 symbol 不进任何 sid（归 __unclassified__，不扫）。
    与 sid_for_integrity_row 双向对拍由单测钉死（category×后缀×freq 含 NULL）。
    """
    # symbol 集合统一从 SM 取（几千行，远快于 bar_1D 1800万行 LIKE 全表扫——审稿 P1）。
    # 加密 sid：按 exchange 取（BTC.XBIN 的 exchange='XBIN'）；日历系：按 category。
    exch_by_sid = {"binance_perp_daily": "XBIN", "okx_perp_daily": "XOKX",
                   "binance_perp_1min": "XBIN", "okx_perp_1min": "XOKX"}
    cat_by_sid = {
        "astock_daily": "stock", "cb_daily": "convertible",
        "listed_fund_daily": ("listed_fund", "fund", "reits"),
        "astock_minute": "stock", "astock_minute_5min": "stock",
    }
    exch = exch_by_sid.get(sid)
    with get_conn() as conn:
        if exch:
            return [r[0] for r in conn.execute(
                "SELECT vt_symbol FROM security_master WHERE exchange = %s", (exch,)).fetchall()]
        cats = cat_by_sid.get(sid)
        if not cats:
            return []
        if isinstance(cats, str):
            cats = (cats,)
        return [r[0] for r in conn.execute(
            "SELECT vt_symbol FROM security_master WHERE category = ANY(%s)",
            (list(cats),)).fetchall()]


def sid_for_integrity_rows(rows: list[dict]) -> list[dict]:
    """V2-5：批量 symbol→sid 填行（扫描落库用，零 N+1）。

    一次批量查 SM category（WHERE vt_symbol=ANY），复用 sid_for_symbol 映射口径；
    加密按后缀；未登记→sid=None（存库不丢，warning 计数）。
    """
    if not rows:
        return rows
    syms = [r["symbol"] for r in rows]
    with get_conn() as conn:
        cats = {r[0]: r[1] for r in conn.execute(
            "SELECT vt_symbol, category FROM security_master WHERE vt_symbol = ANY(%s)",
            (syms,)).fetchall()}
    freq = rows[0].get("freq", "1D")   # scan 批次同 freq（scan 端点单一 freq 调用）
    for r in rows:
        r["sid"] = _sid_from_cat_freq(r["symbol"], cats.get(r["symbol"], ""), freq)
    return rows


def compute_integrity_items(freq: str, sid: str | None = None) -> dict:
    """完整性计算链（层1 单一真源、纯算不写库）——risk.py 扫描端点 + 回补刷新共用。

    搬自 risk.py:_compute_integrity（V2-8 下沉），含 D2「退市地板前判完整」豁免。
    freq: 1D / 1min / 5min；sid 给定时按该数据集 symbol 子集聚合（sid=None 全 freq）。
    返回 {items:[{symbol,local_count,first,last,expected,pct,status,suspended_days,
    suggested_strategy,...}], summary, error?}；status: complete(>=99%)/partial(>0%)/missing(0)。
    """
    if freq not in ("1D", "1min", "5min"):
        return {"error": "freq 必须是 1D/1min/5min"}
    table = "bar_1D" if freq == "1D" else f"bar_{freq}"
    _floor = sync_floor()
    _syms: list[str] | None = None
    if sid is not None:
        _syms = symbols_for_sid(sid, freq)
        if not _syms:
            return {"items": [], "summary": {"total": 0, "complete": 0, "partial": 0, "missing": 0}}
    try:
        with get_conn_for_heavy_read() as conn:
            _where = " WHERE symbol = ANY(%(syms)s)" if _syms is not None else ""
            cur = conn.execute(
                f"SELECT symbol, count(*), "
                f"count(*) FILTER (WHERE ts >= %(floor)s::timestamp), "
                f"(min(ts) AT TIME ZONE 'Asia/Shanghai')::date, "
                f"(max(ts) AT TIME ZONE 'Asia/Shanghai')::date "
                f"FROM {table}{_where} GROUP BY symbol ORDER BY symbol",
                {"floor": _floor, "syms": _syms})
            rows = cur.fetchall()
            cur = conn.execute("SELECT cal_date FROM trade_cal WHERE is_open=1 ORDER BY cal_date")
            day_set = [r[0] for r in cur.fetchall()]
    except Exception as e:
        logger.exception("data-integrity 查询失败（freq=%s table=%s）", freq, table)
        return {"items": [], "summary": {"total": 0, "complete": 0, "partial": 0, "missing": 0},
                "error": f"{type(e).__name__}: {str(e)[:160]}"}

    from datetime import date as _d
    items = []
    complete = partial = missing = 0
    _vt_syms = {r[0] for r in rows}
    _suggest = repair_suggestions_bulk(_vt_syms)
    _non_crypto = {s for s in _vt_syms if not is_crypto(s)}
    _susp = (suspend_days_bulk(min((r[3] for r in rows if r[3]), default=_d(2000, 1, 1)),
                               _d.today(), _non_crypto)
             if _non_crypto else {})
    _delist = delist_map_bulk(()) if (sid and sid.startswith(("binance", "okx"))) else delist_map_bulk()
    _suspended_total = 0
    for sym, cnt, cnt_eff, first, last in rows:
        # D2（A P1）：退市日与「地板前退市」判据必须在 for 首行算——无bar分支之前就要取到。
        _dl = _delist.get(sym)
        # V2-9：地板前无数据属正常的历史品种，无论有无退市登记一律 complete。
        # ①有退市日且退市在地板前（V2-8 原逻辑）②无退市登记但 bar 末日在地板前（老分级基金等）。
        _pre_floor_history = (_floor is not None) and (
            (_dl is not None and _dl < _floor)
            or (_dl is None and last is not None and last < _floor))
        if (not first or not last or cnt == 0) and _pre_floor_history:
            complete += 1
            items.append({"symbol": sym, "local_count": cnt, "first": None, "last": None,
                          "expected": 0, "pct": 100, "status": "complete",
                          "suspended_days": 0, "gap_segments": 0, "gap_days": 0,
                          "raw_expected": 0, "suggested_strategy": _suggest.get(sym)})
            continue
        if not first or not last or cnt == 0:
            missing += 1
            items.append({"symbol": sym, "local_count": cnt, "first": None, "last": None,
                          "expected": 0, "pct": 0, "status": "missing",
                          "suspended_days": 0, "raw_expected": 0})
            continue
        _last_eff = min(last, _dl) if (_dl is not None and _dl < last) else last
        _first_eff = max(first, _floor) if _floor else first
        _cnt_eff = cnt_eff if _floor is not None else cnt
        if _last_eff < _first_eff and _pre_floor_history:
            complete += 1
            items.append({"symbol": sym, "local_count": cnt, "first": first, "last": last,
                          "expected": 0, "pct": 100, "status": "complete",
                          "suspended_days": 0, "gap_segments": 0, "gap_days": 0,
                          "raw_expected": 0, "suggested_strategy": _suggest.get(sym)})
            continue
        if _last_eff < _first_eff:
            missing += 1
            items.append({"symbol": sym, "local_count": cnt, "first": first, "last": last,
                          "expected": 0, "pct": 0, "status": "missing",
                          "suspended_days": len(_susp.get(sym) or []), "raw_expected": 0})
            continue
        _susp_eff = [d for d in (_susp.get(sym) or []) if d >= _first_eff]
        expected = expected_bars(freq, sym, _first_eff, _last_eff, day_set,
                                 day_set[0] if day_set else None,
                                 day_set[-1] if day_set else None,
                                 suspend_days=_susp_eff)
        raw_expected = expected_bars(freq, sym, _first_eff, _last_eff, day_set,
                                     day_set[0] if day_set else None,
                                     day_set[-1] if day_set else None,
                                     suspend_days=None)
        _susp_n = len(_susp_eff)
        _suspended_total += _susp_n
        pct = round(_cnt_eff / expected * 100, 1) if expected else 0
        status = "complete" if pct >= 99 else ("partial" if pct > 0 else "missing")
        if status == "complete":
            complete += 1
        elif status == "partial":
            partial += 1
        else:
            missing += 1
        items.append({"symbol": sym, "local_count": cnt, "first": str(first), "last": str(last),
                      "expected": expected, "pct": pct, "status": status,
                      "suspended_days": _susp_n, "raw_expected": raw_expected,
                      "suggested_strategy": _suggest.get(sym)})
    return {"items": items, "summary": {"total": len(items), "complete": complete,
                                        "partial": partial, "missing": missing,
                                        "suspended_total": _suspended_total}}


def compute_and_store_snapshot(freq: str, sid: str) -> dict:
    """计算 + 构造快照行 + sid 派生 + replace_all 单事务写库（层1 单一真源）。

    内部调 compute_integrity_items；锁由调用方持有（层1 禁 import 层3 SyncLock）。
    返回 {status, scanned_at, count, warning, duration_ms}；error/skipped 亦带 status。
    """
    import time as _t
    t0 = _t.time()
    result = compute_integrity_items(freq, sid=sid)
    if result.get("error"):
        return {"status": "error", "error": result["error"], "scanned_at": None,
                "count": 0, "warning": 0, "duration_ms": int((_t.time() - t0) * 1000)}
    items = result.get("items") or []
    if not items:
        return {"status": "skipped", "reason": "sid 无 symbol，跳过 full refresh",
                "scanned_at": None, "count": 0, "warning": 0,
                "duration_ms": int((_t.time() - t0) * 1000)}
    now_str = _t.strftime("%Y-%m-%dT%H:%M:%S%z")
    rows = []
    for it in items:
        has_gap = float(it["pct"]) < 100
        rows.append({"freq": freq, "symbol": it["symbol"],
                     "local_count": it["local_count"], "first": it["first"], "last": it["last"],
                     "expected": it["expected"], "suspended_days": it["suspended_days"],
                     "pct": it["pct"], "status": it["status"],
                     "gap_segments": 1 if has_gap else 0,
                     "gap_days": (max(0, int(it["expected"]) - int(it["local_count"]))
                                  if has_gap else 0),
                     "suggested_strategy": it.get("suggested_strategy"),
                     "scanned_at": now_str})
    rows = sid_for_integrity_rows(rows)
    warning = sum(1 for r in rows if r.get("sid") is None)
    if warning:
        logger.warning("data-integrity 扫描 sid=%s：%d 行 SM 未登记（sid=NULL，归未分类）",
                       sid, warning)
    replace_all(freq, sid, rows)
    return {"status": "success", "scanned_at": now_str, "count": len(rows),
            "warning": warning, "duration_ms": int((_t.time() - t0) * 1000)}


def _sid_filter(sid: str | None) -> tuple[str, tuple]:
    """sid 过滤子句：None=不加；'__unclassified__'=sid IS NULL；否则 sid=%s。"""
    if sid is None:
        return "", ()
    if sid == "__unclassified__":
        return " AND sid IS NULL", ()
    return " AND sid=%s", (sid,)


def read_page(freq: str, page: int = 1, size: int = 200,
              sid: str | None = None) -> tuple[list[dict], dict]:
    """分页读快照 + SQL 聚合 summary。sid 可选收窄（V2-5）；sid=None 全 freq 兼容 Dashboard。"""
    page = max(1, int(page))
    size = min(1000, max(1, int(size)))
    off = (page - 1) * size
    sf, sargs = _sid_filter(sid)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT symbol, sid, local_count, first, last, expected, suspended_days, pct, status, "
            "gap_segments, gap_days, suggested_strategy, scanned_at "
            "FROM integrity_snapshot WHERE freq=%s" + sf + " ORDER BY symbol LIMIT %s OFFSET %s",
            (freq, *sargs, size, off)).fetchall()
        agg = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE status='complete'), "
            "count(*) FILTER (WHERE status='partial'), "
            "count(*) FILTER (WHERE status='missing'), "
            "coalesce(sum(suspended_days),0) FROM integrity_snapshot WHERE freq=%s" + sf,
            (freq, *sargs)).fetchone()
    items = [{"symbol": r[0], "sid": r[1], "local_count": r[2],
              "first": str(r[3]) if r[3] else None, "last": str(r[4]) if r[4] else None,
              "expected": r[5], "suspended_days": r[6], "pct": float(r[7]), "status": r[8],
              "gap_segments": r[9], "gap_days": r[10], "suggested_strategy": r[11],
              "scanned_at": str(r[12]) if r[12] else None} for r in rows]
    summary = {"total": agg[0] if agg else 0, "complete": agg[1] if agg else 0,
               "partial": agg[2] if agg else 0, "missing": agg[3] if agg else 0,
               "suspended_total": agg[4] if agg else 0}
    return items, summary


def latest_scan_time(freq: str, sid: str | None = None) -> str | None:
    """scanned_at：sid 可选；sid=None 取 freq 全量 max（Dashboard 全景）。"""
    sf, sargs = _sid_filter(sid)
    with get_conn() as conn:
        r = conn.execute(
            "SELECT max(scanned_at) FROM integrity_snapshot WHERE freq=%s" + sf,
            (freq, *sargs)).fetchone()
    return str(r[0]) if r and r[0] else None


def get_open_gaps(symbol: str, sync_id: str | None = None) -> list[dict]:
    """读该标的 open 缺口段（派生视图只读消费，非期望集计算）。

    symbol 为 vt 形态、全局唯一（freq→sync_id 一对多，故默认不按 sid 过滤）；
    sync_id 仅前端单标的 repair 明确知道时传入收窄。
    """
    sql = ("SELECT gap_start, gap_end, state, reason, suggested_strategy FROM sync_gap "
           "WHERE symbol=%s AND state='open'")
    args: tuple = (symbol,)
    if sync_id:
        sql += " AND sync_id=%s"
        args = (symbol, sync_id)
    sql += " ORDER BY gap_start"
    with get_conn() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [{"start": str(r[0]), "end": str(r[1]), "state": r[2], "reason": r[3],
             "suggested_strategy": r[4]} for r in rows]


def aggregate_for_sync_ids(sync_ids_by_freq: dict[str, list[str]]) -> dict[str, dict]:
    """V2-5：按 sid 聚合（GET /sync/config 的 integrity 字段用）。

    入参 {freq: [sid,...]}（兼容调用方的 SYNC_ID_TO_FREQ 反建），输出 {sid: integrity|None}——
    快照表现在有 sid 列，每个数据集挂自己的完整度（修复"同 freq 共享一份"的 bug）。
    一次查询零 N+1：按 freq 批量查后 Python 按 sid 分组（避免每 sid 一次 SQL）。
    """
    out: dict[str, dict | None] = {}
    with get_conn() as conn:
        for freq, sids in sync_ids_by_freq.items():
            if not sids:
                continue
            rows = conn.execute(
                "SELECT sid, count(*), count(*) FILTER (WHERE status='complete'), "
                "count(*) FILTER (WHERE status='partial'), "
                "count(*) FILTER (WHERE status='missing'), "
                "coalesce(sum(gap_segments),0), max(scanned_at), "
                "coalesce(avg(pct),0) "
                "FROM integrity_snapshot WHERE freq=%s GROUP BY sid", (freq,)).fetchall()
            by_sid = {r[0]: r for r in rows}
            for sid in sids:
                r = by_sid.get(sid)
                if not r or r[1] == 0:
                    out[sid] = None
                else:
                    out[sid] = {"pct": round(float(r[7]), 2), "complete": r[2], "partial": r[3],
                                "missing": r[4], "gap_segments": r[5],
                                "scanned_at": str(r[6]) if r[6] else None}
    return out


def get_expected_dates() -> list[str]:
    """真源交易日历（一次查询，层1）——A股口径；crypto 用自然日由 compute_gaps_bulk 内部处理。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        return [r[0] for r in conn.execute(
            "SELECT to_char(cal_date,'YYYYMMDD') FROM trade_cal WHERE is_open=1 ORDER BY 1").fetchall()]


def compute_gaps_bulk(freq: str, first_last: dict[str, tuple[str, str]],
                      expected_dates: list[str] | None = None,
                      floor_date: str | None = None) -> dict[str, list[tuple[str, str]]]:
    """批量现算缺口段（一次 SQL + 内存集合差，零 N+1）。

    **口径与 pct 一致（审稿 P0）**：缺口日只从 `expected_dates`（真源日历：A股=trade_cal
    交易日、crypto=自然日——调用方按 integrity.expected_bars 口径取）里取，不枚举自然日；
    且起点用 `max(first, floor)`（地板前主动不保留不算缺口），与 `_compute_integrity` 的
    `_first_eff` 口径一致。避免"pct=100% 却 gap_segments>0"的假 open。
    """
    table = "bar_1D" if freq == "1D" else f"bar_{freq}"
    out: dict[str, list[tuple[str, str]]] = {}
    if not first_last:
        return out
    # prod 大表全表聚合：必须 heavy read 连接（放宽 web 10s statement_timeout）——
    # 否则 QueryCanceled（2026-12-11 端到端实证）。同 _compute_integrity 的读侧纪律。
    from src.data_platform.db import get_conn_for_heavy_read
    with get_conn_for_heavy_read() as conn:
        # 限定 symbol 范围（走 (symbol,ts) 索引）——禁全表 GROUP BY（prod 1800万行 18s+）
        rows = conn.execute(
            f"SELECT symbol, to_char(ts AT TIME ZONE 'Asia/Shanghai', 'YYYYMMDD') "
            f"FROM {table} WHERE symbol = ANY(%s) GROUP BY symbol, 2 ORDER BY symbol, 2",
            (list(first_last),)).fetchall()
        if expected_dates is None:
            # crypto 24/7 兜底：自然日口径（调用方应显式传真源日历；此处仅保底）
            ed = [r[0] for r in conn.execute(
                "SELECT to_char(cal_date,'YYYYMMDD') FROM trade_cal WHERE is_open=1 ORDER BY 1").fetchall()]
        else:
            ed = list(expected_dates)
    local: dict[str, set[str]] = {}
    for sym, d in rows:
        local.setdefault(sym, set()).add(d)
    expected = sorted(set(ed))
    # crypto 24/7：自然日口径（与 integrity.expected_bars 一致），不能用 A股 trade_cal
    from datetime import datetime as _dt, timedelta as _td
    crypto_cal: list[str] = []
    _has_crypto = any(s.endswith((".XBIN", ".XOKX")) for s in first_last)
    if _has_crypto:
        try:
            d0 = _dt.strptime(min(f for f, _ in first_last.values()), "%Y%m%d")
            d1 = _dt.strptime(max(l for _, l in first_last.values()), "%Y%m%d")
            cur = d0
            while cur <= d1:
                crypto_cal.append(cur.strftime("%Y%m%d")); cur += _td(days=1)
        except ValueError:
            crypto_cal = expected
    for sym, (first, last) in first_last.items():
        is_crypto = sym.endswith((".XBIN", ".XOKX"))
        exp = crypto_cal if is_crypto else expected
        lo = max(first, floor_date) if floor_date and floor_date > first else first
        have = local.get(sym, set())
        missing = [d for d in exp if lo <= d <= last and d not in have]
        if not missing:
            continue
        # 连续段：相邻缺口日在 expected 中相邻（中间无"有数据的 expected 日"）才同段
        pos = {d: i for i, d in enumerate(exp)}
        segs: list[tuple[str, str]] = []
        s = p = missing[0]
        for d in missing[1:]:
            if pos.get(d, -1) != pos.get(p, -2) + 1:
                segs.append((s, p)); s = d
            p = d
        segs.append((s, p))
        out[sym] = segs
    return out
