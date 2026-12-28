"""后台任务管理（PT1 平台化核心）：统一 tasks/task_logs 表 + CRUD + 卡死检测。

所有异步任务（回测/同步/AI/策略）纳入统一 tasks 表：
- create_task / update_heartbeat / complete_task / log_task
- detect_stuck：last_heartbeat 超时 + running -> stuck
- list_tasks / get_task / terminate / force_delete

复用 SyncLock 心跳理念（数据同步已有），推广到所有任务。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from src.data_platform.db import get_conn

logger = logging.getLogger("task_manager")

# 批250：批量删除硬上限与 Asia/Shanghai 显式时区（禁无界清空、禁隐式本机时区）
MAX_BATCH_DELETE = 500
_CST = timezone(timedelta(hours=8))
# 任务状态枚举唯一真源（与 docs/architecture/模块契约/task_manager.md §六 逐值相等）
TASK_STATUSES = ("running", "paused", "completed", "failed", "terminated", "stuck")
_ACTIVE_STATUSES = ("running", "stuck")


class BatchDeleteError(ValueError):
    """批量删除范围非法（fail-closed；web_api 映射为带 code 的 ApiError）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def create_task(task_id: str, name: str, task_type: str, trigger_type: str,
                trigger_user: str, params: dict | None = None) -> None:
    """创建任务（status='running'，last_heartbeat=now）。"""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO tasks (id, name, type, trigger_type, trigger_user, status, "
            "progress, params, last_heartbeat, start_time, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,'running',%s,%s,now(),now(),now(),now()) "
            "ON CONFLICT (id) DO UPDATE SET status='running', last_heartbeat=now(), updated_at=now()",
            (task_id, name, task_type, trigger_type, trigger_user,
             json.dumps({"current": 0, "total": 0, "pct": 0, "step": ""}),
             json.dumps(params or {})))
        conn.commit()


def update_heartbeat(task_id: str, progress: dict | None = None) -> None:
    """更新心跳（progress 可选：{current, total, pct, step}）。"""
    with get_conn() as conn:
        if progress:
            conn.execute(
                "UPDATE tasks SET last_heartbeat=now(), progress=%s, updated_at=now() WHERE id=%s",
                (json.dumps(progress), task_id))
        else:
            conn.execute(
                "UPDATE tasks SET last_heartbeat=now(), updated_at=now() WHERE id=%s", (task_id,))
        conn.commit()


def complete_task(task_id: str, status: str = "completed", error: str | None = None) -> None:
    """完成任务（completed/failed/terminated）。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET status=%s, end_time=now(), error_message=%s, updated_at=now() WHERE id=%s",
            (status, error, task_id))
        conn.commit()


def log_task(task_id: str, level: str, message: str, step_name: str | None = None,
             sql_or_api: str | None = None) -> None:
    """写任务日志（故障定位：step/sql_or_api/resource）。"""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO task_logs (task_id, level, message, step_name, sql_or_api) "
            "VALUES (%s,%s,%s,%s,%s)",
            (task_id, level, message, step_name, sql_or_api))
        conn.commit()
    # 批25：双写 system_log（数据同步任务 step 过程上运行日志页——方案 §2.5 可感知取舍补齐）
    from src.data_platform.log_sink import event
    event(level, f"task:{task_id}"[:60], f"{step_name or ''} {message}".strip())


def list_tasks(status: str | None = None, limit: int = 100) -> list[dict]:
    """列任务（status 可单值或逗号分隔多值如 "running,pending"；空/缺省=不过滤）。
    批23：多值走 ANY（TaskManager 行筛选多选后端过滤，防稀疏状态被 LIMIT 挤出窗口）。"""
    statuses = [s.strip() for s in status.split(",") if s.strip()] if status else []
    with get_conn() as conn:
        if statuses:
            cur = conn.execute(
                "SELECT id, name, type, trigger_type, trigger_user, status, progress, "
                "last_heartbeat, error_message, start_time, end_time "
                "FROM tasks WHERE status = ANY(%s) ORDER BY updated_at DESC LIMIT %s", (statuses, limit))
        else:
            cur = conn.execute(
                "SELECT id, name, type, trigger_type, trigger_user, status, progress, "
                "last_heartbeat, error_message, start_time, end_time "
                "FROM tasks ORDER BY updated_at DESC LIMIT %s", (limit,))
        rows = cur.fetchall()
    return [{"id": r[0], "name": r[1], "type": r[2], "trigger_type": r[3], "trigger_user": r[4],
             "status": r[5], "progress": json.loads(r[6]) if r[6] else {},
             "last_heartbeat": str(r[7]) if r[7] else None, "error_message": r[8],
             "start_time": str(r[9]) if r[9] else None, "end_time": str(r[10]) if r[10] else None}
            for r in rows]


def get_task(task_id: str) -> dict | None:
    """任务详情 + 最近日志。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, name, type, trigger_type, trigger_user, status, progress, params, "
            "last_heartbeat, error_message, start_time, end_time FROM tasks WHERE id=%s", (task_id,))
        r = cur.fetchone()
        if not r:
            return None
        cur = conn.execute(
            "SELECT level, message, step_name, sql_or_api, created_at FROM task_logs "
            "WHERE task_id=%s ORDER BY created_at DESC LIMIT 50", (task_id,))
        logs = [{"level": row[0], "message": row[1], "step_name": row[2], "sql_or_api": row[3],
                 "created_at": str(row[4]) if row[4] else None} for row in cur.fetchall()]
    return {"id": r[0], "name": r[1], "type": r[2], "trigger_type": r[3], "trigger_user": r[4],
            "status": r[5], "progress": json.loads(r[6]) if r[6] else {}, "params": json.loads(r[7]) if r[7] else {},
            "last_heartbeat": str(r[8]) if r[8] else None, "error_message": r[9],
            "start_time": str(r[10]) if r[10] else None, "end_time": str(r[11]) if r[11] else None,
            "logs": logs}


