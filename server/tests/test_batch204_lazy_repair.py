"""lazy read-repair 单测（统一规划 §3.1/§10.3，层1 端口反转）。

覆盖：无缺口不触发、有缺口按策略自动补（逐标的≤6000）、TTL 记忆化、
冷却、日级预算、per-symbol 锁互斥、缓存失效回调、floor 变更只评估不自动。
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _isolate():
    from src.data_sync import lazy_repair as lr
    from src.data_platform import repair_registry as rr
    lr.reset_state()
    rr.reset()
    yield
    lr.reset_state()
    rr.reset()


class TestNoGapNoApi:
    def test_no_local_data_no_repair(self):
        """空标的（first=None）→ lazy 不管，零调用。"""
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine._local_bar_range", return_value=(None, None, 0)), \
             patch("src.data_sync.engine.backfill_symbol") as bf:
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
        bf.assert_not_called()

    def test_no_gap_no_repair(self):
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine._local_bar_range", return_value=("20260101", "20260105", 3)), \
             patch("src.data_sync.engine._find_gaps", return_value=[]), \
             patch("src.data_sync.engine.backfill_symbol") as bf:
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
        bf.assert_not_called()


class TestAutoRepair:
    def _gaps(self):
        return [("20260102", "20260102")]

    def test_small_gap_auto_backfills(self):
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine._local_bar_range", return_value=("20260101", "20260105", 3)), \
             patch("src.data_sync.engine._find_gaps", return_value=self._gaps()), \
             patch("src.data_sync.engine._expected_trade_dates", return_value=["20260101", "20260102", "20260105"]), \
             patch("src.data_sync.engine._local_trade_dates", return_value=["20260101", "20260105"]), \
             patch("src.data_platform.security_master.sm_inception", return_value=None), \
             patch("src.data_sync.engine.record_repair_gap"), \
             patch("src.data_sync.engine.backfill_symbol", return_value={"status": "success"}) as bf, \
             patch("src.data_platform.repair_registry.on_repair_done") as inv:
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
        bf.assert_called_once()
        assert bf.call_args.args[2:4] == ("20260102", "20260102")  # (sid, vt, start, end)——补缺口区间非读取窗口
        inv.assert_called_once()  # 修复后失效缓存

    def test_ttl_dedup(self):
        """同 symbol 60s 内只读一次检测（回测热路径不 N+1）。"""
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine._local_bar_range", return_value=("20260101", "20260105", 3)), \
             patch("src.data_sync.engine._find_gaps", return_value=[]) as fg:
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260103", "20260106")
        assert fg.call_count == 1

    def test_cooldown_blocks_second_auto_repair(self):
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine._local_bar_range", return_value=("20260101", "20260105", 3)), \
             patch("src.data_sync.engine._find_gaps", return_value=self._gaps()), \
             patch("src.data_sync.engine._expected_trade_dates", return_value=["20260101", "20260102", "20260105"]), \
             patch("src.data_sync.engine._local_trade_dates", return_value=["20260101", "20260105"]), \
             patch("src.data_platform.security_master.sm_inception", return_value=None), \
             patch("src.data_sync.engine.record_repair_gap"), \
             patch("src.data_sync.lazy_repair._remember", return_value=True), \
             patch("src.data_sync.engine.backfill_symbol", return_value={"status": "success"}) as bf, \
             patch("src.data_platform.repair_registry.on_repair_done"):
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
            lr.on_bars_read("astock_daily", "000001.XSHE", "1D", "20260101", "20260105")
        assert bf.call_count == 1  # 冷却内第二次不补

    def test_floor_change_only_logs_no_auto(self):
        """floor 改小只评估（不自动执行批量回补）。"""
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine.backfill_symbol") as bf:
            lr.on_floor_changed(date(2020, 1, 1), date(1990, 1, 1))
        bf.assert_not_called()

    def test_floor_increase_noop(self):
        from src.data_sync import lazy_repair as lr
        with patch("src.data_sync.engine.backfill_symbol") as bf:
            lr.on_floor_changed(date(1990, 1, 1), date(2020, 1, 1))
        bf.assert_not_called()


class TestPerSymbolLock:
    """V2：标的级写互斥收敛到 write_fence（key=symbol:{sid}:{code}，与 lazy 同键）。"""

    def test_sync_symbol_uses_symbol_lock(self):
        """sync_symbol 持 write_fence（与 lazy/重入守卫同键），取不到则 skipped。"""
        from src.data_sync import engine
        from contextlib import contextmanager
        from src.data_sync.write_fence import WriteFenceBusy
        seen = []
        def busy(sync_id, symbol, *, enabled=False):
            seen.append((sync_id, symbol))
            raise WriteFenceBusy("busy")
        with patch("src.data_sync.write_fence.write_fence", side_effect=busy), \
             patch("src.data_sync.engine._get_pro_api", return_value=(MagicMock(), "astock", "1D", "daily")):
            r = engine.sync_symbol("astock_daily", "000001.XSHE")
        assert r["status"] == "skipped"
        assert seen == [("astock_daily", "000001.XSHE")]

    def test_backfill_symbol_uses_symbol_lock(self):
        from src.data_sync import engine
        from src.data_sync.write_fence import WriteFenceBusy
        seen = []
        def busy(sync_id, symbol, *, enabled=False):
            seen.append((sync_id, symbol))
            raise WriteFenceBusy("busy")
        with patch("src.data_sync.write_fence.write_fence", side_effect=busy), \
             patch("src.data_sync.engine._get_pro_api", return_value=(MagicMock(), "astock", "1D", "daily")):
            r = engine.backfill_symbol("astock_daily", "000001.XSHE", "20260101", "20260105")
        assert r["status"] == "skipped"
        assert seen == [("astock_daily", "000001.XSHE")]
