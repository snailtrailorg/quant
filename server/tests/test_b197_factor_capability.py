"""批197 因子能力化与预装模板。

覆盖：ctx.data 点时间门面、模板只读/clone 守卫、启动守门、preset_double_low 源码/模板 parity。
"""
from datetime import datetime

import pytest

from src.data_platform.factor_data import FactorDataStore
from src.strategy_framework.factor import (
    BarContext, DoubleLowFactor, get_factor, load_factors_from_db,
)


def _ctx(store, *, price=115.0, ts=datetime(2024, 1, 2)):
    return BarContext(close=price, high=price, low=price, open=price, volume=100,
                      history=[], symbol="113001.XSHG", bar_ts=ts, data=store)


def _store(*, ts=datetime(2024, 1, 2)):
    return FactorDataStore(
        symbol="113001.XSHG",
        static_rows=[{"terms": {"conv_price": 100.0, "stk_code": "600000",
                                "updated_at": datetime(2023, 1, 1)}}],
        underlying_daily=[{"ts": datetime(2024, 1, 1), "close": 12.0},
                          {"ts": datetime(2024, 2, 1), "close": 99.0}],  # 未来行
        bar_ts=ts,
    )


class TestDataFacade:
    def test_point_in_time_filters_future_rows(self):
        rows = _store().get("bar_daily", scope="underlying", window=5)
        assert len(rows) == 1 and rows[0]["close"] == 12.0

    def test_future_as_of_fail_closed(self):
        with pytest.raises(ValueError, match="防前视"):
            _store().get("bar_daily", as_of=datetime(2025, 1, 1))

    def test_unknown_kind_and_scope_rejected(self):
        s = _store()
        with pytest.raises(ValueError, match="kind"):
            s.get("fundamental_daily")
        with pytest.raises(ValueError, match="scope"):
            s.get("bar_daily", scope="whatever")

    def test_field_projection(self):
        rows = _store().get("bar_daily", scope="underlying", fields=["close"])
        assert rows[0] == {"close": 12.0}

    def test_missing_supply_warns_and_returns_empty(self, caplog):
        s = FactorDataStore(bar_ts=datetime(2024, 1, 2))
        assert s.get("bar_daily") == []
        assert any("预取为空" in r.message for r in caplog.records)


class TestTemplateGuards:
    def test_register_cannot_overwrite_template(self):
        from unittest.mock import MagicMock, patch
        from src.strategy_framework.factor import register_custom_factor
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.execute.return_value.fetchone.return_value = (1, True)
        with patch("src.data_platform.db.get_conn", return_value=conn):
            with pytest.raises(ValueError, match="FACTOR_READONLY"):
                register_custom_factor("preset_double_low", "convertible", "def compute(ctx):\n return 0")

    def test_delete_template_rejected(self):
        from src.strategy_framework.factor import delete_custom_factor
        load_factors_from_db()
        with pytest.raises(ValueError, match="FACTOR_READONLY"):
            delete_custom_factor("preset_double_low")

    def test_gate_detects_missing_template(self, monkeypatch):
        import src.strategy_framework.factor as f
        monkeypatch.setattr(f, "REQUIRED_TEMPLATES", frozenset({"no_such_template"}))
        with pytest.raises(RuntimeError, match="缺少必需预装模板"):
            f.verify_factor_templates(strict=True)

    def test_gate_soft_mode_returns_issues(self, monkeypatch):
        import src.strategy_framework.factor as f
        monkeypatch.setattr(f, "REQUIRED_TEMPLATES", frozenset({"no_such_template"}))
        assert any("缺少必需" in x for x in f.verify_factor_templates(strict=False))


class TestDoubleLowParity:
    def test_template_matches_legacy_source(self):
        from unittest.mock import MagicMock, patch
        load_factors_from_db()
        store = _store()
        ctx = _ctx(store)
        # 源码类：mock 掉查库，条款/正股与 store 一致
        c1 = MagicMock()
        c1.__enter__.return_value = c1
        c1.execute.side_effect = [
            MagicMock(fetchone=lambda: ({"conv_price": 100.0, "stk_code": "600000"},)),
            MagicMock(fetchone=lambda: (12.0,)),
        ]
        with patch("src.data_platform.db.get_conn", return_value=c1):
            legacy = DoubleLowFactor().compute(ctx)
        entry = get_factor("preset_double_low")
        f = entry["cls"]()
        f.params = entry["params"]
        templated = f.compute(ctx)
        assert legacy == pytest.approx(templated, abs=1e-9)
        assert templated > ctx.close       # 转股价值120 > 价格100 ⇒ 溢价为正

    def test_template_falls_back_without_supply(self):
        load_factors_from_db()
        entry = get_factor("preset_double_low")
        f = entry["cls"]()
        f.params = entry["params"]
        ctx = _ctx(FactorDataStore(bar_ts=datetime(2024, 1, 2)))
        assert f.compute(ctx) is None      # 降级路径：跳过聚合，不填 0

    def test_non_pit_terms_warning(self, caplog):
        store = _store(ts=datetime(2024, 1, 2))
        store._static[0]["terms"]["updated_at"] = datetime(2026, 1, 1)
        store.get("static_list")
        assert any("非时点数据" in r.message for r in caplog.records)

    def test_template_code_is_sandbox_safe(self):
        code = get_factor("preset_double_low")["code"]
        from src.strategy_framework.factor import _check_ast_blacklist
        assert _check_ast_blacklist(code) is None
