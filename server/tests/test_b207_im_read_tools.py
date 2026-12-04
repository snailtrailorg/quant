"""批207：飞书只读工具接真实数据源（持仓/盈亏/研判）。"""
from datetime import datetime
from types import SimpleNamespace


def test_query_position_from_snapshots(monkeypatch):
    import src.data_platform.config_store as cs
    from src.im_bot.handlers import execute_read_tool

    monkeypatch.setattr(cs, "exposure_snapshots", lambda: {
        "td-xtp": {"pos_value": 206790.6, "snap": (300000.0, 1200.0, datetime.now())}})
    out = execute_read_tool("query_position", {})
    assert "206790.60" in out and "td-xtp" in out
    assert "未接入实盘" not in out


def test_query_pnl_from_snapshots(monkeypatch):
    import src.data_platform.config_store as cs
    from src.im_bot.handlers import execute_read_tool

    monkeypatch.setattr(cs, "exposure_snapshots", lambda: {
        "td-xtp": {"pos_value": 206790.6,
                   "snap": (300000.0, 1234.5, datetime.now())}})
    out = execute_read_tool("query_pnl", {})
    assert "+1234.50" in out and "300000.00" in out
    assert "未接入实盘" not in out


def test_query_position_empty(monkeypatch):
    import src.data_platform.config_store as cs
    from src.im_bot.handlers import execute_read_tool

    monkeypatch.setattr(cs, "exposure_snapshots", lambda: {})
    assert execute_read_tool("query_position", {}) == "无持仓数据"


def test_astock_analysis_from_engine(monkeypatch):
    """批211：研判工具接个股 AI 分析（非全市场选股）。"""
    import src.astock_analysis.stock_ai as sd
    from src.im_bot.handlers import execute_read_tool

    seen = {}

    def _analyze(symbol, role="analyst", caller=""):
        seen["symbol"] = symbol
        seen["caller"] = caller
        return "共进股份(通信设备) 收14.12 评分=0.5; 趋势偏弱"

    monkeypatch.setattr(sd, "analyze_stock_text", _analyze)
    out = execute_read_tool("get_astock_analysis", '{"symbol":"603118"}')
    assert seen["symbol"] == "603118" and "趋势偏弱" in out
    assert "请告诉我要研判的标的" in execute_read_tool("get_astock_analysis", "{}")

def test_finance_tools_gated_to_live_control():
    from src.llm_gateway.gateway import gateway

    viewer = {t["function"]["name"] for t in gateway._filter_tools("viewer", None, {"read"})}
    trader = {t["function"]["name"] for t in
              gateway._filter_tools("trader", None, {"read", "live_control"})}
    assert "query_position" not in viewer and "query_pnl" not in viewer
    assert "query_position" in trader and "query_pnl" in trader
    assert "get_astock_analysis" not in viewer   # 批211：研判收口到 strategy_control


def test_execute_read_tool_rejects_unallowed(monkeypatch):
    import src.data_platform.config_store as cs
    from src.im_bot.handlers import execute_read_tool

    monkeypatch.setattr(cs, "exposure_snapshots", lambda: {"td-xtp": {"pos_value": 1.0}})
    out = execute_read_tool("query_position", {}, allowed={"query_risk_state"})
    assert "未授权" in out and "td-xtp" not in out
