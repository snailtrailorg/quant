"""批209：tick_factor 端到端——创建→写DB→注册表标记→重载→compute→OBI。"""
import os
from uuid import uuid4

import pytest

from src.strategy_framework import factor as fmod
from src.strategy_framework.factor import (
    build_bar_ctx, get_factor, load_factors_from_db, register_custom_factor,
)

NAME = f"b209_tick_factor_e2e_{os.getpid()}_{uuid4().hex[:6]}"   # 唯一名，防并行测试冲突
CODE = "def compute(ctx):\n    return ctx.tick_stat('tick_orderbook', 10, 'obi')"


def test_tick_factor_end_to_end():
    from src.data_platform.db import get_conn
    snapshot = dict(fmod._FACTOR_REGISTRY)   # 重载会灌入全部因子，测试后恢复
    try:
        # 1) 创建（type=tick_factor 写 DB）
        out = register_custom_factor(NAME, "custom", CODE, ftype="tick_factor",
                                     needs={"tick_orderbook": 10})
        assert out["id"]

        # 2) 当前进程注册表标记与 DB 同源（修复点）
        entry = get_factor(NAME)
        assert entry["type"] == "tick_factor"
        assert entry["needs"].get("tick_orderbook") == 10

        # 3) DB 行核对
        with get_conn() as conn:
            row = conn.execute(
                "SELECT type, needs FROM factor_def WHERE identifier=%s", (NAME,)).fetchone()
        assert row[0] == "tick_factor"
        assert "tick_orderbook" in (row[1] or "")

        # 4) 模拟重启：清注册表后从 DB 重载，类型不漂移
        fmod._FACTOR_REGISTRY.pop(NAME, None)
        assert NAME in load_factors_from_db()
        assert get_factor(NAME)["type"] == "tick_factor"

        # 5) compute 真跑：事件流 → OBI
        ctx = build_bar_ctx({"close": 10.0, "ts": "2024-01-02 10:30"}, [],
                            drive_freq="bar_1min")
        ctx.data.set_tick_events("tick_orderbook", [{"bid_vol": 120, "ask_vol": 40}])
        entry = get_factor(NAME)
        f = entry["cls"]()
        f.params = entry["params"]
        assert f.compute(ctx) == pytest.approx(0.5)

        # 6) 缺 type 更新走存量读取，类型不漂移（API update 传 ftype=None 的同源逻辑）
        register_custom_factor(NAME, "custom", CODE, ftype=None,
                               needs={"tick_orderbook": 10})
        assert get_factor(NAME)["type"] == "tick_factor"
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM factor_def WHERE identifier=%s", (NAME,))
            conn.commit()
        fmod._FACTOR_REGISTRY.clear()
        fmod._FACTOR_REGISTRY.update(snapshot)


def test_series_unavailable_skips_aggregation():
    """无供给抛 SeriesUnavailable 的因子不填 0.0 进聚合（批209 A-P1-2）。"""
    from src.strategy_framework.strategy import Strategy, StrategyConfig

    st = Strategy(StrategyConfig(id="t", name="t", type="astock_analysis",
                                 symbol="S", adapter="xtp"), __import__(
        "unittest.mock", fromlist=["MagicMock"]).MagicMock())

    class _NoSupply:
        name = "no_supply"
        def compute(self, ctx):
            from src.strategy_framework.factor import SeriesUnavailable
            raise SeriesUnavailable("tick_factor 无事件供给")
    st._factors = [_NoSupply()]
    ctx = build_bar_ctx({"close": 10.0, "ts": "2024-01-02 10:30"}, [])
    assert st.compute_factors(ctx) == {}     # 不进 0.0
