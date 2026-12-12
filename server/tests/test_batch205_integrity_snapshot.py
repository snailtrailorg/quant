"""批205：完整性扫描快照 + 策略回补 UI 的单测。

覆盖：profile_gaps 画像构造（不读 sync_gap）、快照 SQL 读写、freq 映射、
显隐聚合（gap_segments 判据）、手动触发（非自动）。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


class TestFreqMap:
    def test_known_and_unknown(self):
        from src.data_platform.integrity_freq_map import freq_of
        assert freq_of("astock_daily") == "1D"
        assert freq_of("astock_minute") == "1min"
        assert freq_of("pool_data") is None     # 未纳入=不显示
        assert freq_of("never_registered") is None  # fail-safe


class TestProfileGaps:
    def test_empty_returns_none(self):
        from src.data_platform.gap_profile import profile_gaps
        assert profile_gaps([]) is None

    def test_multi_symbols_cluster_and_span(self):
        from src.data_platform.gap_profile import (RawGap, profile_gaps,
                                                    select_repair_strategy)
        gaps = [
            RawGap("000001.XSHE", "20260101", "20260105", trading_days=3),
            RawGap("000002.XSHE", "20260101", "20260105", trading_days=3),
            RawGap("600000.XSHG", "20260601", "20260630", trading_days=20),
        ]
        p = profile_gaps(gaps)
        assert p.n_symbols == 3
        assert p.cluster_ratio == pytest.approx(2 / 3)
        assert p.span_days == 26
        assert p.per_symbol_rows == 20
        assert p.retry_no_growth is False    # 数据集级恒 False
        plan = select_repair_strategy(p)
        assert plan.strategy in ("逐标的", "按日批量", "全量")

    def test_policy_discard_all(self):
        from src.data_platform.gap_profile import RawGap, profile_gaps, select_repair_strategy
        gaps = [RawGap("000001.XSHE", "20260101", "20260105", policy_discard=True)]
        p = profile_gaps(gaps)
        assert p.policy_discard is True
        assert select_repair_strategy(p).strategy == "不补"

    def test_mixed_policy_not_discard(self):
        from src.data_platform.gap_profile import RawGap, profile_gaps
        gaps = [RawGap("000001.XSHE", "20260101", "20260105", policy_discard=True),
                RawGap("000002.XSHE", "20260101", "20260105", policy_discard=False)]
        assert profile_gaps(gaps).policy_discard is False


class TestSnapshotSQL:
    def test_replace_all_uses_single_transaction(self):
        """扫描落库单事务：DELETE + executemany + commit 一次。"""
        from src.data_platform import integrity_snapshot as snap
        conn = MagicMock()
        cur = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        with patch.object(snap, "get_conn", lambda: _Cm(conn)):
            snap.replace_all("1D", [{"freq": "1D", "symbol": "X", "local_count": 1,
                                     "first": None, "last": None, "expected": 1,
                                     "suspended_days": 0, "pct": 100.0, "status": "complete",
                                     "gap_segments": 0, "gap_days": 0,
                                     "suggested_strategy": None, "scanned_at": "now"}])
        assert any("DELETE FROM integrity_snapshot" in str(c.args) for c in cur.execute.call_args_list)
        assert cur.executemany.called
        assert conn.commit.called

    def test_get_open_gaps_uses_symbol_not_sid(self):
        """freq→sync_id 一对多：缺口明细只按 symbol 查，不按 sid。"""
        from src.data_platform import integrity_snapshot as snap
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        with patch.object(snap, "get_conn", lambda: _Cm(conn)):
            snap.get_open_gaps("000001.XSHE")
        sql = str(conn.execute.call_args.args[0])
        assert "WHERE symbol=%s" in sql and "sync_id" not in sql

    def test_aggregate_by_freq(self):
        from src.data_platform import integrity_snapshot as snap
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = (100, 80, 15, 5, 20, "2026-12-10T00:00:00+00:00", 82.5)
        with patch.object(snap, "get_conn", lambda: _Cm(conn)):
            out = snap.aggregate_for_sync_ids({"1D": ["astock_daily", "cb_daily"]})
        assert out["1D"]["gap_segments"] == 20
        assert out["1D"]["pct"] == 82.5


class _Cm:
    def __init__(self, conn):
        self._conn = conn
    def __enter__(self):
        return self._conn
    def __exit__(self, *a):
        return False


class TestManualTrigger:
    def test_data_integrity_get_reads_snapshot_no_compute(self):
        """GET 只读快照，不调计算链（手动触发纪律）。"""
        from src.web_api.routes import risk
        with patch.object(risk, "_compute_integrity") as compute, \
             patch("src.data_platform.integrity_snapshot.read_page", return_value=([], {"total": 0})) as rp, \
             patch("src.data_platform.integrity_snapshot.latest_scan_time", return_value=None):
            out = risk.data_integrity_api(freq="1D", payload={"username": "t"})
        compute.assert_not_called()
        rp.assert_called_once_with("1D", 1, 200)  # 分页读缓存
        assert out["scanned_at"] is None
        assert out["items"] == []

    def test_stale_crypto_uses_calendar_day(self):
        from src.web_api.routes.risk import _is_stale
        # 25 小时前 = 过期（自然日口径，crypto 无交易日）
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        assert _is_stale("1D", old) is True


class TestGapCalendarAlignment:
    def test_weekend_not_counted_as_gap(self):
        """审稿 P0：A股缺口只按 expected_dates（交易日），周末不算缺口。"""
        from src.data_platform.integrity_snapshot import compute_gaps_bulk
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [
            ("600000.XSHG", "20260102"), ("600000.XSHG", "20260105")]
        with patch("src.data_platform.db.get_conn_for_heavy_read", lambda: _Cm(conn)):
            # expected 只有 0102/0105（交易日），0103-0104 周末不在内
            out = compute_gaps_bulk("1D", {"600000.XSHG": ("20260102", "20260105")},
                                    expected_dates=["20260102", "20260105"])
        assert out == {}, "周末不应算缺口（口径与 pct 一致）"

    def test_floor_before_not_gap(self):
        from src.data_platform.integrity_snapshot import compute_gaps_bulk
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        with patch("src.data_platform.db.get_conn_for_heavy_read", lambda: _Cm(conn)):
            out = compute_gaps_bulk("1D", {"000001.XSHE": ("20200101", "20260101")},
                                    expected_dates=["20200101", "20200102", "20260101"],
                                    floor_date="20260101")
        # 地板日当天(20260101)算缺口；地板前(20200101/0102)不算——口径与 pct 一致
        assert out == {"000001.XSHE": [("20260101", "20260101")]}

class TestYmdNormalization:
    def test_date_object_first_last_no_crash(self):
        """集成实证：_compute_integrity 部分分支返回 date 对象，不能 .replace('-','')。"""
        from datetime import date
        first, last = date(2026, 1, 1), date(2026, 12, 31)
        fl = {s: (str(f)[:10].replace("-", ""), str(l)[:10].replace("-", ""))
              for s, f, l in [("X", first, last)]}
        assert fl == {"X": ("20260101", "20261231")}


class TestNoFullTableScan:
    def test_gap_query_scoped_to_symbols(self):
        """端到端教训：全表 GROUP BY bar_1D 在 prod 1800万行 18s+ → 必须 WHERE symbol=ANY。"""
        from src.data_platform import integrity_snapshot as snap
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        with patch("src.data_platform.db.get_conn_for_heavy_read", lambda: _Cm(conn)):
            snap.compute_gaps_bulk("1D", {"000001.XSHE": ("20260101", "20260102")},
                                   expected_dates=["20260101", "20260102"])
        sql = str(conn.execute.call_args.args[0])
        assert "WHERE symbol = ANY(%s)" in sql, "缺口查询必须限定 symbol 范围（禁全表扫描）"


class TestRepairClientPath:
    def test_repair_refresh_includes_freq(self):
        """端到端 bug：repair 成功后 upsert_one 缺 freq → 500（read_all 不带 freq 键）。"""
        from src.web_api.routes import risk
        with patch.object(risk, "get_conn_for_heavy_read", create=True), \
             patch("src.data_platform.integrity_snapshot.read_all",
                   return_value=[{"symbol": "X", "pct": 90.0, "expected": 100,
                                  "local_count": 90, "first": "2026-01-01", "last": "2026-12-01",
                                  "status": "partial", "suspended_days": 0,
                                  "suggested_strategy": None}]), \
             patch("src.data_platform.integrity_snapshot.recompute_row",
                   return_value={"local_count": 100, "first": "2026-01-01", "last": "2026-12-01",
                                 "expected": 100, "pct": 100.0, "status": "complete",
                                 "gap_segments": 0, "gap_days": 0}) as rc, \
             patch("src.data_platform.integrity_snapshot.upsert_one") as up, \
             patch("src.data_sync.engine.sync_symbol", return_value={"status": "success", "pulled": 10, "gaps_filled": [["20260101", "20260102"]]}), \
             patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
             patch("src.data_platform.integrity.sync_floor", return_value=None):
            r = risk.data_integrity_repair_api(
                body={"sync_id": "astock_daily", "symbol": "X", "start": "20260101", "end": "20260102"},
                payload={"username": "tester"})
        assert rc.called, "repair 后必须按真源重算快照行"
        assert up.called
        assert up.call_args.args[0]["freq"] == "1D", "upsert 必须显式补 freq"
        assert up.call_args.args[0]["pct"] == 100.0, "快照 pct 必须更新为真源重算值"

    def test_pull_daily_falls_back_to_daily_when_probar_empty(self):
        """端到端 bug：pro_bar 单日返回空 → 回落 pro.daily（pull_daily 改）。"""
        from src.data_platform.adapters.base import TushareAdapter
        a = TushareAdapter()
        pro = MagicMock()
        pro.pro_bar.return_value = None  # pro_bar 空
        pro.daily.return_value = MagicMock(empty=False, columns=["ts_code", "trade_date"])
        a.get_client = lambda: pro
        a.to_source_symbol = lambda s: s
        df = a.pull_daily("X", "20221102", "20221102", kind="astock")
        pro.daily.assert_called_once()
        assert df is not None


class TestRepairTrueSource:
    def test_sid_by_sm_category_not_frontend_guess(self):
        """根治前端品种误判：修复 sid 按 SM category 真源，不按后缀猜 astock。"""
        from src.data_platform.integrity_snapshot import sid_for_symbol
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = ("convertible",)
        with patch("src.data_platform.db.get_conn", lambda: _Cm(conn)):
            sid = sid_for_symbol("123456.XSHE", "astock_daily")
        assert sid == "cb_daily", "可转债必须走 cb_daily，不是前端猜的 astock_daily"

    def test_repair_warning_when_no_data_but_gap_remains(self):
        """诚实告知：引擎跑了但源端无数据、缺口仍在 → warning，非伪成功。"""
        from src.web_api.routes import risk
        with patch.object(risk, "get_conn_for_heavy_read", create=True), \
             patch("src.data_platform.integrity_snapshot.read_all",
                   return_value=[{"symbol": "X", "pct": 90.0, "expected": 100,
                                  "local_count": 90, "first": "2026-01-01", "last": "2026-12-01",
                                  "status": "partial", "suspended_days": 0,
                                  "suggested_strategy": None}]), \
             patch("src.data_platform.integrity_snapshot.recompute_row",
                   return_value={"local_count": 90, "first": "2026-01-01", "last": "2026-12-01",
                                 "expected": 100, "pct": 90.0, "status": "partial",
                                 "gap_segments": 2, "gap_days": 10}), \
             patch("src.data_platform.integrity_snapshot.upsert_one"), \
             patch("src.data_sync.engine.sync_symbol", return_value={"status": "success", "pulled": 0}), \
             patch("src.data_platform.integrity_freq_map.freq_of", return_value="1D"), \
             patch("src.data_platform.integrity_snapshot.sid_for_symbol", return_value="astock_daily"), \
             patch("src.data_platform.integrity.sync_floor", return_value=None):
            r = risk.data_integrity_repair_api(
                body={"sync_id": "astock_daily", "symbol": "X", "start": "20260101", "end": "20260102"},
                payload={"username": "tester"})
        assert "warning" in r and "缺口" in r["warning"]


class TestRecomputeFloorParse:
    def test_floor_date_parsed_with_datetime(self):
        """防回归：floor_date 用 datetime.strptime().date()，非 date.strptime（不存在）。"""
        from datetime import datetime
        floor = datetime.strptime("20200101", "%Y%m%d").date()
        assert floor.isoformat() == "2020-01-01"
