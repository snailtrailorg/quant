"""修复自动决策闸（数据同步 V2 六铁律之①：自动决策单源，层1 纯函数）。

设计真源：`flow/方案/数据同步统一作业契约V2-设计层重构-20261213.md` §1/§4。
V2 前史：`can_auto` 的判定散在 lazy_repair 三处自判、M2 完全不查——同一 plan
lazy 拒绝自动而 job 自动跑全量。本模块把它收敛成唯一纯函数，lazy 与 M2 共用。

纯函数：零 IO、零上层依赖；阈值从入参注入（由调用方经 config_store 读）。
V2-1 只提供函数，零生产调用点（V2-2 才接 lazy:62/169/171 与 M2:3080）。
"""
from __future__ import annotations

from .gap_profile import RepairPlan, Threshold, budget_exceeded, S_FULL


def can_auto(plan: RepairPlan, th: Threshold | None = None,
             budget_ok: bool | None = None) -> bool:
    """唯一自动闸：这个修复计划是否允许自动执行（不经过用户二次确认）。

    四条合取，缺一不可：
      1. strategy != S_FULL         —— 全量重建永不自动（方案 §6）
      2. plan.auto_allowed          —— 选择器判定为"小修可自动"
      3. not budget_exceeded(plan,th) —— 单次 API 次数未超平台预算
      4. budget_ok（若提供）         —— 调用方的日级/冷却预算是否充足

    budget_ok：由调用方传入（lazy_repair._budget_ok 的日级 API 预算）；缺省 True
    表示仅判断 plan 自身的可自动性。冷却(_cooled)是 lazy 的阶段态，不属本函数——
    V2-2 接线时 lazy 保留自己的冷却判断，只把 auto/budget 判定换成本函数。
    """
    if plan.strategy == S_FULL:
        return False
    if not plan.auto_allowed:
        return False
    if budget_exceeded(plan, th):
        return False
    return budget_ok is not False
