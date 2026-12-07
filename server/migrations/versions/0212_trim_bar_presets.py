"""精简 bar_factor 预置：保留 5 个，删除 funding_rate 与 range_position_robust。

- funding_rate：占位因子，恒返回 0.0，原文档标注"勿用于真实信号"
- range_position_robust：与 DSL range_position 高度重复，不新增信号族

保留的 5 个覆盖互不重叠的维度：
double_low(业务特化) / zscore_ma_dev(趋势标准化) / dynamic_rsi(均值回归)
/ cross_daily_ma_dev(跨频) / price_volume_corr(量价)

Revision ID: 0212
Revises: 0211
"""
from __future__ import annotations

import json

from alembic import op
from sqlalchemy import text

revision = "0212"
down_revision = "0211"

REMOVED = ("builtin.funding_rate", "builtin.range_position_robust")

# downgrade 恢复用（来自 0198/0208 原始定义 + 0210 domain 词表）
RESTORE = (
    dict(
        id="funding_rate", dom="other",
        nj=json.dumps({"zh": "资金费率", "en": "Funding Rate", "zh-tw": "資金費率"},
                      ensure_ascii=False),
        desc="占位因子：恒返回 0.0（资金费率数据未供给，勿用于真实信号）",
        code="def compute(ctx):\n    return 0.0\n",
        params="{}", needs="{}", key="builtin.funding_rate",
    ),
    dict(
        id="range_position_robust", dom="meanrev",
        nj=json.dumps({"zh": "区间位置因子（动态防除零版）", "en": "Range Position (Robust)",
                       "zh-tw": "區間位置因子（動態防除零版）"}, ensure_ascii=False),
        desc="区间位置 bar_factor 版，区间宽度为 0 时返回 0.5",
        code='''def compute(ctx):
    hist = ctx.series(ctx.drive_freq, 20)
    if not hist:
        return 0.5
    highs = [h.get("high", 0) for h in hist] + [ctx.high]
    lows = [h.get("low", 0) for h in hist] + [ctx.low]
    top, bottom = max(highs), min(lows)
    return 0.5 if top == bottom else (ctx.close - bottom) / (top - bottom)
''',
        params="{}", needs=json.dumps({"bar_minute": 20}),
        key="builtin.range_position_robust",
    ),
)


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(text("DELETE FROM factor_def WHERE template_key = ANY(:keys)"),
                 {"keys": list(REMOVED)})


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    for r in RESTORE:
        conn.execute(text("""
            INSERT INTO factor_def
                (identifier, domain, name, description, type, code, params,
                 needs, read_only, template_key, owner_user_id)
            VALUES (:id, :dom, CAST(:nj AS jsonb), :desc, 'bar_factor', :code,
                    CAST(:params AS jsonb), CAST(:needs AS jsonb), true, :key, NULL)
            ON CONFLICT (identifier) DO NOTHING
        """), r)
