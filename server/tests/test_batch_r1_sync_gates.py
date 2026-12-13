"""批 R1（2026-10-11 健壮性测试修复）：sync 入口闸 + audit_log 防 NUL。

来源：六阶段黑盒测试两个发现——
- %00 路径参数经 audit_log 落 PG → psycopg.DataError → 500（Internal Server Error）；
- backfill_from=abc 静默成功（脏值落 start 列）。

修：① audit_log fail-soft + NUL→␀（审计是旁路，永不炸业务）；
② trigger/symbol/backfill/delete 四端点 sid 白名单正则 + 日期 YYYYMMDD 校验（4xx）。
"""
from contextlib import contextmanager
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient


def _client():
    from src.web_api.main import app
    return TestClient(app, raise_server_exceptions=False)


_AUTH = {"Authorization": "Bearer t"}


def _perm_ok():
    """绕认证（仓内惯例＝test_route_auth_gate.py 同款：patch verify_jwt +
    load_effective_permissions——路由在注册时已绑定 require_perm 闭包，patch 工厂无效）。"""
    from contextlib import ExitStack
    return ExitStack(), patch("src.web_api.auth.verify_jwt",
                              return_value={"sub": 1, "username": "admin", "role": "admin", "db_role": "admin"}), \
        patch("src.web_api.auth.load_effective_permissions",
              return_value=({"data_sync", "read"}, set()))


@contextmanager
def _authed():
    with patch("src.web_api.auth.verify_jwt",
               return_value={"sub": 1, "username": "admin", "role": "admin", "db_role": "admin"}), \
         patch("src.web_api.auth.load_effective_permissions",
               return_value=({"data_sync", "read"}, set())):
        yield


class TestSidGate:
    """重构后校验闸下沉 M0.submit_job._validate（层3，返回 SubmitResult）。"""
    def test_bad_sid_4xx(self):
        from src.scheduler.submit import _validate
        for bad in ("nonexistent xyz", "x'; drop", "%00", "UPPER", "a" * 65):
            r = _validate({"sid": bad, "temporal": "increment"})
            assert not r.ok and r.error_code == "SYNC_SID_INVALID", (bad, r)

    def test_good_sid_passes_gate(self):
        from src.scheduler.submit import _validate
        with patch("src.scheduler.submit.get_conn") as mc:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
            r = _validate({"sid": "st_list_sync", "temporal": "increment"})
        assert r.ok, r


class TestBackfillGate:
    def test_bad_date_4xx(self):
        from src.scheduler.submit import _validate
        with patch("src.scheduler.submit.get_conn") as mc:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
            for bad in ("abc", "20261345", "2099-01-01x"):
                r = _validate({"sid": "st_list_sync", "temporal": "history",
                               "target": {"window": {"from": bad}}})
                assert not r.ok and r.error_code == "SYNC_TARGET_INVALID", (bad, r)

    def test_valid_date_passes(self):
        from src.scheduler.submit import _validate
        with patch("src.scheduler.submit.get_conn") as mc, \
             patch("src.scheduler.submit.check_retention") as cr:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
            cr.return_value = MagicMock(ok=True)
            r = _validate({"sid": "st_list_sync", "temporal": "history",
                           "target": {"window": {"from": "20260101"}}})
        assert r.ok, r

    def test_backfill_symbol_dates_validated(self):
        from src.scheduler.submit import _validate
        with patch("src.scheduler.submit.get_conn") as mc:
            mc.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (1,)
            r = _validate({"sid": "st_list_sync", "temporal": "increment",
                           "scope": "symbol", "target": {"symbol": "000001.XSHE"}})
        assert r.ok, r   # 单标的用 auto 自找缺口，不需要日期

class TestAuditNul:
    def test_audit_log_nul_sanitized(self):
        """NUL→␀ 后可写（不炸 psycopg）；DB 故障 fail-soft 放行。"""
        from src.data_platform.audit import audit_log, _no_nul
        assert _no_nul("ab\x00cd") == "ab␀cd"
        with patch("src.data_platform.db.get_conn") as mg:
            mg.return_value.__enter__.return_value.execute.side_effect = RuntimeError("db down")
            audit_log("u", "a", "t")   # 不 raise = fail-soft 生效

    def test_audit_log_normal_write(self):
        from src.data_platform.audit import audit_log
        with patch("src.data_platform.db.get_conn") as mg:
            conn = mg.return_value.__enter__.return_value
            audit_log("u\x00", "act", "tgt")
            sql_args = conn.execute.call_args[0][1]
            assert "␀" in sql_args[0] and "\x00" not in sql_args[0]
