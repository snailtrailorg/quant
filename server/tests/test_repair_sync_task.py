"""重构 §4 M2 repair_sync_task 单测：评估边界、四执行面映射、market_meta 注入、
checkpoint 续跑、协作取消、进度字段全集、防重入（I2/I7/I8）。"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest


class _FakeRedis:
    def __init__(self):
        self.data = {}
    def hgetall(self, key):
        return self.data.get(key, {})
    def hget(self, key, field):
        d = self.data.get(key, {})
        k = field.encode() if isinstance(field, str) else field
        return d.get(k, d.get(field))
    def hset(self, key, mapping=None, **kw):
        self.data.setdefault(key, {}).update(
            {k.encode() if isinstance(k, str) else k:
             (str(v).encode() if isinstance(v, str) else v) for k, v in (mapping or {}).items()})
    def exists(self, key):
        return 1 if key in self.data else 0
    def get(self, key):
        v = self.data.get(key)
        return v.encode() if isinstance(v, str) else v
    def set(self, key, v, ex=None):
        self.data[key] = v
    def delete(self, key):
        self.data.pop(key, None)
    def expire(self, key, ttl):
        pass


def _run_task(task, **kwargs):
    task.push_request(id="test-job-1")
    try:
        return task.run(**kwargs)
    finally:
        task.pop_request()


def _base_patches(r, sync_symbol=None, sync_all=None, sync=None):
    lock = MagicMock()
    lock.acquired = True
    return [
        patch("src.data_sync.sync_lock.SyncLock", return_value=lock),
        patch("src.scheduler.tasks.business_redis", lambda **kw: r),
        patch("src.task_manager.create_task"),
        patch("src.task_manager.complete_task"),
        patch("src.task_manager.update_heartbeat"),
        patch("src.data_sync.engine.sync_symbol", side_effect=sync_symbol or (lambda *a, **k: {"pulled": 1})),
        patch("src.data_sync.engine.sync_all", side_effect=sync_all or (lambda *a, **k: {"status": "success"})),
        patch("src.data_sync.engine.sync", side_effect=sync or (lambda *a, **k: {"status": "success"})),
    ]


class TestDispatch:
    def test_explicit_increment_calls_sync(self):
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.engine.sync", return_value={"status": "success"}) as s:
            out = _run_task(repair_sync_task, sid="astock_daily", action="sync",
                            scope="dataset", target={}, origin="manual", gen=1)
        s.assert_called_once()
        assert out["status"] == "success"

    def test_explicit_rebuild_calls_sync_all(self):
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_sync.engine.sync_all", return_value={"status": "success"}) as sa:
            SL.return_value.acquired = True
            _run_task(repair_sync_task, sid="astock_daily", action="rebuild",
                      scope="dataset", target={}, origin="manual", gen=1)
        sa.assert_called_once_with("astock_daily")
        # 两把锁：作业存活探针 job:{task_id}（生命周期）+ 全量 sid 锁（数据互斥）
        assert any(c.args == ("astock_daily",) for c in SL.call_args_list)
        assert any(c.args == ("job:test-job-1",) for c in SL.call_args_list)

    def test_auto_injects_market_meta(self):
        """auto 必须传 market_meta 给 plan_repair（画像不阉割，I7）。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        plan = {"strategy": "不补", "reason": "test", "affected_symbols": [], "backfill_from": None}
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_platform.repair_policy.can_auto", return_value=True), \
             patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
             patch("src.scheduler.tasks._build_market_meta", return_value={"A": {"inception": None, "source_earliest": None}}), \
             patch("src.data_sync.lazy_repair.read_threshold", return_value=None), \
             patch("src.data_platform.integrity_snapshot.plan_repair", return_value=plan) as pr:
            _run_task(repair_sync_task, sid="astock_daily", action="auto-repair",
                      scope="dataset", target={}, origin="manual", gen=1)
        assert pr.called
        assert "market_meta" in pr.call_args.kwargs, "plan_repair 必须收到 market_meta"


