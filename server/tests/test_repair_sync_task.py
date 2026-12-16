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


def _base_patches(r, sync_symbol=None, sync_all=None, sync=None, backfill_symbol=None):
    lock = MagicMock()
    lock.acquired = True
    return [
        patch("src.data_sync.sync_lock.SyncLock", return_value=lock),
        patch("src.scheduler.tasks.business_redis", lambda **kw: r),
        patch("src.task_manager.create_task"),
        patch("src.task_manager.complete_task"),
        patch("src.task_manager.update_heartbeat"),
        patch("src.data_sync.engine.sync_symbol", side_effect=sync_symbol or (lambda *a, **k: {"pulled": 1})),
        patch("src.data_sync.engine.backfill_symbol",
              side_effect=backfill_symbol or (lambda *a, **k: {"pulled": 1, "saved": 1})),
        patch("src.data_sync.engine.sync_all", side_effect=sync_all or (lambda *a, **k: {"status": "success"})),
        patch("src.data_sync.engine.sync", side_effect=sync or (lambda *a, **k: {"status": "success"})),
        # V2-8：auto-repair 成功终态会刷新快照——默认 stub 隔离真库（新测试另覆盖）。
        patch("src.data_platform.integrity_snapshot.compute_and_store_snapshot",
              return_value={"status": "success"}),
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

    def test_auto_repair_decoupled_from_snapshot(self):
        """V2-7：auto-repair 不调 plan_repair、走 symbols_for_sid 全标的逐标的（审 A P1）。"""
        from contextlib import ExitStack
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        calls = []
        def _backfill(sid, sym, start, end):
            calls.append((sid, sym, start))
            # P3 钉：每标的 pulled/saved 非零，终态须累计而非清零
            return {"status": "success", "pulled": 3, "saved": 2}
        patches = _base_patches(r, backfill_symbol=_backfill)
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            pr = stack.enter_context(patch("src.data_platform.integrity_snapshot.plan_repair"))
            sfs = stack.enter_context(patch(
                "src.data_platform.integrity_snapshot.symbols_for_sid", return_value=["A", "B"]))
            bulk = stack.enter_context(patch("src.data_sync.engine.sync"))
            stack.enter_context(patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"))
            out = _run_task(repair_sync_task, sid="astock_daily", action="auto-repair",
                            scope="dataset", target={}, origin="manual", gen=1)
        pr.assert_not_called()   # 不再读快照/做策略判断
        sfs.assert_called_once_with("astock_daily", "1D")
        bulk.assert_not_called()   # 不得误入 strategy dispatch 的批量 else 分支
        assert calls == [("astock_daily", "A", "19900101"), ("astock_daily", "B", "19900101")]
        assert out["status"] == "success" and out["done"] == 2 and out["total"] == 2
        # P3 回归钉：终态 rows 累计（2 标的 × pulled3/saved2 = 6/4），不得写 0 清零
        assert out["rows_pulled"] == 6 and out["rows_saved"] == 4
        term = r.hgetall("sync:job:test-job-1")
        def _g(k):
            v = term.get(k.encode()) or term.get(k)
            return v.decode() if isinstance(v, bytes) else v
        assert int(_g("rows_pulled") or 0) == 6 and int(_g("rows_saved") or 0) == 4

    def test_auto_repair_freq_none_early_return(self):
        """V2-7 能力门后端兜底：freq_of=None（如 trade_cal）→ success skip、不逐标的。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.sync_lock.SyncLock"), \
             patch("src.data_platform.integrity_snapshot.symbols_for_sid") as sfs, \
             patch("src.data_sync.engine.backfill_symbol") as bf:
            out = _run_task(repair_sync_task, sid="trade_cal", action="auto-repair",
                            scope="dataset", target={}, origin="manual", gen=1)
        assert out == {"status": "success", "reason": "skip freq"}
        sfs.assert_not_called()
        bf.assert_not_called()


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
             patch("src.data_sync.engine.backfill_symbol", side_effect=lambda s, sym, start, end: calls.append(sym) or {"pulled": 1}), \
             patch("src.data_platform.integrity_snapshot.compute_and_store_snapshot",
                   return_value={"status": "success"}):
            SL.return_value.acquired = True
            # V2-7：auto-repair 从 symbols_for_sid 取全标的，checkpoint 续跑语义不变
            with patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
                 patch("src.data_platform.integrity_snapshot.symbols_for_sid",
                       return_value=["A", "B", "C"]):
                out = _run_task(repair_sync_task, sid="astock_daily", action="auto-repair",
                                scope="dataset", target={}, origin="manual", gen=1)
        # 断点 B：跳过 A，从 B 开始补 B、C
        assert calls == ["B", "C"], f"应从 last_done 续跑，实际 {calls}"
        assert out["done"] == 2 and out["total"] == 3

    def test_cancel_stops_at_symbol_boundary(self):
        """cancel_requested=1 → 标的边界停（软取消，I8）。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        calls = []
        def _sync(s, sym, start, end):
            calls.append(sym)
            r.hset("sync:job:test-job-1", {"cancel_requested": 1})
            return {"pulled": 1}
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_sync.engine.backfill_symbol", side_effect=_sync):
            SL.return_value.acquired = True
            with patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
                 patch("src.data_platform.integrity_snapshot.symbols_for_sid",
                       return_value=["A", "B", "C"]):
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

    def test_dispatch_scope_symbol_terminal_rows_accumulated(self):
        """dispatch 逐标的分支终态 rows_pulled/saved 须累计（不能写0覆盖running真值）。"""
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        terminal = {}
        orig_hset = r.hset
        def _cap(key, mapping=None, **kw):
            if mapping and mapping.get("status") == "success":
                terminal.update(mapping)
            return orig_hset(key, mapping, **kw)
        r.hset = _cap
        def _sync(sid, sym, mode):
            return {"status": "success", "pulled": 3, "saved": 2}
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.engine.sync_symbol", side_effect=_sync):
            out = _run_task(repair_sync_task, sid="listed_fund_daily", action="sync",
                            scope="symbol", target={"symbol": "158000.XSHE"},
                            origin="manual", gen=1)
        assert out["status"] == "success"
        assert terminal.get("rows_pulled") == 3 and terminal.get("rows_saved") == 2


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


class TestAutoRepairNoGate:
    """V2-7：auto-repair 无策略闸/无 awaiting_input——全标的逐标的实时判缺（安全由 sync_symbol 自身保证）。"""

    def test_no_awaiting_input_all_symbols_processed(self):
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        calls = []
        with patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
             patch("src.data_platform.integrity_snapshot.symbols_for_sid", return_value=["A", "B"]), \
             patch("src.data_sync.engine.backfill_symbol",
                   side_effect=lambda s, sym, start, end: calls.append(sym) or
                   {"status": "empty", "pulled": 0, "saved": 0}), \
             patch("src.data_sync.engine.sync_all") as sall, \
             patch("src.data_sync.engine.sync") as bulk, \
             patch("src.data_sync.sync_lock.SyncLock"), \
             patch("src.data_platform.integrity_snapshot.compute_and_store_snapshot",
                   return_value={"status": "success"}):
            out = _run_task(repair_sync_task, sid="cb_daily", action="auto-repair",
                            scope="dataset", target={}, origin="manual", gen=1)
        assert out["status"] == "success"   # 无策略闸 → 不再落 awaiting_input
        assert calls == ["A", "B"]           # 全标的逐标的，不取舍
        sall.assert_not_called()
        bulk.assert_not_called()
        assert r.hget("sync:job:test-job-1", "confirm_token") is None   # 无 confirm_token 落盘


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


class TestRepairSnapshotRefresh:
    """V2-8：auto-repair 成功终态刷新该 sid 快照——异常绝不翻转 success，锁占用跳过。"""

    @staticmethod
    def _run_refresh(snapshot, lock_acquired=True):
        from contextlib import ExitStack
        from src.scheduler.tasks import repair_sync_task
        r = _FakeRedis()
        lock = MagicMock()
        lock.__enter__.return_value.acquired = lock_acquired
        patches = [
            patch("src.data_sync.sync_lock.SyncLock", return_value=lock),
            patch("src.scheduler.tasks.business_redis", lambda **kw: r),
            patch("src.task_manager.create_task"),
            patch("src.task_manager.complete_task"),
            patch("src.task_manager.update_heartbeat"),
            patch("src.data_sync.engine.backfill_symbol",
                  return_value={"pulled": 1, "saved": 1}),
            patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"),
            patch("src.data_platform.integrity_snapshot.symbols_for_sid",
                  return_value=["A"]),
            patch("src.data_platform.integrity_snapshot.compute_and_store_snapshot", new=snapshot),
        ]
        with ExitStack() as stk:
            for p in patches:
                stk.enter_context(p)
            out = _run_task(repair_sync_task, sid="cb_daily", action="auto-repair",
                            scope="dataset", target={}, origin="manual", gen=1)
        return out, r

    def test_success_refreshes_snapshot_once(self):
        snap = MagicMock(return_value={"status": "success", "count": 1})
        out, _r = self._run_refresh(snap)
        assert out["status"] == "success"
        snap.assert_called_once_with("1D", "cb_daily")

    def test_refresh_exception_does_not_flip_success(self):
        """刷新异常只留 note/warning，绝不 re-raise 翻成 failed（外层 except 陷阱）。"""
        snap = MagicMock(side_effect=Exception("refresh boom"))
        out, r = self._run_refresh(snap)
        assert out["status"] == "success"
        note = r.hget("sync:job:test-job-1", "note")
        note = note.decode() if isinstance(note, bytes) else note
        assert note and "快照刷新失败" in note
        st = r.hget("sync:job:test-job-1", "status")
        assert (st.decode() if isinstance(st, bytes) else st) == "success"

    def test_lock_busy_skips_refresh(self):
        """扫描锁被占用（用户并发扫描）→ 跳过刷新，不写快照。"""
        snap = MagicMock(return_value={"status": "success"})
        out, _r = self._run_refresh(snap, lock_acquired=False)
        assert out["status"] == "success"
        snap.assert_not_called()
