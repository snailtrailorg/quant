"""落地《预置因子说明》15 个因子：3 个同名合并更新 + 12 个新增。

同名 3 个（ma_dev/rsi/volume_ratio）按用户裁定「更新现有的、合并取长补短」：
从 bar_factor 版改为文档 DSL 版（表达式更简洁、窗口可在编辑页改），
量比保留原版防除零语义（DSL 不支持窗口嵌套，改用 +0.0001）。其余 12 个按文档语义新增 identifier。
所有行 read_only=true、template_key=builtin.*，用户同名因子不覆盖。

Revision ID: 0208
Revises: 0207
"""
from __future__ import annotations

import json

from alembic import op
from sqlalchemy import text

revision = "0208"
down_revision = "0207"

# ---------- 代码（与 docs/manual/06-a-预置因子说明.md 一致，均经编译+数值验证） ----------
DSL_MA_DEV = "close / mean(close, 20) - 1"
DSL_RSI = "rsi(close, 14)"
DSL_RANGE_POS = "(close - min(low, 20)) / (max(high, 20) - min(low, 20))"
DSL_NORM_VOL = "std(close, 20) / mean(close, 20)"
DSL_VOLUME_RATIO = "volume / (avevol(volume, 20) + 0.0001)"

BAR_ZSCORE_MA = '''def compute(ctx):
    closes = [h.get("close", 0) for h in ctx.series(ctx.drive_freq, 20)] + [ctx.close]
    if len(closes) < 20:
        return 0.0
    avg = sum(closes[-20:]) / 20
    var = sum((c - avg) ** 2 for c in closes[-20:]) / 20
    std = var ** 0.5
    return (ctx.close - avg) / std if std else 0.0
'''
BAR_DYN_RSI = '''def compute(ctx):
    hist = [h.get("close", 0) for h in ctx.series(ctx.drive_freq, 15)] + [ctx.close]
    if len(hist) < 15:
        return 0.0
    gains, losses = 0.0, 0.0
    for i in range(1, len(hist)):
        d = hist[i] - hist[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    if gains + losses == 0:
        return 0.5
    return gains / (gains + losses)
'''
BAR_PV_CORR = '''def compute(ctx):
    return ctx.calc.rolling_corr("close", "volume", 20)
'''
BAR_RANGE_ROBUST = '''def compute(ctx):
    hist = ctx.series(ctx.drive_freq, 20)
    if not hist:
        return 0.5
    highs = [h.get("high", 0) for h in hist] + [ctx.high]
    lows = [h.get("low", 0) for h in hist] + [ctx.low]
    top, bottom = max(highs), min(lows)
    return 0.5 if top == bottom else (ctx.close - bottom) / (top - bottom)
'''
BAR_CROSS_DAILY = '''def compute(ctx):
    hist = ctx.series("bar_daily", 20)
    if len(hist) < 20:
        return 0.0
    avg = sum(h.get("close", 0) for h in hist[-20:]) / 20
    return ctx.close / avg - 1 if avg else 0.0
'''
TICK_OBI = '''def compute(ctx):
    return ctx.tick_stat("tick_orderbook", 100, "obi")
'''
TICK_MEAN_OBI = '''def compute(ctx, n=100):
    ticks = ctx.tick_series("tick_orderbook", n)
    if not ticks:
        return 0.0
    vals = []
    for t in ticks:
        bid = float(t.get("bid_vol") or 0)
        ask = float(t.get("ask_vol") or 0)
        if bid + ask > 0:
            vals.append((bid - ask) / (bid + ask))
    return sum(vals) / len(vals) if vals else 0.0
'''
TICK_OBI_VOL = '''def compute(ctx, n=100):
    ticks = ctx.tick_series("tick_orderbook", n)
    if len(ticks) < 2:
        return 0.0
    vals = []
    for t in ticks:
        bid = float(t.get("bid_vol") or 0)
        ask = float(t.get("ask_vol") or 0)
        if bid + ask > 0:
            vals.append((bid - ask) / (bid + ask))
    if len(vals) < 2:
        return 0.0
    avg = sum(vals) / len(vals)
    var = sum((v - avg) ** 2 for v in vals) / len(vals)
    return var ** 0.5
'''
TICK_NET_BUY = '''def compute(ctx, n=200):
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
TICK_MOMENTUM = '''def compute(ctx, n=100):
    trades = ctx.tick_series("tick_trade", n)
    if len(trades) < 2:
        return 0.0
    prices = [float(t.get("last_price") or 0) for t in trades]
    prices = [p for p in prices if p > 0]
    if len(prices) < 2 or prices[0] == 0:
        return 0.0
    return prices[-1] / prices[0] - 1
