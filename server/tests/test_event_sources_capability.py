"""批228：事件源级能力声明与接口能力校验。"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.quant_common.event_sources import (
    EVENT_SOURCES, STRATEGY_BAR_SOURCES, TICK_SOURCES, is_bar_source, is_tick_source,
    normalize_source,
)


def test_event_source_vocabulary_and_normalization():
    assert normalize_source("bar_minute") == "bar_1min"
    assert normalize_source("bar_1d") == "bar_daily"
    assert normalize_source("bar_daily") == "bar_daily"
    for tok in STRATEGY_BAR_SOURCES:
        assert is_bar_source(tok) and not is_tick_source(tok)
    for tok in TICK_SOURCES:
        assert is_tick_source(tok) and not is_bar_source(tok)
    with pytest.raises(ValueError, match="SOURCE_UNSUPPORTED"):
        normalize_source("bar_30min")
    with pytest.raises(ValueError, match="SOURCE_UNSUPPORTED"):
        normalize_source("bar_1d_extra")
    assert set(EVENT_SOURCES) == set(STRATEGY_BAR_SOURCES) | set(TICK_SOURCES)


def test_manifests_declare_event_sources():
    from src.providers.xtp.manifest import Manifest as XtpM
    from src.providers.emt.manifest import Manifest as EmtM
    from src.providers.binance_perp.manifest import Manifest as BinM
    from src.providers.okx_perp.manifest import Manifest as OkxM
    for cls in (XtpM, EmtM, BinM, OkxM):
        ev = cls().event_sources
        assert set(ev) == set(EVENT_SOURCES), cls


def test_provider_event_sources_and_unknown_fail_closed():
    from src.data_platform.capabilities import (
        assert_event_sources_supported, provider_event_sources, validate_event_sources,
    )
    assert provider_event_sources("xtp") == set(EVENT_SOURCES)
    assert set(provider_event_sources("mt5_unknown")) == set()
    miss = validate_event_sources({"bar_1min"}, {"bar_1min", "tick_orderbook"})
    assert miss == ["tick_orderbook"]
    with pytest.raises(Exception):
        assert_event_sources_supported(["bar_1min"], md_code="md-unknown-xyz")


def test_provider_event_sources_data_adapter_normalized():
    from src.data_platform.capabilities import provider_event_sources
    caps = provider_event_sources("tushare")
    assert "bar_daily" in caps
    # adapter capability_decls 的 bar_minute 归一为 bar_1min；不虚报 tick
    assert "tick_orderbook" not in caps


def test_interface_event_sources_and_startup_assert():
    from src.data_platform import capabilities as cap
    class _Conn:
        def __init__(self, row): self._row = row
        def execute(self, sql, params=None): return SimpleNamespace(fetchone=lambda: self._row)
        def rollback(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    import src.data_platform.db as db
    with patch.object(db, "get_conn", lambda: _Conn(("xtp",))):
        assert cap.interface_event_sources("md-xtp") == set(EVENT_SOURCES)
        cap.assert_event_sources_supported(["bar_1min", "tick_orderbook"], md_code="md-xtp")
    with patch.object(db, "get_conn", lambda: _Conn(None)):
        assert cap.interface_event_sources("md-none") == set()
        with pytest.raises(Exception):
            cap.assert_event_sources_supported(["bar_1min"], md_code="md-none")
