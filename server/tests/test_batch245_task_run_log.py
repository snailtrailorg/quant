"""批245：关键任务运行日志（成功/失败/语义失败双落痕，复用 system_log module=task_run）。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from celery.signals import task_postrun, task_prerun


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.rows: list[tuple[int, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.rows.append((record.levelno, record.name, record.getMessage()))


def _capture():
    lg = logging.getLogger("task_run")
    h = _Capture()
    old_level = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    return lg, h, old_level


def _release(lg, h, old_level):
    lg.removeHandler(h)
    lg.setLevel(old_level)


class _Dummy:
    def __init__(self, name: str):
        self.name = name
        self.request = SimpleNamespace()


class TestRunLogDeclaration:
    def test_covers_failure_prone_security_tasks(self):
        from src.scheduler import run_log
        assert run_log.LOGGED_TASKS == frozenset({
            "src.scheduler.tasks.grype_db_update",
            "src.scheduler.tasks.security_scan",
            "src.scheduler.tasks.dep_audit",
        })

    def test_app_installs_signals_once(self):
        import src.scheduler.app  # noqa: F401 —— 导入即装配
        from src.scheduler import run_log
        assert run_log._installed is True
        before = len(task_prerun.receivers)
        run_log.install()
        assert len(task_prerun.receivers) == before


class TestRunLogFormat:
    def test_start_and_success_failure_lines(self):
        from src.scheduler import run_log
        assert run_log.format_start("t", "u1") == "[RUN][start] task=t id=u1"
        msg, lv = run_log.format_outcome("t", "u1", "success", 42, {"ok": 1})
        assert lv == logging.INFO and "[RUN][success]" in msg and "duration_ms=42" in msg
        msg, lv = run_log.format_outcome("t", "u1", "failure", 7,
                                         None, RuntimeError("column missing\nline2"))
        assert lv == logging.ERROR and "[RUN][failure]" in msg and "RuntimeError: column missing line2" in msg
        msg, lv = run_log.format_outcome("t", "u1", "retry", 3, None)
        assert lv == logging.WARNING and "[RUN][retry]" in msg


class TestRunLogSignals:
    def _send(self, name: str, task_id: str, state: str, retval=None, einfo=None):
        sender = _Dummy(name)
        task_prerun.send(sender=sender, task_id=task_id)
        task_postrun.send(sender=sender, task_id=task_id, state=state,
                          retval=retval, einfo=einfo)

    def test_start_and_both_outcomes_logged_only_for_declared(self):
        from src.scheduler import run_log
        run_log.install()
        lg, h, old = _capture()
        try:
            g = "src.scheduler.tasks.grype_db_update"
            self._send(g, "u-ok", "SUCCESS", {"state": "updated"})
            self._send(g, "u-fail", "FAILURE", None, SimpleNamespace(exception=RuntimeError("db down")))
            self._send("src.scheduler.tasks.strategy_schedule_scan", "u-other", "SUCCESS", {})

            texts = [m for _, _, m in h.rows]
            assert sum("[RUN][start]" in m for m in texts) == 2
            assert any(lv == logging.INFO and "[RUN][success]" in m and "u-ok" in m
                       for lv, _, m in h.rows)
            assert any(lv == logging.ERROR and "[RUN][failure]" in m and "RuntimeError: db down" in m
                       for lv, _, m in h.rows)
            assert not any("u-other" in m for m in texts)
        finally:
            _release(lg, h, old)

    def test_fail_soft_semantic_failures_and_busy(self):
        """返回值语义失败不抛异常也必须 ERROR，锁忙不得记 success。"""
        from src.scheduler import run_log
        run_log.install()
        lg, h, old = _capture()
        try:
            g = "src.scheduler.tasks.grype_db_update"
            s = "src.scheduler.tasks.security_scan"
            self._send(g, "u-db", "SUCCESS", {"state": "update-failed", "error": "rc=1"})
            self._send(s, "u-deg", "SUCCESS", {"status": "degraded", "degraded_zones": ["vulns"]})
            self._send(s, "u-busy", "SUCCESS", {"status": "busy"})
            self._send(s, "u-noeinfo", "FAILURE", None)

            assert any(lv == logging.ERROR and "u-db" in m and "state=update-failed" in m
                       for lv, _, m in h.rows)
            assert any(lv == logging.ERROR and "u-deg" in m and "status=degraded" in m
                       for lv, _, m in h.rows)
            assert any(lv == logging.WARNING and "[RUN][busy]" in m and "u-busy" in m
                       for lv, _, m in h.rows)
            assert any(lv == logging.ERROR and "[RUN][failure]" in m and "u-noeinfo" in m
                       for lv, _, m in h.rows)
        finally:
            _release(lg, h, old)

    def test_log_sink_module_routing(self):
        """日志器名=task_run ⇒ system_log.module=task_run（/api/log 模块筛直接可查）。"""
        from src.scheduler import run_log
        run_log.install()
        lg, h, old = _capture()
        try:
            sender = _Dummy("src.scheduler.tasks.security_scan")
            task_prerun.send(sender=sender, task_id="u-mod")
            assert h.rows and all(mod == "task_run" for _, mod, _ in h.rows)
            assert "[RUN][start]" in h.rows[0][2]
        finally:
            _release(lg, h, old)