'''

# identifier, domain, 三语言名, 描述, type, code, params, needs, needs_history
TEMPLATES = [
    # —— 同名合并更新（原 bar_factor → DSL） ——
    ("ma_dev", "trend",
     {"zh": "均线偏离因子", "en": "MA Deviation", "zh-tw": "均線偏離因子"},
     "均线偏离：close / mean(close,20) - 1；文档 DSL 版，窗口可在编辑页修改", "dsl",
     DSL_MA_DEV, {"expr": DSL_MA_DEV}, {"bar_minute": 20}, 20),
    ("rsi", "meanrev",
     {"zh": "相对强弱指标因子", "en": "RSI (Relative Strength Index)", "zh-tw": "相對強弱指標因子"},
     "RSI 相对强弱：rsi(close,14)，返回 0~100（平台口径）", "dsl",
     DSL_RSI, {"expr": DSL_RSI}, {"bar_minute": 14}, 14),
    ("volume_ratio", "trend",
     {"zh": "量比因子", "en": "Volume Ratio", "zh-tw": "量比因子"},
     "量比：volume / max(avevol(volume,20),1)；合并原版防除零（+0.0001）", "dsl",
     DSL_VOLUME_RATIO, {"expr": DSL_VOLUME_RATIO}, {"bar_minute": 20}, 20),
    # —— 新增 DSL ——
    ("range_position", "meanrev",
     {"zh": "区间位置因子", "en": "Range Position", "zh-tw": "區間位置因子"},
     "当前价在 20 周期高低区间中的相对位置，返回 0~1", "dsl",
     DSL_RANGE_POS, {"expr": DSL_RANGE_POS}, {"bar_minute": 20}, 20),
    ("normalized_volatility", "custom",
     {"zh": "归一化波动率因子", "en": "Normalized Volatility", "zh-tw": "歸一化波動率因子"},
     "std(close,20) / mean(close,20)，量纲归一可跨标的比较", "dsl",
     DSL_NORM_VOL, {"expr": DSL_NORM_VOL}, {"bar_minute": 20}, 20),
    # —— 新增 bar_factor ——
    ("zscore_ma_dev", "trend",
     {"zh": "标准化均线偏离因子", "en": "Z-scored MA Deviation", "zh-tw": "標準化均線偏離因子"},
     "均线偏离除以同期标准差（z-score 动量），σ=0 返回 0", "bar_factor",
     BAR_ZSCORE_MA, {}, {"bar_minute": 20}, 20),
    ("dynamic_rsi", "meanrev",
     {"zh": "动态相对强弱因子", "en": "Dynamic RSI", "zh-tw": "動態相對強弱因子"},
     "用 ctx.series 手工实现 RSI，边界显式处理，返回 0~1", "bar_factor",
     BAR_DYN_RSI, {}, {"bar_minute": 15}, 15),
    ("price_volume_corr", "custom",
     {"zh": "量价滚动相关因子", "en": "Rolling Price-Volume Correlation", "zh-tw": "量價滾動相關因子"},
     "ctx.calc.rolling_corr(close,volume,20)，量价配合度", "bar_factor",
     BAR_PV_CORR, {}, {"bar_daily": 20}, 20),
    ("range_position_robust", "meanrev",
     {"zh": "区间位置因子（动态防除零版）", "en": "Range Position (Robust)", "zh-tw": "區間位置因子（動態防除零版）"},
     "区间位置 bar_factor 版，区间宽度为 0 时返回 0.5", "bar_factor",
     BAR_RANGE_ROBUST, {}, {"bar_minute": 20}, 20),
    ("cross_daily_ma_dev", "trend",
     {"zh": "跨频日线均线偏离因子", "en": "Cross-Frequency Daily MA Deviation", "zh-tw": "跨頻日線均線偏離因子"},
     "昨日及更早日线均线与当前 bar 比较，天然防前视", "bar_factor",
     BAR_CROSS_DAILY, {}, {"bar_daily": 20}, 20),
    # —— 新增 tick_factor ——
    ("order_book_imbalance", "custom",
     {"zh": "订单簿失衡因子", "en": "OBI (Order Book Imbalance)", "zh-tw": "訂單簿失衡因子"},
     "平台白名单 tick 统计：最近 100 条盘口 OBI，返回 [-1,1]", "tick_factor",
     TICK_OBI, {}, {"tick_orderbook": 100}, 0),
    ("mean_obi", "custom",
     {"zh": "盘口失衡均值因子", "en": "Mean OBI", "zh-tw": "盤口失衡均值因子"},
     "逐条计算 OBI 再取窗口均值，抑制瞬时假单", "tick_factor",
     TICK_MEAN_OBI, {"n": 100}, {"tick_orderbook": 100}, 0),
    ("obi_volatility", "custom",
     {"zh": "盘口失衡波动率因子", "en": "OBI Volatility", "zh-tw": "盤口失衡波動率因子"},
     "窗口内 OBI 标准差，衡量挂单稳定性/流动性质量", "tick_factor",
     TICK_OBI_VOL, {"n": 100}, {"tick_orderbook": 100}, 0),
    ("net_buy_ratio", "custom",
     {"zh": "主买净流入占比因子", "en": "Net Buy Volume Ratio (Tick Rule)", "zh-tw": "主買淨流入佔比因子"},
     "主动买卖量差额占比，无方向字段时按 Tick Rule 兜底", "tick_factor",
     TICK_NET_BUY, {"n": 200}, {"tick_trade": 200}, 0),
    ("tick_price_momentum", "trend",
     {"zh": "成交价短期动量因子", "en": "Tick Price Momentum", "zh-tw": "成交價短期動量因子"},
     "最新成交价相对最早成交价变化率，字段依赖最少", "tick_factor",
     TICK_MOMENTUM, {"n": 100}, {"tick_trade": 100}, 0),
]

def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    for ident, domain, name_json, desc, ftype, code, params, needs, nh in TEMPLATES:
        row = conn.execute(
            text("SELECT template_key FROM factor_def WHERE identifier=:n"), {"n": ident}
        ).fetchone()
        values = {
            "id": ident, "dom": domain, "nj": json.dumps(name_json, ensure_ascii=False),
            "desc": desc, "type": ftype, "code": code,
            "params": json.dumps(params, ensure_ascii=False),
            "needs": json.dumps(needs, ensure_ascii=False), "nh": nh,
            "key": f"builtin.{ident}",
        }
        if row is None:
            conn.execute(text("""
                INSERT INTO factor_def
                    (identifier, domain, name, description, type, code, params,
                     needs, needs_history, read_only, template_key, owner_user_id)
                VALUES (:id, :dom, CAST(:nj AS jsonb), :desc, :type, :code, CAST(:params AS jsonb),
                        CAST(:needs AS jsonb), :nh, true, :key, NULL)
            """), values)
        elif row[0] == values["key"]:
            # 同名预置：合并更新（用户裁定）。GUC 已开，只读守卫放行。
            conn.execute(text("""
                UPDATE factor_def SET domain=:dom, name=CAST(:nj AS jsonb), description=:desc,
                    type=:type, code=:code, params=CAST(:params AS jsonb), needs=CAST(:needs AS jsonb),
                    needs_history=:nh, updated_at=now()
                WHERE identifier=:id
            """), values)
        else:
            # 用户同名因子：永不覆盖
            raise RuntimeError(
                f"factor {ident} exists as user factor (template_key={row[0]}) — refusing to overwrite")


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    # 删除本批 12 个新增（保留 3 个同名，它们是更新不是新增）
    added = [t[0] for t in TEMPLATES if t[0] not in ("ma_dev", "rsi", "volume_ratio")]
    conn.execute(text(
        "DELETE FROM factor_def WHERE template_key = ANY(:keys)"
    ), {"keys": [f"builtin.{i}" for i in added]})
    # 同名 3 个恢复 0198 原定义（bar_factor）
    restore = {
        "ma_dev": ("trend", 'def compute(ctx, n=20):\n    return ctx.close / ctx.sma(n) - 1\n',
                   '{"n": 20}', '{"bar_minute": 20}', 20),
        "rsi": ("trend",
                'def compute(ctx, n=14):\n'
                '    closes = [h.get("close", 0) for h in ctx.history[-n:]] + [ctx.close]\n'
                '    if len(closes) < 2:\n        return 50.0\n'
                '    gains, losses = [], []\n'
                '    for i in range(1, len(closes)):\n'
                '        diff = closes[i] - closes[i - 1]\n'
                '        gains.append(max(diff, 0))\n        losses.append(max(-diff, 0))\n'
                '    avg_gain = sum(gains) / len(gains)\n'
                '    avg_loss = sum(losses) / len(losses) if sum(losses) > 0 else 0.0001\n'
                '    return round(100 - 100 / (1 + avg_gain / avg_loss), 2)\n',
                '{"n": 14}', '{"bar_minute": 14}', 14),
        "volume_ratio": ("trend",
                         'def compute(ctx, n=5):\n    return ctx.volume / max(ctx.sma(n), 1)\n',
                         '{"n": 5}', '{"bar_minute": 5}', 5),
    }
    for ident, (dom, code, params, needs, nh) in restore.items():
        conn.execute(text("""
            UPDATE factor_def SET domain=:dom, type='bar_factor', code=:code,
                params=CAST(:params AS jsonb), needs=CAST(:needs AS jsonb), needs_history=:nh,
                updated_at=now()
            WHERE identifier=:id AND template_key=:key
        """), {"id": ident, "key": f"builtin.{ident}", "dom": dom, "code": code,
               "params": params, "needs": needs, "nh": nh})
