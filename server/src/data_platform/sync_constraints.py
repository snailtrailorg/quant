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


# --- V2 约束单源（六铁律之④：effective_window 全路径过闸；V2-1 仅提供纯函数，零调用点）---

@dataclass(frozen=True)
class Window:
    start_ok: bool
    effective_start: str        # YYYYMMDD；拒绝时=有效地板 lo，放行时=start_ymd
    reason: str


def _ymd(value) -> str | None:
    """任意日期形态归一成 YYYYMMDD；坏值/空返回 None（fail-open 安全侧）。"""
    if value is None or value == "":
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y%m%d")
    s = str(value)[:10].replace("-", "").replace("/", "")
    return s if len(s) == 8 and s.isdigit() else None


def _max_ymd(*values: str | None) -> str | None:
    """取最晚的 YYYYMMDD（None 项忽略；全 None → None）。"""
    valid = [v for v in values if v]
    return max(valid) if valid else None


def effective_window(sid: str, *, inception: str | None = None) -> tuple[str | None, str | None]:
    """返回 (floor_ymd, retention_ceiling_ymd)，均为 YYYYMMDD 或 None。算法逐项钉死：

      floor_ymd = max(inception, retention(日期型), 全局floor) 的最晚者（None 忽略；全 None→None）。
        inception    = 标的上市日——**标的级属性，由调用方按 symbol 注入**（sid 是 dataset id，
                       与 security_master.vt_symbol 键空间不重叠，不能拿 sid 查表——历史 bug）。
        retention    = sync_config.retention（日期型固定地板，engine.py:1448 消费，
                       例 binance_perp_hourly=2026-09-29；不能丢，否则复活已裁段）
        全局floor     = system_config.sync_floor_default
        source_earliest 不在此读（adapter 能力），由 enforce_window 入参注入。
      retention_ceiling_ymd = sync_config.retention_days=N>0 时 = today−N 天（滚动保留窗起点，
        早于此即已裁）；N 空/0 → None（该档永不裁）。

    与 engine.py:1448-1456 的四源 max 对齐（inception/retention/source_earliest/floor_default），
    其中 source_earliest 标的级，注入 enforce_window。坏值 fail-open 为 None。
    """
    floor_ymd: str | None = None
    ceiling_ymd: str | None = None
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT value FROM system_config WHERE key='sync_floor_default'").fetchone()
            global_floor = _ymd(row[0]) if row else None
            row = conn.execute(
                "SELECT retention, retention_days FROM sync_config WHERE id=%s", (sid,)).fetchone()
            retention = _ymd(row[0]) if row else None
            rd = row[1] if row else None
        floor_ymd = _max_ymd(_ymd(inception), retention, global_floor)
        if rd:
            try:
                ceiling_ymd = (_d.today() - _td(days=int(rd))).strftime("%Y%m%d")
            except (ValueError, TypeError):
                ceiling_ymd = None
    except Exception:  # noqa: BLE001 — 读配置失败 fail-open，留日志由上层告警
        pass
    return floor_ymd, ceiling_ymd


def enforce_window(sid: str, start_ymd: str, end_ymd: str | None = None,
                   *, source_earliest: str | None = None,
                   inception: str | None = None) -> Window:
    """lo = max(有效 floor_ymd, retention_ceiling_ymd, source_earliest) 的最晚者。
    start < lo ⇒ start_ok=False + policy_discard 理由 + effective_start=lo；否则放行。
    与 check_retention 并存（V2-1 不替换调用点，V2-2 才全路径接线）。
    """
    floor_ymd, ceiling_ymd = effective_window(sid, inception=inception)
    lo = _max_ymd(floor_ymd, ceiling_ymd, _ymd(source_earliest))
    start = _ymd(start_ymd) or ""
    if lo and start and start < lo:
        return Window(False, lo,
                      f"policy_discard: 回补起点 {start_ymd} 早于有效地板 {lo}"
                      "（inception/retention/source_earliest/floor），拒绝复活已裁数据")
    return Window(True, start, "在有效窗口内")


def retain_ceiling(sids: list[str]) -> str | None:
    """共享表 (table,provider) 的最长保留起点 = 各 sid retention_ceiling_ymd 的**最早者(min)**。

    保留期最长者 cutoff 更早（sid A 365天→20251213 vs sid B 30天→20261113）；取 min
    才保证 A 已补的 X 日行不被 B 的清道夫删（任一 sid 窗口内不删）。例：
    A=20251213、B=20261113、C=None(retention_days=NULL=永不裁) → 返回 '20251213'。
    **安全不变量**：若组内任一 sid retention_ceiling=None（永不裁档），返回 None——
    整组不裁，杜绝共享 min cutoff 误删永不裁档的行（fail-safe）。

    纯函数，不读表；V2-2 接清道夫调用点。
    """
    ceilings = [effective_window(sid)[1] for sid in sids]
    if not ceilings or any(c is None for c in ceilings):
        return None   # 永不裁档在组内 → 整组不裁（fail-safe）
    return min(ceilings)
