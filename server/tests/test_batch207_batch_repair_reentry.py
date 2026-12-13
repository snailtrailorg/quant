"""批207：批量回补后台任务 + 同步接口防重入（用户 2026-12-12 需求）。"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


class _FakeRedis:
    def __init__(self, data=None, locks=()):
        self._data = data or {}
        self._locks = set(locks)
    def hgetall(self, key):
        return self._data.get(key, {})
    def exists(self, key):
        return 1 if key in self._locks else 0
    def hset(self, key, mapping=None, **kw):
        self._data.setdefault(key, {}).update(
            {k.encode() if isinstance(k, str) else k:
             v.encode() if isinstance(v, str) else v for k, v in (mapping or {}).items()})
    def expire(self, key, ttl):
        pass


class TestReentryGuard:
    def test_lock_held_rejects(self):
        from src.web_api.routes.sync import _guard_sync_reentry
        from src.web_api.errors import ApiError
        r = _FakeRedis(locks={"sync:lock:astock_daily"})
        with patch("src.web_api.routes.sync.redis_client", lambda: r):
            with pytest.raises(ApiError) as e:
                _guard_sync_reentry("sync:lock:astock_daily", "astock_daily")
        assert e.value.status_code == 409

    def test_running_progress_rejects(self):
        from src.web_api.routes.sync import _guard_sync_reentry
        from src.web_api.errors import ApiError
        r = _FakeRedis(data={"sync:type:astock_daily": {b"status": b"running"}})
        with patch("src.web_api.routes.sync.redis_client", lambda: r):
            with pytest.raises(ApiError) as e:
                _guard_sync_reentry("sync:lock:astock_daily", "astock_daily")
        assert e.value.status_code == 409

    def test_idle_allows(self):
        from src.web_api.routes.sync import _guard_sync_reentry
        r = _FakeRedis()
        with patch("src.web_api.routes.sync.redis_client", lambda: r):
            _guard_sync_reentry("sync:lock:astock_daily", "astock_daily")


class TestBatchRepairEndpoint:
    def test_submit_returns_task_id(self):
        from src.web_api.routes import sync
        r = _FakeRedis()
        task = MagicMock()
        task.id = "task-123"
        with patch("src.web_api.routes.sync.redis_client", lambda: r), \
             patch("src.scheduler.tasks.batch_repair_symbols") as bt, \
             patch.object(sync, "audit_log"):
            bt.delay.return_value = task
            out = sync.batch_repair_api(sid="astock_daily",
                                        body={"symbols": ["000001.XSHE", "000002.XSHE"]},
                                        payload={"username": "tester"})
        assert out["status"] == "submitted" and out["task_id"] == "task-123"
        assert out["n_symbols"] == 2
        bt.delay.assert_called_once_with("astock_daily", ["000001.XSHE", "000002.XSHE"])

    def test_reject_when_running(self):
        from src.web_api.routes import sync
        from src.web_api.errors import ApiError
        r = _FakeRedis(locks={"sync:lock:astock_daily"})
        with patch("src.web_api.routes.sync.redis_client", lambda: r):
            with pytest.raises(ApiError):
                sync.batch_repair_api(sid="astock_daily",
                                      body={"symbols": ["000001.XSHE"]},
                                      payload={"username": "tester"})

    def test_empty_symbols_rejected(self):
        from src.web_api.routes import sync
        from src.web_api.errors import ApiError
        r = _FakeRedis()
        with patch("src.web_api.routes.sync.redis_client", lambda: r):
            with pytest.raises(ApiError):
                sync.batch_repair_api(sid="astock_daily", body={"symbols": []},
                                      payload={"username": "tester"})


class TestBatchRepairTask:
    def test_serial_all_symbols_and_progress(self):
        """批量任务串行补全部标的（无 cap=50），进度写 sync:type:{sid}。"""
        from src.scheduler.tasks import batch_repair_symbols
        r = _FakeRedis()
        calls = []

        def _sync(sid, sym, mode):
            calls.append(sym)
            return {"status": "success", "pulled": 1}
        lock = MagicMock()
        lock.acquired = True
        lock.__enter__ = MagicMock(return_value=lock)
        lock.__exit__ = MagicMock(return_value=False)
        with patch("src.data_sync.sync_lock.SyncLock", return_value=lock), \
             patch("src.scheduler.tasks.business_redis", lambda **kw: r), \
             patch("src.task_manager.create_task"), \
             patch("src.task_manager.complete_task"), \
             patch("src.task_manager.update_heartbeat"), \
             patch("src.data_sync.engine.sync_symbol", side_effect=_sync):
            batch_repair_symbols.push_request(id="t1")
            try:
                out = batch_repair_symbols.run("astock_daily", ["A", "B", "C"])
            finally:
                batch_repair_symbols.pop_request()
        assert calls == ["A", "B", "C"], "全部标的串行补完（无 50 上限）"
        assert out["status"] == "success" and out["done"] == 3


class TestReentryCoverage:
    def test_pool_guard_checks_both_real_lock_keys(self):
        """pool 守卫键必须匹配真实锁（pool_data / pool_data_exec），否则防重入零生效。"""
        from src.web_api.routes.sync import _guard_sync_reentry
        from src.web_api.errors import ApiError
        for key in ("sync:lock:pool_data", "sync:lock:pool_data_exec"):
            r = _FakeRedis(locks={key})
            with patch("src.web_api.routes.sync.redis_client", lambda: r):
                with pytest.raises(ApiError):
                    _guard_sync_reentry(["sync:lock:pool_data", "sync:lock:pool_data_exec"], "pool")

    def test_409_i18n_exists_in_all_locales(self):
        """409 码三语词条齐全（否则 en/繁中界面显示简体中文）。"""
        import pathlib
        p = pathlib.Path(__file__).resolve().parents[2] / "web" / "src" / "locales" / "index.js"
        text = p.read_text()
        assert text.count("SYNC_ALREADY_RUNNING") == 3

    def test_sync_all_task_holds_sid_lock(self):
        """全量任务持 SyncLock(sid)——与批量互斥（审稿 P0：两任务并发写同表）。"""
        import inspect
        from src.scheduler import tasks
        src = inspect.getsource(tasks.sync_all_symbols)
        assert "SyncLock(sync_id)" in src, "全量任务必须持 sid 锁防与批量并发"
