"""批208：分市场频次闸——规则分段独立、计数按 market 分桶、失败 fail-closed。"""
from src.risk_control import risk as risk_mod
from src.risk_control.risk import DEFAULT_RULES, RiskControl


def _rc():
    rc = RiskControl.__new__(RiskControl)   # 只测 helper，绕过/redis/DB 初始化
    rc._rules = RiskControl._merged_rules(None)
    return rc


def test_rules_per_market_independent():
    assert DEFAULT_RULES["etf_conv"]["max_trades_per_day"] == 20
    assert DEFAULT_RULES["crypto"]["max_trades_per_day"] == 10


def _fake_conn(monkeypatch, count):
    seen = {}

    class _Cur:
        def execute(self, sql, params):
            seen["sql"], seen["params"] = sql, params
            return self

        def fetchone(self):
            return (count,)
    class _Conn:
        def __enter__(self): return _Cur()
        def __exit__(self, *a): return False
    monkeypatch.setattr(risk_mod, "get_conn", lambda: _Conn())
    return seen


def test_crypto_gate_rejects_and_uses_market_bucket(monkeypatch):
    seen = _fake_conn(monkeypatch, 10)
    out = _rc()._check_daily_trade_count(
        {"symbol": "BTCUSDT.XBIN", "strategy_id": "s1", "action": "BUY"},
        DEFAULT_RULES["crypto"], "crypto")
    assert out is not None and not out.approved
    assert out.rule == "MAX_TRADES_PER_DAY"
    assert "LIKE ANY" in seen["sql"]                 # 加密桶
    assert set(seen["params"][2]) == {"%.XBIN", "%.XOKX", "%.BINANCE", "%.OKX", "%PERP"}


def test_etf_gate_uses_own_threshold_and_bucket(monkeypatch):
    seen = _fake_conn(monkeypatch, 19)   # 未达 A 股 20
    out = _rc()._check_daily_trade_count(
        {"symbol": "600000.XSHG", "strategy_id": "s1", "action": "BUY"},
        DEFAULT_RULES["etf_conv"], "etf_conv")
    assert out is None
    assert "NOT LIKE ALL" in seen["sql"]             # A 股桶


def test_count_failure_fail_closed(monkeypatch):
    def boom():
        raise RuntimeError("PG down")
    monkeypatch.setattr(risk_mod, "get_conn", boom)
    out = _rc()._check_daily_trade_count(
        {"symbol": "BTCUSDT.XBIN", "strategy_id": "s1"},
        DEFAULT_RULES["crypto"], "crypto")
    assert out is not None and not out.approved and out.rule == "TRADE_COUNT_ERROR"


def test_crypto_param_in_schema():
    from src.risk_control.risk_schema import RISK_PARAM_SCHEMA
    keys = {p["key"] for p in RISK_PARAM_SCHEMA["crypto"]["params"]}
    assert "max_trades_per_day" in keys
