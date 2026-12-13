"""完整性扫描快照表的 SQL 访问（层1——只做 SQL，不碰计算链/编排）。

方案《完整性扫描持久化和策略回补UI》§3/§4：
- 快照表是缓存不是事实真源；计算链编排落 web_api 层4（层4→层3 缺口视图重同步入口→本模块单向）。
- `get_open_gaps` 是 sync_gap 的**只读消费**（合法先例 integrity.py:206
  repair_suggestions_bulk）——禁读闸钉的是 engine.py 内"窗口/期望集计算禁读 sync_gap"，
  只读展示端点不触闸。
"""
from __future__ import annotations

from src.data_platform.db import get_conn


def replace_all(freq: str, rows: list[dict]) -> None:
    """单事务整 freq 覆盖（调用方分批，本函数单批）——用于 POST /scan。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM integrity_snapshot WHERE freq=%s", (freq,))
            if rows:
                cur.executemany(
                    "INSERT INTO integrity_snapshot "
                    "(freq, symbol, local_count, first, last, expected, suspended_days, "
                    " pct, status, gap_segments, gap_days, suggested_strategy, scanned_at) "
                    "VALUES (%(freq)s, %(symbol)s, %(local_count)s, %(first)s, %(last)s, "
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
                "(freq, symbol, local_count, first, last, expected, suspended_days, "
                " pct, status, gap_segments, gap_days, suggested_strategy, scanned_at) "
                "VALUES (%(freq)s, %(symbol)s, %(local_count)s, %(first)s, %(last)s, "
                "%(expected)s, %(suspended_days)s, %(pct)s, %(status)s, "
                "%(gap_segments)s, %(gap_days)s, %(suggested_strategy)s, %(scanned_at)s) "
                "ON CONFLICT (freq, symbol) DO UPDATE SET "
                "local_count=EXCLUDED.local_count, first=EXCLUDED.first, last=EXCLUDED.last, "
                "expected=EXCLUDED.expected, suspended_days=EXCLUDED.suspended_days, "
                "pct=EXCLUDED.pct, status=EXCLUDED.status, "
                "gap_segments=EXCLUDED.gap_segments, gap_days=EXCLUDED.gap_days, "
                "suggested_strategy=EXCLUDED.suggested_strategy, scanned_at=EXCLUDED.scanned_at",
                row)
        conn.commit()


def read_all(freq: str) -> list[dict]:
    """读快照全表（GET /data-integrity 用；空表=未扫描）。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT symbol, local_count, first, last, expected, suspended_days, pct, status, "
            "gap_segments, gap_days, suggested_strategy, scanned_at "
            "FROM integrity_snapshot WHERE freq=%s ORDER BY symbol", (freq,)).fetchall()
    return [{"symbol": r[0], "local_count": r[1], "first": str(r[2]) if r[2] else None,
             "last": str(r[3]) if r[3] else None, "expected": r[4],
             "suspended_days": r[5], "pct": float(r[6]), "status": r[7],
             "gap_segments": r[8], "gap_days": r[9], "suggested_strategy": r[10],
             "scanned_at": str(r[11]) if r[11] else None} for r in rows]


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


def plan_repair(freq: str, th=None, market_meta: dict | None = None) -> dict:
    """从快照构造画像→策略选择器→执行计划（零重活：读快照 <0.1s，禁 _compute_integrity 全量）。

    重构 I7：market_meta 由层3 M2 构造注入（inception/source_earliest）——画像字段
    early_gap/in_source_range 从真源算而非硬编码 False，选择器判据 2/5 全可达。
    th 由调用方（层3/4）传入（层1 不 import 层3 lazy_repair）。
    """
    from src.data_platform.gap_profile import RawGap, profile_gaps, select_repair_strategy
    from src.data_platform.integrity import sync_floor
    from src.data_platform.sync_constraints import check_retention
    market_meta = market_meta or {}
    sid_for_retention = market_meta.get("_sid")
    rows = read_all(freq)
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


def sid_for_integrity_row(symbol: str, freq: str) -> str | None:
    """按 SM category + freq 真源判定完整性某行的 daily/minute sid（禁前端后缀猜）。

    双盲审 P0：DataIntegrity 行级修复曾前端按后缀猜 sid，convertible/fund 全误投
    astock_daily。这里统一按 category 归一，freq 决定 daily/分钟族，未登记=返回
    None（fail-safe，不提交）。仅有明确映射才回 sid。
    """
    if not symbol:
        return None
    crypto = symbol.endswith(".XBIN") or symbol.endswith(".XOKX")
    if freq == "1D":
        if symbol.endswith(".XBIN"):
            return "binance_perp_daily"
        if symbol.endswith(".XOKX"):
            return "okx_perp_daily"
        return sid_for_symbol(symbol, "") or None
    if freq == "1min":
        return "binance_perp_1min" if symbol.endswith(".XBIN") else (
            "okx_perp_1min" if symbol.endswith(".XOKX") else "astock_minute")
    if freq == "5min":
        return "astock_minute_5min" if not crypto else None
    return None