def terminate_task(task_id: str) -> None:
    """终止任务（status='terminated'）。实际进程 kill 由调用方（有 pid 时）。"""
    with get_conn() as conn:
        conn.execute("UPDATE tasks SET status='terminated', end_time=now(), updated_at=now() WHERE id=%s", (task_id,))
        conn.commit()


def force_delete_task(task_id: str) -> None:
    """强制删除（卡死时清理，删 tasks + task_logs）。"""
    with get_conn() as conn:
        conn.execute("DELETE FROM task_logs WHERE task_id=%s", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id=%s", (task_id,))
        conn.commit()


def _parse_time_bound(value: str | None, label: str, *, end_of_day: bool = False) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    s = str(value).strip()
    try:
        if len(s) == 10:
            dt = datetime.strptime(s, "%Y-%m-%d")
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
        else:
            dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError as e:
        raise BatchDeleteError("BATCH_DELETE_INVALID",
                               f"{label} 格式非法（须 YYYY-MM-DD HH:MM:SS 或 YYYY-MM-DD）") from e
    return dt.replace(tzinfo=_CST).isoformat()


def _validate_str_list(value, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set)):
        raise BatchDeleteError("BATCH_DELETE_INVALID", f"{label}参数须为列表")
    if any(not isinstance(x, str) for x in value):
        raise BatchDeleteError("BATCH_DELETE_INVALID", f"{label}参数须为字符串列表")
    return sorted({x.strip() for x in value if x.strip()})


def normalize_batch_delete_criteria(types=None, statuses=None,
                                    created_from=None, created_to=None) -> dict:
    """批量删除条件归一化（三条件 AND；空范围/倒置/未知枚举 fail-closed；时间显式 +08:00）。"""
    type_list = _validate_str_list(types, "任务类别")
    status_list = _validate_str_list(statuses, "任务状态")
    unknown = set(status_list) - set(TASK_STATUSES)
    if unknown:
        raise BatchDeleteError("BATCH_DELETE_INVALID",
                               f"未知任务状态：{', '.join(sorted(unknown))}")
    _from = _parse_time_bound(created_from, "开始时间")
    _to = _parse_time_bound(created_to, "结束时间", end_of_day=True)
    if not type_list and not status_list and not _from and not _to:
        raise BatchDeleteError("BATCH_DELETE_INVALID", "至少指定任务类别、任务状态或时间段")
    if _from and _to and _from > _to:
        raise BatchDeleteError("BATCH_DELETE_INVALID", "开始时间不得晚于结束时间")
    return {"types": type_list, "statuses": status_list,
            "created_from": _from, "created_to": _to}


def build_batch_delete_filter(criteria: dict) -> tuple[str, list]:
    """谓词唯一真源：三条件 AND + 仅白名单字段 + 参数化 %s，preview 与执行共用。"""
    clauses, params = [], []
    if criteria["types"]:
        clauses.append("type = ANY(%s)")
        params.append(criteria["types"])
    if criteria["statuses"]:
        clauses.append("status = ANY(%s)")
        params.append(criteria["statuses"])
    if criteria["created_from"]:
        clauses.append("created_at >= %s::timestamptz")
        params.append(criteria["created_from"])
    if criteria["created_to"]:
        clauses.append("created_at <= %s::timestamptz")
        params.append(criteria["created_to"])
    if not clauses:
        raise BatchDeleteError("BATCH_DELETE_INVALID", "批量删除条件为空——拒绝全表删除")
    return " AND ".join(clauses), params


