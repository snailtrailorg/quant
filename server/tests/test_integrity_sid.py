"""V2-5：完整性按 sid 拆页签——层1契约 + 扫描隔离（全 mock，不连真 DB）。

覆盖：INTEGRITY_CHECKABLE 三守卫、symbols_for_sid↔sid_for_integrity_row 双向、
read_page(sid=) 过滤、replace_all 按 symbol 删（幽灵行不撞 UNIQUE）、
scan 端点 sid 必填/校验、warning 计数、单 sid 覆盖隔离。
"""
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import integrity_snapshot as snap
from src.data_platform import integrity_freq_map as fmap


@contextmanager
def _cm(conn):
    yield conn


def _conn_with(sql_rows_map):
    """按 SQL 关键字分派 fetchall 结果的 mock conn；execute 记录调用。"""
    conn = MagicMock()
    calls = []
    def execute(sql, params=None):
        calls.append((sql, params))
        c = MagicMock()
        for key, rows in sql_rows_map.items():
            if key in sql:
                c.fetchall.return_value = list(rows)
                c.fetchone.return_value = rows[0] if rows else None
                return c
        c.fetchall.return_value = []
        c.fetchone.return_value = None
        return c
    conn.execute.side_effect = execute
    conn.cursor.return_value = conn
    conn.__enter__ = lambda self: self
    conn.__exit__ = lambda self, *a: False
    return conn, calls


class TestRegistryGuards:
    def test_all_checkable_freq_consistent(self):
        assert fmap.validate_registry() == []

    def test_checkable_sids_are_five_daily(self):
        got = set(fmap.checkable_sids())
        assert got == {"astock_daily", "cb_daily", "listed_fund_daily",
                       "binance_perp_daily", "okx_perp_daily"}

    def test_market_keys_are_full_i18n_paths(self):
        """页签 label 走 t(market_key) 直译——market_key 必须是带命名空间的完整路径。
        2026-12-15 实测回归：裸 mk_astock 让 t() 找不到 key、页签回显字面量 mk_astock。"""
        for sid, meta in fmap.INTEGRITY_CHECKABLE.items():
            mk = meta["market_key"]
            assert "." in mk, f"{sid} market_key={mk!r} 非完整 i18n 路径（裸 key 会回显字面量）"
            if sid != "__unclassified__":
                assert mk.startswith("perm."), f"{sid} market_key={mk!r} 应是 perm.mk_* 全路径"

    def test_checkable_subset_of_sync_id_to_freq(self):
        assert set(fmap.INTEGRITY_CHECKABLE) <= set(fmap.SYNC_ID_TO_FREQ)
        for sid, meta in fmap.INTEGRITY_CHECKABLE.items():
            assert fmap.SYNC_ID_TO_FREQ[sid] == meta["freq"]

    def test_derived_outputs_covered(self):
        # sid_for_integrity_row 的全部输出都在登记表（派生⊆登记）
        samples = [("600000.SH", "1D", "astock_daily"),
                   ("110059.SH", "1D", "cb_daily"),
                   ("510300.SH", "1D", "listed_fund_daily"),
                   ("BTC.XBIN", "1D", "binance_perp_daily"),
                   ("ETH.XOKX", "1D", "okx_perp_daily"),
                   ("BTC.XBIN", "1min", "binance_perp_1min")]
        # 单行版非 crypto 走函数内 from db import get_conn —— patch db.get_conn 返回 category
        cat_map = {"600000.SH": "stock", "110059.SH": "convertible", "510300.SH": "listed_fund"}
        conn, _ = _conn_with({"WHERE vt_symbol=%s": [(c,) for c in cat_map.values()]})
        # 按调用参数返回对应 category
        def cat_execute(sql, params=None):
            c = MagicMock()
            c.fetchone.return_value = (cat_map.get((params or [None])[0], ""),)
            return c
        conn.execute.side_effect = cat_execute
        with patch("src.data_platform.db.get_conn", lambda: _cm(conn)):
            for sym, freq, expect in samples:
                assert snap.sid_for_integrity_row(sym, freq) == expect
                assert expect in fmap.INTEGRITY_CHECKABLE
        # 新增 P2 回归钉：分钟×非加密 单行/批量一致
        assert snap._sid_from_cat_freq("600000.SH", "stock", "1min") == "astock_minute"
        assert snap._sid_from_cat_freq("BTC.XBIN", "", "5min") is None


