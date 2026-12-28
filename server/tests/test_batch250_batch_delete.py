"""批250/251：后台任务按类别/状态/时间段（AND）批量删除（谓词单源、运行态 fail-closed、上限、关联日志同删）。

反向注入自证：_source_ok 为纯校验谓词，改坏任一真判据副本必判红。
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TM_SRC = ROOT / "src" / "task_manager.py"
MGMT_SRC = ROOT / "src" / "web_api" / "routes" / "mgmt.py"


def _source_ok(tm_txt: str, mgmt_txt: str) -> bool:
    assert "\nMAX_BATCH_DELETE = 500\n" in tm_txt
    assert 'BatchDeleteError("BATCH_DELETE_INVALID"' in tm_txt
    assert '"BATCH_DELETE_RUNNING_TASKS"' in tm_txt
    assert 'TASK_STATUSES = ("running", "paused", "completed", "failed", "terminated", "stuck")' in tm_txt
    assert '_ACTIVE_STATUSES = ("running", "stuck")' in tm_txt
    assert "status = ANY(%s)" in tm_txt
    assert "def _active_predicate(" in tm_txt
    assert "status IN ('running','stuck')" not in tm_txt
    assert "FOR UPDATE" in tm_txt
    assert "if deleted != deletable:" in tm_txt
    assert "def build_batch_delete_filter(criteria: dict)" in tm_txt
    assert "DELETE FROM task_logs WHERE task_id IN" in tm_txt
    assert '@router.post("/api/tasks/batch-delete")' in mgmt_txt
    assert 'Depends(require_perm("system_config"))' in mgmt_txt
    assert '"statuses": list(TASK_STATUSES)' in mgmt_txt
    return True


class _Cur:
    def __init__(self, rows, rowcount=0):
        self._rows = rows
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Conn:
    """内存 SQL 桩：按真实谓词形状过滤，验证 SELECT 计数与两表 DELETE 同谓词。"""

    def __init__(self, tasks, logs):
        self.tasks = tasks
        self.logs = logs
        self.sqls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        pass

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.sqls.append((s, params or []))
        if s.startswith("SELECT id FROM tasks") and s.endswith("FOR UPDATE"):
            return _Cur([(t["id"],) for t in self.tasks if _match_row(s, params or [], t)])
        if s.startswith("SELECT count(*)"):
            matched = [t for t in self.tasks if _match_row(s, params or [], t)]
            return _Cur([(len(matched), sum(1 for t in matched if t["status"] in ("running", "stuck")))])
        if s.startswith("SELECT DISTINCT type"):
            return _Cur(sorted({(t["type"],) for t in self.tasks if t["type"]}))
        if s.startswith("DELETE FROM task_logs"):
            ids = {t["id"] for t in self.tasks if _match_row(s, params or [], t)}
            self.logs[:] = [l for l in self.logs if l["task_id"] not in ids]
            return _Cur([])
        if s.startswith("DELETE FROM tasks"):
            keep = [t for t in self.tasks if not _match_row(s, params or [], t)]
            deleted = len(self.tasks) - len(keep)
            self.tasks[:] = keep
            return _Cur([], rowcount=deleted)
        raise AssertionError(f"unexpected SQL: {s}")


def _match_row(sql: str, params: list, t: dict) -> bool:
    """按 SQL 中占位符出现顺序消耗 params，验证真实谓词（含活跃态守卫与锁行）。"""
    where = sql.rsplit("FROM tasks WHERE ", 1)[1]
    if where.endswith(" FOR UPDATE"):
        where = where[: -len(" FOR UPDATE")]
    i = 0
    # SELECT count 的 FILTER 子句先于 WHERE 消耗活跃态参数
    marker = "FILTER (WHERE status IN ("
    if marker in sql:
        i = sql.split(marker, 1)[1].split("))", 1)[0].count("%s")
    for clause in where.split(" AND "):
        c = clause.strip()
        if c.startswith("type = ANY"):
            if t["type"] not in params[i]:
                return False
            i += 1
        elif c.startswith("status = ANY"):
            if t["status"] not in params[i]:
                return False
            i += 1
        elif c.startswith("created_at >="):
            if t["created_at"] < params[i]:
                return False
            i += 1
        elif c.startswith("created_at <="):
            if t["created_at"] > params[i]:
                return False
            i += 1
        elif c.startswith("status NOT IN") or c.startswith("status IN"):
            n = c.count("%s")
            vals = params[i:i + n]
            i += n
            in_active = t["status"] in vals
            if c.startswith("status IN") and not in_active:
                return False
            if c.startswith("status NOT IN") and in_active:
                return False
        else:
            raise AssertionError(f"unexpected WHERE clause: {c}")
    assert i == len(params), f"params mismatch: consumed={i}, given={len(params)}"
    return True


def _fixture(monkeypatch):
    from src import task_manager as TM
    tasks = [
        {"id": "s1", "type": "sync", "status": "completed", "created_at": "2026-12-20T10:00:00+08:00"},
        {"id": "s2", "type": "sync", "status": "failed", "created_at": "2026-12-22T10:00:00+08:00"},
        {"id": "b1", "type": "backtest", "status": "completed", "created_at": "2026-12-21T10:00:00+08:00"},
        {"id": "s3", "type": "sync", "status": "running", "created_at": "2026-12-22T11:00:00+08:00"},
        {"id": "s4", "type": "sync", "status": "stuck", "created_at": "2026-12-22T12:00:00+08:00"},
    ]
    logs = [{"task_id": t["id"], "message": "x"} for t in tasks]
    conn = _Conn(tasks, logs)
    monkeypatch.setattr(TM, "get_conn", lambda: conn)
    return TM, conn


def test_criteria_validation_fail_closed():
    from src.task_manager import BatchDeleteError, normalize_batch_delete_criteria
    with pytest.raises(BatchDeleteError) as e1:
        normalize_batch_delete_criteria()
    assert e1.value.code == "BATCH_DELETE_INVALID"
    with pytest.raises(BatchDeleteError) as e2:
        normalize_batch_delete_criteria(types=["sync"], created_from="2026-12-22 10:00:00",
                                        created_to="2026-12-20 10:00:00")
    assert e2.value.code == "BATCH_DELETE_INVALID"
    with pytest.raises(BatchDeleteError) as e3:
        normalize_batch_delete_criteria(created_from="bad-time")
    assert e3.value.code == "BATCH_DELETE_INVALID"
    for bad_types in ("sync", [123], {"sync": 1}):
        with pytest.raises(BatchDeleteError) as e4:
            normalize_batch_delete_criteria(types=bad_types)
        assert e4.value.code == "BATCH_DELETE_INVALID"
    for bad_statuses in ("completed", [123], ["unknown_status"]):
        with pytest.raises(BatchDeleteError) as e5:
            normalize_batch_delete_criteria(statuses=bad_statuses)
        assert e5.value.code == "BATCH_DELETE_INVALID"
    c = normalize_batch_delete_criteria(types=["sync", "sync", "backtest"],
                                        statuses=["completed", "completed", "failed"],
                                        created_from="2026-12-20", created_to="2026-12-22")
    assert c["types"] == ["backtest", "sync"] and c["statuses"] == ["completed", "failed"]
    assert c["created_from"] == "2026-12-20T00:00:00+08:00"
    assert c["created_to"] == "2026-12-22T23:59:59+08:00"
    assert build_where(c)[0] == (
        "type = ANY(%s) AND status = ANY(%s) AND "
        "created_at >= %s::timestamptz AND created_at <= %s::timestamptz")


def build_where(criteria):
    from src.task_manager import build_batch_delete_filter
    return build_batch_delete_filter(criteria)


def test_preview_matches_execute_and_deletes_logs(monkeypatch):
    TM, conn = _fixture(monkeypatch)
    pv = TM.batch_delete_tasks(types=["sync"], created_from="2026-12-20 00:00:00",
                               created_to="2026-12-21 23:59:59", dry_run=True)
    assert pv["matched"] == 1 and pv["running"] == 0 and pv["over_limit"] is False
    assert pv["criteria"]["types"] == ["sync"]
    r = TM.batch_delete_tasks(types=["sync"], created_from="2026-12-20 00:00:00",
                              created_to="2026-12-21 23:59:59", dry_run=False)
    assert r["deleted"] == 1
    assert [t["id"] for t in conn.tasks] == ["s2", "b1", "s3", "s4"]
    assert [l["task_id"] for l in conn.logs] == ["s2", "b1", "s3", "s4"]
    assert "FOR UPDATE" in conn.sqls[-4][0]
    assert "status NOT IN (%s, %s)" in conn.sqls[-2][0]
    assert "status NOT IN (%s, %s)" in conn.sqls[-1][0]


def test_three_conditions_and_and_status_gate(monkeypatch):
    TM, conn = _fixture(monkeypatch)
    # 三条件 AND：types=['sync','backtest'] + statuses=['completed'] + 12-20~12-22 → s1 + b1
    pv = TM.batch_delete_tasks(types=["sync", "backtest"], statuses=["completed"],
                               created_from="2026-12-20", created_to="2026-12-22", dry_run=True)
    assert pv["matched"] == 2 and pv["deletable"] == 2 and pv["running"] == 0, pv
    assert pv["criteria"]["statuses"] == ["completed"]
    r = TM.batch_delete_tasks(types=["sync", "backtest"], statuses=["completed"],
                              created_from="2026-12-20", created_to="2026-12-22", dry_run=False)
    assert r["deleted"] == 2 and r["criteria"]["statuses"] == ["completed"]
    assert [t["id"] for t in conn.tasks] == ["s2", "s3", "s4"]
    assert [l["task_id"] for l in conn.logs] == ["s2", "s3", "s4"]
    # 状态筛选选中 running/stuck 不放行删除
    pv_run = TM.batch_delete_tasks(statuses=["running", "stuck"], dry_run=True)
    assert pv_run["running"] == 2 and pv_run["deletable"] == 0
    with pytest.raises(TM.BatchDeleteError) as e:
        TM.batch_delete_tasks(statuses=["running", "stuck"], dry_run=False)
    assert e.value.code == "BATCH_DELETE_RUNNING_TASKS"


def test_running_scope_rejected_even_when_other_rows_match(monkeypatch):
    TM, conn = _fixture(monkeypatch)
    pv = TM.batch_delete_tasks(types=["sync"], dry_run=True)
    assert pv["matched"] == 4 and pv["running"] == 2
    with pytest.raises(TM.BatchDeleteError) as e:
        TM.batch_delete_tasks(types=["sync"], dry_run=False)
    assert e.value.code == "BATCH_DELETE_RUNNING_TASKS"
    assert len(conn.tasks) == 5 and len(conn.logs) == 5


def test_time_range_only_and_over_limit(monkeypatch):
    TM, conn = _fixture(monkeypatch)
    # 时间段内 12-22 含 running/stuck → 拒绝
    with pytest.raises(TM.BatchDeleteError) as e:
        TM.batch_delete_tasks(created_from="2026-12-22", created_to="2026-12-22", dry_run=False)
    assert e.value.code == "BATCH_DELETE_RUNNING_TASKS"
    # 只删非运行态的 12-20~12-21 时间段（sync s1 + backtest b1）
    r = TM.batch_delete_tasks(created_from="2026-12-20", created_to="2026-12-21", dry_run=False)
    assert r["deleted"] == 2
    assert [t["id"] for t in conn.tasks] == ["s2", "s3", "s4"]
    # 超上限：注入 501 条已完成 backtest
    conn.tasks.extend({"id": f"x{i}", "type": "backtest", "status": "completed",
                       "created_at": "2026-12-01T10:00:00+08:00"} for i in range(501))
    with pytest.raises(TM.BatchDeleteError) as e2:
        TM.batch_delete_tasks(types=["backtest"], dry_run=False)
    assert e2.value.code == "BATCH_DELETE_INVALID"
    assert TM.batch_delete_tasks(types=["backtest"], dry_run=True)["over_limit"] is True


def test_route_auth_and_error_mapping():
    from src.web_api.errors import ApiError
    from src.web_api.routes import mgmt
    fn = mgmt.batch_delete_tasks_api
    assert fn.__name__ == "batch_delete_tasks_api"
    assert _source_ok(TM_SRC.read_text(encoding="utf-8"), MGMT_SRC.read_text(encoding="utf-8"))
    with pytest.raises(ApiError) as e:
        fn({"dry_run": "false"}, {"username": "u"})
    assert e.value.code == "BATCH_DELETE_INVALID" and e.value.status_code == 400


def test_negative_injection_self_proof():
    good_tm = TM_SRC.read_text(encoding="utf-8")
    good_mgmt = MGMT_SRC.read_text(encoding="utf-8")
    _source_ok(good_tm, good_mgmt)
    mutations = [
        (good_tm.replace("MAX_BATCH_DELETE = 500", "MAX_BATCH_DELETE = 5000"), good_mgmt),
        (good_tm.replace('"BATCH_DELETE_RUNNING_TASKS"', '"X"'), good_mgmt),
        (good_tm.replace('_ACTIVE_STATUSES = ("running", "stuck")', '_ACTIVE_STATUSES = ("running",)'), good_mgmt),
        (good_tm.replace("FOR UPDATE", "LOCK"), good_mgmt),
        (good_tm.replace("if deleted != deletable:", "if False:"), good_mgmt),
        (good_tm.replace("DELETE FROM task_logs WHERE task_id IN", "DELETE FROM tasks WHERE"), good_mgmt),
        (good_tm.replace("status = ANY(%s)", ""), good_mgmt),
        (good_tm.replace('TASK_STATUSES = ("running", "paused", "completed", "failed", "terminated", "stuck")',
                         'TASK_STATUSES = ("running", "paused", "completed", "failed", "terminated")'), good_mgmt),
        (good_tm, good_mgmt.replace('"statuses": list(TASK_STATUSES)', '"statuses": []')),
        (good_tm, good_mgmt.replace('Depends(require_perm("system_config"))', 'Depends(require_perm("read"))')),
        (good_tm, good_mgmt.replace('@router.post("/api/tasks/batch-delete")', "")),
    ]
    for tm, mgmt in mutations:
        with pytest.raises(AssertionError):
            _source_ok(tm, mgmt)
