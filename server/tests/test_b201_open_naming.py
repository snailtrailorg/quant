"""批201 · ctx.open 命名一致性行为断言。

真源：flow/方案/批201-open命名一致性-方案.md §4/§6。
"""
import pytest

from src.strategy_framework.factor import (
    BarContext, DSLFactor, _check_ast_blacklist, build_bar_ctx,
    validate_dsl_expr,
)


class TestCtxOpen:
    def test_ctx_open_readable(self):
        ctx = build_bar_ctx({"close": 10, "high": 11, "low": 9, "open": 9.8,
                             "volume": 100, "ts": "t"}, [], drive_freq="bar_daily")
        assert ctx.open == 9.8 and ctx.close == 10.0

    def test_no_open_attr(self):
        ctx = build_bar_ctx({"close": 10, "high": 11, "low": 9, "open": 9.8,
                             "volume": 100, "ts": "t"}, [], drive_freq="bar_daily")
        assert not hasattr(ctx, "open_")

    def test_series_field_open(self):
        from src.data_platform.factor_data import FactorDataStore
        store = FactorDataStore(own_daily=[{"ts": "2024-01-01", "open": 9.5, "close": 10}],
                                bar_ts="2024-01-02")
        ctx = build_bar_ctx({"close": 10, "high": 11, "low": 9, "open": 9.8,
                             "volume": 100, "ts": "2024-01-02"}, [],
                            drive_freq="bar_daily", data=store)
        assert ctx.series("bar_daily", 2, field="open") == [{"open": 9.5}]


class TestSandboxAndDsl:
    def test_bare_open_rejected(self):
        assert _check_ast_blacklist("x = open('/etc/passwd')") is not None

    def test_ctx_open_allowed(self):
        assert _check_ast_blacklist("x = ctx.open") is None

    def test_dsl_mean_open(self):
        assert validate_dsl_expr("mean(open,20)") == 20
        ctx = build_bar_ctx({"close": 11, "high": 12, "low": 9, "open": 10,
                             "volume": 100, "ts": "t"}, [], drive_freq="bar_daily")
        assert isinstance(DSLFactor("t", "mean(open,20)").compute(ctx), float)

    def test_dsl_arithmetic_open(self):
        assert validate_dsl_expr("close/open") == 1
        assert validate_dsl_expr("open-low") == 1

    def test_dsl_open_rejected(self):
        with pytest.raises(ValueError):
            validate_dsl_expr("mean(open_,20)")


class TestMigrationRewrite:
    def test_all_forms(self):
        import sys
        from pathlib import Path
        from importlib import import_module
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrations" / "versions"))
        m = import_module("0201_b201_open_naming")
        cases = {
            "return ctx.open_": "return ctx.open",
            "return mean(open_,20)": "return mean(open,20)",
            "return close/open_": "return close/open",
            "return open_-low": "return open-low",
            'return mean("open_",20)': 'return mean("open",20)',
        }
        for src, expect in cases.items():
            assert m._rewrite(src) == expect, (src, m._rewrite(src))

    def test_comments_and_strings_untouched(self):
        import sys
        from pathlib import Path
        from importlib import import_module
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrations" / "versions"))
        m = import_module("0201_b201_open_naming")
        src = '# ctx.open_ 注释\ns = "ctx.open_ 字符串"\nreturn ctx.open_'
        out = m._rewrite(src)
        assert "# ctx.open_ 注释" in out and '"ctx.open_ 字符串"' in out
        assert out.endswith("return ctx.open")
