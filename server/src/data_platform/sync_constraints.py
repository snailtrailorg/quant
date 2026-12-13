"""同步约束真源（数据同步重构 §4 M10，层1）。

设计铁律（I10 约束全路径一致）：约束的**计算**（读 retention_days + 算 cutoff + 判断）
在此处唯一实现；HTTP 适配（抛 400）由层4 M1 负责，任务内处理由层3 M2 负责。
不同层复制同一判定 = 漂移（本模块杜绝）。

来源：从 web_api/routes/sync.py 的 _validate_backfill_retention（批171d-B）抽取——
语义完全保留（cutoff=date.today()-retention_days，NULL/0=无裁剪），仅去掉 ApiError。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date as _d, datetime as _dt, timedelta as _td

from .db import get_conn


def load_source_params(code: str) -> dict | None:
    """读 data_source.params（层1）——rate-policy 端点用，禁 web_api 内联 SQL。

    身份=code（ds-*，迁移 0192/b189 后 data_source 主键，**无 id 列**）。
    """
    with get_conn() as conn:
        row = conn.execute("SELECT params FROM data_source WHERE code=%s", (code,)).fetchone()
    if not row:
        return None
    return json.loads(row[0]) if isinstance(row[0], str) else (row[0] or {})


def merge_source_params(code: str, patch: dict) -> dict:
    """合并写 data_source.params 指定键（rate_limits/pacer），不覆盖其他键（层1）。"""
    params = load_source_params(code) or {}
    if "rate_limits" in patch:
        params["rate_limits"] = {**(params.get("rate_limits") or {}), **patch["rate_limits"]}
    if "pacer" in patch:
        params["pacer"] = {**(params.get("pacer") or {}), **patch["pacer"]}
    with get_conn() as conn:
        conn.execute("UPDATE data_source SET params=%s::jsonb WHERE code=%s",
                     (json.dumps(params), code))
        conn.commit()
    return params


@dataclass(frozen=True)
class RetentionResult:
    ok: bool
    cutoff: _d | None
    effective_start: str
    reason: str


def check_retention(sid: str, start_ymd: str | None) -> RetentionResult:
    """回补起点是否落在滚动裁剪窗内（层1 纯判定，无 HTTP 异常）。

    retention_days NULL/0 = 无裁剪 → ok=True。
    cutoff 用 date.today()（GC 侧 PG now() 为 UTC，边角 1 天模糊——沿用原实现并注释）。
    """
    if not start_ymd:
        return RetentionResult(True, None, "", "无起点")
    with get_conn() as conn:
        row = conn.execute(
            "SELECT retention_days FROM sync_config WHERE id=%s", (sid,)).fetchone()
    rd = row[0] if row else None
    if not rd:
        return RetentionResult(True, None, start_ymd, "无裁剪")
    cutoff = _d.today() - _td(days=int(rd))
    start = _dt.strptime(str(start_ymd)[:10].replace("-", ""), "%Y%m%d").date()
    if start < cutoff:
        return RetentionResult(
            False, cutoff, cutoff.strftime("%Y%m%d"),
            f"回补起点 {start_ymd} 落在滚动裁剪窗内（retention_days={rd}，cutoff≈{cutoff}）；"
            "回补会复活已裁数据与 GC 互斥——调大 retention_days 或临时置 NULL")
    return RetentionResult(True, cutoff, start_ymd, "在裁剪窗外")
