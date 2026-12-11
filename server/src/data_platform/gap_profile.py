"""缺口画像 + 修复策略选择器（数据同步统一规划 §3.2/§4.2，层1 纯逻辑）。

设计铁律（用户裁定）：两种回补机制（逐标的 / 按日批量 / 全量）都是系统内置能力，
由系统按缺口画像自动选择，**禁止针对当前数据人工分类后固化唯一方案**。
本模块是纯函数（零 DB、零上层依赖），阈值从入参注入（由调用方经 config_store 读），
便于多画像单测与 shadow 标定。

画像特征（§3.2）→ 策略（§4.2）：
  N 缺口标的数 / 聚集同段占比 / 跨度 / 位置(相对 floor/源界) / 重试次数 / local 是否增长。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GapProfile:
    """缺口画像（纯数据）——由调用方从 sync_gap + 完整性数据构造。"""
    n_symbols: int                      # 缺口标的数
    cluster_ratio: float                # 同段标的占比 0..1
    span_days: int                      # 缺口跨度（交易日数）
    in_source_range: bool = True        # 缺口是否在源可达区间内
    policy_discard: bool = False        # 是否系"地板前主动不保留"
    early_gap: bool = False             # 是否触及上市日~first（早期缺口）
    single_symbol: bool = False         # 是否仅单标的
    per_symbol_rows: int = 0            # 单标的缺口行数（>6000 需分段）
    retry_no_growth: bool = False       # 重试多次但 local 不增长（源端真缺）


@dataclass(frozen=True)
class Threshold:
    """可调阈值（注入，不硬编码；由 config_store 读 system_config）。"""
    sparse_max_symbols: int = 50        # N < 此值 → 逐标的
    cluster_min_ratio: float = 0.3      # 同段占比 > 此值 → 按日批（还需 N 达规模下限）
    api_budget: int = 2000              # 单次 API 上界（超 → 建议+确认，不自动）
    rows_weight: float = 1.0            # 行数成本权重（双口径综合）
    max_rows_per_call: int = 6000       # 单标的单次上限（Tushare 文档）


@dataclass(frozen=True)
class RepairPlan:
    """选择器输出：策略 + 理由 + 双口径成本 + 是否可自动。"""
    strategy: str                       # 逐标的 / 按日批量 / 全量 / 不补
    reason: str
    api_calls: int                      # API 次数上界
    rows: int                           # 行数上界
    auto_allowed: bool = False          # 仅 lazy 小修复可自动
    segments: int = 1                   # 逐标的超 6000 时的分段数


# 策略字面量（单一真源，与 sync_gap.suggested_strategy 值域一致）
S_BY_SYMBOL = "逐标的"
S_BY_DATE = "按日批量"
S_FULL = "全量"
S_NONE = "不补"


def cost_breakdown(profile: GapProfile, th: Threshold) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """两种机制各自的双口径成本：返回 (逐标的(api,rows,seg), 按日批(api,rows,seg))。"""
    seg = max(1, (profile.per_symbol_rows + th.max_rows_per_call - 1) // th.max_rows_per_call) \
        if profile.per_symbol_rows else 1
    by_symbol = (profile.n_symbols * seg,
                 min(profile.per_symbol_rows, th.max_rows_per_call) * profile.n_symbols, seg)
    by_date = (profile.span_days, profile.span_days * 5500, 1)  # 全市场盲拉 ~5500/日
    return by_symbol, by_date


def _composite(calls_and_rows: tuple[int, int, int], th: Threshold) -> float:
    calls, rows, _ = calls_and_rows
    return calls + (rows / th.max_rows_per_call) * th.rows_weight


def estimate_cost(profile: GapProfile, th: Threshold) -> tuple[int, int, int]:
    """返回**成本更低者**的 (api, rows, seg)（判据0：双口径综合成本取小）。"""
    by_symbol, by_date = cost_breakdown(profile, th)
    return by_symbol if _composite(by_symbol, th) <= _composite(by_date, th) else by_date


def select_repair_strategy(profile: GapProfile, th: Threshold | None = None) -> RepairPlan:
    """按画像选策略（§4.2 判据 0-6，顺序即优先级）。纯函数，零副作用。"""
    th = th or Threshold()

    # 6. 重试多次且 local 不增长 → 源端真缺，停止浪费
    if profile.retry_no_growth:
        return RepairPlan(S_NONE, "重试多次且 local 不增长（源端真缺）", 0, 0)

    # 1. 源界外 → 不补
    if not profile.in_source_range:
        return RepairPlan(S_NONE, "缺口在源可达区间外（unreachable）", 0, 0)

    # 2. 主动不保留 → 不补（除非用户显式改了 floor，由调用方保证此处 policy_discard=False）
    if profile.policy_discard:
        return RepairPlan(S_NONE, "地板前主动不保留（policy_discard）", 0, 0)

    by_symbol, by_date = cost_breakdown(profile, th)
    sym_cheaper = _composite(by_symbol, th) <= _composite(by_date, th)
    api_calls, rows, seg = by_symbol if sym_cheaper else by_date

    # 3. 早期缺口：单标的≤6000 用分段 backfill；多标的/超长用全量
    if profile.early_gap:
        if profile.single_symbol and profile.per_symbol_rows <= th.max_rows_per_call:
            return RepairPlan(S_BY_SYMBOL, "单标的早期缺口，分段 backfill 足够",
                              api_calls=by_symbol[0], rows=by_symbol[1], segments=by_symbol[2],
                              auto_allowed=True)
        return RepairPlan(S_FULL, "多标的/超长早期缺口，仅全量覆盖上市日~first",
                          profile.n_symbols, profile.n_symbols * by_symbol[1])

    # 4/5. **成本比较优先**（判据0，修审稿 P1：判据4先于5误选）：
    #   聚集度只是"按日批可行"的前提，不是选它的理由；只有按日批综合成本真更低才选。
    if sym_cheaper:
        return RepairPlan(S_BY_SYMBOL,
                          f"逐标的综合成本更低（{by_symbol[0]} 次/{by_symbol[1]} 行 vs "
                          f"按日批 {by_date[0]} 次/{by_date[1]} 行）",
                          api_calls=by_symbol[0], rows=by_symbol[1], segments=by_symbol[2],
                          auto_allowed=(by_symbol[0] <= th.sparse_max_symbols and by_symbol[2] <= 1))
    if profile.cluster_ratio >= th.cluster_min_ratio:
        return RepairPlan(S_BY_DATE,
                          f"同段聚集 {profile.cluster_ratio:.0%}，按日批综合成本更低",
                          api_calls=by_date[0], rows=by_date[1], segments=by_date[2])
    return RepairPlan(S_BY_SYMBOL, "聚集度不足且成本不占优，逐标的精确补",
                      api_calls=by_symbol[0], rows=by_symbol[1], segments=by_symbol[2])


def budget_exceeded(plan: RepairPlan, th: Threshold | None = None) -> bool:
    """成本超预算 → 转"建议+确认"而非自动（§5 平台次数纪律）。"""
    th = th or Threshold()
    return plan.api_calls > th.api_budget


# --- 数据集级画像构造器（方案《完整性扫描持久化+策略回补UI》§5.1）---
# 铁律：不读 sync_gap（派生视图禁读闸）；入参 gaps 由调用方（web_api 层4）从真源
# （bar 表 + 日历 + SM + 窗口规则，复用 engine._expected_trade_dates/_local_trade_dates）现算。

@dataclass(frozen=True)
class RawGap:
    """一段现算缺口（来自真源，非 sync_gap 派生视图）。"""
    symbol: str
    start: str          # YYYYMMDD
    end: str            # YYYYMMDD
    trading_days: int = 0
    in_source_range: bool = True
    policy_discard: bool = False
    early_gap: bool = False
    retry_no_growth: bool = False  # 数据集级恒 False（lazy 职责）


def profile_gaps(gaps: list[RawGap], floor: str | None = None,
                 retention: str | None = None) -> GapProfile | None:
    """从真源现算的缺口段构造数据集级 GapProfile；无缺口返回 None。

    字段来源逐项钉死：
      n_symbols      = 不同 symbol 数
      cluster_ratio  = 最大同段桶标的数 / 总缺口标的数（同段＝start/end 完全相同）
      span_days      = 缺口交易日合计（Σ trading_days）
      in_source_range= 全部段都在源界内（任一段外 ⇒ 该段应被上层过滤，此处取合取）
      policy_discard = 全部段均为策略主动不保留（合取；混合时按可补处理）
      early_gap      = 任一段触及上市日~first
      per_symbol_rows= 单标的时其缺口行数；多标的时取最大单标的缺口行数（供分段估算）
      retry_no_growth= 恒 False（数据集级不适用，lazy 职责）
    """
    if not gaps:
        return None
    symbols = {g.symbol for g in gaps}
    buckets: dict[tuple[str, str], set[str]] = {}
    for g in gaps:
        buckets.setdefault((g.start, g.end), set()).add(g.symbol)
    cluster = max(len(v) for v in buckets.values()) / len(symbols) if symbols else 0.0
    per_symbol: dict[str, int] = {}
    for g in gaps:
        per_symbol[g.symbol] = per_symbol.get(g.symbol, 0) + max(1, g.trading_days)
    return GapProfile(
        n_symbols=len(symbols),
        cluster_ratio=min(1.0, cluster),
        span_days=sum(max(1, g.trading_days) for g in gaps),
        in_source_range=all(g.in_source_range for g in gaps),
        policy_discard=all(g.policy_discard for g in gaps),
        early_gap=any(g.early_gap for g in gaps),
        single_symbol=len(symbols) == 1,
        per_symbol_rows=max(per_symbol.values()) if per_symbol else 0,
        retry_no_growth=False,  # 数据集级恒 False（方案 §5.1）
    )
