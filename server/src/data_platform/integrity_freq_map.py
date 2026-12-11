"""freq→sync_id 显式映射（方案 §5.3，层1 常量单源）。

快照表只有 freq 列没有 sync_id 列——哪个数据类别对应哪个 freq 必须显式登记，
不靠推断（sync_config 无 freq 列）。新增 sync_id 须显式登记，未登记=不显示完整度（fail-safe）。
crypto 24/7 口径归 integrity.expected_bars；分钟档按 bar 表 freq 对应。
"""
from __future__ import annotations

# sync_id -> freq（仅纳入完整性扫描的类别；列表/日历类不纳入=None）
SYNC_ID_TO_FREQ: dict[str, str | None] = {
    "astock_daily": "1D",
    "cb_daily": "1D",
    "listed_fund_daily": "1D",
    "astock_minute": "1min",
    "astock_minute_5min": "5min",
    "binance_perp_daily": "1D",
    "binance_perp_hourly": "1D",   # 按日聚合口径（小时 bar 缺口按日计）
    "binance_perp_1min": "1min",
    "binance_perp_15min": "1min",
    "okx_perp_daily": "1D",
    "okx_perp_hourly": "1D",
    "okx_perp_1min": "1min",
    "okx_perp_15min": "1min",
    # 列表/基础/日历类不纳入完整性%（无 bar 缺口概念）
    "astock_basic": None, "cb_basic": None, "listed_fund_basic": None,
    "trade_cal": None, "adj_factor": None, "convertible_terms": None,
    "pool_data": None, "pool_data_full_calibrate": None,
}


def freq_of(sync_id: str) -> str | None:
    """未登记 → None（fail-safe：不显示完整度，不参与策略回补显隐）。"""
    return SYNC_ID_TO_FREQ.get(sync_id)
