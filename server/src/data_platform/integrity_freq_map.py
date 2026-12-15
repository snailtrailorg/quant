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


# --- V2-5 可校验登记真源：数据检查页 sid 页签唯一来源（注册驱动，禁前端硬编码）---
# checkable=True 且 sync_config 有行 → 建页签；label 用 market_key 走 i18n（完整命名空间路径 perm.mk_*，前端 t() 直译；禁中文 name）。
# 本表只在"有可信口径+有数据源"时为 True；分钟线 stk_mins 未开通、加密分钟源未启用 → False。
INTEGRITY_CHECKABLE: dict[str, dict] = {
    "astock_daily":       {"freq": "1D", "checkable": True,  "market_key": "perm.mk_astock",       "why": "trade_cal+停牌净化，现成一致口径"},
    "cb_daily":           {"freq": "1D", "checkable": True,  "market_key": "perm.mk_convertible",  "why": "同上（缺净化时如实多报）"},
    "listed_fund_daily":  {"freq": "1D", "checkable": True,  "market_key": "perm.mk_etf",          "why": "同上"},
    "binance_perp_daily": {"freq": "1D", "checkable": True,  "market_key": "perm.mk_binance_perp", "why": "24/7 自然日口径"},
    "okx_perp_daily":     {"freq": "1D", "checkable": True,  "market_key": "perm.mk_okx_perp",     "why": "24/7 自然日口径"},
    # 派生输出全登记（sid_for_integrity_row 的全部可能输出），当前 checkable=False：
    "astock_minute":       {"freq": "1min", "checkable": False, "market_key": "perm.mk_astock",       "why": "stk_mins 积分包未开通，无数据"},
    "astock_minute_5min":  {"freq": "5min", "checkable": False, "market_key": "perm.mk_astock",       "why": "同上"},
    "binance_perp_1min":   {"freq": "1min", "checkable": False, "market_key": "perm.mk_binance_perp", "why": "加密分钟源未启用"},
    "binance_perp_15min":  {"freq": "1min", "checkable": False, "market_key": "perm.mk_binance_perp", "why": "同上（按1min口径）"},
    "okx_perp_1min":       {"freq": "1min", "checkable": False, "market_key": "perm.mk_okx_perp",     "why": "加密分钟源未启用"},
    "okx_perp_15min":      {"freq": "1min", "checkable": False, "market_key": "perm.mk_okx_perp",     "why": "同上（按1min口径）"},
}


def checkable_sids() -> dict[str, dict]:
    """可校验 sid 登记（checkable=True）——页签列表真源，调用方 join sync_config(name 不用于 label)。"""
    return {sid: meta for sid, meta in INTEGRITY_CHECKABLE.items() if meta["checkable"]}


def existing_sids() -> set[str]:
    """层1：sync_config 现有 id 集合（checkable-sids 端点 join 用，禁路由内联 SQL）。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        return {r[0] for r in conn.execute("SELECT id FROM sync_config").fetchall()}


def validate_registry() -> list[str]:
    """三守卫：①CHECKABLE⊆SYNC_ID_TO_FREQ（键/freq 一致）；返回违规列表（空=通过）。
    ②checkable sid 在 sync_config 有行、③派生输出⊆登记 由单测/启动侧查 DB/派生函数校验（此处只做静态①②的①）。"""
    errs: list[str] = []
    for sid, meta in INTEGRITY_CHECKABLE.items():
        f = SYNC_ID_TO_FREQ.get(sid)
        if f != meta["freq"]:
            errs.append(f"{sid}: freq 登记不一致 CHECKABLE={meta['freq']} SYNC_ID_TO_FREQ={f}")
    return errs
