"""批211：个股研判接真正的 AI 分析——helper 复用、缓存、权限门。"""
from types import SimpleNamespace


def test_helper_cache_hit_skips_llm(monkeypatch):
    import src.data_platform.stock_detail as sd
    import src.astock_analysis.stock_ai as ai

    monkeypatch.setattr(sd, "analyze_cache_get", lambda code: "缓存的分析文本")
    def boom(*a, **kw):
        raise AssertionError("缓存命中不应调 LLM")
    import src.llm_gateway.gateway as gw
    monkeypatch.setattr(gw, "gateway", SimpleNamespace(chat=boom))
    assert ai.analyze_stock_text("603118.XSHG") == "缓存的分析文本"


def test_helper_no_cache_calls_llm_and_writes_cache(monkeypatch):
    import src.data_platform.stock_detail as sd
    import src.astock_analysis.stock_ai as ai
    import src.llm_gateway.gateway as gw

    seen = {}
    monkeypatch.setattr(sd, "analyze_cache_get", lambda code: None)
    monkeypatch.setattr(sd, "get_stock_detail", lambda sym: {
        "ts_code": "603118.SH", "name": "共进股份", "industry": "通信设备",
        "in_pool": True, "quote": {"last": 14.12, "pct_chg": -4.53},
        "moneyflow": [], "chips": {}, "finance": {}, "events": [], "name_changes": []})
    monkeypatch.setattr(sd, "analyze_cache_set", lambda code, text: seen.setdefault("cached", text))

    class _GW:
        def chat(self, *, messages, role, caller, tools):
            seen["caller"] = caller
            seen["tools"] = tools
            seen["prompt"] = messages[-1]["content"]
            return SimpleNamespace(content="共进股份 AI 分析文本")

    monkeypatch.setattr(gw, "gateway", _GW())
    out = ai.analyze_stock_text("603118.XSHG", caller="test")
    assert out == "共进股份 AI 分析文本"
    assert seen["cached"] == out and seen["caller"] == "test" and seen["tools"] == []
    assert "共进股份" in seen["prompt"] and "14.12" in seen["prompt"]


def test_web_analyze_endpoint_reuses_helper(monkeypatch):
    """Web 端点与 IM 工具共用 analyze_stock_text 真源。"""
    import src.data_platform.stock_detail as sd
    import src.astock_analysis.stock_ai as ai
    import src.web_api.routes.stock as stock_route
    import src.web_api.auth as auth

    seen = {}
    def _fake(sym, role="analyst", caller=""):
        seen["sym"] = sym
        return "ai文本"
    monkeypatch.setattr(ai, "analyze_stock_text", _fake)
    monkeypatch.setattr(sd, "analyze_cache_get", lambda code: None)
    monkeypatch.setattr(auth, "audit_log", lambda *a, **kw: None)
    out = stock_route.analyze_stock_api("603118.XSHG", payload={"role": "analyst", "username": "u"})
    assert seen["sym"] == "603118.XSHG" and out["analysis"] == "ai文本" and out["cached"] is False


def test_permission_gate_strategy_control():
    from src.llm_gateway.gateway import gateway

    names = lambda perms, role: {t["function"]["name"] for t in gateway._filter_tools(role, None, perms)}
    assert "get_astock_analysis" in names({"read", "strategy_control"}, "analyst")
    assert "get_astock_analysis" not in names({"read"}, "analyst")   # 群聊钳 read / viewer
    assert "get_astock_analysis" in names(None, "trader")            # 旧 role 档位
    assert "get_astock_analysis" not in names(None, "viewer")