class TestSidDerivation:
    def test_symbols_for_sid_crypto_uses_exchange(self):
        # 审稿 P1：不再 bar_1D LIKE 全表扫，改 SM exchange 查（几千行）
        conn, calls = _conn_with({"exchange =": [("BTC.XBIN",), ("ETH.XBIN",)]})
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            out = snap.symbols_for_sid("binance_perp_daily", "1D")
        assert out == ["BTC.XBIN", "ETH.XBIN"]
        assert "exchange =" in calls[0][0] and "LIKE" not in calls[0][0]

    def test_symbols_for_sid_daily_uses_category(self):
        conn, calls = _conn_with({"category = ANY": [("600000.SH",), ("000001.XSHE",)]})
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            out = snap.symbols_for_sid("astock_daily", "1D")
        assert out == ["600000.SH", "000001.XSHE"]
        assert "category = ANY" in calls[0][0]

    def test_sid_for_integrity_rows_batch_and_none(self):
        # patch 目标修正：函数内 from db import get_conn —— 统一 patch db.get_conn
        conn, _ = _conn_with({
            "WHERE vt_symbol = ANY": [("600000.SH", "stock"), ("BTC.XBIN", "perp")],
        })
        rows = [{"symbol": "600000.SH"}, {"symbol": "BTC.XBIN"}, {"symbol": "158008.OF"}]
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            out = snap.sid_for_integrity_rows(rows)
        assert out[0]["sid"] == "astock_daily"
        assert out[1]["sid"] == "binance_perp_daily"
        assert out[2]["sid"] is None   # SM 未登记 → NULL，不丢行


class TestReadPageSid:
    def test_read_page_sid_filter(self):
        conn, calls = _conn_with({
            "FROM integrity_snapshot WHERE freq": [("600000.SH", "astock_daily", 250, None, None,
                                                     250, 0, 250, 100.0, "complete", 0, 0, None, None,
                                                     "2026-12-14T00:00:00+0000")],
            "coalesce(sum(suspended_days)": [(1, 1, 0, 0, 0)],
        })
        # fetchone 单独钉聚合值（避免被 fetchall 的行污染）
        def execute2(sql, params=None):
            c = MagicMock()
            if "coalesce(sum(suspended_days)" in sql:
                c.fetchone.return_value = (1, 1, 0, 0, 0)
            else:
                c.fetchall.return_value = [("600000.SH", "astock_daily", 250, None, None,
                                            250, 0, 250, 100.0, "complete", 0, 0, None, None,
                                            "2026-12-14T00:00:00+0000")]
                c.fetchone.return_value = None
            return c
        conn.execute.side_effect = execute2
        calls = [(sql, p) for sql, p in []]  # 保留断言写法兼容：下面用 conn.execute 调
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            items, summary = snap.read_page("1D", sid="astock_daily")
        assert items and items[0]["sid"] == "astock_daily"
        assert summary["total"] == 1
        # WHERE 带 sid 参数
        assert any("sid=%s" in c.args[0] for c in conn.execute.call_args_list)

    def test_unclassified_uses_is_null(self):
        conn, calls = _conn_with({"FROM integrity_snapshot WHERE freq": [],
                                  "coalesce(sum(suspended_days)": [(0, 0, 0, 0, 0)]})
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            snap.read_page("1D", sid="__unclassified__")
        assert any("sid IS NULL" in c.args[0] for c in conn.execute.call_args_list)


class TestReplaceAll:
    @staticmethod
    def _rows():
        return [{"freq": "1D", "sid": "astock_daily", "symbol": "600000.SH",
                 "local_count": 250, "first": None, "last": None, "expected": 250,
                 "suspended_days": 0, "pct": 100.0, "status": "complete", "gap_segments": 0,
                 "gap_days": 0, "suggested_strategy": None, "scanned_at": "t"}]

    @staticmethod
    def _conn():
        conn = MagicMock()
        cur = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        conn.__enter__ = lambda self: self
        conn.__exit__ = lambda self, *a: False
        return conn, cur

    def test_full_refresh_two_deletes(self):
        """V2-6 full refresh：两个 DELETE（sid truncate + symbol=ANY 清漂移）+ INSERT 带 sid。"""
        conn, cur = self._conn()
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            snap.replace_all("1D", "astock_daily", self._rows())
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        assert any("sid=%s" in s and "DELETE" in s for s in sqls)      # ①truncate 目标 sid
        assert any("symbol=ANY" in s for s in sqls)                    # ②清 symbol 漂移
        insert_sql = cur.executemany.call_args.args[0]
        assert "sid" in insert_sql and "%(sid)s" in insert_sql
        assert conn.commit.called

    def test_empty_rows_skips_without_delete(self):
        """空集保护（审稿 B P1）：空 rows 不执行任何 DELETE，不清空快照。"""
        conn, cur = self._conn()
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            snap.replace_all("1D", "astock_daily", [])
        assert not cur.execute.called and not cur.executemany.called
        assert not conn.commit.called

    def test_rollback_on_insert_failure(self):
        """单事务回滚：INSERT 抛异常时不 commit（快照不被清空）。"""
        conn, cur = self._conn()
        cur.executemany.side_effect = Exception("insert fail")
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            with pytest.raises(Exception):
                snap.replace_all("1D", "astock_daily", self._rows())
        assert not conn.commit.called   # 未提交 → 两 DELETE 回滚

    def test_upsert_updates_sid(self):
        conn = MagicMock()
        cur = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        conn.__enter__ = lambda self: self
        conn.__exit__ = lambda self, *a: False
        row = {"freq": "1D", "sid": "astock_daily", "symbol": "600000.SH",
               "local_count": 250, "first": None, "last": None, "expected": 250,
               "suspended_days": 0, "pct": 100.0, "status": "complete", "gap_segments": 0,
               "gap_days": 0, "suggested_strategy": None, "scanned_at": "t"}
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            snap.upsert_one(row)
        sql = cur.execute.call_args.args[0]
        assert "sid=EXCLUDED.sid" in sql