class TestLifecycle:
    def test_checkpoint_resume_skips_done(self):
        """checkpoint 按 job_id+gen（V2 代次围栏），重投从 last_done 续跑（I8）。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        r.data["sync:checkpoint:test-job-1:1"] = {
            b"job_id": b"test-job-1", b"gen": 1, b"last_done": b"B",
            b"scope": b"dataset", b"target": b"{}", b"ts": b"t"}
        calls = []
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_sync.engine.sync_symbol", side_effect=lambda s, sym, mode: calls.append(sym) or {"pulled": 1}):
            SL.return_value.acquired = True
            # 逐标的策略：auto-repair 逐标的
            with patch("src.data_platform.repair_policy.can_auto", return_value=True), \
                 patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
                 patch("src.scheduler.tasks._build_market_meta", return_value={}), \
                 patch("src.data_sync.lazy_repair.read_threshold", return_value=None), \
                 patch("src.data_platform.integrity_snapshot.plan_repair", return_value={
                     "strategy": "逐标的", "reason": "test",
                     "affected_symbols": ["A", "B", "C"], "backfill_from": "20200101"}):
                _run_task(repair_sync_task, sid="astock_daily", action="auto-repair",
                          scope="dataset", target={}, origin="manual", gen=1)
        # 断点 B：跳过 A，从 B 开始补 B、C
        assert calls == ["B", "C"], f"应从 last_done 续跑，实际 {calls}"

    def test_cancel_stops_at_symbol_boundary(self):
        """cancel_requested=1 → 标的边界停（软取消，I8）。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        calls = []
        def _sync(s, sym, mode):
            calls.append(sym)
            r.hset("sync:job:test-job-1", {"cancel_requested": 1})
            return {"pulled": 1}
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_sync.engine.sync_symbol", side_effect=_sync):
            SL.return_value.acquired = True
            with patch("src.data_platform.repair_policy.can_auto", return_value=True), \
                 patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
                 patch("src.scheduler.tasks._build_market_meta", return_value={}), \
                 patch("src.data_sync.lazy_repair.read_threshold", return_value=None), \
                 patch("src.data_platform.integrity_snapshot.plan_repair", return_value={
                     "strategy": "逐标的", "reason": "test",
                     "affected_symbols": ["A", "B", "C"], "backfill_from": "20200101"}):
                out = _run_task(repair_sync_task, sid="astock_daily", action="auto-repair",
                                scope="dataset", target={}, origin="manual", gen=1)
        assert out["status"] == "cancelled"
        assert calls == ["A"], f"取消后应在当前标的完成即停，实际 {calls}"


class TestConstraints:
    def test_check_retention_single_source(self):
        """M10 纯函数：NULL retention → ok；窗内 → 不 ok（I10）。"""
        from src.data_platform.sync_constraints import check_retention
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = (5,)
        import contextlib
        cm = contextlib.nullcontext(conn)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            r = check_retention("astock_daily", "20200101")
        assert r.ok is False and r.cutoff is not None
        conn.execute.return_value.fetchone.return_value = (None,)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            assert check_retention("astock_daily", "20200101").ok is True


