"""批198（因子能力化推广）：把 ma_dev/rsi/volume_ratio/funding_rate 迁为 factor_def 只读模板。

seed code 是本批模板的唯一定义（版本化、可回滚），运行时源码不再保留同名 @register_factor
实现（非注册参考类仅用于 parity 对照）。本迁移只增删模板行，无破坏性 DDL。

Revision ID: 0198
Revises: 0197
"""
from __future__ import annotations

import json

from alembic import op
from sqlalchemy import text

revision = "0198"
down_revision = "0197"

# 沙箱形态：params 由 _make_factor_class 按函数签名注入，禁 self.params。
MA_DEV = '''def compute(ctx, n=20):
    return ctx.close / ctx.sma(n) - 1
'''

RSI = '''def compute(ctx, n=14):
    closes = [h.get("close", 0) for h in ctx.history[-n:]] + [ctx.close]
    if len(closes) < 2:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_gain = sum(gains) / len(gains)
    avg_loss = sum(losses) / len(losses) if sum(losses) > 0 else 0.0001
    return round(100 - 100 / (1 + avg_gain / avg_loss), 2)
'''

VOLUME_RATIO = '''def compute(ctx, n=5):
    return ctx.volume / max(ctx.sma(n), 1)
'''

FUNDING_RATE = '''def compute(ctx):
    return 0.0
'''

# (template_key, name, category, description, params, needs, needs_history, code)
TEMPLATES = (
    ("builtin.ma_dev", "ma_dev", "trend", "均线偏离度: close / sma(close,n) - 1",
     {"n": 20}, {"bar_minute": 20}, 20, MA_DEV),
    ("builtin.rsi", "rsi", "trend", "RSI: 相对强弱指标（n 日窗口）",
     {"n": 14}, {"bar_minute": 14}, 14, RSI),
    ("builtin.volume_ratio", "volume_ratio", "trend", "量比: volume / max(sma(volume,n),1)",
     {"n": 5}, {"bar_minute": 5}, 5, VOLUME_RATIO),
    ("builtin.funding_rate", "funding_rate", "crypto",
     "占位因子：恒返回 0.0（资金费率数据未供给，勿用于真实信号）",
     {}, {}, 0, FUNDING_RATE),
)


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    for key, name, category, description, params, needs, needs_history, code in TEMPLATES:
        row = conn.execute(
            text("SELECT template_key FROM factor_def WHERE name=:n"), {"n": name}
        ).fetchone()
        values = {
            "key": key, "n": name, "cat": category, "desc": description,
            "code": code, "params": json.dumps(params), "needs": json.dumps(needs),
            "nh": needs_history,
        }
        if row is not None:
            # 必需模板不容忍静默跳过：同名用户因子会顶掉模板、守门 missing
            if row[0] != key:
                raise RuntimeError(
                    f"factor name {name} exists with template_key={row[0]!r}; "
                    f"expected {key!r}——请先改名用户因子再迁移")
            conn.execute(text(
                "UPDATE factor_def SET template_key=:key, read_only=true, category=:cat, "
                "description=:desc, code=:code, params=:params, needs=:needs, "
                "needs_history=:nh, type='python', updated_at=now() WHERE name=:n"), values)
        else:
            conn.execute(text(
                "INSERT INTO factor_def (name, category, description, code, params, "
                "needs_history, type, needs, template_key, read_only) "
                "VALUES (:n, :cat, :desc, :code, :params, :nh, 'python', :needs, :key, true)"),
                values)
    conn.execute(text("RESET quant.allow_template_write"))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    conn.execute(
        text("DELETE FROM factor_def WHERE template_key = ANY(:keys)"),
        {"keys": [t[0] for t in TEMPLATES]},
    )
    conn.execute(text("RESET quant.allow_template_write"))
    # 0197 的 double_low 模板、列、触发器、索引与用户克隆行一律保留
