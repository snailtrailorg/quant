"""2026-12-09 两处修复的回归测试：

1. backfill_symbol 格式归一 —— 入参可为 vt 形态或源格式，统一经 adapter.to_source_symbol
   （注册接口，engine 零 tushare 专有逻辑）；两种形态都到达 pull_daily 的是源格式。
2. sync_floor() 读 system_config.sync_floor_default（含 TTL 缓存 + 坏值 fail-open）。
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# ① backfill_symbol 格式归一（vt 入参 → 源格式，走注册接口）
# ---------------------------------------------------------------------------

class _FakeAdapter:
    provider = "tushare"
    calls: list[tuple] = []

    def to_source_symbol(self, symbol: str) -> str:
        # 模拟 tushare 的幂等归一（vt→ts，源格式原样返回）
        return symbol.replace(".XSHE", ".SZ").replace(".XSHG", ".SH")

    def pull_daily(self, symbol, start, end, kind=None):
        self.calls.append((symbol, start, end, kind))
        import pandas as pd
        return pd.DataFrame({"trade_date": ["20260102"], "close": [1.0]})

    def pull_adj_factor(self, symbol, start, end):
        return None  # 因子降级路径（COALESCE 兜底）

    def to_bar_rows(self, df, freq, adj_map=None):
        return []  # 写库由 save_bars_overwrite mock 接管，行数不影响格式断言


def test_backfill_symbol_vt_input_normalized_via_adapter():
    from src.data_sync import engine as eng
    fa = _FakeAdapter(); fa.calls = []
    meta = ("1D", "bar_1D", "astock", "daily")  # (freq,table,kind,bar_type) -> _get_pro_api 返回 (adapter,kind,freq,bar_type)
    with patch.object(eng, "_get_pro_api", return_value=(fa, meta[2], meta[0], meta[3])), \
         patch.object(eng, "_get_rate_ds", return_value="tushare"), \
         patch("src.data_platform.rate_limit.rate_limit_context"), \
         patch("src.data_platform.db.save_bars_overwrite", return_value=1), \
         patch.object(fa, "pull_adj_factor", side_effect=RuntimeError("no adj")):
        r = eng.backfill_symbol("astock_daily", "000557.XSHE", "20260101", "20260105")
    assert r["status"] == "success"
    assert fa.calls[0][0] == "000557.SZ", fa.calls  # vt → 源格式


def test_backfill_symbol_source_format_idempotent():
    from src.data_sync import engine as eng
    fa = _FakeAdapter(); fa.calls = []
    meta = ("1D", "bar_1D", "astock", "daily")  # (freq,table,kind,bar_type) -> _get_pro_api 返回 (adapter,kind,freq,bar_type)
    with patch.object(eng, "_get_pro_api", return_value=(fa, meta[2], meta[0], meta[3])), \
         patch.object(eng, "_get_rate_ds", return_value="tushare"), \
         patch("src.data_platform.rate_limit.rate_limit_context"), \
         patch("src.data_platform.db.save_bars_overwrite", return_value=1), \
         patch.object(fa, "pull_adj_factor", side_effect=RuntimeError("no adj")):
        r = eng.backfill_symbol("astock_daily", "000557.SZ", "20260101", "20260105")
    assert r["status"] == "success"
    assert fa.calls[0][0] == "000557.SZ"  # 源格式幂等


def test_backfill_symbol_uses_registered_interface(monkeypatch):
    """engine 不得自行写 tushare 后缀映射——必须调 adapter.to_source_symbol。"""
    from src.data_sync import engine as eng
    fa = _FakeAdapter(); fa.calls = []
    called = []
    def _norm(s):
        called.append(s)
        return "000557.SZ"
    monkeypatch.setattr(fa, "to_source_symbol", _norm)
    meta = ("1D", "bar_1D", "astock", "daily")  # (freq,table,kind,bar_type) -> _get_pro_api 返回 (adapter,kind,freq,bar_type)
    with patch.object(eng, "_get_pro_api", return_value=(fa, meta[2], meta[0], meta[3])), \
         patch.object(eng, "_get_rate_ds", return_value="tushare"), \
         patch("src.data_platform.rate_limit.rate_limit_context"), \
         patch("src.data_platform.db.save_bars_overwrite", return_value=1), \
         patch.object(fa, "pull_adj_factor", side_effect=RuntimeError("no adj")):
        eng.backfill_symbol("astock_daily", "000557.XSHE", "20260101", "20260105")
    assert called == ["000557.XSHE"]  # 注册接口被调用，非 engine 内联转换


# ---------------------------------------------------------------------------
# ② sync_floor 读取（TTL 缓存 + 坏值 fail-open）
# ---------------------------------------------------------------------------

def test_sync_floor_reads_config(monkeypatch):
    from src.data_platform import integrity
    integrity._FLOOR_CACHE = None
    rows = [("2020-01-01",)]
    conn = MagicMock()
    conn.execute.return_value.fetchone.side_effect = rows
    monkeypatch.setattr("src.data_platform.db.get_conn",
                        lambda: MagicMock(__enter__=lambda s: conn,
                                          __exit__=lambda s, *a: False))
    assert integrity.sync_floor() == date(2020, 1, 1)


def test_sync_floor_bad_value_fail_open(monkeypatch, caplog):
    from src.data_platform import integrity
    integrity._FLOOR_CACHE = None
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = ("garbage",)
    monkeypatch.setattr("src.data_platform.db.get_conn",
                        lambda: MagicMock(__enter__=lambda s: conn,
                                          __exit__=lambda s, *a: False))
    assert integrity.sync_floor() is None
    assert any("sync_floor_default" in r.getMessage() for r in caplog.records)


def test_sync_floor_ttl_cache(monkeypatch):
    from src.data_platform import integrity
    integrity._FLOOR_CACHE = None
    calls = []
    conn = MagicMock()
    def _fetch(sql, p=None):
        calls.append(sql)
        r = MagicMock(); r.fetchone.return_value = ("2020-01-01",); return r
    conn.execute.side_effect = _fetch
    monkeypatch.setattr("src.data_platform.db.get_conn",
                        lambda: MagicMock(__enter__=lambda s: conn,
                                          __exit__=lambda s, *a: False))
    assert integrity.sync_floor() == date(2020, 1, 1)
    assert integrity.sync_floor() == date(2020, 1, 1)
    assert len(calls) == 1  # TTL 内只读一次
