"""分钟 bar 时间戳单源归一（批242 U-4；层0 纯函数，无业务依赖）。

canonical = end-slot（分钟末标注，见 A03:182-183 与 MARKETS.sessions_skeleton）：
A 股 bar_1min 每日 240 根 09:31..15:00。历史 PG 另存一根 09:30 开盘集合竞价统计条
（真库实证 600000.XSHG 2026-12-18：09:30 vol=322300，09:31..15:00 本就是 end-slot），
读边界把 09:30 竞价条并入 09:31（open=竞价 open、volume/amount 累加、high/low 取极值），
**不平移其余 240 根**，避免整体错位一分钟或丢 15:00 收盘竞价。

生产 PG 时区为 UTC，故判槽必须先按 MARKETS[market]["timezone"] 本地化再取时分，
不得对 UTC-aware ts 取裸壁钟（01:30Z 必须还原为 09:30+08 才识别为竞价条）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .markets import MARKETS, _market_tz, bar_slot_valid


def _parse_dt(ts) -> datetime | None:
    if isinstance(ts, datetime):
        return ts
    try:
        return datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _local_dt(ts, market: str) -> datetime | None:
    dt = _parse_dt(ts)
    if dt is None:
        return None
    tz = _market_tz(market)
    return dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)


def _auction_slot_hm(market: str) -> int | None:
    """竞价统计条标签 = 声明首槽前 1 分钟（A 股 09:31-1min=09:30）。"""
    skel = (MARKETS.get(market) or {}).get("sessions_skeleton")
    if not isinstance(skel, list) or not skel:
        return None
    sh, sm = str(skel[0][0]).split(":")[:2]
    return int(sh) * 60 + int(sm) - 1


def to_canonical_bar_ts(ts, market: str, source_convention: str = "start"):
    """把 start-labeled ts 转为 canonical end-slot；越出声明交易槽返回 None。

    source_convention="end" 时恒等校验（幂等）；未知方言 fail-closed 抛 ValueError。
    """
    if source_convention not in ("start", "end"):
        raise ValueError(f"未知 bar 时间方言: {source_convention!r}")
    dt = _local_dt(ts, market)
    if dt is None:
        return None
    if source_convention == "start":
        dt = dt + timedelta(minutes=1)
    return dt if bar_slot_valid(market, dt) else None


def _merge_auction(target: dict, auction: dict) -> dict:
    """把 09:30 开盘竞价统计条并入首根 09:31（量额累加、open 取竞价、高低取极值）。"""
    out = dict(target)
    def _f(row, key):
        try:
            return float(row.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
    a_open = _f(auction, "open")
    if a_open > 0:
        out["open"] = a_open
    for key in ("high", "low"):
        a_val, t_val = _f(auction, key), _f(out, key)
        if a_val > 0:
            out[key] = max(a_val, t_val) if key == "high" else min(a_val, t_val or a_val)
    for key in ("volume", "amount"):
        out[key] = _f(out, key) + _f(auction, key)
    return out


def normalize_minute_bars(bars: list[dict], market: str, *, ts_key: str = "ts"):
    """把读到的 bar_1min 归为 canonical end-slot；返回 (规范化 bars, 合并竞价条数, 孤立/越界条数)。

    未知市场 fail-closed 抛 ValueError；合法市场内按声明交易槽过滤，09:30 竞价条合并至 09:31。
    """
    if market not in MARKETS:
        raise ValueError(f"未知市场 bar 方言声明: {market!r}")
    if (MARKETS[market].get("sessions_skeleton") or "") == "24x7":
        return list(bars or []), 0, 0
    auction_hm = _auction_slot_hm(market)
    out: list[dict] = []
    auction: dict | None = None
    auction_count = 0
    orphan_count = 0
    for row in bars or []:
        dt = to_canonical_bar_ts(row.get(ts_key), market, source_convention="end")
        if dt is not None:
            if auction is not None:
                row = _merge_auction(row, auction)
                auction = None
            out.append(row)
            continue
        local = _local_dt(row.get(ts_key), market)
        hm = local.hour * 60 + local.minute if local is not None else None
        if auction_hm is not None and hm == auction_hm:
            auction = dict(row)
            auction_count += 1
            continue
        orphan_count += 1  # 非法/越界槽行不入执行窗，留痕计数
    if auction is not None:
        orphan_count += 1
    return out, auction_count, orphan_count
