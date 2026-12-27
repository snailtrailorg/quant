"""批245：关键任务运行日志——成功/失败都落 system_log（module=task_run）。

复用既有真源（批25 `log_sink` → `system_log`，`/api/log` 与「运行日志」页 module 筛选天然可查），
不另建表/不另造 API。通过 Celery `task_prerun`/`task_postrun` 信号统一覆盖声明的任务，
避免在每个任务里散落 try/except 日志补丁。

设计纪律：
- 声明驱动：`LOGGED_TASKS` 为唯一任务清单，新增仅扩集合、零逻辑改动。
- 失败语义显式：异常一律 ERROR 带异常类型与摘要；任务返回 `state='update-failed'` 等
  fail-soft 语义失败由任务自身补 ERROR（见 `grype_db_update`），不被 `[success]` 掩盖。
- fail-soft：日志设施自身异常绝不阻断任务执行；`log_sink` 异步批量落库失败丢批次不拖死主服务。
"""
from __future__ import annotations

import logging
import time

from celery.signals import task_postrun, task_prerun

# 唯一真源：易失败、需运维追溯的定时任务（按 Celery 全名声明）
LOGGED_TASKS = frozenset({
    "src.scheduler.tasks.grype_db_update",
    "src.scheduler.tasks.security_scan",
    "src.scheduler.tasks.dep_audit",
})

_MODULE = "task_run"
_START_ATTR = "_quant_run_log_start"
_logger = logging.getLogger(_MODULE)
_installed = False


def _task_name(sender) -> str:
    return getattr(sender, "name", "") or ""


def format_start(name: str, task_id: str) -> str:
    return f"[RUN][start] task={name} id={task_id}"


def _semantic_error(name: str, result) -> str | None:
    """fail-soft 返回值语义失败判定（声明式，不抛异常但绝不能记 success）。"""
    if not isinstance(result, dict):
        return None
    if name == "src.scheduler.tasks.grype_db_update":
        st = result.get("state")
        if st and st != "updated":
            return f"state={st} error={result.get('error') or ''}"
    elif name in ("src.scheduler.tasks.security_scan", "src.scheduler.tasks.dep_audit"):
        if result.get("status") == "degraded":
            return f"status=degraded zones={result.get('degraded_zones') or ''}"
    return None


def _one_line(value, limit: int = 400) -> str:
    return " ".join(str(value).split())[:limit]


def format_outcome(name: str, task_id: str, state: str,
                   duration_ms: int, result=None, exc=None) -> tuple[str, int]:
    """返回 (日志行, 级别)；异常/语义失败 ERROR、锁忙与其余 WARN、成功 INFO。"""
    base = f"[RUN][{state}] task={name} id={task_id} duration_ms={duration_ms}"
    if exc is not None:
        err = f"{type(exc).__name__}: {exc}"
        return f"{base} error={_one_line(err, 600)}", logging.ERROR
    sem = _semantic_error(name, result)
    if sem:
        return f"{base} error={_one_line(sem, 600)} result={_one_line(result)}", logging.ERROR
    if state in ("failure", "error"):
        return f"{base} error={_one_line(state, 40)} result={_one_line(result)}", logging.ERROR
    if state == "success":
        if isinstance(result, dict) and result.get("status") == "busy":
            return f"{base} result={_one_line(result)}", logging.WARNING
        return f"{base} result={_one_line(result)}", logging.INFO
    return f"{base} state={_one_line(state, 40)} result={_one_line(result)}", logging.WARNING


def _on_prerun(sender=None, task_id=None, **_kw):
    try:
        if _task_name(sender) not in LOGGED_TASKS:
            return
        req = getattr(sender, "request", None)
        if req is not None:
            setattr(req, _START_ATTR, time.monotonic())
        _logger.info(format_start(_task_name(sender), str(task_id or "")))
    except Exception:
        pass   # 日志设施不阻断任务


def _on_postrun(sender=None, task_id=None, state=None, retval=None, einfo=None, **_kw):
    try:
        name = _task_name(sender)
        if name not in LOGGED_TASKS:
            return
        req = getattr(sender, "request", None)
        started = getattr(req, _START_ATTR, None) if req is not None else None
        duration_ms = int((time.monotonic() - started) * 1000) if started else -1
        exc = getattr(einfo, "exception", None) if einfo is not None else None
        if state == "FAILURE" or exc is not None or _semantic_error(name, retval):
            status = "failure"
        elif state == "SUCCESS":
            status = "busy" if isinstance(retval, dict) and retval.get("status") == "busy" else "success"
        else:
            status = str(state or "unknown").lower()
        msg, level = format_outcome(name, str(task_id or ""), status,
                                    duration_ms, retval, exc)
        _logger.log(level, msg)
    except Exception:
        pass   # 日志设施不阻断任务


def install() -> None:
    """幂等装配信号（scheduler/app.py 导入期调用一次）。"""
    global _installed
    if _installed:
        return
    task_prerun.connect(_on_prerun)
    task_postrun.connect(_on_postrun)
    _installed = True