def recompute_row(freq: str, symbol: str, floor_date: str | None = None) -> dict | None:
    """单标的按真源重算快照行（repair 成功后刷新用；零 API、单标的 SQL <0.1s）。

    expected 用层1 `expected_bars` 现算（与 _compute_integrity 同口径：日历/停牌/乘数），
    不沿用旧快照值——根治"快照 pct/gap_segments 陈旧误导"（2026-12-12）。
    """
    from src.data_platform.db import get_conn
    table = "bar_1D" if freq == "1D" else f"bar_{freq}"
    with get_conn() as conn:
        r = conn.execute(
            f"SELECT count(*), (min(ts) AT TIME ZONE 'Asia/Shanghai')::date, "
            f"(max(ts) AT TIME ZONE 'Asia/Shanghai')::date FROM {table} WHERE symbol=%s",
            (symbol,)).fetchone()
    if not r or not r[1] or not r[2]:
        return None
    count, first, last = r
    # 地板后行数（与 _compute_integrity 分子同口径）
    if floor_date:
        with get_conn() as conn:
            # 上海日期口径（与 compute_gaps_bulk/_compute_integrity 一致，避免 UTC 错位）
            c_eff = conn.execute(
                f"SELECT count(*) FROM {table} WHERE symbol=%s AND "
                f"(ts AT TIME ZONE 'Asia/Shanghai')::date >= to_date(%s,'YYYYMMDD')",
                (symbol, floor_date)).fetchone()[0]
    else:
        c_eff = count
    cal = get_expected_dates()
    segs = compute_gaps_bulk(freq, {symbol: (first.strftime("%Y%m%d"), last.strftime("%Y%m%d"))},
                             expected_dates=cal, floor_date=floor_date).get(symbol, [])
    # expected 现算（与面板 _compute_integrity 同口径，不传旧值）
    from src.data_platform.integrity import (expected_bars, is_crypto, suspend_days_bulk)
    from datetime import datetime as _dt
    fl = _dt.strptime(floor_date, "%Y%m%d").date() if floor_date else None
    first_eff = max(first, fl) if fl else first
    open_days = [_dt.strptime(x, "%Y%m%d").date() for x in cal]
    susp = [] if is_crypto(symbol) else (suspend_days_bulk(first_eff, last, {symbol}).get(symbol) or [])
    expected = expected_bars(freq, symbol, first_eff, last, open_days,
                             open_days[0] if open_days else None,
                             open_days[-1] if open_days else None, suspend_days=susp)
    pct = round(c_eff / expected * 100, 1) if expected else 0
    return {"local_count": count, "first": first, "last": last, "expected": expected,
            "pct": pct, "status": "complete" if pct >= 99 else ("partial" if pct > 0 else "missing"),
            "gap_segments": len(segs), "gap_days": sum(1 for a, b in segs)}


def read_page(freq: str, page: int = 1, size: int = 200) -> tuple[list[dict], dict]:
    """分页读快照 + SQL 聚合 summary（读缓存快路径：不拉全表到 Python）。"""
    page = max(1, int(page))
    size = min(1000, max(1, int(size)))
    off = (page - 1) * size
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT symbol, local_count, first, last, expected, suspended_days, pct, status, "
            "gap_segments, gap_days, suggested_strategy, scanned_at "
            "FROM integrity_snapshot WHERE freq=%s ORDER BY symbol LIMIT %s OFFSET %s",
            (freq, size, off)).fetchall()
        agg = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE status='complete'), "
            "count(*) FILTER (WHERE status='partial'), "
            "count(*) FILTER (WHERE status='missing'), "
            "coalesce(sum(suspended_days),0) FROM integrity_snapshot WHERE freq=%s",
            (freq,)).fetchone()
    items = [{"symbol": r[0], "local_count": r[1], "first": str(r[2]) if r[2] else None,
              "last": str(r[3]) if r[3] else None, "expected": r[4],
              "suspended_days": r[5], "pct": float(r[6]), "status": r[7],
              "gap_segments": r[8], "gap_days": r[9], "suggested_strategy": r[10],
              "scanned_at": str(r[11]) if r[11] else None} for r in rows]
    summary = {"total": agg[0] if agg else 0, "complete": agg[1] if agg else 0,
               "partial": agg[2] if agg else 0, "missing": agg[3] if agg else 0,
               "suspended_total": agg[4] if agg else 0}
    return items, summary


def latest_scan_time(freq: str) -> str | None:
    with get_conn() as conn:
        r = conn.execute("SELECT max(scanned_at) FROM integrity_snapshot WHERE freq=%s",
                         (freq,)).fetchone()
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
    """按 freq 分组聚合（GET /sync/config 增 integrity 字段用，一次查询零 N+1）。

    入参 {freq: [sync_id,...]}，但快照表无 sync_id 列——freq 映射在层4 完成：
    这里只按 freq 聚合，调用方把结果挂到每个 sync_id（同 freq 共享完整度）。
    """
    out: dict[str, dict] = {}
    for freq in sync_ids_by_freq:
        with get_conn() as conn:
            r = conn.execute(
                "SELECT count(*), count(*) FILTER (WHERE status='complete'), "
                "count(*) FILTER (WHERE status='partial'), "
                "count(*) FILTER (WHERE status='missing'), "
                "coalesce(sum(gap_segments),0), max(scanned_at), "
                "coalesce(avg(pct),0) "
                "FROM integrity_snapshot WHERE freq=%s", (freq,)).fetchone()
        if not r or r[0] == 0:
            out[freq] = None
            continue
        out[freq] = {"pct": round(float(r[6]), 2), "complete": r[1], "partial": r[2],
                     "missing": r[3], "gap_segments": r[4],
                     "scanned_at": str(r[5]) if r[5] else None}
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
