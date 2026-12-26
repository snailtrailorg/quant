"""批235 执行策略声明层：解析矩阵 / 边界 / 逐键叠加 / API 固化 / 迁移守卫。"""
from __future__ import annotations

import ast
import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.data_platform import specs as S
from src.strategy_framework import execution_policy as EP
from src.strategy_framework import execution_rules as ER

ASTOCK_SESSIONS = [
    {"phase": "pre", "start": "09:15", "end": "09:20", "cancel": True},
    {"phase": "auction", "start": "09:20", "end": "09:25", "cancel": False},
    {"phase": "open", "start": "09:30", "end": "11:30"},
    {"phase": "lunch", "start": "11:30", "end": "13:00"},
    {"phase": "open", "start": "13:00", "end": "14:57"},
    {"phase": "close_auct", "start": "14:57", "end": "15:00", "scope": "XSHE|BJSE|XSHG:STAR"},
    {"phase": "post_fix", "start": "15:05", "end": "15:30", "scope": "XSHG:STAR|XSHE:CHINEXT"},
]
CRYPTO_SESSIONS = [{"phase": "open", "start": "00:00", "end": "24:00"}]


def _astock_spec(calendar="none"):
    return S.MarketSpec("astock", "+08:00", calendar, "15:00", ASTOCK_SESSIONS, ["bar"],
                        deferred_exec_policy="next_vwap", default_vwap_minutes=5)


def _crypto_spec():
    return S.MarketSpec("crypto", "UTC", "none", "00:00", CRYPTO_SESSIONS, ["bar"],
                        deferred_exec_policy="immediate", default_vwap_minutes=0)


def _cal_conn(closed: set[str] | None = None):
    closed = closed or set()
    conn = MagicMock()
    conn.__enter__.return_value = conn

    def _execute(sql, params=None):
        c = MagicMock()
        if "market_hours" in sql:
            if params and params[0] != "astock_main":
                c.fetchone.return_value = None
            else:
                c.fetchone.return_value = (
                    "+08:00", "trade_cal", "15:00",
                    [{"phase": "auction", "start": "09:15", "end": "09:25"},
                     {"phase": "open", "start": "09:30", "end": "11:30"},
                     {"phase": "open", "start": "13:00", "end": "15:00"}])
            return c
        if "cal_date>=" in sql:
            d0, d1 = date.fromisoformat(params[0]), date.fromisoformat(params[1])
            days = []
            cur = d0
            while cur < d1 and len(days) < 20000:
                if cur.weekday() < 5 and cur.isoformat() not in closed:
                    days.append((cur.isoformat(),))
                cur += timedelta(days=1)
            c.fetchall.return_value = days
            c.fetchone.return_value = (0,)
            return c
        d = params[0] if params else ""
        if isinstance(d, datetime):
            d = d.date()
        s = str(d)
        # 默认周一至周五开市；closed 中的日期闭市
        is_open = 0 if s in closed else (1 if date.fromisoformat(s).weekday() < 5 else 0)
        c.fetchone.return_value = (is_open,)
        return c
    conn.execute.side_effect = _execute
    return conn


class TestNormalize:
    def test_timing(self):
        for raw in (None, "", "auto", " AUTO "):
            assert EP.normalize_exec_timing(raw) == ""
        for raw in ("immediate", "next_open", "next_vwap"):
            assert EP.normalize_exec_timing(raw) == raw
        for raw in ("pre_open", "post_close", "bad"):
            with pytest.raises(ValueError, match="EXEC_POLICY_INVALID"):
                EP.normalize_exec_timing(raw)

    def test_vwap_min(self):
        assert EP.normalize_exec_vwap_min(None) == 5
        assert EP.normalize_exec_vwap_min("") == 5
        assert EP.normalize_exec_vwap_min(1) == 1
        assert EP.normalize_exec_vwap_min(60) == 60
        for raw in (0, 61, -1, 5.5, True, "5"):
            with pytest.raises(ValueError, match="EXEC_POLICY_INVALID"):
                EP.normalize_exec_vwap_min(raw)

    def test_tick_helpers_single_source(self):
        from src.quant_common.event_sources import is_tick_source
        assert EP.is_tick_source is is_tick_source
        assert EP.is_tick_source("tick_trade") and not EP.is_tick_source("bar_daily")
        assert EP.uses_tick({"factors": [{"name": "x", "source": "tick_orderbook"}]})