class TestScanEndpoint:
    def test_missing_sid_returns_error(self):
        from src.web_api.routes import risk as risk_mod
        out = risk_mod.scan_integrity_api(freq="1D", sid="", payload={"role": "admin"})
        assert "error" in out and "sid" in out["error"]

    def test_unregistered_sid_returns_error(self):
        from src.web_api.routes import risk as risk_mod
        out = risk_mod.scan_integrity_api(freq="1D", sid="not_exist", payload={"role": "admin"})
        assert "error" in out

    def test_freq_mismatch_returns_error(self):
        from src.web_api.routes import risk as risk_mod
        out = risk_mod.scan_integrity_api(freq="5min", sid="astock_daily", payload={"role": "admin"})
        assert "error" in out

    def test_warning_count_from_null_sid(self):
        from src.web_api.routes import risk as risk_mod
        items = [{"symbol": "600000.SH", "local_count": 250, "first": None, "last": None,
                  "expected": 250, "suspended_days": 0, "pct": 100.0, "status": "complete"}]
        result = {"items": items, "summary": {"total": 1}}
        rows = [{"sid": "astock_daily"}, {"sid": None}, {"sid": None}]
        with patch("src.data_platform.integrity_snapshot.compute_integrity_items", return_value=result), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_platform.integrity_snapshot.sid_for_integrity_rows", return_value=rows), \
             patch("src.data_platform.integrity_snapshot.replace_all") as rep:
            SL.return_value.__enter__.return_value.acquired = True
            out = risk_mod.scan_integrity_api(freq="1D", sid="astock_daily", payload={"role": "admin"})
        assert out["warning"] == 2
        assert rep.called


class TestSyncConfigIntegrity:
    """V2-7 反判定钉：/sync/config 不再返回 integrity 字段（完整度统一去数据检查页，防字段复活）。"""
    def test_config_has_no_integrity_field(self):
        from types import SimpleNamespace
        from src.web_api.routes import sync as sync_routes
        row = ("trade_cal", "交易日历", "pro.trade_cal", "trade_cal", "full", "0 9 1 * *",
               "none", True, None, None, 0, "idle", "", "tushare", True, None, None)
        conn = MagicMock()
        conn.__enter__.return_value.execute.return_value = SimpleNamespace(fetchall=lambda: [row])
        with patch.object(sync_routes, "get_conn", return_value=conn):
            out = sync_routes.list_sync_config()
        assert "integrity" not in out[0], "sync/config 不得复活 integrity 字段"


class TestScanFullRefreshContract:
    """V2-6：scan 空集 skipped + full refresh 调 replace_all(freq,sid,rows)。"""
    def test_empty_items_skipped(self):
        from src.web_api.routes import risk as risk_mod
        with patch("src.data_platform.integrity_snapshot.compute_integrity_items",
                   return_value={"items": [], "summary": {}}), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_platform.integrity_snapshot.replace_all") as rep:
            SL.return_value.__enter__.return_value.acquired = True
            out = risk_mod.scan_integrity_api(freq="1D", sid="astock_daily", payload={"role": "admin"})
        assert out["status"] == "skipped" and "无 symbol" in out["reason"]
        assert not rep.called   # 空集不清空快照

    def test_replace_all_called_with_sid(self):
        from src.web_api.routes import risk as risk_mod
        items = [{"symbol": "600000.SH", "local_count": 250, "first": None, "last": None,
                  "expected": 250, "pct": 100.0, "status": "complete", "suspended_days": 0}]
        with patch("src.data_platform.integrity_snapshot.compute_integrity_items",
                   return_value={"items": items}), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_platform.integrity_snapshot.sid_for_integrity_rows",
                   side_effect=lambda rows: [dict(r, sid="astock_daily") for r in rows]), \
             patch("src.data_platform.integrity_snapshot.replace_all") as rep:
            SL.return_value.__enter__.return_value.acquired = True
            risk_mod.scan_integrity_api(freq="1D", sid="astock_daily", payload={"role": "admin"})
        assert rep.called
        assert rep.call_args.args[0] == "1D" and rep.call_args.args[1] == "astock_daily"