def list_task_types() -> list[str]:
    """现存类别投影（唯一真源=tasks.type；前端下拉选项由此派生）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT DISTINCT type FROM tasks WHERE type IS NOT NULL ORDER BY 1")
        return [str(r[0]) for r in cur.fetchall() if str(r[0]).strip()]


def _active_predicate(*, negate: bool = False) -> tuple[str, list]:
    """活跃态谓词唯一真源=_ACTIVE_STATUSES（preview/锁行/两条 DELETE 共用）。"""
    placeholders = ", ".join(["%s"] * len(_ACTIVE_STATUSES))
    return f"status {'NOT IN' if negate else 'IN'} ({placeholders})", list(_ACTIVE_STATUSES)


def _count_on_conn(conn, where: str, params: list) -> tuple[int, int]:
    active_sql, active_params = _active_predicate()
    cur = conn.execute(
        f"SELECT count(*), count(*) FILTER (WHERE {active_sql}) FROM tasks WHERE {where}",
        active_params + params)
    matched, active = cur.fetchone()
    return int(matched), int(active)


def _preview_on_conn(conn, where: str, params: list, criteria: dict) -> dict:
    matched, active = _count_on_conn(conn, where, params)
    deletable = matched - active
    return {"matched": matched, "running": active, "deletable": deletable,
            "over_limit": deletable > MAX_BATCH_DELETE, "limit": MAX_BATCH_DELETE,
            "criteria": criteria}


def batch_delete_tasks(types=None, statuses=None, created_from=None, created_to=None,
                       *, dry_run: bool = False) -> dict:
    """按类别/状态/时间段（AND）批量删除（preview 与执行共用谓词；运行态与超上限 fail-closed）。

    - 运行/卡死任务禁止批量删除：须先走 terminate_task_api（含回测 run 收口与日志）。
    - 同事务先 FOR UPDATE 锁住命中行，再查计数、删 task_logs、删 tasks；
      断言 deleted == deletable，否则抛错回滚，杜绝并发状态变化引发的静默漏删/日志孤儿。
    """
    criteria = normalize_batch_delete_criteria(types, statuses, created_from, created_to)
    where, params = build_batch_delete_filter(criteria)
    with get_conn() as conn:
        if dry_run:
            return _preview_on_conn(conn, where, params, criteria)
        conn.execute(f"SELECT id FROM tasks WHERE {where} FOR UPDATE", params)
        matched, active = _count_on_conn(conn, where, params)
        if active > 0:
            raise BatchDeleteError(
                "BATCH_DELETE_RUNNING_TASKS",
                f"范围内含 {active} 个运行中/卡死任务，请先终止后再批量删除")
        deletable = matched - active
        if deletable > MAX_BATCH_DELETE:
            raise BatchDeleteError(
                "BATCH_DELETE_INVALID",
                f"命中 {deletable} 条超过单次上限 {MAX_BATCH_DELETE}，请缩小类别或时间段")
        active_guard, active_params = _active_predicate(negate=True)
        conn.execute(f"DELETE FROM task_logs WHERE task_id IN "
                     f"(SELECT id FROM tasks WHERE {where} AND {active_guard})",
                     params + active_params)
        cur = conn.execute(f"DELETE FROM tasks WHERE {where} AND {active_guard}",
                           params + active_params)
        deleted = int(cur.rowcount)
        if deleted != deletable:
            raise BatchDeleteError(
                "BATCH_DELETE_INVALID",
                f"并发状态变化：预期删除 {deletable}，实际 {deleted}，本次事务回滚")
        conn.commit()
    return {"deleted": deleted, "matched": matched, "criteria": criteria}


def detect_stuck(timeout_s: int = 300) -> int:
    """卡死检测：last_heartbeat 超时 + running -> stuck。返回标记数。"""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status='stuck' WHERE status='running' "
            "AND last_heartbeat < now() - (%s || ' seconds')::interval RETURNING id", (str(timeout_s),))
        stuck_ids = [r[0] for r in cur.fetchall()]
        conn.commit()
    if stuck_ids:
        logger.warning(f"卡死检测标记 {len(stuck_ids)} 个任务: {stuck_ids}")
    return len(stuck_ids)

def notify_on_failure(title: str, body: str, provider: str = "wechat_work") -> None:
    """任务失败通知（PT7 跨层联动）→ 通知中心（站内铃铛；warn 级不外推，按 2026-08-14 推送规则）。"""
    try:
        from src.alert_notify import notify
        notify("warn", "task", title, body, code="task.failed")
    except Exception as e:
        logger.warning(f"告警发送失败: {e}")
