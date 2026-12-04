"""批210：研判按标的——代码/中文名匹配、经 im_bot 工具透传。"""
from types import SimpleNamespace

import pandas as pd


def _df():
    return pd.DataFrame([
        {"ts_code": "600000.SH", "name": "浦发银行", "score": 0.9},
        {"ts_code": "603118.SH", "name": "共进股份", "score": 0.4},
        {"ts_code": "000001.SZ", "name": "平安银行", "score": 0.1},
    ])


def test_match_by_code_and_chinese_name():
    from src.astock_analysis.analysis import match_symbol_rows
    assert list(match_symbol_rows(_df(), "603118.SH")["name"]) == ["共进股份"]
    assert list(match_symbol_rows(_df(), "共进股份")["name"]) == ["共进股份"]
    assert len(match_symbol_rows(_df(), None)) == 3


def test_handlers_pass_symbol_and_show_detail(monkeypatch):
    """批211：研判工具转接个股 AI 分析（原批210 的全市场过滤已不作为工具数据源）。"""
    import src.astock_analysis.stock_ai as sd
    from src.im_bot.handlers import execute_read_tool

    seen = {}

    def _analyze(symbol, role="analyst", caller=""):
        seen["symbol"] = symbol
        return "共进股份(通信设备) 收14.12 评分=0.500; 风险信号多于催化"

    monkeypatch.setattr(sd, "analyze_stock_text", _analyze)
    # 生产 tool_call 的 arguments 是 JSON 字符串
    out = execute_read_tool("get_astock_analysis", '{"symbol":"共进股份"}')
    assert seen["symbol"] == "共进股份" and "评分" in out
    # 非法 JSON → 无 symbol → 提示指定标的，不得崩
    assert "请告诉我要研判的标的" in execute_read_tool("get_astock_analysis", "not-json")

def test_run_uses_market_wide_rating_for_single_symbol(monkeypatch):
    """单标的 rating 用全市场分位：最低分标的应 AVOID，不能恒 BUY。"""
    import src.astock_analysis.analysis as am
    import src.data_platform.db as db

    cols = ["snap", "ts_code", "name", "industry", "close", "net_mf_pct", "lg_flow_pct",
            "winner_rate", "ma_dev", "lo20", "hi20"]
    # 引擎要求每个因子列 notna >= 30（防数据不足跳过），故造 32 行
    rows = [
        (f"2026-01-{i%28+1:02d}", f"00000{i}.SZ", f"测试{i}", "行业", 10.0,
         0.5, 0.5, 0.5, 0.5, 9.5, 10.5)
        for i in range(31)
    ] + [("2026-01-01", "603118.SH", "共进股份", "通信设备", 10.0, 0.1, 0.1, 0.1, 0.1, 9.5, 10.5)]

    class _Cur:
        description = [SimpleNamespace(name=c) for c in cols]
        def execute(self, *a, **kw): pass
        def fetchall(self): return rows
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class _Conn:
        def cursor(self): return _Cur()
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(db, "get_conn", lambda: _Conn())
    monkeypatch.setattr(am, "_load_selection_weights", lambda: {})
    res = am.DailySelectionEngine(top_n=5).run(symbol="共进股份")
    assert len(res) == 1 and res[0].symbol == "603118.SH"
    assert res[0].rating == "AVOID"   # 全市场最低分；top 内分位会误判 BUY


def test_chat_tool_handles_bad_json_and_shows_conclusion(monkeypatch):
    """批211：chat 研判工具转接个股 AI 分析，非法 JSON→提示指定标的。"""
    import src.astock_analysis.stock_ai as sd
    from src.web_api.routes.chat import _execute_readonly_tool

    seen = []

    def _analyze(symbol, role="analyst", caller=""):
        seen.append(symbol)
        return "共进股份(通信设备) 收14.12 评分=0.500; 风险信号多于催化"

    monkeypatch.setattr(sd, "analyze_stock_text", _analyze)
    out = _execute_readonly_tool("get_astock_analysis", "not-json")
    assert seen == [] and "请告诉我要研判的标的" in out
    out = _execute_readonly_tool("get_astock_analysis", '{"symbol":"共进股份"}')
    assert seen == ["共进股份"] and "评分" in out