class TestSpecWindows:
    def test_is_executable_at_continuous_boundaries(self):
        spec = _astock_spec("trade_cal")
        with patch.object(S, "get_conn", return_value=_cal_conn()):
            for ts, want in (
                ("2026-12-24T09:20:00+08:00", False),
                ("2026-12-24T09:25:00+08:00", False),
                ("2026-12-24T09:30:00+08:00", True),
                ("2026-12-24T11:29:00+08:00", True),
                ("2026-12-24T11:30:00+08:00", False),
                ("2026-12-24T13:00:00+08:00", True),
                ("2026-12-24T14:56:00+08:00", True),
                ("2026-12-24T14:57:00+08:00", False),
                ("2026-12-24T14:59:00+08:00", False),
                ("2026-12-24T15:00:00+08:00", False),
                ("2026-12-26T10:30:00+08:00", False),  # 周六
            ):
                assert spec.is_executable_at(ts) is want, ts

    def test_next_session_windows_and_holiday(self):
        spec = _astock_spec("trade_cal")
        with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-25"})):
            w = spec.next_session_windows("2026-12-24T15:00:00+08:00", 5)
        assert w == [("2026-12-28T09:30:00+08:00", "2026-12-28T09:35:00+08:00")]
        # 跨午休多段（直接测窗口方法，N=150）
        with patch.object(S, "get_conn", return_value=_cal_conn()):
            w2 = spec.next_session_windows("2026-12-24T15:00:00+08:00", 150)
        assert w2 == [("2026-12-25T09:30:00+08:00", "2026-12-25T11:30:00+08:00"),
                      ("2026-12-25T13:00:00+08:00", "2026-12-25T13:30:00+08:00")]

    def test_next_open_window_continuous_open(self):
        spec = _astock_spec()
        assert spec.next_open_window("2026-12-24T15:00:00+08:00") == (
            "2026-12-25T09:30:00+08:00", "2026-12-25T09:31:00+08:00")
        assert _crypto_spec().next_open_window("2026-12-24T15:00:00+00:00") is not None


