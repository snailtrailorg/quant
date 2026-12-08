"""批 161 · dep_audit 异步幂等心跳化——替代 155 契约钉（新语义）+161 新增六套。

语义变更（方案 v2）：契约瘦身（last_complete/os/映射+兼容 :rows 键）；表=rows 真源
（judge 随行落列）；心跳三态（done/zombie>10min/interrupted）；单线程（ThreadPool 删）；
refresh 参数删（缓存恒读+7d TTL 轮转）；时限=名义 172800。
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch


def test_local_pkg_zero_upstream():
    """local 包不发起 pypi 请求（155 原语义保留——批161 源码断言更新）。"""
    import inspect
    from src.scheduler import tasks
    src = inspect.getsource(tasks._dep_audit_impl)
    assert 'if local:' in src and 'managed = "local"' in src
    assert "pypi_versions_cached" not in src.split('if local:')[1].split("elif")[0]


def test_no_threadpool_and_no_random_rotation():
    """单线程+抽签退役（用户原则：时限拆除后提速无刚需）。"""
    import inspect
    from src.scheduler import tasks
    src = inspect.getsource(tasks._dep_audit_impl)
    assert "ThreadPoolExecutor" not in src
    assert "1 / 7" not in src and "_rnd" not in src


def test_nominal_time_limit_172800():
    """时限=名义保命值（None 豁免在 billiard 回落 300——双盲审铁证，显式大值唯一路径）。"""
    from src.scheduler import tasks
    assert tasks.dep_audit.soft_time_limit == 172800
    assert tasks.dep_audit.time_limit == 172800


def test_heartbeat_key_ttl_and_done_state():
    """心跳键 TTL 26h（跨 24h 判定窗）+done 终态。"""
    import inspect
    from src.scheduler import tasks
    src = inspect.getsource(tasks._dep_audit_impl)
    assert "26 * 3600" in src
    assert "done" in src


def test_zombie_detection_three_states():
    """入口三态判定（纯逻辑段）：done=正常 / beat 停>10min=zombie / 无键=interrupted。"""
    import inspect
    from src.scheduler import tasks
    src = inspect.getsource(tasks._dep_audit_impl)
    assert '"zombie" if age > 600' in src or "'zombie' if age > 600" in src
    assert "interrupted" in src
    assert "zombie" in src


def test_contract_shape_v3():
    """契约瘦身形态：last_complete/os 段/constraints/dev_names/counts；兼容 :rows 键已删（收尾批——表为唯一真源）。"""
    import inspect
    from src.scheduler import tasks
    src = inspect.getsource(tasks._dep_audit_impl)
    for frag in ("last_complete", '"os"', "constraints", "dev_names", "prev_state"):
        assert frag in src, frag
    assert ":rows" not in src and "8 * 86400" not in src   # 收尾批：兼容键已删


# ---------------------------------------------------------------------------
# 步4盲审 A/B 同撞 P2 补：mock 全链行为测试（字符串断言放走 P0-1 幽灵 API 的教训）
# ---------------------------------------------------------------------------

def _mock_env(monkeypatch):
    """全链桩：pip 枚举 2 包（1 local）+provider OS 2 包+表读写桩+Valkey 桩。"""
    from unittest.mock import MagicMock
    import src.scheduler.tasks as T
    import src.health_monitor.os_pkg as OP

    installed = [{"name": "pandas", "cur": "2.3.3", "local": False},
                 {"name": "vnpy", "cur": "4.5.0", "local": True}]
    monkeypatch.setattr(OP, "pip_installed", lambda: installed)
    monkeypatch.setattr(OP, "pypi_versions_cached",
                        lambda name, timeout=10: {"versions": ["2.3.3", "3.1.0"], "yanked": []})

    class _P:
        name, version = "openssl", "3.0.1"
    class _Prov:
        id = "dnf"
        def list_installed(self):
            return [_P()]
        def upgrade_candidates(self):
            return {"openssl": {"version": "3.2.0"}}
    monkeypatch.setattr(OP, "detect_provider", lambda: _Prov())

    store = {}
    client = MagicMock()
    client.get.side_effect = lambda k: store.get(k)
    def _set(k, v, ex=None, nx=False):     # 批190：入口锁走 SET NX，桩需同签名
        if nx and k in store:
            return None
        store[k] = v
        return True
    client.set.side_effect = _set
    monkeypatch.setattr("src.quant_common.redis_client.business_redis", lambda **kw: client)

    sql_calls = []
    class _Cur:
        def executemany(self, sql, rows):
            sql_calls.append((sql, list(rows)))
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, *a):
            return MagicMock(fetchall=lambda: [], fetchone=lambda: None)
    _conn = MagicMock()
    _cur = _Cur()
    _conn.cursor.return_value = _cur
    _conn.commit = lambda: None
    import contextlib
    import src.data_platform.db as DB

    @contextlib.contextmanager
    def _gc():
        yield _conn

    monkeypatch.setattr(DB, "get_conn", _gc)
    return sql_calls, store


def test_full_chain_os_rows_reach_db(monkeypatch):
    """P0-1 回归钉：OS 域经 provider 正门落表（幽灵 API 使 os 恒空的病根防复发）。"""
    import importlib, json
    import src.scheduler.tasks as T
    sql_calls, store = _mock_env(monkeypatch)
    r = T.dep_audit.run()
    assert r["status"] == "ok" and r["n_os"] == 1, r
    os_writes = [c for c in sql_calls if "VALUES ('os'" in c[0]]   # 批184a：域=os（实现走 pkg_mgr）
    assert os_writes and os_writes[0][1][0][0] == "openssl", sql_calls
    pip_writes = [c for c in sql_calls if "'pip'" in c[0]]
    assert pip_writes and len(pip_writes[0][1]) == 2


def test_full_chain_beat_done_and_contract(monkeypatch):
    """终态键 done+契约形态（含 os 段非空——B-P0-3 兜底前提）。"""
    import json
    import src.scheduler.tasks as T
    sql_calls, store = _mock_env(monkeypatch)
    r = T.dep_audit.run()
    beat = json.loads(store["sec:dep_audit:beat"])
    assert beat.get("status") == "done" and beat["n"] == 2
    contract = json.loads(store["sec:dep_audit"])
    assert contract["counts"]["n_os"] == 1
    assert contract["os"]["installed"], "os 段非空（P0-1 防复发）"
    # 批184a：实现标识必须随契约下发——缺它台账 pkg_mgr 永远 NULL、
    # 且 Unsupported 的降级分支（os.pkg_mgr == "unsupported"）永不触发
    assert "pkg_mgr" in contract["os"] and contract["os"]["pkg_mgr"]
    assert contract["os"]["installed_n"] == 1
    # 批185：仓库坐标集（区分「已最新 current」与「仓库无坐标 unknown」）
    assert "all_repos" in contract["os"]


def test_full_chain_running_mutex(monkeypatch):
    """B-P1-2：beat 活（running）时重入被拒。"""
    import json
    import src.scheduler.tasks as T
    sql_calls, store = _mock_env(monkeypatch)
    # 预置 running beat（新鲜 ts）
    import datetime as dt
    store["sec:dep_audit:beat"] = json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "n": 5})
    r = T.dep_audit.run()
    assert r["status"] == "skipped", r


def test_priority_pkg_uses_refresh(monkeypatch):
    """批181：优先集合内的包走 pypi_versions_refresh，其余走 cached。"""
    import json
    import src.health_monitor.os_pkg as OP
    import src.scheduler.tasks as T

    sql_calls, store = _mock_env(monkeypatch)
    monkeypatch.setattr(OP, "pip_installed", lambda: [
        {"name": "a", "cur": "1.0", "local": False},
        {"name": "b", "cur": "1.0", "local": False}])
    calls = []
    monkeypatch.setattr(OP, "pypi_versions_cached", lambda name, timeout=10: (
        calls.append(("cached", name)) or {"versions": ["1.0"], "yanked": []}))
    monkeypatch.setattr(OP, "pypi_versions_refresh", lambda name, timeout=10, ttl_d=1: (
        calls.append(("refresh", name)) or {"versions": ["1.0"], "yanked": []}))
    store["sec:dep_refresh:priority"] = json.dumps(["a"])
    T.dep_audit.run()
    assert ("refresh", "a") in calls and ("cached", "b") in calls, calls
    assert ("cached", "a") not in calls and ("refresh", "b") not in calls, calls


# ---------------------------------------------------------------------------
# 批182：续跑 judge 每轮重置 + 有界刷新额度 + Valkey 单次 IO 上限
# ---------------------------------------------------------------------------

def test_reuse_judge_reset_per_package(monkeypatch):
    """续跑复用的 judge 不得污染下一个包（原 _reuse_judge 漏每轮重置）。"""
    import contextlib
    import src.data_platform.db as DB
    import src.health_monitor.os_pkg as OP
    import src.scheduler.tasks as T

    sql_calls, store = _mock_env(monkeypatch)
    monkeypatch.setattr(OP, "pip_installed", lambda: [
        {"name": "a", "cur": "1.0", "local": False},
        {"name": "b", "cur": "1.0", "local": False}])
    monkeypatch.setattr(OP, "pypi_versions_cached",
                        lambda name, timeout=10: {"versions": ["2.0"], "yanked": []})

    batches = []

    class _R:
        def __init__(self, row=None, rows=None):
            self._row, self._rows = row, rows or []

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._rows

    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def commit(self):
            pass

        def executemany(self, sql, rows):
            batches.append(list(rows))

        def cursor(self):
            return self

        def execute(self, sql, params=None):
            if "SELECT name FROM security_component" in sql:
                return _R(rows=[("a",)])
            if "SELECT latest_version" in sql:
                return _R(row=("1.0", "current", ""))
            return _R()

    @contextlib.contextmanager
    def _gc():
        yield _C()

    monkeypatch.setattr(DB, "get_conn", _gc)
    store.pop("sec:dep_audit:beat", None)   # 无 beat => interrupted => 续跑
    T.dep_audit.run()
    by_name = {r[0]: r[3] for b in batches for r in b}
    assert by_name.get("b") == "actionable", by_name   # 被 a 的 current 污染则失败


def test_refill_budget_caps_network(monkeypatch):
    """每轮全量直查（用户裁定 2026-12-08）：300 包全查，不再 200 截断；_REFILL_MAX 仅兜底防失控。"""
    import src.health_monitor.os_pkg as OP
    import src.scheduler.tasks as T

    sql_calls, store = _mock_env(monkeypatch)

    class _BR:
        def get(self, k):
            return store.get(k)

        def set(self, k, v, ex=None, nx=False):   # 批190：入口锁 SET NX 同签名
            if nx and k in store:
                return None
            store[k] = v
            return True

        def mget(self, keys):
            return [None] * len(keys)          # 全 miss => 触发额度

    monkeypatch.setattr("src.quant_common.redis_client.business_redis", lambda **kw: _BR())
    monkeypatch.setattr(OP, "pip_installed", lambda: [
        {"name": f"p{i}", "cur": "1.0", "local": False} for i in range(300)])
    calls = []
    monkeypatch.setattr(OP, "pypi_versions_cached", lambda name, timeout=10: (
        calls.append(name) or {"versions": ["1.0"], "yanked": []}))
    r = T.dep_audit.run()
    assert len(calls) == 300, f"全量直查应 300，实得 {len(calls)}"
    assert r["n_remote"] == 300


def test_valkey_client_has_socket_timeout():
    """Valkey 客户端必须带单次 IO 上限（防 get/set 永久阻塞）。"""
    import inspect
    from src.health_monitor import os_pkg
    from src.scheduler import tasks
    assert "socket_timeout=3" in inspect.getsource(os_pkg.pypi_versions_cached)
    assert "socket_timeout=3" in inspect.getsource(tasks._dep_audit_impl)




# ---------------------------------------------------------------------------
# 批 180：续跑判据按「轮次」（非 26h 时间窗）+ 调试信息契约
# ---------------------------------------------------------------------------

def test_new_round_queries_all_installed(monkeypatch):
    """新轮（上轮 done）必须全量查上游——钉死「26h 窗 > 24h 调度 ⇒ 整轮跳过网络」回归。"""
    import datetime as dt
    import json
    import src.health_monitor.os_pkg as OP
    import src.scheduler.tasks as T

    sql_calls, store = _mock_env(monkeypatch)
    monkeypatch.setattr(OP, "pip_installed", lambda: [
        {"name": "a", "cur": "1.0", "local": False},
        {"name": "b", "cur": "1.0", "local": False},
        {"name": "c", "cur": "1.0", "local": False}])
    calls = []
    monkeypatch.setattr(OP, "pypi_versions_cached", lambda name, timeout=10: (
        calls.append(name) or {"versions": ["1.0"], "yanked": []}))
    store["sec:dep_audit:beat"] = json.dumps({
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(), "n": 3, "status": "done"})

    # 正向控制：DB 桩模拟「上轮已完成、last_seen 在 26h 窗内」——若代码仍按时间窗
    # 复用（改动前形态），这里会返回 a/b/c 使 calls=[]，本测试必须失败。
    import contextlib
    import src.data_platform.db as DB

    class _R:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return None

    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def commit(self):
            pass

        def executemany(self, sql, rows):
            pass

        def execute(self, sql, params=None):
            if "SELECT name FROM security_component" in sql:
                return _R([("a",), ("b",), ("c",)])
            return _R([])

        def cursor(self):
            return self

    @contextlib.contextmanager
    def _gc():
        yield _C()

    monkeypatch.setattr(DB, "get_conn", _gc)

    r = T.dep_audit.run()
    assert sorted(calls) == ["a", "b", "c"], calls
    assert r["n_remote"] == 3 and r["n_reuse"] == 0, r


def test_resuming_reuses_already_done(monkeypatch):
    """续跑（无 beat 键=interrupted）复用 last_seen 窗内已刷包，只查未完成包。"""
    import contextlib
    import src.data_platform.db as DB
    import src.health_monitor.os_pkg as OP
    import src.scheduler.tasks as T

    sql_calls, store = _mock_env(monkeypatch)
    monkeypatch.setattr(OP, "pip_installed", lambda: [
        {"name": "a", "cur": "1.0", "local": False},
        {"name": "b", "cur": "1.0", "local": False}])
    calls = []
    monkeypatch.setattr(OP, "pypi_versions_cached", lambda name, timeout=10: (
        calls.append(name) or {"versions": ["1.0"], "yanked": []}))

    class _R:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return None

    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def commit(self):
            pass

        def executemany(self, sql, rows):
            pass

        def execute(self, sql, params=None):
            if "SELECT name FROM security_component" in sql:
                return _R([("a",)])
            return _R([])

        def cursor(self):
            return self

    @contextlib.contextmanager
    def _gc():
        yield _C()

    monkeypatch.setattr(DB, "get_conn", _gc)
    store.pop("sec:dep_audit:beat", None)     # 无 beat 键 => prev_state=interrupted
    r = T.dep_audit.run()
    assert calls == ["b"], calls              # a 复用不查，b 查
    assert r["n_reuse"] == 1 and r["n_remote"] == 1, r


def test_contract_exposes_ok_and_counts(monkeypatch):
    """契约补顶层 ok + counts 调试字段（/dep-audit-debug 自证刷新量的前提）。"""
    import json
    import src.scheduler.tasks as T

    sql_calls, store = _mock_env(monkeypatch)
    r = T.dep_audit.run()
    c = json.loads(store["sec:dep_audit"])
    assert c["ok"] is True
    assert c["counts"]["n_remote"] == 1        # 2 包中 vnpy=local，只 pandas 查
    assert c["counts"]["n_reuse"] == 0
    assert "n_null_latest" in c["counts"]
    assert r["n_reuse"] == 0 and "n_null_latest" in r


def test_debug_endpoint_reads_nested_counts(monkeypatch):
    """n_pip 必须读 counts（契约 v2 顶层已无该键）——钉契约消费者路径回归。"""
    import json
    from src.web_api.routes import security as S

    contract = {"schema_version": 2, "ts": "2026-11-15T00:00:00+00:00",
                "ok": True, "prev_state": "done",
                "counts": {"n_pip": 171, "n_remote": 171, "n_reuse": 0,
                           "n_fail": 2, "n_null_latest": 12, "n_os": 690},
                "os": {"pkg_mgr": "dnf"}, "errors": []}

    class _R:
        def get(self, key):
            return json.dumps(contract)

    monkeypatch.setattr("src.quant_common.redis_client.business_redis", lambda **kw: _R())
    out = S.dep_audit_debug(_u={})
    assert out["n_pip"] == 171 and out["ok"] is True
    assert out["n_remote"] == 171 and out["n_reuse"] == 0
    assert out["prev_state"] == "done" and out["n_fail"] == 2