class TestProgressPayload:
    def test_clamped_serialized_as_json_string(self):
        """hset 值必须标量：clamped dict→JSON 串，round-trip 回原 dict。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        captured = {}
        orig_hset = r.hset
        def _cap(key, mapping=None, **kw):
            if mapping and mapping.get("status") in ("success", "skipped"):
                captured.update(mapping)
            return orig_hset(key, mapping, **kw)
        r.hset = _cap
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.engine.sync", return_value={
                 "status": "success", "clamped": {"floor": None, "span": True},
                 "next_from": "20250101"}):
            _run_task(repair_sync_task, sid="astock_daily", action="backfill",
                      scope="dataset", target={"window": {"from": "20240101"}},
                      origin="manual", gen=1)
        assert isinstance(captured.get("clamped"), str)
        assert json.loads(captured["clamped"]) == {"floor": None, "span": True}
        assert captured.get("next_from") == "20250101"


class TestPlanRepairReal:
    """P0 回归：plan_repair 真接 market_meta（不 mock），画像字段来自真源。"""
    def test_plan_repair_accepts_market_meta(self):
        import inspect
        from src.data_platform.integrity_snapshot import plan_repair
        sig = inspect.signature(plan_repair)
        assert "market_meta" in sig.parameters, "plan_repair 必须接 market_meta（auto 画像不阉割）"

    def test_profile_fields_not_hardcoded(self):
        """plan_repair 源码不再硬编码 early_gap=False/in_source_range=True。"""
        import inspect
        from src.data_platform import integrity_snapshot
        src = inspect.getsource(integrity_snapshot.plan_repair)
        assert "early_gap = bool(inception" in src, "early_gap 须从 market_meta.inception 算"
        assert "in_source_range = bool(" in src, "in_source_range 须从 source_earliest 算"
        assert "in_source_range=True, policy_discard=False, early_gap=False" not in src


class TestPolicyDiscardReal:
    """I10 真路径：plan_repair 用注入的 sid 调 M10.check_retention，裁剪窗内段剔除。"""
    def test_policy_discarded_segments_excluded(self):
        from src.data_platform import integrity_snapshot as snap
        rows = [{"symbol": "600000.XSHG", "pct": 80.0, "first": "2020-01-01",
                 "last": "2026-01-01", "expected": 100, "local_count": 80}]
        fake_rc = MagicMock(ok=False, reason="裁剪窗内")
        with patch.object(snap, "read_all", return_value=rows), \
             patch("src.data_platform.integrity.sync_floor", return_value=None), \
             patch("src.data_platform.sync_constraints.check_retention", return_value=fake_rc):
            plan = snap.plan_repair("1D", market_meta={"_sid": "astock_daily"})
        assert plan["policy_discarded"] == 1
        assert plan["strategy"] == "不补"
        assert "裁剪" in plan.get("note", "")

    def test_normal_segment_kept(self):
        from src.data_platform import integrity_snapshot as snap
        rows = [{"symbol": "600000.XSHG", "pct": 80.0, "first": "2020-01-01",
                 "last": "2026-01-01", "expected": 100, "local_count": 80}]
        fake_rc = MagicMock(ok=True, reason="窗外")
        with patch.object(snap, "read_all", return_value=rows), \
             patch("src.data_platform.integrity.sync_floor", return_value=None), \
             patch("src.data_platform.sync_constraints.check_retention", return_value=fake_rc):
            plan = snap.plan_repair("1D", market_meta={"_sid": "astock_daily"})
        assert plan["policy_discarded"] == 0
        assert "600000.XSHG" in plan.get("affected_symbols", [])


class TestAutoGateE2E:
    """§10 自动闸验收：auto-repair 落 awaiting_input 且 sync_all 零调用（安全二次授权）。"""

    def test_full_plan_lands_awaiting_input_without_sync_all(self):
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        # S_FULL 画像 + can_auto=false（超预算/不可自动）→ 应落 awaiting_input。
        plan = {"strategy": "全量", "reason": "缺口过大需确认", "affected_symbols": [],
                "backfill_from": None, "api_calls": 4241, "rows": 11046}
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_platform.repair_policy.can_auto", return_value=False), \
             patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
             patch("src.scheduler.tasks._build_market_meta", return_value={"_sid": "cb_daily"}), \
             patch("src.data_sync.lazy_repair.read_threshold", return_value=None), \
             patch("src.data_platform.integrity_snapshot.plan_repair", return_value=plan), \
             patch("src.data_platform.sync_confirm.make_confirm_token", return_value="tok-e2e"), \
             patch("src.data_sync.engine.sync_all") as sall, \
             patch("src.data_sync.sync_lock.SyncLock") as SL:
            SL.return_value.acquired = True
            out = _run_task(repair_sync_task, sid="cb_daily", action="auto-repair",
                            scope="dataset", target={}, origin="manual", gen=1)
        assert out.get("status") == "awaiting_input", out
        assert out.get("confirm_token") == "tok-e2e"
        sall.assert_not_called()   # 全量绝不被自动执行


class _StrictRedis(_FakeRedis):
    """模拟真实 redis-py：hset 遇 None 值抛 DataError（_FakeRedis 容忍 None 才掩盖了这个 bug）。"""
    def hset(self, key, mapping=None, **kw):
        for k, v in (mapping or {}).items():
            if v is None:
                raise ValueError(f"DataError: NoneType at key={k!r}")  # 等价 redis.exceptions.DataError
        return super().hset(key, mapping, **kw)


class TestProgressNoneTolerant:
    """回归钉：supply 类 sync() 返回 expected_days/actual_days=None，不得污染 hset（否则 redis DataError）。
    去掉 _progress 内的 None 过滤行，本用例必失败——精确复现生产 3201 行 DataError。"""
    def test_none_progress_fields_normalized(self):
        from src.scheduler.tasks import repair_sync_task
        r = _StrictRedis()
        # 用 _base_patches 的 sync stub 返回含 None 的字段（真实 supply 项形态）
        patches = _base_patches(r, sync=lambda *a, **k: {
            "status": "success", "expected_days": None, "actual_days": None,
            "rows_pulled": 5582, "rows_saved": 5582, "failed_dates": []})
        from contextlib import ExitStack
        with ExitStack() as stk:
            for pt in patches:
                stk.enter_context(pt)
            out = _run_task(repair_sync_task, sid="astock_list", action="sync",
                            scope="dataset", target={}, origin="manual", gen=1)
        assert out["status"] == "success"
