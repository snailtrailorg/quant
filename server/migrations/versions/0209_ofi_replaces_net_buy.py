"""把 tick 预置因子 net_buy_ratio 替换为 OFI（盘口量差分近似）。

net_buy_ratio 依赖逐笔成交的 volume/side，当前 md_hub 只落盘口快照
（ts/last_price/bid_vol/ask_vol），该因子恒返回 0.0。改用只依赖盘口量的
OFI（Order Flow Imbalance，Cont/Kukanov/Stoikov 2014 的快照近似版），
与 OBI 族形成水平/平滑/波动/流量的完整组合。

Revision ID: 0209
Revises: 0208
"""
from __future__ import annotations

import json

from alembic import op
from sqlalchemy import text

revision = "0209"
down_revision = "0208"

OLD_ID = "net_buy_ratio"
NEW_ID = "order_flow_imbalance"

OFI_CODE = '''def compute(ctx, n=100):
    ticks = ctx.tick_series("tick_orderbook", n)
    if len(ticks) < 2:
        return 0.0
    vals = []
    for i in range(1, len(ticks)):
        prev, cur = ticks[i-1], ticks[i]
        db = float(cur.get("bid_vol") or 0) - float(prev.get("bid_vol") or 0)
        da = float(cur.get("ask_vol") or 0) - float(prev.get("ask_vol") or 0)
        denom = float(cur.get("bid_vol") or 0) + float(cur.get("ask_vol") or 0)
        if denom > 0:
            vals.append((db - da) / denom)
    return sum(vals) / len(vals) if vals else 0.0
'''

NEW = dict(
    id=NEW_ID, dom="microstructure",
    nj=json.dumps({"zh": "订单流不平衡因子", "en": "OFI (Order Flow Imbalance)",
                   "zh-tw": "訂單流不平衡因子"}, ensure_ascii=False),
    desc="相邻盘口快照买卖挂单量变化之差（OFI 近似），正值=买盘增量占优",
    code=OFI_CODE,
    params=json.dumps({"n": 100}),
    needs=json.dumps({"tick_orderbook": 100}),
    key=f"builtin.{NEW_ID}",
)

OLD_CODE = '''def compute(ctx, n=200):
    trades = ctx.tick_series("tick_trade", n)
    if not trades:
        return 0.0
    buy_vol = sell_vol = 0.0
    prev = None
    for t in trades:
        price = float(t.get("last_price") or 0)
        vol = float(t.get("volume") or t.get("vol") or 0)
        side = t.get("side") or t.get("direction")
        if side in ("B", "BUY", "buy", 1):
            buy_vol += vol
        elif side in ("S", "SELL", "sell", -1):
            sell_vol += vol
        elif prev is not None and price > 0:
            if price > prev:
                buy_vol += vol
            elif price < prev:
                sell_vol += vol
        if price > 0:
            prev = price
    total = buy_vol + sell_vol
    return (buy_vol - sell_vol) / total if total else 0.0
'''
OLD = dict(
    id=OLD_ID, dom="custom",
    nj=json.dumps({"zh": "主买净流入占比因子", "en": "Net Buy Volume Ratio (Tick Rule)",
                   "zh-tw": "主買淨流入佔比因子"}, ensure_ascii=False),
    desc="主动买卖量差额占比，无方向字段时按 Tick Rule 兜底",
    code=OLD_CODE,
    params=json.dumps({"n": 200}),
    needs=json.dumps({"tick_trade": 200}),
    key=f"builtin.{OLD_ID}",
)


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    row = conn.execute(text(
        "SELECT template_key FROM factor_def WHERE identifier=:n"), {"n": OLD_ID}).fetchone()
    if row is not None and row[0] == OLD["key"]:
        conn.execute(text("DELETE FROM factor_def WHERE identifier=:n"), {"n": OLD_ID})
    # 目标已存在（重复执行）则跳过插入
    if conn.execute(text("SELECT 1 FROM factor_def WHERE identifier=:n"),
                    {"n": NEW_ID}).fetchone() is None:
        conn.execute(text("""
            INSERT INTO factor_def
                (identifier, domain, name, description, type, code, params,
                 needs, needs_history, read_only, template_key, owner_user_id)
            VALUES (:id, :dom, CAST(:nj AS jsonb), :desc, 'tick_factor', :code,
                    CAST(:params AS jsonb), CAST(:needs AS jsonb), 0, true, :key, NULL)
        """), NEW)


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(text("DELETE FROM factor_def WHERE identifier=:n"), {"n": NEW_ID})
    if conn.execute(text("SELECT 1 FROM factor_def WHERE identifier=:n"),
                    {"n": OLD_ID}).fetchone() is None:
        conn.execute(text("""
            INSERT INTO factor_def
                (identifier, domain, name, description, type, code, params,
                 needs, needs_history, read_only, template_key, owner_user_id)
            VALUES (:id, :dom, CAST(:nj AS jsonb), :desc, 'tick_factor', :code,
                    CAST(:params AS jsonb), CAST(:needs AS jsonb), 0, true, :key, NULL)
        """), OLD)
