"""P3 修浪费单测（统一规划 §8 P3）：
- convertible_terms：轮转覆盖（修每天固定前50、其余永不更新）
- pool_data：idle（无池标的）如实标 skipped，不伪装 success 0/0
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


class TestConvertibleTermsRotation:
    def _run(self, cfg_last, bonds, fetch_results):
        from src.data_sync.engine import _sync_convertible_terms
        cfg = {"id": "convertible_terms", "last_sync_date": cfg_last, "provider": "tushare"}
        adapter = MagicMock()
        calls = []

        def _fetch(kind, sub, **kw):
            if "ts_code" not in kw:
                return pd.DataFrame({"ts_code": bonds})
            calls.append(kw["ts_code"])
            return pd.DataFrame([{"ts_code": kw["ts_code"], "terms": "x"}])

        adapter.fetch_supply.side_effect = _fetch
        with patch("src.data_sync.engine._get_supply_adapter", return_value=adapter), \
             patch("src.data_sync.engine._provider_of", return_value="tushare"), \
             patch("src.data_sync.engine._get_rate_ds", return_value=MagicMock()), \
             patch("src.data_platform.rate_limit.rate_limit_context"), \
             patch("src.data_sync.engine.get_conn") as gc:
            gc.return_value.__enter__.return_value.execute.return_value = None
            r = _sync_convertible_terms(cfg, "20261210", None)
        return r, calls

    def test_rotation_covers_different_slice_next_day(self):
        bonds = [f"{i:06d}.SZ" for i in range(120)]
        _, day1 = self._run("20260101", bonds, None)
        _, day2 = self._run("20260102", bonds, None)
        assert len(day1) == 50 and len(day2) == 50
        assert day1 != day2, "次日应覆盖不同50只（轮转），不能固定前50"
        # 次日相对当日：整体后移1（环形）。用索引验证，不依赖起始日距2020的固定偏移
        i1, i2 = bonds.index(day1[0]), bonds.index(day2[0])
        assert i2 == (i1 + 1) % len(bonds), "偏移1天⇒起点后移1"

    def test_all_symbols_covered_over_rounds(self):
        bonds = [f"{i:06d}.SZ" for i in range(120)]
        seen = set()
        for d in range(1, 5):
            _, calls = self._run(f"2026010{d}", bonds, None)
            seen.update(calls)
        assert len(seen) > 50, "多轮应覆盖超过首批50只"

    def test_note_reports_rotation(self):
        bonds = [f"{i:06d}.SZ" for i in range(120)]
        r, _ = self._run("20260101", bonds, None)
        assert "轮转" in r["note"] and "清单120" in r["note"]


class TestPoolIdleStatus:
    def test_idle_maps_to_skipped_not_success(self):
        from src.data_sync.engine import _make_pool_handler
        handler = _make_pool_handler(full=False)
        fake_result = {"status": "idle", "reason": "无池标的", "symbols": 0,
                       "saved": 0, "errors": []}
        with patch("src.data_sync.pool_data.run_pool_sync", return_value=fake_result):
            r = handler({"id": "pool_data"}, "20261210")
        assert r["log_status"] == "skipped", "idle 必须标 skipped，不能伪装 success 0/0"
        assert r["note"] == "无池标的"

    def test_done_still_success(self):
        from src.data_sync.engine import _make_pool_handler
        handler = _make_pool_handler(full=False)
        fake_result = {"status": "done", "symbols": 10, "saved": 10, "errors": []}
        with patch("src.data_sync.pool_data.run_pool_sync", return_value=fake_result):
            r = handler({"id": "pool_data"}, "20261210")
        assert r["log_status"] is None  # 无显式状态 ⇒ 通用 success 路径
        assert r["pulled"] == 10
