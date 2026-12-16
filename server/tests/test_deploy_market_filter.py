"""批192b · deploy_markets 三处过滤守门（SA4 期望态 / hub 订阅 / Web 列表）。

行为级断言 + called_once 钉生产代码真调用；单市场真触发、双市场 no-op；突变必红。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.quant_common.markets import MARKETS


# ---------- S1/S2: SA4 期望态 ----------

def _desired(conn):
    from src.scheduler.tasks import _desired_units
    return _desired_units(conn)


def test_sa4_single_market_filters_hub_and_td():
    conn = MagicMock()
    # live_task：astock 任务 + crypto 任务
    with patch("src.quant_common.deploy_config.load_deploy_markets", return_value=("astock",)) as ld, \
         patch("src.scheduler.tasks._sa4_strategy_unit_files", return_value=[]), \
         patch("src.strategy_framework.md_gateway.list_md_gateway_providers", return_value=["xtp", "binance_perp"]), \
         patch("src.registry.registered", return_value=[]), \
         patch("src.providers.ensure_registered"), \
         patch("src.data_platform.config_store.exec_interface_codes", return_value=["td-xtp", "td-binance-perp"]):
        conn.execute.side_effect = None
        def execute(sql, params=None):
            r = MagicMock()
            if "live_task WHERE status='running'" in sql:
                r.fetchall.return_value = [(1, "600000.XSHG"), (2, "BTCUSDT.XBIN")]
            elif "DISTINCT strategy_id" in sql:
                r.fetchall.return_value = []
            elif "market_interface" in sql:
                r.fetchall.return_value = [("md-xtp", "astock"), ("md-binance-perp", "crypto")]
            return r
        conn.execute.side_effect = execute
        units = _desired(conn)
    names = [u for u, _ in units]
    assert "quant-md-hub@md-xtp.service" in names
    assert "quant-md-hub@md-binance-perp.service" not in names
    assert "quant-td-exec@td-xtp.service" in names
    assert "quant-td-exec@td-binance-perp.service" not in names
    assert "quant-live-task@1.service" in names
    assert "quant-live-task@2.service" not in names   # crypto symbol 入单市场被滤
    ld.assert_called_once()


def test_sa4_dual_market_noop():
    conn = MagicMock()
    def execute(sql, params=None):
        r = MagicMock()
        if "live_task WHERE status='running'" in sql:
            r.fetchall.return_value = [(1, "600000.XSHG"), (2, "BTCUSDT.XBIN")]
        elif "DISTINCT strategy_id" in sql:
            r.fetchall.return_value = []
        elif "market_interface" in sql:
            r.fetchall.return_value = [("md-xtp", "astock"), ("md-binance-perp", "crypto")]
        return r
    conn.execute.side_effect = execute
    with patch("src.quant_common.deploy_config.load_deploy_markets", return_value=tuple(MARKETS)), \
         patch("src.scheduler.tasks._sa4_strategy_unit_files", return_value=[]), \
         patch("src.strategy_framework.md_gateway.list_md_gateway_providers", return_value=["xtp", "binance_perp"]), \
         patch("src.registry.registered", return_value=[]), \
         patch("src.providers.ensure_registered"), \
         patch("src.data_platform.config_store.exec_interface_codes", return_value=["td-xtp", "td-binance-perp"]):
        names = [u for u, _ in _desired(conn)]
    for expected in ("quant-md-hub@md-xtp.service", "quant-md-hub@md-binance-perp.service",
                     "quant-td-exec@td-xtp.service", "quant-td-exec@td-binance-perp.service",
                     "quant-live-task@1.service", "quant-live-task@2.service"):
        assert expected in names


# ---------- S3: hub 订阅（纯函数口径，market_of_symbol 市场维） ----------

def test_subscription_market_dimension():
    """S3：真调生产纯函数 filter_symbols_by_market——删掉 _desired_symbols 里的过滤必红。"""
    from src.md_hub.main import filter_symbols_by_market
    rows = {"600000.XSHG", "001309.XSHE", "BTCUSDT.XBIN", "ETHUSDT.XOKX"}
    kept = filter_symbols_by_market(rows, "astock", {"astock"})
    assert kept == {"600000.XSHG", "001309.XSHE"}
    assert "BTCUSDT.XBIN" not in kept and "ETHUSDT.XOKX" not in kept
    # 双市场 no-op
    assert filter_symbols_by_market(rows, "astock", tuple(MARKETS)) == rows
    # 接口 market 不在部署集 / 缺失 → 不过滤（保守）
    assert filter_symbols_by_market(rows, "crypto", {"astock"}) == rows
    assert filter_symbols_by_market(rows, None, {"astock"}) == rows


def test_sa4_numbered_td_suffix_stripped():
    """P1-1 突变：真调生产 provider_of_td_code——删掉生产 re.sub 必红。"""
    from src.scheduler.tasks import provider_of_td_code
    from src.quant_common.markets import PROVIDER_MARKET
    for code, expect_provider in [("td-xtp-2", "xtp"),
                                   ("td-binance-perp-2", "binance_perp"),
                                   ("td-xtp", "xtp")]:
        assert provider_of_td_code(code) == expect_provider
        assert expect_provider in PROVIDER_MARKET
    # 单市场 astock：crypto provider 不在集 → 应被 skip（消费方 _desired_units 单测已钉）
    assert PROVIDER_MARKET["binance_perp"] not in {"astock"}
    assert PROVIDER_MARKET["xtp"] in {"astock"}


# ---------- S4: Web 列表（interfaces_api deploy_markets 收窄） ----------

_ROWS_MIX = [
    {"code": "x-xtp", "provider": "xtp", "market": "astock", "is_virtual": False},
    {"code": "x-bn", "provider": "binance_perp", "market": "crypto", "is_virtual": False},
    {"code": "x-paper", "provider": "paper", "market": "astock", "is_virtual": True},
    {"code": "x-custom", "provider": "custom_astock", "market": "astock", "is_virtual": False},
]


@pytest.mark.parametrize("fn_name", ["list_md", "list_td", "list_ds"])
def test_interface_lists_filter_by_deploy_markets(fn_name):
    from unittest.mock import patch
    from src.web_api.routes import interfaces_api as IA
    fn = getattr(IA, fn_name)
    with patch("src.quant_common.deploy_config.load_deploy_markets", return_value=("astock",)) as ld, \
         patch.object(IA.S, "list_interfaces", return_value=_ROWS_MIX):
        out = fn()
    codes = [x["code"] for x in out["items"]]
    assert codes == ["x-xtp", "x-paper", "x-custom"]   # 未知 provider 回落 row.market；virtual 恒保留
    ld.assert_called_once()


@pytest.mark.parametrize("fn_name", ["list_md", "list_td", "list_ds"])
def test_interface_lists_dual_market_noop(fn_name):
    from unittest.mock import patch
    from src.web_api.routes import interfaces_api as IA
    fn = getattr(IA, fn_name)
    with patch("src.quant_common.deploy_config.load_deploy_markets", return_value=tuple(MARKETS)), \
         patch.object(IA.S, "list_interfaces", return_value=_ROWS_MIX):
        out = fn()
    assert {x["code"] for x in out["items"]} == {r["code"] for r in _ROWS_MIX}


def test_interface_lists_deploy_read_failure_does_not_filter():
    from unittest.mock import patch
    from src.web_api.routes import interfaces_api as IA
    rows = [{"code": "x-bn", "provider": "binance_perp", "market": "crypto"}]
    with patch("src.quant_common.deploy_config.load_deploy_markets", side_effect=RuntimeError("no config")), \
         patch.object(IA.S, "list_interfaces", return_value=rows):
        out = IA.list_ds()
    assert [x["code"] for x in out["items"]] == ["x-bn"]
