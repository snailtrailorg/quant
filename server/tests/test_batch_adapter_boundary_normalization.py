"""格式归一职责下沉到 adapter 边界的回归测试（2026-12-09，方案 A）。

根因：engine 把内部 vt 形态（000557.XSHE）传给 TushareAdapter.pull_daily，
而 Tushare pro 要源格式（000557.SZ）→ 返回空 → sync_symbol auto 误判 uptodate。
修法：归一在 adapter 类方法入口（有 to_source_symbol 注册接口）统一做，engine 零形态知识。

覆盖：
1. TushareAdapter.pull_daily / pull_minute / pull_adj_factor 入口幂等归一（vt→源）。
2. engine.backfill_symbol / sync_symbol 传原始形态（不自行归一）——职责不回潮。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def _adapter():
    from src.data_platform.adapters.base import TushareAdapter
    a = TushareAdapter()
    a._pro = MagicMock()
    return a, a._pro


class TestTushareAdapterBoundaryNormalization:
    """adapter 入口归一：vt 形态与源格式都到达 pro 的是源格式。"""

    def test_pull_daily_vt_to_source(self):
        a, pro = _adapter()
        pro.pro_bar.return_value = pd.DataFrame({"trade_date": ["20260102"], "close": [1.0]})
        with patch.object(a, "get_client", return_value=pro):
            a.pull_daily("000557.XSHE", "20260101", "20260105")
        assert pro.pro_bar.call_args.kwargs["ts_code"] == "000557.SZ"

    def test_pull_daily_source_idempotent(self):
        a, pro = _adapter()
        pro.pro_bar.return_value = pd.DataFrame({"trade_date": ["20260102"], "close": [1.0]})
        with patch.object(a, "get_client", return_value=pro):
            a.pull_daily("000557.SZ", "20260101", "20260105")
        assert pro.pro_bar.call_args.kwargs["ts_code"] == "000557.SZ"

    def test_pull_minute_vt_to_source(self):
        a, pro = _adapter()
        df = pd.DataFrame({"trade_time": ["2026-01-02 09:31:00"], "close": [1.0]})
        pro.stk_mins.return_value = df
        with patch.object(a, "get_client", return_value=pro):
            a.pull_minute("000557.XSHE", "1min", "20260101 00:00:00", "20260105 15:00:00")
        assert pro.stk_mins.call_args.kwargs["ts_code"] == "000557.SZ"

    def test_pull_adj_factor_vt_to_source(self):
        a, pro = _adapter()
        pro.adj_factor.return_value = pd.DataFrame(
            {"ts_code": ["000557.SZ"], "trade_date": ["20260102"], "adj_factor": [1.0]})
        with patch.object(a, "get_client", return_value=pro):
            a.pull_adj_factor(symbol="000557.XSHE", start="20260101", end="20260105")
        assert pro.adj_factor.call_args.kwargs["ts_code"] == "000557.SZ"

    def test_unknown_suffix_still_fails_loud(self):
        """边界归一不吞异常：未知后缀照常 ValueError（不猜标的）。"""
        a, pro = _adapter()
        with patch.object(a, "get_client", return_value=pro):
            with pytest.raises(ValueError):
                a.pull_daily("000557.XXXX", "20260101", "20260105")
        pro.pro_bar.assert_not_called()


class TestEngineNoShapeKnowledge:
    """engine 不碰形态：backfill/sync 把原始形态透传给 adapter（adapterself 归一）。"""

    def test_backfill_passes_raw_vt_to_adapter(self):
        from src.data_sync import engine as eng
        fa = MagicMock()
        fa.provider = "tushare"
        fa.pull_daily.return_value = pd.DataFrame(
            {"trade_date": ["20260102"], "close": [1.0]})
        fa.pull_adj_factor.return_value = None
        fa.to_bar_rows.return_value = []
        meta = ("1D", "bar_1D", "astock", "daily")
        with patch.object(eng, "_get_pro_api",
                          return_value=(fa, meta[2], meta[0], meta[3])), \
             patch.object(eng, "_get_rate_ds", return_value="tushare"), \
             patch("src.data_platform.rate_limit.rate_limit_context"), \
             patch("src.data_platform.db.save_bars_overwrite", return_value=0):
            eng.backfill_symbol("astock_daily", "000557.XSHE", "20260101", "20260105")
        # engine 传原始 vt 形态，不做源格式转换（转换是 adapter 的事）
        assert fa.pull_daily.call_args.args[0] == "000557.XSHE"
        fa.to_source_symbol.assert_not_called()

    def test_sync_symbol_passes_raw_vt_to_adapter(self):
        from src.data_sync import engine as eng
        fa = MagicMock()
        fa.provider = "tushare"
        fa.to_source_symbol.return_value = "000557.SZ"  # 真实 adapter 会归一
        fa.pull_daily.return_value = pd.DataFrame(
            {"trade_date": ["20260102"], "close": [1.0]})
        fa.to_bar_rows.return_value = []
        # 本地有数据 → auto 走 _find_gaps（mock 返回空缺口，只断言传参）
        meta = ("1D", "bar_1D", "astock", "daily")
        with patch.object(eng, "_get_pro_api",
                          return_value=(fa, meta[2], meta[0], meta[3])), \
             patch.object(eng, "_local_bar_range", return_value=("20260101", "20260105", 1)), \
             patch.object(eng, "_find_gaps", return_value=[("20260102", "20260102")]), \
             patch.object(eng, "_get_rate_ds", return_value="tushare"), \
             patch("src.data_platform.rate_limit.rate_limit_context"), \
             patch.object(eng, "_fetch_and_save", return_value=fa.pull_daily.return_value) as fetch:
            eng.sync_symbol("astock_daily", "000557.XSHE", mode="auto")
        # engine 传原始 vt 形态给 _fetch_and_save（后者转交 adapter.pull_daily）
        assert fetch.call_args.args[1] == "000557.XSHE"