class TestMigration0219:
    """迁移 0219：精确删 158008.OF 孤例，不误删 XSHE。"""
    def test_upgrade_deletes_only_of(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "m0219", "migrations/versions/0219_purge_orphan_of_snapshot.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        assert m.revision == "0219" and m.down_revision == "0218"
        with patch.object(m.op, "execute") as ex:
            m.upgrade()
        sql = ex.call_args.args[0]
        assert "DELETE FROM integrity_snapshot" in sql and "158008.OF" in sql
        assert "158008.XSHE" not in sql

    def test_downgrade_noop(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "m0219b", "migrations/versions/0219_purge_orphan_of_snapshot.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with patch.object(m.op, "execute") as ex:
            m.downgrade()
        assert not ex.called


class TestDelistedRegistration:
    """V2-6：退市股补登记——ts_code→vt→有bar交集→只写SM不写asset_static_info + delist_date。"""
    def test_delisted_only_sm_with_bar_intersection(self):
        from src.data_sync import engine as eng
        # fetch_supply: L 批（在市）+ D 批（退市含 5 只 + 1 无 bar）
        df_l = MagicMock()
        df_l.to_dict.return_value = [{"ts_code": "600000.SH", "name": "浦发", "industry": "银行",
                                      "market": "主板", "list_status": "L", "delist_date": None}]
        df_d = MagicMock()
        df_d.to_dict.return_value = [
            {"ts_code": "000004.SZ", "name": "国华退", "industry": None, "market": "主板", "delist_date": "20260714"},
            {"ts_code": "920305.BJ", "name": "云创退", "industry": None, "market": "北交所", "delist_date": "20260730"},
            {"ts_code": "999999.SZ", "name": "无bar退市", "industry": None, "market": "主板", "delist_date": "20260101"},
        ]
        cfg = {"id": "astock_list"}
        conn = MagicMock()
        # bar_1D 交集查询只返回 2 只有 bar 的 vt
        conn.execute.return_value.fetchall.return_value = [("000004.XSHE",), ("920305.BJSE",)]
        conn.__enter__ = lambda self: self
        conn.__exit__ = lambda self, *a: False
        upserted = []
        with patch.object(eng, "_provider_of", return_value="tushare"), \
             patch.object(eng, "_get_supply_adapter") as ga, \
             patch.object(eng, "_get_rate_ds") as grds, \
             patch("src.data_platform.rate_limit.rate_limit_context", MagicMock()), \
             patch.object(eng, "get_conn", return_value=conn), \
             patch.object(eng, "_sm_upsert", side_effect=lambda rows: upserted.extend(rows)):
            ga.return_value.fetch_supply.side_effect = [df_l, df_d]
            grds.return_value.record_usage = MagicMock()
            eng._sync_astock_list(cfg, "20261215")
        # asset_static_info 写入只含 L 行（1 行），不含退市股
        insert_calls = [c for c in conn.cursor.return_value.executemany.call_args_list
                        if "asset_static_info" in str(c)]
        # SM upsert 含 L(1) + D 有 bar(2) = 3，不含无 bar 的 999999
        assert len(upserted) == 3
        # 回归钉（真实 tushare：默认 fields 无 delist_date 列）：D 调用必须显式 fields 含 delist_date
        d_call = [c for c in ga.return_value.fetch_supply.call_args_list
                  if c.kwargs.get("list_status") == "D"][0]
        assert "delist_date" in d_call.kwargs.get("fields", "")
        delisted_vts = {r[0] for r in upserted if r[3] == "stock"}   # 元组序: (vt,"astock",exch,"stock",board,...)
        assert "000004.XSHE" in delisted_vts and "920305.BJSE" in delisted_vts
        assert "999999.XSHE" not in delisted_vts
        # delist_date 正确带入（000004=20260714）
        d000004 = next(r for r in upserted if r[0] == "000004.XSHE")
        assert d000004[11] == "20260714"


class TestPreFloorDelistIntegrity:
    """V2-8/V2-9 D2：地板前无数据属正常的历史品种 ⇒ complete(pct=100)。
    V2-8：退市日<地板；V2-9 补全：未退市但 bar 末日<地板（老分级基金等）。
    边界严格 `<`；活跃标的(last>=地板)不豁免。
    直接调层1 compute_integrity_items（单一真源），patch 其依赖使计算链真被 mock。
    """
    @staticmethod
    def _run(bar_rows, delist, floor=None):
        from contextlib import contextmanager
        from datetime import date
        floor = floor if floor is not None else date(2020, 1, 1)
        conn = MagicMock()

        def _exec(sql, params=None):
            c = MagicMock()
            if "trade_cal" in sql:
                c.fetchall.return_value = []   # 日历空：本组只走 complete/missing 早退分支
            else:
                c.fetchall.return_value = list(bar_rows)
            return c

        conn.execute.side_effect = _exec

        @contextmanager
        def _cm():
            yield conn

        with patch("src.data_platform.integrity_snapshot.get_conn_for_heavy_read",
                   lambda *a, **k: _cm()), \
             patch("src.data_platform.integrity_snapshot.sync_floor", return_value=floor), \
             patch("src.data_platform.integrity_snapshot.delist_map_bulk", return_value=delist), \
             patch("src.data_platform.integrity_snapshot.suspend_days_bulk", return_value={}), \
             patch("src.data_platform.integrity_snapshot.repair_suggestions_bulk", return_value={}):
            return snap.compute_integrity_items("1D")

    def test_delist_before_floor_with_bars_is_complete(self):
        """退市地板前 + 有bar(cnt>0，bar全在地板前) → complete/pct=100（D2 分支C）。"""
        from datetime import date
        rows = [("110059.XSHG", 100, 100, date(2015, 1, 1), date(2017, 1, 1))]
        out = self._run(rows, {"110059.XSHG": date(2018, 1, 1)})
        it = out["items"][0]
        assert it["status"] == "complete" and it["pct"] == 100
        assert it["expected"] == 0 and it["gap_segments"] == 0 and it["suspended_days"] == 0
        assert it["first"] == date(2015, 1, 1) and it["last"] == date(2017, 1, 1)  # 保留原始值
        assert out["summary"]["complete"] == 1 and out["summary"]["missing"] == 0

    def test_delist_before_floor_no_bars_is_complete(self):
        """退市地板前 + 无bar(cnt=0) → complete（D2 分支A，`_dl` 在 for 首行已取到）。"""
        rows = [("110060.XSHG", 0, 0, None, None)]
        out = self._run(rows, {"110060.XSHG": date(2018, 1, 1)})
        it = out["items"][0]
        assert it["status"] == "complete" and it["pct"] == 100
        assert it["expected"] == 0 and it["gap_segments"] == 0 and it["suspended_days"] == 0
        assert it["first"] is None and it["last"] is None
        assert out["summary"]["complete"] == 1 and out["summary"]["missing"] == 0

    def test_delist_after_floor_with_pre_floor_bars_is_missing(self):
        """退市地板后 + bar全地板前 → 严格 `<` 不豁免 → missing（D2 分支D）。"""
        from datetime import date
        rows = [("110061.XSHG", 100, 100, date(2015, 1, 1), date(2017, 1, 1))]
        out = self._run(rows, {"110061.XSHG": date(2022, 1, 1)})
        it = out["items"][0]
        assert it["status"] == "missing" and it["pct"] == 0
        assert out["summary"]["missing"] == 1 and out["summary"]["complete"] == 0

    def test_not_delisted_with_pre_floor_bars_is_complete(self):
        """V2-9：未退市(delist=None) + bar全地板前 → 历史品种 → complete（语义变更）。"""
        from datetime import date
        rows = [("150001.XSHE", 709, 709, date(2007, 9, 21), date(2012, 7, 13))]
        out = self._run(rows, {})
        it = out["items"][0]
        assert it["status"] == "complete" and it["pct"] == 100
        assert out["summary"]["missing"] == 0 and out["summary"]["complete"] == 1

    def test_active_last_after_floor_not_exempt(self):
        """V2-9：活跃标的 last>=地板 → 不豁免，按 pct 正常判定（不误伤）。"""
        from datetime import date
        rows = [("510300.XSHG", 100, 100, date(2021, 1, 1), date(2025, 12, 1))]
        out = self._run(rows, {})
        it = out["items"][0]
        assert it["status"] == "partial" and it["expected"] > 0 and it["pct"] < 100
        assert out["summary"]["complete"] == 0
