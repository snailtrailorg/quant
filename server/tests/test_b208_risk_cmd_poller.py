"""批208：急停 GETDEL 消费线程——独立于主循环、可停止。"""
import time

from src.strategy_runner import risk_cmd_poller as mod


def test_poller_consumes_periodically_and_stops(monkeypatch):
    monkeypatch.setattr(mod, "business_redis", lambda **kw: object())
    seen = []
    p = mod.RiskCmdPoller(consume=lambda r: seen.append(r), interval=0.02)
    p.start()
    time.sleep(0.1)
    p.stop()
    assert len(seen) >= 2
    n = len(seen)
    time.sleep(0.05)
    assert len(seen) == n   # 停止后不再消费


def test_poller_survives_consume_error(monkeypatch):
    monkeypatch.setattr(mod, "business_redis", lambda **kw: object())
    seen = []
    def boom(r):
        seen.append(1)
        raise RuntimeError("cmd failed")
    p = mod.RiskCmdPoller(consume=boom, interval=0.02)
    p.start()
    time.sleep(0.08)
    p.stop()
    assert len(seen) >= 2


def test_consume_risk_cmd_parses_bytes_payload():
    """复审 P0：GETDEL 返 bytes 时命令不得被当空指令丢弃。"""
    import json
    import src.strategy_runner.hub_worker as hw

    cmd = {"id": "r1", "verb": "cancel-all", "req_id": "r1", "accounts": ["td-xtp"]}
    seen = []

    class _R:
        def getdel(self, key):
            return json.dumps(cmd).encode()   # bytes（无 decode_responses）

    class _Q:
        def put_nowait(self, item):
            seen.append(item)

    hw.consume_risk_cmd(_R(), adapter=object(), tid="42", cmd_queue=_Q())
    assert seen and seen[0]["req_id"] == "r1" and seen[0]["verb"] == "cancel-all"
