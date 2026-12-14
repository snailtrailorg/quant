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
    """V2-4 约束收口：retention_ceiling_for（清道夫 ceiling 真源）+ retain_ceiling（min 最早 cutoff）。"""

    def test_retention_ceiling_fallback(self):
        from src.data_platform.sync_constraints import retention_ceiling_for
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None   # 无配置
        cm = contextlib.nullcontext(conn)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            assert retention_ceiling_for("nope") is None

    def test_retention_ceiling_extracts_real_rows(self):
        """单查询 retention_days → today−N（YYYYMMDD）；列名写错由本测试暴露。"""
        from src.data_platform.sync_constraints import retention_ceiling_for
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = (30,)   # retention_days=30
        cm = contextlib.nullcontext(conn)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            ceiling = retention_ceiling_for("sid")
        assert ceiling is not None and ceiling.startswith("20")   # today-30
        q = conn.execute.call_args.args[0]
        assert "retention_days" in q and "retention," not in q    # 只查 retention_days，不查日期型 retention

    def test_retain_ceiling_min(self):
        """最长保留者 cutoff 更早 → 取 min，A 已补数据不被 B 清道夫删。"""
        from src.data_platform.sync_constraints import retain_ceiling
        ceilings = {"A": "20251213", "B": "20261113"}
        with patch("src.data_platform.sync_constraints.retention_ceiling_for",
                   side_effect=lambda sid: ceilings[sid]):
            assert retain_ceiling(["A", "B"]) == "20251213"   # min，不是 max

    def test_retain_ceiling_none_group_fail_safe(self):
        """任一 sid 永不裁(retention_days=NULL) → 整组 None（不裁），杜绝误删永不裁档。"""
        from src.data_platform.sync_constraints import retain_ceiling
        ceilings = {"A": "20251213", "B": "20261113", "C": None}
        with patch("src.data_platform.sync_constraints.retention_ceiling_for",
                   side_effect=lambda sid: ceilings[sid]):
            assert retain_ceiling(["A", "B"]) == "20251213"
            assert retain_ceiling(["A", "C"]) is None   # C 永不裁 → 整组不裁
            assert retain_ceiling(["C"]) is None


class TestWriteFence:
    """写围栏：enabled=False no-op；enabled=True 抢锁成功才执行、抢不到 fail-closed。"""

    def test_disabled_noop(self):
        from src.data_sync.write_fence import write_fence
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            with write_fence("cb_daily", "110059.SH", enabled=False):
                pass
        SL.assert_not_called()

    def test_enabled_acquires_and_yields(self):
        from src.data_sync.write_fence import write_fence
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            lock = SL.return_value
            lock.acquired = True
            executed = []
            with write_fence("cb_daily", "110059.SH", enabled=True):
                executed.append("critical")
        SL.assert_called_once_with("symbol:cb_daily:110059.XSHG")
        lock.acquire.assert_called_once()
        lock.release.assert_called_once()
        assert executed == ["critical"]

    def test_enabled_busy_fails_closed(self):
        """P0：抢不到锁必须抛错拒绝裸写，绝不静默执行临界体。"""
        from src.data_sync.write_fence import write_fence, WriteFenceBusy
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            lock = SL.return_value
            lock.acquired = False   # 另一 writer 持锁
            executed = []
            with pytest.raises(WriteFenceBusy):
                with write_fence("cb_daily", "110059.SH", enabled=True):
                    executed.append("critical")
        assert executed == []          # 临界体没执行
        lock.release.assert_not_called()

    def test_enabled_releases_on_exception(self):
        from src.data_sync.write_fence import write_fence
        with patch("src.data_sync.write_fence.SyncLock") as SL:
            lock = SL.return_value
            lock.acquired = True
            with pytest.raises(RuntimeError):
                with write_fence("cb_daily", "110059.SH", enabled=True):
                    raise RuntimeError("boom")
        lock.release.assert_called_once()

    def test_sync_id_vs_key_matches_reentry_guard(self):
        """围栏 key 必须与 submit.py 重入守卫 sync:lock:symbol:{sid}:{code} 同键。"""
        from src.data_sync.sync_lock import SyncLock
        real = SyncLock("symbol:cb_daily:110059.XSHG")
        assert real.sync_id == "symbol:cb_daily:110059.XSHG"
        assert real.key == "sync:lock:symbol:cb_daily:110059.XSHG"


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
