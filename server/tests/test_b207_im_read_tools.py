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
    import src.astock_analysis as aa
    from src.im_bot.handlers import execute_read_tool

    class _Engine:
        def __init__(self, *, top_n):
            assert top_n == 5

        def run(self, symbol=None):   # 批210：研判支持按标的，run 新增 symbol 参数
            return [SimpleNamespace(symbol="600000.XSHG", rating="买入", score=0.82,
                                    conclusion="浦发银行 评分=0.820"),
                    SimpleNamespace(symbol="000001.XSHE", rating="持有", score=0.31,
                                    conclusion="平安银行 评分=0.310")]

    monkeypatch.setattr(aa, "DailySelectionEngine", _Engine)
    out = execute_read_tool("get_astock_analysis", {})
    assert "600000.XSHG" in out and "0.82" in out
    assert "待 astock_analysis 运行产出" not in out


def test_finance_tools_gated_to_live_control():
    from src.llm_gateway.gateway import gateway

    viewer = {t["function"]["name"] for t in gateway._filter_tools("viewer", None, {"read"})}
    trader = {t["function"]["name"] for t in
              gateway._filter_tools("trader", None, {"read", "live_control"})}
    assert "query_position" not in viewer and "query_pnl" not in viewer
    assert "query_position" in trader and "query_pnl" in trader
    assert "get_astock_analysis" in viewer   # 研判仍属普通读类


def test_execute_read_tool_rejects_unallowed(monkeypatch):
    import src.data_platform.config_store as cs
    from src.im_bot.handlers import execute_read_tool

    monkeypatch.setattr(cs, "exposure_snapshots", lambda: {"td-xtp": {"pos_value": 1.0}})
    out = execute_read_tool("query_position", {}, allowed={"query_risk_state"})
    assert "未授权" in out and "td-xtp" not in out
