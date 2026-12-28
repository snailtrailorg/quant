"""批248：R6 按 market_interface.enabled 过滤（判定与恢复沿同门）+ paper 快照能力早退。

反向注入自证：_r6_source_ok / _paper_source_ok 为纯校验谓词，改坏真源码副本必判红。
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MONITOR_SRC = ROOT / "src" / "health_monitor" / "monitor.py"
TRADING_SRC = ROOT / "src" / "strategy_runner" / "trading.py"
ADAPTER_SRC = ROOT / "src" / "strategy_framework" / "adapters.py"
PORT_SRC = ROOT / "src" / "ports" / "execution.py"   # 批249：能力派生唯一真源迁入本文件


def _snap(hubs: dict, enabled: set[str] | None = None, evidence: bool = True) -> dict:
    return {"ts": 0.0, "units": {}, "deps": {"postgres": True, "valkey": True},
            "hubs": hubs, "hub_expected": list(hubs),
            "hub_enabled": enabled if enabled is not None else set(hubs),
            "hub_enabled_evidence": evidence, "tasks": {}}


def _hub(stalls: int) -> dict:
    return {"gen": 10, "subs": 1, "ticks": 500, "sess_ticks": stalls, "bars": 9,
            "dropped_pg": 0, "tick_age": 400.0}


def _r6_source_ok(text: str) -> None:
    assert 'if _in_session() and snap.get("hub_enabled_evidence") is True:' in text
    assert 'for acct in list(stalls):' in text
    assert 'if rule_id == "hub_tick_stalled" and snap.get("hub_enabled_evidence") is not True:' in text
    assert "SELECT code FROM market_interface WHERE enabled = true AND provider = ANY(%s)" in text
    assert 'logger.warning("R6 启用集查询失败（不判 R6、不判恢复）: %s", e)' in text


def _paper_source_ok(port_txt: str, trading_txt: str) -> None:
    assert "return not self.paper_mode" in port_txt
    assert "if not adapter.supports_account_snapshot:" in trading_txt
    assert 'logger.debug("适配器 %s 无券商账户快照能力，跳过本轮快照"' in trading_txt


class TestR6DeclarationGate:
    def test_disabled_hub_no_critical_and_stale_streak_reset(self, monkeypatch):
        from src.health_monitor import monitor
        monkeypatch.setattr(monitor, "_in_session", lambda: True)
        # 停用 hub 曾累计 11994 轮；本轮不得告警且必须清零跨轮状态（防日后重新启用瞬间误报）
        state = {"hub_lost_streak": {}, "sess_stall": {"md-binance-perp": 11994},
                 "prev_sess_ticks": {"md-binance-perp": 0}}
        snap = _snap({"md-binance-perp": _hub(0)}, enabled={"md-xtp"})
        findings, out_state = monitor.evaluate(snap, state)
        assert not [f for f in findings if f["rule_id"] == "hub_tick_stalled"]
        assert out_state["sess_stall"]["md-binance-perp"] == 0
        assert out_state["prev_sess_ticks"]["md-binance-perp"] is None

    def test_enabled_hub_still_fires_after_two_stalls(self, monkeypatch):
        from src.health_monitor import monitor
        monkeypatch.setattr(monitor, "_in_session", lambda: True)
        snap = _snap({"md-xtp": _hub(42)}, enabled={"md-xtp"})
        f1, s1 = monitor.evaluate(snap)
        f2, s2 = monitor.evaluate(snap, s1)
        f3, _ = monitor.evaluate(snap, s2)
        assert not [f for f in f1 + f2 if f["rule_id"] == "hub_tick_stalled"]
        fired = [f for f in f3 if f["rule_id"] == "hub_tick_stalled"]
        assert len(fired) == 1 and fired[0]["severity"] == "critical"
        assert fired[0]["component"] == "md-hub:md-xtp"

    @pytest.mark.parametrize("evidence", [False, None])
    def test_missing_evidence_fail_closed(self, monkeypatch, evidence):
        from src.health_monitor import monitor
        monkeypatch.setattr(monitor, "_in_session", lambda: True)
        snap = _snap({"md-xtp": _hub(42)}, enabled={"md-xtp"})
        if evidence is None:
            snap.pop("hub_enabled_evidence")
        else:
            snap["hub_enabled_evidence"] = evidence
        f1, s1 = monitor.evaluate(snap)
        f2, _ = monitor.evaluate(snap, s1)
        assert not [f for f in f1 + f2 if f["rule_id"] == "hub_tick_stalled"]

    def test_hub_enabled_ids_db_failure_warns_and_fail_closed(self, caplog, monkeypatch):
        from src.health_monitor import monitor

        def _boom():
            raise RuntimeError("pg down")

        monkeypatch.setattr("src.data_platform.db.get_conn", _boom)
        monkeypatch.setattr(monitor, "_md_provider_whitelist", lambda: ["xtp"])
        with caplog.at_level(logging.WARNING, logger="health_monitor"):
            codes, evidence = monitor._hub_enabled_ids()
        assert codes == set() and evidence is False
        assert "R6 启用集查询失败" in caplog.text

    def test_run_check_no_fake_recovery_when_evidence_missing(self, monkeypatch):
        """P0：DB 证据缺失不得删除既有 R6 电平键、不得广播假恢复。"""
        from src.health_monitor import monitor, collector

        class FakeR:
            def __init__(self):
                self.d = {monitor._STATE_PREFIX + "hub_tick_stalled:md-binance-perp": "critical"}

            def get(self, k):
                return self.d.get(k)

            def set(self, k, v, ex=None):
                self.d[k] = v

            def hset(self, k, mapping=None):
                self.d[k] = dict(mapping or {})

            def expire(self, k, ttl):
                return True

            def scan_iter(self, pattern, count=None):
                return iter([k for k in list(self.d) if k.startswith(pattern.rstrip("*"))])

            def delete(self, k):
                self.d.pop(k, None)

        r = FakeR()
        snap = _snap({"md-binance-perp": _hub(0)}, enabled={"md-xtp"}, evidence=False)
        events = []
        monkeypatch.setattr(collector, "collect", lambda: snap)
        monkeypatch.setattr(collector, "_valkey", lambda: r)
        monkeypatch.setattr(monitor, "_hub_expected_ids", lambda: ["md-binance-perp"])
        monkeypatch.setattr(monitor, "_hub_enabled_ids", lambda: (set(), False))
        monkeypatch.setattr(monitor, "_task_expected_ids", lambda: ({}, True))
        monkeypatch.setattr(monitor, "_notify", lambda *a, **k: events.append(("notify", a)))
        monkeypatch.setattr(monitor, "_write_event", lambda *a, **k: events.append(("event", a)))
        monkeypatch.setattr(monitor, "_in_session", lambda: True)
        monitor.run_check()
        assert monitor._STATE_PREFIX + "hub_tick_stalled:md-binance-perp" in r.d
        assert not [e for e in events if "恢复" in str(e)]

        # 证据恢复为真：允许电平键收敛（证明门确实由证据驱动而非恒定不恢复）
        monkeypatch.setattr(monitor, "_hub_enabled_ids", lambda: ({"md-xtp"}, True))
        monitor.run_check()
        assert monitor._STATE_PREFIX + "hub_tick_stalled:md-binance-perp" not in r.d


class TestPaperSnapshotCapability:
    def test_capability_derived_from_paper_mode(self):
        from src.strategy_framework.adapters import PaperAdapter
        a = PaperAdapter()
        assert a.supports_account_snapshot is True
        a.paper_mode = True
        assert a.supports_account_snapshot is False
        # 能力从 paper_mode 推导，而非第二处独立声明
        assert "supports_account_snapshot =" not in ADAPTER_SRC.read_text(encoding="utf-8")

    def test_paper_snapshot_silent_no_db(self, caplog, monkeypatch):
        from src.strategy_framework.adapters import PaperAdapter
        from src.strategy_runner import trading
        a = PaperAdapter()
        a.paper_mode = True

        def _boom():
            raise AssertionError("paper 模式不得触发账户快照写库")

        monkeypatch.setattr("src.data_platform.db.get_conn", _boom)
        with caplog.at_level(logging.DEBUG, logger="strategy_runner.trading"):
            trading.snapshot_cycle(a, "td-paper", 27, {"baseline": None})
        assert "query_account 无结果" not in caplog.text
        assert "无券商账户快照能力" in caplog.text

    def test_real_adapter_empty_query_still_warns_and_skips(self, caplog, monkeypatch):
        from src.strategy_runner import trading

        class _RealAdapter:
            supports_account_snapshot = True

            def query_account(self):
                return []

        def _boom():
            raise AssertionError("空账户不得写假快照")

        monkeypatch.setattr("src.data_platform.db.get_conn", _boom)
        with caplog.at_level(logging.WARNING, logger="strategy_runner.trading"):
            trading.snapshot_cycle(_RealAdapter(), "td-xtp", None, {"baseline": None})
        assert "query_account 无结果" in caplog.text


def test_negative_injection_self_proof():
    """改坏任一真判据副本 → 纯校验谓词必抛 AssertionError（改坏必红）。"""
    good_m, good_t, good_p = (MONITOR_SRC.read_text(encoding="utf-8"),
                              TRADING_SRC.read_text(encoding="utf-8"),
                              PORT_SRC.read_text(encoding="utf-8"))
    _r6_source_ok(good_m)
    _paper_source_ok(good_p, good_t)
    with pytest.raises(AssertionError):
        _r6_source_ok(good_m.replace('and snap.get("hub_enabled_evidence") is True', ""))
    with pytest.raises(AssertionError):
        _r6_source_ok(good_m.replace('if rule_id == "hub_tick_stalled" and snap.get("hub_enabled_evidence") is not True:', ""))
    with pytest.raises(AssertionError):
        _r6_source_ok(good_m.replace("for acct in list(stalls):", ""))
    with pytest.raises(AssertionError):
        _paper_source_ok(good_p.replace("return not self.paper_mode", "return True"), good_t)
    with pytest.raises(AssertionError):
        _paper_source_ok(good_p, good_t.replace("if not adapter.supports_account_snapshot:", ""))
