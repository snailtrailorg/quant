"""批206：floor 改小=真实缺口回补、改大=policy_discard（用户裁定）。

覆盖：钩子只提交 Celery 任务（重活不进 HTTP）、改小/改大/不变分支、
串行任务链（clamped→next_from 续跑、sid 顺序）、mark_floor_discard 写侧。
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest


class _Cm:
    def __init__(self, conn): self._conn = conn
    def __enter__(self): return self._conn
    def __exit__(self, *a): return False


class TestFloorHookLightweight:
    def test_shrink_submits_step_task_only(self):
        """改小：只 .delay 提交任务，不在请求里现算（重活不进 HTTP）。"""
        from src.data_sync import lazy_repair as lr
        with patch("src.scheduler.tasks.floor_reconcile_step") as step, \
             patch("src.scheduler.tasks.floor_reconcile_discard") as disc, \
             patch.object(lr, "_first_floor_sid", return_value="astock_daily"):
            lr.on_floor_changed(date(2020, 1, 1), date(1990, 1, 1))
        step.delay.assert_called_once_with("astock_daily", "19900101", 0, "19900101")
        disc.delay.assert_not_called()

    def test_grow_submits_discard_task(self):
        from src.data_sync import lazy_repair as lr
        with patch("src.scheduler.tasks.floor_reconcile_step") as step, \
             patch("src.scheduler.tasks.floor_reconcile_discard") as disc:
            lr.on_floor_changed(date(1990, 1, 1), date(2020, 1, 1))
        disc.delay.assert_called_once_with("2020-01-01")
        step.delay.assert_not_called()

    def test_no_change_no_task(self):
        from src.data_sync import lazy_repair as lr
        with patch("src.scheduler.tasks.floor_reconcile_step") as step, \
             patch("src.scheduler.tasks.floor_reconcile_discard") as disc:
            lr.on_floor_changed(date(2020, 1, 1), date(2020, 1, 1))
            lr.on_floor_changed(None, date(2020, 1, 1))
        step.delay.assert_not_called()
        disc.delay.assert_not_called()


class TestFloorReconcileChain:
    def _task(self):
        from src.scheduler.tasks import floor_reconcile_step
        return floor_reconcile_step

    def _patch_gaps(self, missing):
        """mock 真源现算：expected−have = missing（YYYYMMDD 列表）。"""
        from unittest.mock import patch as _p
        return (_p("src.scheduler.tasks._floor_reconcile_sids",
                   return_value=["astock_daily", "cb_daily"]),
                _p("src.data_sync.engine._PER_SYMBOL_META",
                   {"astock_daily": ("1D", "bar_1D", "astock", "daily"),
                    "cb_daily": ("1D", "bar_1D", "cb", "daily")}, create=True),
                _p("src.data_sync.engine._trade_dates_in_range", return_value=missing),
                _p("src.data_sync.engine._local_dates", return_value=set()))

    def test_real_gaps_only_no_wholerange_pull(self):
        """用户裁定②：只补真实缺失段，不白拉 [new_floor,today] 全量。"""
        task = self._task()
        p1, p2, p3, p4 = self._patch_gaps(["19900102", "19900103", "19900104"])
        with p1, p2, p3, p4, \
             patch("src.data_sync.engine.sync", return_value={"status": "success"}) as sync, \
             patch.object(task, "delay") as delay:
            task.run("astock_daily", "19900101", 0, "19900101")
        assert sync.call_args.kwargs["backfill_from"] == "19900102"
        assert sync.call_args.kwargs["backfill_until"] == "19900104"
        delay.assert_called_once()  # 还有剩余段 → 续跑同 sid

    def test_no_gap_moves_to_next_sid(self):
        """真实无缺口 → 不调 sync，直接下一个 sid。"""
        task = self._task()
        p1, p2, p3, p4 = self._patch_gaps([])
        with p1, p2, p3, p4, \
             patch("src.data_sync.engine.sync") as sync, \
             patch.object(task, "delay") as delay:
            r = task.run("astock_daily", "19900101", 0, "19900101")
        sync.assert_not_called()
        assert r["next_sid"] == "cb_daily"

    def test_skipped_reschedules_with_retry_cap(self):
        """撞锁 skip 不丢链：重排本段，超 20 次放弃。"""
        task = self._task()
        p1, p2, p3, p4 = self._patch_gaps(["19900102"])
        with p1, p2, p3, p4, \
             patch("src.data_sync.engine.sync", return_value={"status": "skipped", "reason": "上次同步仍在运行"}), \
             patch.object(task, "delay") as delay:
            r = task.run("astock_daily", "19900102", 0, "19900101", "0")
        assert r["status"] == "retry" and r["attempt"] == 1
        delay.assert_called_once()
        with p1, p2, p3, p4, \
             patch("src.data_sync.engine.sync", return_value={"status": "skipped", "reason": "锁"}), \
             patch.object(task, "delay") as delay:
            r = task.run("astock_daily", "19900102", 0, "19900101", "20")
        assert r["status"] == "error"
        delay.assert_not_called()

    def test_unknown_sid_skipped(self):
        task = self._task()
        with patch("src.scheduler.tasks._floor_reconcile_sids", return_value=["cb_daily"]), \
             patch("src.data_sync.engine.sync") as sync:
            r = task.run("astock_daily", "19900101", 0, "19900101")
        assert r["status"] == "skipped"
        sync.assert_not_called()


class TestMarkFloorDiscard:
    def test_open_before_floor_to_policy_discard(self):
        from src.data_sync import engine
        conn = MagicMock()
        conn.execute.return_value.rowcount = 7
        with patch.object(engine, "get_conn", lambda: _Cm(conn)):
            n = engine.mark_floor_discard("2020-01-01")
        assert n == 7
        sql = str(conn.execute.call_args.args[0])
        assert "policy_discard" in sql and "state='open'" in sql and "gap_start <" in sql
        assert conn.execute.call_args.args[1] == ("20200101",)


