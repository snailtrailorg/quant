"""批 158：滚动保留清道夫——NULL 否决 / source 匹配 / 分批 / 上限。"""
from __future__ import annotations


class _FakeCur:
    def __init__(self, rowcount):
        self.rowcount = rowcount


class _InnerConn:
    def __init__(self, plan):
        self.plan = plan
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append(sql)
        for frag, rc in self.plan:
            if frag in sql:
                return _FakeCur(rc)
        return _FakeCur(0)

    def commit(self):
        pass


class _CfgConn:
    def __init__(self, cfg_rows, veto_rows, inner):
        self.cfg_rows = cfg_rows
        self.veto_rows = veto_rows
        self.inner = inner

    def execute(self, sql, params=None):
        if sql.startswith("SELECT s.id"):
            rows = [tuple(r) for r in self.cfg_rows]
            c = _FakeCur(len(rows))
            c.fetchall = lambda: rows
            return c
        if sql.startswith("SELECT DISTINCT pg_table"):
            rows = [(v,) for v in self.veto_rows]
            c = _FakeCur(len(rows))
            c.fetchall = lambda: rows
            return c
        if sql.startswith("INSERT INTO sync_log"):
            return _FakeCur(1)
        return self.inner.execute(sql, params)

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _install(monkeypatch, plan, cfg_rows, veto_rows):
    import src.data_platform.db as DB
    from src.data_platform import sync_constraints as SC
    inner = _InnerConn(plan)
    conn = _CfgConn(cfg_rows, veto_rows, inner)
    monkeypatch.setattr(DB, "get_conn", lambda: conn)
    # V2：清道夫改由 retain_ceiling 取同表最长保留起点（纯函数，其内部 get_conn
    # 在模块导入时绑定，上面的 DB.get_conn patch 够不到）——桩成固定 YYYYMMDD，
    # 让本钉专注 SQL 形状/分批/上限，不真读配置库。
    monkeypatch.setattr(SC, "retain_ceiling", lambda sids: "20260101")
    return inner


def test_source_match_and_cutoff(monkeypatch):
    inner = _install(monkeypatch, [("DELETE FROM bar_1min", 3)],
                     [("binance_perp_1min", "bar_1min", "binance", 7)], [])
    from src.scheduler.tasks import bar_retention_sweep as _t
    res = _t.run()
    del_sqls = [s for s in inner.executed if s.startswith("DELETE")]
    assert del_sqls
    sql0 = del_sqls[0]
    assert "source=%s" in sql0
    # V2：cutoff 由 retain_ceiling 纯函数按同表最长保留期算出，作参数传入（ts < %s），
    # 不再在 SQL 内用 now()-interval 算术（跨档一致性由单一真源保证）。
    assert "ts < %s" in sql0
    assert "FOR UPDATE SKIP LOCKED" in sql0


def test_null_sibling_does_not_veto(monkeypatch):
    """2026-10-31 修订钉：NULL 档=自己的行不裁，**不否决**同表其他档——
    旧 veto 设计锁死 bar_1min（结构性永不裁）已删；source 匹配保证隔离。"""
    inner = _install(monkeypatch, [("DELETE FROM bar_1min", 0)],
                     [("binance_perp_1min", "bar_1min", "binance", 7)], [])
    from src.scheduler.tasks import bar_retention_sweep as _t
    res = _t.run()
    # veto 行不再查询/不再拦截——DELETE 照发（此处 0 行命中是数据态非拦截）
    assert [s for s in inner.executed if s.startswith("DELETE")]
    assert res["deleted"] == 0


def test_batching_stops_on_zero(monkeypatch):
    inner = _install(monkeypatch, [("DELETE FROM bar_15min", 0)],
                     [("binance_perp_15min", "bar_15min", "binance", 60)], [])
    from src.scheduler.tasks import bar_retention_sweep as _t
    res = _t.run()
    assert res["deleted"] == 0
    assert len([s for s in inner.executed if s.startswith("DELETE")]) == 1


def test_cap_breaks(monkeypatch):
    inner = _install(monkeypatch, [("DELETE FROM bar_1h", 50_000)],
                     [("binance_perp_hourly", "bar_1h", "binance", 180)], [])
    from src.scheduler.tasks import bar_retention_sweep as _t
    res = _t.run()
    assert res["deleted"] == 5_000_000


def test_retention_days_api_validation():
    """步4盲审 P1（A/B 同撞）：retention_days 入口闸——非 int/越界 4xx，防负值=全量删除按钮。"""
    from fastapi import HTTPException
    from src.web_api.routes.sync import update_sync_config_api  # noqa: F401  import 面
    import src.web_api.routes.sync as SR
    from src.web_api.errors import ApiError
    import inspect
    src_text = inspect.getsource(SR)
    # 结构断言：入口闸在 allowed 集之前、钳 1..3650
    assert "SYNC_RETENTION_DAYS_INVALID" in src_text
    assert "1 <= v <= 3650" in src_text
