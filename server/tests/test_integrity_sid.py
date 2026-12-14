"""V2-5：完整性按 sid 拆页签——层1契约 + 扫描隔离（全 mock，不连真 DB）。

覆盖：INTEGRITY_CHECKABLE 三守卫、symbols_for_sid↔sid_for_integrity_row 双向、
read_page(sid=) 过滤、replace_all 按 symbol 删（幽灵行不撞 UNIQUE）、
scan 端点 sid 必填/校验、warning 计数、单 sid 覆盖隔离。
"""
from contextlib import contextmanager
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
    def test_delete_by_symbol_not_by_sid(self):
        conn = MagicMock()
        cur = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        conn.__enter__ = lambda self: self
        conn.__exit__ = lambda self, *a: False
        rows = [{"freq": "1D", "sid": "astock_daily", "symbol": "600000.SH",
                 "local_count": 250, "first": None, "last": None, "expected": 250,
                 "suspended_days": 0, "pct": 100.0, "status": "complete", "gap_segments": 0,
                 "gap_days": 0, "suggested_strategy": None, "scanned_at": "t"}]
        with patch("src.data_platform.integrity_snapshot.get_conn", lambda: _cm(conn)):
            snap.replace_all("1D", rows)
        delete_sql = cur.execute.call_args_list[0].args[0]
        assert "symbol=ANY" in delete_sql and "sid=" not in delete_sql
        # INSERT 带 sid 列
        insert_sql = cur.executemany.call_args.args[0]
        assert "sid" in insert_sql and "%(sid)s" in insert_sql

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
        with patch.object(risk_mod, "_compute_integrity", return_value=result), \
             patch("src.data_sync.sync_lock.SyncLock") as SL, \
             patch("src.data_platform.integrity_snapshot.sid_for_integrity_rows", return_value=rows), \
             patch("src.data_platform.integrity_snapshot.replace_all") as rep:
            SL.return_value.__enter__.return_value.acquired = True
            out = risk_mod.scan_integrity_api(freq="1D", sid="astock_daily", payload={"role": "admin"})
        assert out["warning"] == 2
        assert rep.called


class TestSyncConfigIntegrity:
    """复审 P0 回归钉：/sync/config 非空完整性聚合时 _is_stale不得NameError（局部 import 被误删过）。"""
    def test_config_with_integrity_computes_stale(self):
        from types import SimpleNamespace
        from src.web_api.routes import sync as sync_routes
        row = ("trade_cal", "交易日历", "pro.trade_cal", "trade_cal", "full", "0 9 1 * *",
               "none", True, None, None, 0, "idle", "", "tushare", True, None, None)
        conn = MagicMock()
        conn.__enter__.return_value.execute.return_value = SimpleNamespace(fetchall=lambda: [row])
        agg = {"trade_cal": {"pct": 95.0, "scanned_at": "2026-12-14T00:00:00+00:00"}}
        with patch.object(sync_routes, "get_conn", return_value=conn), \
             patch("src.data_platform.integrity_snapshot.aggregate_for_sync_ids", return_value=agg):
            out = sync_routes.list_sync_config()
        assert out[0]["integrity"]["stale"] is False   # 非空 agg → truthy 分支必算 stale（曾NameError）