class TestResolvePlan:
    def test_astock_daily_auto(self):
        p = EP.resolve_execution_plan("astock", "bar_daily", "2026-12-24T15:00:00+08:00",
                                      spec=_astock_spec())
        assert p.policy == "next_vwap"
        assert p.execute_after == "2026-12-25T09:30:00+08:00"
        assert p.execute_by == "2026-12-25T09:35:00+08:00"
        assert p.price_basis == "vwap" and p.slices == 5 and p.vwap_minutes == 5
        assert p.sessions == [("2026-12-25T09:30:00+08:00", "2026-12-25T09:35:00+08:00")]

    def test_friday_to_monday_and_holiday(self):
        spec = _astock_spec("trade_cal")
        with patch.object(S, "get_conn", return_value=_cal_conn()):
            p = EP.resolve_execution_plan("astock", "bar_daily", "2026-12-25T15:00:00+08:00", spec=spec)
        assert p.execute_after == "2026-12-28T09:30:00+08:00"
        with patch.object(S, "get_conn", return_value=_cal_conn({"2026-12-28"})):
            p2 = EP.resolve_execution_plan("astock", "bar_daily", "2026-12-25T15:00:00+08:00", spec=spec)
        assert p2.execute_after == "2026-12-29T09:30:00+08:00"

    def test_intraday_and_crypto_auto(self):
        p = EP.resolve_execution_plan("astock", "bar_1min", "2026-12-24T10:30:00+08:00",
                                      spec=_astock_spec())
        assert p.policy == "immediate" and p.execute_after == "2026-12-24T10:30:00+08:00"
        assert p.price_basis == "current" and p.slices == 1 and p.vwap_minutes == 0
        c = EP.resolve_execution_plan("crypto", "bar_daily", "2026-12-24T00:00:00+00:00",
                                      spec=_crypto_spec())
        assert c.policy == "immediate" and c.price_basis == "current"

    def test_explicit_timings(self):
        spec = _astock_spec()
        k = "2026-12-24T15:00:00+08:00"
        po = EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="next_open", spec=spec)
        assert po.policy == "next_open" and po.execute_after == "2026-12-25T09:30:00+08:00"
        assert po.execute_by == "2026-12-25T09:31:00+08:00" and po.price_basis == "open"
        pi = EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="immediate", spec=spec)
        assert pi.policy == "next_open" and pi.price_basis == "open"  # 闭市 immediate 归一
        pv = EP.resolve_execution_plan("astock", "bar_daily", k, exec_timing="next_vwap",
                                       exec_vwap_min=10, spec=spec)
        assert pv.execute_by == "2026-12-25T09:40:00+08:00" and pv.slices == 10

    def test_intraday_deferred_goes_to_next_trading_day(self):
        spec = _astock_spec("trade_cal")
        with patch.object(S, "get_conn", return_value=_cal_conn()):
            p = EP.resolve_execution_plan("astock", "bar_1min", "2026-12-24T10:30:00+08:00",
                                          exec_timing="next_vwap", exec_vwap_min=10, spec=spec)
            po = EP.resolve_execution_plan("astock", "bar_1min", "2026-12-24T10:30:00+08:00",
                                           exec_timing="next_open", spec=spec)
        assert p.execute_after == "2026-12-25T09:30:00+08:00"
        assert p.execute_by == "2026-12-25T09:40:00+08:00"
        assert po.execute_after == "2026-12-25T09:30:00+08:00"

    def test_default_vwap_from_spec(self):
        p = EP.resolve_execution_plan("astock", "bar_daily", "2026-12-24T15:00:00+08:00",
                                      spec=_astock_spec())
        assert p.vwap_minutes == 5 and p.execute_by == "2026-12-25T09:35:00+08:00"

    def test_no_session_fail_closed(self):
        spec = _astock_spec("trade_cal")
        with patch.object(S.MarketSpec, "is_trading_day", return_value=False):
            with pytest.raises(ValueError, match="EXEC_POLICY_NO_SESSION"):
                EP.resolve_execution_plan("astock", "bar_daily", "2099-01-01T15:00:00+08:00",
                                          exec_timing="next_vwap", spec=spec)

    def test_no_market_name_branch(self):
        tree = ast.parse(Path(EP.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in ("astock", "crypto"), "execution_policy 禁止市场名分支"

    def test_load_market_execution_defaults(self):
        with patch.object(S, "get_conn", return_value=_cal_conn()):
            a = S.MarketSpec.of("astock")
            c = S.MarketSpec.of("crypto")
        assert a.deferred_exec_policy == "next_vwap" and a.default_exec_vwap_minutes() == 5
        assert c.deferred_exec_policy == "immediate" and c.default_exec_vwap_minutes() == 0


class TestEffectiveRules:
    def test_key_by_key_overlay(self):
        five = {"volume_type": "SHARES", "volume": 100, "volume_pct": 10,
                "price_type": "LIMIT", "order_validity": "DAY"}
        out = ER.effective_execution_rules(
            five, strategy_cfg={"exec_timing": "next_vwap", "exec_vwap_min": 10},
            symbol="600000.XSHG")
        assert len(out) == 7
        assert out["exec_timing"] == "next_vwap" and out["exec_vwap_min"] == 10
        out2 = ER.effective_execution_rules(
            {"exec_timing": "", **five},
            strategy_cfg={"exec_timing": "next_vwap", "exec_vwap_min": 10},
            symbol="600000.XSHG")
        assert out2["exec_timing"] == ""  # 显式 auto 覆写策略
        with pytest.raises(ValueError, match="EXEC_POLICY_INVALID"):
            ER.effective_execution_rules({"exec_timing": "bad"}, symbol="600000.XSHG")
        with pytest.raises(ValueError, match="execution_rules 必须是对象"):
            ER.effective_execution_rules(["bad"], symbol="600000.XSHG")
        with pytest.raises(ValueError, match="EXEC_POLICY_INVALID"):
            ER.normalize_execution_rules({"exec_vwap_min": 61})
        with pytest.raises(ValueError, match="显式传 defaults"):
            ER.normalize_execution_rules({"exec_vwap_min": 61}, strict=False)
        assert ER.normalize_execution_rules(
            {"exec_vwap_min": 61}, defaults=ER.default_execution_rules(), strict=False
        ) == ER.default_execution_rules()


def _cur(val):
    c = MagicMock()
    c.fetchone.return_value = val
    return c


def _conn(results):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.execute.side_effect = [_cur(r) for r in results]
    return conn


class TestApiSnapshot:
    def test_strategy_create_invalid_and_defaults_api(self):
        from src.web_api.errors import ApiError
        from src.web_api.models import StrategyConfig as PydanticCfg
        from src.web_api.routes import strategy as SRoute
        req = PydanticCfg(id="api_ep_t", name="t", type="combo", symbol="600000.XSHG",
                          adapter="xtp", exec_timing="bad")
        with pytest.raises(ApiError) as e:
            SRoute.create_strategy(req, {"username": "u"})
        assert e.value.code == "EXEC_POLICY_INVALID"
        conn = _conn([("next_vwap", 10)])
        with patch.object(SRoute, "get_conn", MagicMock(return_value=conn)):
            res = SRoute.execution_rule_defaults_api("600000.XSHG", "api_ep_t",
                                                     {"username": "u", "role": "admin"})
        assert res["rules"]["exec_timing"] == "next_vwap" and res["rules"]["exec_vwap_min"] == 10

    def test_live_task_snapshot_carries_strategy_override(self):
        from src.web_api.routes import trading as T
        strat = ("s1", "s", "combo", "600000.XSHG", "xtp", True, [], {}, {}, {},
                 "bar_daily", "", "", "next_vwap", 10, [], False, True, "bar_daily")
        five = {"volume_type": "SHARES", "volume": 100, "volume_pct": 10,
                "price_type": "LIMIT", "order_validity": "DAY"}
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        def _exec(sql, params=None):
            c = MagicMock()
            if "FROM strategy_config" in sql:
                c.fetchone.return_value = strat
            elif "FROM trade_interface" in sql:
                c.fetchone.return_value = ("td-xtp", False)
            elif "INSERT INTO live_task" in sql:
                c.fetchone.return_value = (101,)
            return c
        conn.execute.side_effect = _exec
        body = {"name": "t", "strategy_id": "s1", "symbol": "600000.XSHG",
                "account_id": "td-xtp", "initial_capital": 100000, "mode": "live",
                "execution_rules": five}
        with patch.object(T, "get_conn", MagicMock(return_value=conn)), \
             patch("src.web_api.auth.load_effective_permissions", return_value=({"live_control"}, {})), \
             patch.object(T, "audit_log"), \
             patch.object(T, "resolve_task_md_code") if hasattr(T, "resolve_task_md_code") else patch("src.data_platform.iface_store.resolve_task_md_code"), \
             patch("src.data_platform.perms.account_allows", return_value=True):
            T.create_live_task(body, {"username": "u", "role": "admin"})
        ins = [c for c in conn.execute.call_args_list if "INSERT INTO live_task" in c.args[0]][0]
        rules = ER.normalize_execution_rules(__import__("json").loads(ins.args[1][9]))
        snap = __import__("json").loads(ins.args[1][4])
        assert rules["exec_timing"] == "next_vwap" and rules["exec_vwap_min"] == 10
        assert snap["exec_timing"] == "next_vwap" and snap["exec_vwap_min"] == 10
        assert "signal_trigger" not in snap and "intent_ttl_min" not in snap

    def test_backtest_snapshot_carries_strategy_override(self):
        import json
        from src.web_api.routes import backtest as B
        srow = ("{}", "[]", "combo", None, False, "next_vwap", 10)
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = False
        def _exec(sql, params=None):
            c = MagicMock()
            if "FROM strategy_config" in sql:
                c.fetchone.return_value = srow
            elif "INSERT INTO backtest_runs" in sql:
                c.fetchone.return_value = (77,)
            return c
        conn.execute.side_effect = _exec
        body = {"strategy_config_id": "s1", "symbols": ["600000.XSHG"],
                "execution_rules": {"volume_type": "SHARES", "volume": 100, "volume_pct": 10,
                                    "price_type": "LIMIT", "order_validity": "DAY"}}
        with patch.object(B, "get_conn", MagicMock(return_value=conn)), \
             patch("src.web_api.auth.load_effective_permissions", return_value=({"strategy_control"}, {})), \
             patch.object(B, "audit_log"), \
             patch("src.scheduler.tasks.backtest_run_task") as _task:
            B.create_backtest_api(body, {"username": "u", "role": "admin"})
        ins = [c for c in conn.execute.call_args_list if "INSERT INTO backtest_runs" in c.args[0]][0]
        rules = json.loads(ins.args[1][5])
        assert rules["exec_timing"] == "next_vwap" and rules["exec_vwap_min"] == 10

    def test_runner_and_scheduler_pass_exec_fields(self):
        root = Path(__file__).resolve().parents[1] / "src"
        main_src = (root / "strategy_runner/main.py").read_text(encoding="utf-8")
        sched_src = (root / "scheduler/tasks.py").read_text(encoding="utf-8")
        assert "exec_timing=exec_timing or \"\"" in main_src
        assert "exec_timing=(sc[6]" in sched_src and "exec_vwap_min=(sc[7]" in sched_src

    def test_tick_strategy_rejects_explicit_deferred(self):
        from src.web_api.errors import ApiError
        from src.web_api.routes import trading as T
        strat = ("s1", "s", "combo", "600000.XSHG", "xtp", True,
                 [{"name": "x", "source": "tick_trade"}], {}, {}, {},
                 "bar_minute", "", "", "", 5, [], False, True, "tick_trade")
        conn = _conn([strat])
        body = {"name": "t", "strategy_id": "s1", "symbol": "600000.XSHG",
                "account_id": "td-xtp", "initial_capital": 100000, "mode": "paper",
                "execution_rules": {"exec_timing": "next_vwap"}}
        with patch.object(T, "get_conn", MagicMock(return_value=conn)), \
             patch("src.web_api.auth.load_effective_permissions", return_value=({"paper_trade"}, {})), \
             patch.object(T, "audit_log"), \
             patch("src.data_platform.iface_store.resolve_task_md_code"):
            with pytest.raises(ApiError) as e:
                T.create_live_task(body, {"username": "u", "role": "admin"})
        assert e.value.code == "EXEC_POLICY_UNSUPPORTED"


class TestMigrationGuard:
    def test_0232_guard_has_no_dropped_columns(self):
        p = Path(__file__).resolve().parents[1] / "migrations/versions/0232_execution_policy_and_intent.py"
        spec = importlib.util.spec_from_file_location("mig0232", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        up = mod._guard_sql(include_dead=False, include_exec=True)
        down = mod._guard_sql(include_dead=True, include_exec=False)
        assert "exec_timing" in up and "exec_vwap_min" in up and "trigger_on" in up
        assert "signal_trigger" not in up and "intent_ttl_min" not in up
        assert "signal_trigger" in down and "intent_ttl_min" in down
        assert "exec_timing" not in down

    def test_0232_live_db_guard_and_columns(self):
        from src.data_platform.db import get_conn
        try:
            with get_conn() as conn:
                body = conn.execute(
                    "SELECT prosrc FROM pg_proc WHERE proname='strategy_config_readonly_guard'"
                ).fetchone()[0]
                cols = {r[0] for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='strategy_config'"
                ).fetchall()}
                intent = {r[0] for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='exec_intent'"
                ).fetchall()}
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"DB 不可达/迁移未应用: {e}")
        assert "exec_timing" in body and "exec_vwap_min" in body and "trigger_on" in body
        assert "signal_trigger" not in body and "intent_ttl_min" not in body
        assert {"exec_timing", "exec_vwap_min"} <= cols
        assert not {"signal_trigger", "intent_ttl_min"} & cols
        assert {"intent_key", "execute_after", "execute_by", "event_ts", "seq", "planned_volume"} <= intent
