"""数据同步统一规划（方案 §3/§4）：缺口画像 + 策略选择器 + 注册表端口的单测。

铁律（用户裁定）：两种回补机制都内置，系统按缺口画像自动选，不针对当前数据特判。
本测试用构造画像覆盖各种状况（含双盲审 P1 指出的"小 N 高聚集误选"边界）。
"""
from __future__ import annotations

from datetime import date

import pytest


class TestRepairRegistry:
    """分层反转端口：层1 注册槽，未注册 no-op，实现异常不外抛。"""

    def test_unregistered_is_noop(self):
        from src.data_platform import repair_registry as rr
        rr.reset()
        rr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
        rr.on_floor_changed(date(2020, 1, 1), date(1990, 1, 1))

    def test_register_and_invoke(self):
        from src.data_platform import repair_registry as rr
        rr.reset()
        calls = []
        rr.register(on_bars_read=lambda *a: calls.append(a),
                    on_floor_changed=lambda o, n: calls.append((o, n)))
        rr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
        rr.on_floor_changed(date(2020, 1, 1), date(1990, 1, 1))
        assert len(calls) == 2
        rr.reset()

    def test_callback_exception_swallowed(self):
        """读路径绝不被修复回调拖垮。"""
        from src.data_platform import repair_registry as rr
        rr.reset()
        rr.register(on_bars_read=lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        rr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")  # 不抛
        rr.reset()


class TestStrategySelector:
    def _sel(self, **kw):
        from src.data_platform.gap_profile import GapProfile, select_repair_strategy
        return select_repair_strategy(GapProfile(**kw))

    def test_source_unreachable_no_repair(self):
        p = self._sel(n_symbols=5, cluster_ratio=0.5, span_days=100, in_source_range=False)
        assert p.strategy == "不补" and p.api_calls == 0

    def test_policy_discard_no_repair(self):
        p = self._sel(n_symbols=100, cluster_ratio=0.9, span_days=1000, policy_discard=True)
        assert p.strategy == "不补"

    def test_source_truly_missing_no_repair(self):
        p = self._sel(n_symbols=100, cluster_ratio=0.9, span_days=1000, retry_no_growth=True)
        assert p.strategy == "不补" and "源端真缺" in p.reason

    def test_small_n_high_cluster_uses_per_symbol(self):
        """双盲审 P1 边界：高聚集但小 N，必须逐标的，不能按日批全市场深拉。"""
        p = self._sel(n_symbols=10, cluster_ratio=1.0, span_days=1680, per_symbol_rows=1600)
        assert p.strategy == "逐标的" and p.api_calls == 10

    def test_medium_batch_per_symbol_cheaper_by_rows(self):
        """794 标的：逐标的 794 次 vs 按日批 1680 次+900万行 → 逐标的最省。"""
        p = self._sel(n_symbols=794, cluster_ratio=0.82, span_days=1680, per_symbol_rows=1600)
        assert p.strategy == "逐标的" and p.api_calls == 794

    def test_large_batch_uses_by_date(self):
        p = self._sel(n_symbols=6000, cluster_ratio=0.9, span_days=1680, per_symbol_rows=1600)
        assert p.strategy == "按日批量" and p.api_calls == 1680

    def test_single_symbol_early_gap_uses_backfill_not_full(self):
        """审稿 P1：单标的早期缺口不必全量，分段 backfill 够。"""
        p = self._sel(n_symbols=1, cluster_ratio=1.0, span_days=500, single_symbol=True,
                      early_gap=True, per_symbol_rows=500)
        assert p.strategy == "逐标的" and p.auto_allowed

    def test_multi_symbol_early_gap_uses_full(self):
        p = self._sel(n_symbols=50, cluster_ratio=0.8, span_days=1000,
                      early_gap=True, per_symbol_rows=1000)
        assert p.strategy == "全量"

    def test_auto_only_small_per_symbol(self):
        small = self._sel(n_symbols=5, cluster_ratio=0.9, span_days=100, per_symbol_rows=500)
        assert small.auto_allowed
        big = self._sel(n_symbols=6000, cluster_ratio=0.9, span_days=1680, per_symbol_rows=1600)
        assert not big.auto_allowed

    def test_budget_exceeded_flag(self):
        from src.data_platform.gap_profile import (GapProfile, Threshold,
                                                   budget_exceeded, select_repair_strategy)
        p = select_repair_strategy(GapProfile(n_symbols=6000, cluster_ratio=0.9,
                                              span_days=1680, per_symbol_rows=1600))
        assert budget_exceeded(p, Threshold(api_budget=1000))


class TestCostBreakdown:
    def test_double_metric(self):
        from src.data_platform.gap_profile import GapProfile, Threshold, cost_breakdown
        sym, date = cost_breakdown(
            GapProfile(n_symbols=794, cluster_ratio=0.8, span_days=1680, per_symbol_rows=1600),
            Threshold())
        assert sym[0] == 794 and sym[2] == 1       # 逐标的：794 次、1 段
        assert date[0] == 1680 and date[1] == 1680 * 5500  # 按日批：全市场盲拉行数

    def test_segmentation_over_6000(self):
        from src.data_platform.gap_profile import GapProfile, Threshold, cost_breakdown
        sym, _ = cost_breakdown(
            GapProfile(n_symbols=2, cluster_ratio=1.0, span_days=3000, per_symbol_rows=13000),
            Threshold())
        assert sym[2] == 3   # 13000/6000 → 3 段
        assert sym[0] == 6   # 2 标的 × 3 段
