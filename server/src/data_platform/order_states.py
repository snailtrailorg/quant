"""订单状态词表单源常量（层1 纯常量，零业务 import）。

ORDER_FINAL_STATES 为不可被迟到回报覆写的终态集（part_cancelled=部成后剩余撤单）。
注意：send_failed 不在终态集内——提交侧伪终态可被券商迟到回报纠正（trading.write_order_status），
因此「未终结（unsettled）」判据恒用 status <> ALL(ORDER_FINAL_STATES)（含 send_failed 与 unknown）。
"""
from __future__ import annotations

ORDER_FINAL_STATES: tuple[str, ...] = ("all_traded", "cancelled", "rejected", "part_cancelled")

# 既有 cancel-all DB 轮询查询的原始 open 集合（保留给 trading.py:590 原语义）
ORDER_OPEN_POLL_STATES: tuple[str, ...] = ("submitting", "submitted", "partial", "unknown")
