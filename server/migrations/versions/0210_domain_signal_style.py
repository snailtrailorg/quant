"""factor_def.domain 统一为「信号风格」单一维度。

原词表把策略风格(trend/meanrev)、市场品类(convertible/crypto)、兜底(custom)
混在一个字段，9/20 因子落在无信息量的 custom。统一为：
trend / meanrev / volatility / volume / microstructure / fundamental / other。
市场适用性写在因子描述与手册 06-a 的「适用范围」段落里。

Revision ID: 0210
Revises: 0209
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0210"
down_revision = "0209"

# identifier -> 新 domain（仅列变化的；其余保持）
NEW_DOMAIN = {
    "double_low": "meanrev",          # 双低=价格+溢价率，均值回归/价值
    "funding_rate": "other",          # 资金费率是持仓成本，非五类信号
    "volume_ratio": "volume",         # 量比属量价信号
    "tick_price_momentum": "microstructure",
    "normalized_volatility": "volatility",
    "price_volume_corr": "volume",
    "order_book_imbalance": "microstructure",
    "mean_obi": "microstructure",
    "obi_volatility": "microstructure",
    "order_flow_imbalance": "microstructure",
    "b209_tick_factor_e2e_915980_f4dc65": "other",
    "b209_tick_factor_e2e_919001_a27184": "other",
    "stage_calc_z20": "other",
}
# 旧值（downgrade 用）
OLD_DOMAIN = {
    "double_low": "convertible",
    "funding_rate": "crypto",
    "volume_ratio": "trend",
    "tick_price_momentum": "trend",
    "normalized_volatility": "custom",
    "price_volume_corr": "custom",
    "order_book_imbalance": "custom",
    "mean_obi": "custom",
    "obi_volatility": "custom",
    "order_flow_imbalance": "custom",
    "b209_tick_factor_e2e_915980_f4dc65": "custom",
    "b209_tick_factor_e2e_919001_a27184": "custom",
    "stage_calc_z20": "custom",
}


def _apply(mapping: dict) -> None:
    conn = op.get_bind()
    conn.execute(text("SET LOCAL quant.allow_template_write='on'"))
    for ident, dom in mapping.items():
        conn.execute(text(
            "UPDATE factor_def SET domain=:dom, updated_at=now() WHERE identifier=:n"
        ), {"dom": dom, "n": ident})


def upgrade() -> None:
    _apply(NEW_DOMAIN)


def downgrade() -> None:
    _apply(OLD_DOMAIN)
