"""双盲审 P0/P1 回归：_CODE_STATUS 未定义→拒绝提交 500、重入守卫 bytes 比较失效、
服务端 sid 解析（禁前端后缀猜）、progress stale 判活锁键、单标的 history 走 backfill_symbol。"""
from unittest.mock import MagicMock, patch

import pytest


class _FakeRedis:
    def __init__(self, decode=True):
        self.data = {}
        self.decode = decode
    def _k(self, k):
        return k.encode() if self.decode and isinstance(k, str) else k
    def _v(self, v):
        return str(v).encode() if self.decode and isinstance(v, str) else v
    def exists(self, key):
        return 1 if any(self._k(key) == k for k in self.data) else 0
    def hgetall(self, key):
        out = {}
        for k, v in self.data.get(key, {}).items():
            dk = k.decode() if isinstance(k, bytes) else k
            dv = v.decode() if isinstance(v, bytes) else v
            out[dk] = dv
        return out
    def hset(self, key, mapping=None, **kw):
        self.data.setdefault(key, {}).update(
            {self._k(k): self._v(v) for k, v in (mapping or {}).items()})
    def get(self, key):
        v = self.data.get(key)
        return v.encode() if isinstance(v, str) else v
    def set(self, key, v, ex=None):
        self.data[key] = self._v(v)
    def expire(self, key, ttl):
        pass
    def hget(self, key, field):
        d = self.data.get(key, {})
        return d.get(self._k(field), d.get(field))


class TestSubmitErrorCode:
    """双盲审 A-P0：_CODE_STATUS 原未定义，任何拒绝提交都 NameError→500。"""
    def test_rejected_submit_raises_coded_apierror_not_nameerror(self):
        from src.web_api.errors import ApiError
        from src.web_api.routes.sync import submit_job_api
        from src.scheduler.submit import SubmitResult
        with patch("src.scheduler.submit.submit_job",
                   return_value=SubmitResult(False, error_code="SYNC_ALREADY_RUNNING",
                                             detail="running")):
            with pytest.raises(ApiError) as e:
                submit_job_api({"sid": "astock_daily"})
        assert e.value.status_code == 409
        assert e.value.code == "SYNC_ALREADY_RUNNING"

    def test_unknown_code_defaults_400(self):
        from src.web_api.errors import ApiError
        from src.web_api.routes.sync import submit_job_api
        from src.scheduler.submit import SubmitResult
        with patch("src.scheduler.submit.submit_job",
                   return_value=SubmitResult(False, error_code="SYNC_NEW_CODE", detail="x")):
            with pytest.raises(ApiError) as e:
                submit_job_api({"sid": "astock_daily"})
        assert e.value.status_code == 400


class TestReentryGuardDecode:
    """双盲审 A-P1：redis_client decode_responses=True，bytes 比较恒 False→重入守卫失效。"""
    def test_running_progress_blocks_resubmit(self):
        from src.web_api.errors import ApiError
        from src.web_api.routes.sync import _guard_sync_reentry
        r = _FakeRedis(decode=True)
        # progress key = lock key 的 sync:lock:→sync:type: 替换
        r.hset("sync:type:adj-factor", {"status": "running"})
        with patch("src.web_api.routes.sync.redis_client", lambda: r):
            with pytest.raises(ApiError) as e:
                _guard_sync_reentry("sync:lock:adj-factor", "复权因子")
        assert e.value.status_code == 409


class TestServerSideSid:
    """双盲审 P0：DataIntegrity 前端按后缀猜 sid 把 convertible/fund 误投 astock_daily。"""
    def test_convertible_resolves_cb_daily(self):
        from src.data_platform.integrity_snapshot import sid_for_integrity_row
        with patch("src.data_platform.db.get_conn") as mc:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = ("convertible",)
            assert sid_for_integrity_row("123456.XSHG", "1D") == "cb_daily"

    def test_fund_resolves_listed_fund_daily(self):
        from src.data_platform.integrity_snapshot import sid_for_integrity_row
        with patch("src.data_platform.db.get_conn") as mc:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = ("listed_fund",)
            assert sid_for_integrity_row("510300.XSHG", "1D") == "listed_fund_daily"

    def test_minute_astock(self):
        from src.data_platform.integrity_snapshot import sid_for_integrity_row
        assert sid_for_integrity_row("600000.XSHG", "1min") == "astock_minute"
        assert sid_for_integrity_row("600000.XSHG", "5min") == "astock_minute_5min"

    def test_submit_auto_resolves_sid(self):
        """submit_job 收到 sid='auto' 时按服务端真源解析后入库校验。"""
        from src.scheduler.submit import submit_job
        r = _FakeRedis()
        with patch("src.scheduler.submit.business_redis", lambda **kw: r), \
             patch("src.scheduler.submit.get_conn") as mc, \
             patch("src.scheduler.tasks.repair_sync_task") as rt, \
             patch("src.data_platform.integrity_snapshot.sid_for_integrity_row",
                   return_value="cb_daily"):
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
            rt.apply_async.return_value = MagicMock(id="job-x")
            out = submit_job({"sid": "auto", "temporal": "increment", "scope": "symbol",
                              "decision": "explicit",
                              "target": {"symbol": "123456.XSHG", "freq": "1D"}})
        assert out.ok and out.job_id == "job-x"
        assert rt.apply_async.call_args.kwargs["args"][0] == "cb_daily"
        # lock_key 持久化供 progress 判活（symbol scope）
        assert r.hgetall("sync:job:job-x").get("lock_key") == "sync:lock:symbol:cb_daily:123456.XSHG"


class TestMinuteRebuildGate:
    def test_15min_rebuild_rejected(self):
        from src.scheduler.submit import _validate
        with patch("src.scheduler.submit.get_conn") as mc:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
            r = _validate({"sid": "binance_perp_15min", "temporal": "rebuild"})
        assert not r.ok and r.error_code == "SYNC_TEMPORAL_UNSUPPORTED"


class TestRatePolicyIdentity:
    """E2E 发现的 P0：data_source 主键=code（迁移0192），旧查询 id 列不存在→500。"""
    def test_load_uses_code_not_id(self):
        from src.data_platform.sync_constraints import load_source_params
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = ({"rate_limits": {"daily": 0.5}},)
        import contextlib
        cm = contextlib.nullcontext(conn)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            out = load_source_params("ds-tushare")
        sql = conn.execute.call_args.args[0]
        assert "WHERE code=" in sql and "WHERE id=" not in sql, sql
        assert conn.execute.call_args.args[1] == ("ds-tushare",)
        assert out == {"rate_limits": {"daily": 0.5}}

    def test_merge_uses_code_not_id(self):
        from src.data_platform.sync_constraints import merge_source_params
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = ({},)
        import contextlib
        cm = contextlib.nullcontext(conn)
        with patch("src.data_platform.sync_constraints.get_conn", lambda: cm):
            merge_source_params("ds-tushare", {"pacer": {"min_interval": 0.5}})
        update_sql = conn.execute.call_args[0][0]
        assert "WHERE code=" in update_sql and "WHERE id=" not in update_sql, update_sql
