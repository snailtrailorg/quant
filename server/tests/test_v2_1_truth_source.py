"""V2-1 设计真源层单测：5 模块纯函数/围栏，零生产调用点，默认走旧路径。

按任务文件 `flow/任务/V2-1-设计真源层.md` §验收，每个真源一组独立可跑。
mock 不连真实 DB/Valkey/Tushare。
"""
from __future__ import annotations

import contextlib
from unittest.mock import MagicMock, patch

import pytest


class TestCanAuto:
    """自动决策单源：全量永不自动、超预算拒、budget_ok 传递。"""

    def test_full_never_auto(self):
        from src.data_platform.repair_policy import can_auto
        from src.data_platform.gap_profile import RepairPlan, S_FULL
        plan = RepairPlan(S_FULL, "x", 10, 10, auto_allowed=True)
        assert can_auto(plan) is False

    def test_small_auto_allowed(self):
        from src.data_platform.repair_policy import can_auto
        from src.data_platform.gap_profile import RepairPlan, S_BY_SYMBOL, Threshold
        plan = RepairPlan(S_BY_SYMBOL, "x", 2, 2, auto_allowed=True)
        assert can_auto(plan, Threshold()) is True

    def test_budget_exceeded_rejected(self):
        from src.data_platform.repair_policy import can_auto
        from src.data_platform.gap_profile import RepairPlan, S_BY_SYMBOL, Threshold
        plan = RepairPlan(S_BY_SYMBOL, "x", 9999, 9999, auto_allowed=True)
        assert can_auto(plan, Threshold()) is False

    def test_auto_allowed_false_rejected(self):
        from src.data_platform.repair_policy import can_auto
        from src.data_platform.gap_profile import RepairPlan, S_BY_SYMBOL
        plan = RepairPlan(S_BY_SYMBOL, "x", 2, 2, auto_allowed=False)
        assert can_auto(plan) is False

    def test_budget_ok_param(self):
        from src.data_platform.repair_policy import can_auto
        from src.data_platform.gap_profile import RepairPlan, S_BY_SYMBOL
        plan = RepairPlan(S_BY_SYMBOL, "x", 2, 2, auto_allowed=True)
        assert can_auto(plan, budget_ok=False) is False
        assert can_auto(plan, budget_ok=True) is True


class TestJobLifecycleV2:
    """终态单调 + 代次围栏 + stale 转终态。"""

    def test_can_transition(self):
        from src.data_platform.job_lifecycle import (
            can_transition, TERMINAL, AWAITING_INPUT, CANCELLED, RUNNING, QUEUED)
        for t in TERMINAL:
            assert can_transition(t, RUNNING) is False
        assert can_transition(AWAITING_INPUT, CANCELLED) is True
        assert can_transition(AWAITING_INPUT, RUNNING) is False
        assert can_transition(QUEUED, RUNNING) is True
        assert can_transition(None, RUNNING) is True

    def test_checkpoint_key_v2_and_fence(self):
        from src.data_platform.job_lifecycle import checkpoint_key_v2, fence_ok
        assert checkpoint_key_v2("j1", 2) == "sync:checkpoint:j1:2"
        assert fence_ok(2, 2) is True
        assert fence_ok(2, 1) is False   # 旧代次拒绝

    def test_reconcile_stale(self):
        from src.data_platform.job_lifecycle import reconcile_stale, CANCELLED, RUNNING
        assert reconcile_stale("stale") == CANCELLED
        assert reconcile_stale(RUNNING) is None


class TestWindowConstraints:
    """约束单源：effective_window / enforce_window / retain_ceiling（min 最早 cutoff）。"""

    def test_effective_window_fallback(self):
        from src.data_platform.sync_constraints import effective_window
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None   # 无配置
        cm = contextlib.nullcontext(conn)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            assert effective_window("nope") == (None, None)

    def test_enforce_window_policy_discard(self):
        from src.data_platform.sync_constraints import enforce_window
        with patch("src.data_platform.sync_constraints.effective_window",
                   return_value=("20260101", "20260301")):
            r = enforce_window("sid", "20250101")
        assert r.start_ok is False
        assert r.effective_start == "20260301"   # lo = max(floor, ceiling, source)=ceiling
        assert "policy_discard" in r.reason or "地板" in r.reason

    def test_enforce_window_ok(self):
        from src.data_platform.sync_constraints import enforce_window
        with patch("src.data_platform.sync_constraints.effective_window",
                   return_value=("20260101", "20260301")):
            r = enforce_window("sid", "20260601")
        assert r.start_ok is True and r.effective_start == "20260601"

    def test_retain_ceiling_min(self):
        """最长保留者 cutoff 更早 → 取 min，A 已补数据不被 B 清道夫删。"""
        from src.data_platform.sync_constraints import retain_ceiling
        ceilings = {"A": "20251213", "B": "20261113", "C": None}
        with patch("src.data_platform.sync_constraints.effective_window",
                   side_effect=lambda sid: (None, ceilings[sid])):
            assert retain_ceiling(["A", "B", "C"]) == "20251213"   # min，不是 max
            assert retain_ceiling(["B", "C"]) == "20261113"
            assert retain_ceiling(["C"]) is None


class TestWriteFence:
    """写围栏：enabled=False no-op；enabled=True 区分 sync_id/key。"""

    def test_disabled_noop(self):
        from src.data_sync.write_fence import write_fence
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            with write_fence("bar_1D", "600000.XSHG", enabled=False):
                pass
        SL.assert_not_called()

    def test_enabled_key(self):
        from src.data_sync.write_fence import write_fence
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            with write_fence("bar_1D", "600000.XSHG", enabled=True):
                pass
        SL.assert_called_once_with("write:bar_1D:600000.XSHG")
        # key 由 SyncLock 拼成 sync:lock:{sync_id}（验证真实 SyncLock 拼法）
        from src.data_sync.sync_lock import SyncLock
        real = SyncLock("write:bar_1D:600000.XSHG")
        assert real.sync_id == "write:bar_1D:600000.XSHG"
        assert real.key == "sync:lock:write:bar_1D:600000.XSHG"

    def test_enabled_releases_on_exception(self):
        from src.data_sync.write_fence import write_fence
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            lock = SL.return_value.__enter__.return_value
            with pytest.raises(RuntimeError):
                with write_fence("bar_1D", "600000.XSHG", enabled=True):
                    raise RuntimeError("boom")
        SL.return_value.__exit__.assert_called_once()


class TestEffectiveInterval:
    """限流上限真源：get_rate_limit 唯一真源，override 只收紧不抹除。"""

    def test_override_zero_does_not_wipe(self):
        from src.data_platform.rate_limit import effective_interval
        ds = MagicMock()
        ds.get_rate_limit.return_value = 0.5
        assert effective_interval(ds, "daily", override=0) == 0.5
        ds.get_rate_limit.assert_called_once_with("daily")

    def test_override_tightens(self):
        from src.data_platform.rate_limit import effective_interval
        ds = MagicMock()
        ds.get_rate_limit.return_value = 0.5
        assert effective_interval(ds, "daily", override=2.0) == 2.0

    def test_provider_gate_default_nonzero(self):
        from src.data_platform.rate_limit import (
            provider_gate_interval, PROV_GATE_DEFAULT, CRITICAL_FAIL_CLOSED)
        assert PROV_GATE_DEFAULT != 0
        assert CRITICAL_FAIL_CLOSED is True
        ds = MagicMock(spec=[])   # 无 get_param_float
        assert provider_gate_interval(ds) == PROV_GATE_DEFAULT
