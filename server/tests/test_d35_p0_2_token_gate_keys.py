"""批254 P0-2 M28 密钥供给/轮换 + M09 令牌链两幂等域 + M25 入口门守门。"""
from __future__ import annotations

import json
import logging
import time

import pytest

from src.agent_platform import entry_gate, key_supply, peer_auth, token_broker
from src.quant_common.agent_dto import SigningKey
from src.data_platform.perms import UserAuthContext
from src.quant_common.errors import ApiErrorBase, UdsFailure
from src.quant_common.jcs import digest_hash
from src.data_platform import agent_event_vocab as vocab

TOKEN_KEY = SigningKey("tok-k1", b"token-signing-key-32-bytes-00001")
PEER_CLIENT = peer_auth.PeerContext(101, "quant-p02-token-client.service")
PEER_ENTRY_SERVER = peer_auth.PeerContext(102, "quant-p02-entry-server.service")
PEER_ENTRY_CLIENT = peer_auth.PeerContext(103, "quant-p02-entry-client.service")


class FakeValkey:
    def __init__(self):
        self.data: dict[str, str] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return False
        self.data[key] = str(value)
        return True

    def get(self, key):
        return self.data.get(key)


@pytest.fixture
def broker(monkeypatch):
    ns = FakeValkey()
    monkeypatch.setattr(peer_auth, "WHITELIST", (
        peer_auth.PeerWhitelistRow(
            "quant-p02-token-client.service", "agent-token-broker.sock", "POST", None,
            (("agent-p02-target.sock", "POST", None),),
        ),
        peer_auth.PeerWhitelistRow(
            "quant-p02-entry-server.service", "agent-token-broker.sock", "POST", None,
            (),
        ),
        peer_auth.PeerWhitelistRow(
            "quant-p02-entry-client.service", "agent-p02-target.sock", "POST", None,
            (),
        ),
    ))
    monkeypatch.setattr(token_broker, "permissions_for_user_id", lambda sub: _ctx(sub))
    b = token_broker.TokenBroker(signing_key=TOKEN_KEY, namespace=ns, epoch="epoch-A",
                                 now=lambda: 1_800_000_000)
    monkeypatch.setattr(token_broker, "_ACTIVE", b)
    return b


def _ctx(sub="7"):
    return UserAuthContext(str(sub), "alice", "admin", True, None, set(), {})


def _chain(b, *, cred_target=("agent-p02-target.sock", "POST", None)):
    token = b.issue_user_request_token(_ctx(), "web", "conv_1")
    ref = b.derive_handle_ref(token)
    handle = b.exchange_for_handle(PEER_CLIENT, "agent-token-broker.sock", "POST", token, ref)
    assert not isinstance(handle, UdsFailure)
    digest = "signed-tools-digest-token"
    handle = b.attach_digest(PEER_CLIENT, "agent-token-broker.sock", "POST", handle, digest)
    assert not isinstance(handle, UdsFailure)
    cred = b.mint_credential(PEER_CLIENT, "agent-token-broker.sock", "POST", handle, cred_target)
    assert not isinstance(cred, UdsFailure)
    return token, ref, handle, cred, digest


class TestKeySupply:
    def test_rotation_grace_window_and_fail_closed(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv("QUANT_AGENT_KEY_DIR", str(tmp_path))
        monkeypatch.setenv("QUANT_DEPLOY_ROOT", str(tmp_path / "unused"))
        key_supply._FAILED_ROTATIONS.clear()
        t0 = 1_800_000_000.0
        monkeypatch.setattr(key_supply.time, "time", lambda: t0)
        kid1 = key_supply.rotate_signing_key("token")
        assert kid1.startswith("token-")
        keys = key_supply.load_signing_keys("token")
        assert kid1 in keys and len(keys[kid1]) >= 32
        assert key_supply.active_signing_key("token")[0] == kid1

        # 轮换：新 kid 签发，宽限窗口内旧 kid 仍可验签
        t1 = t0 + 10
        monkeypatch.setattr(key_supply.time, "time", lambda: t1)
        kid2 = key_supply.rotate_signing_key("token")
        keys = key_supply.load_signing_keys("token")
        assert set(keys) == {kid1, kid2}
        assert key_supply.active_signing_key("token")[0] == kid2

        # 越窗旧 kid 被移除（禁默认/跨用途回退）
        monkeypatch.setattr(key_supply.time, "time", lambda: t1 + key_supply.KEY_ROTATION_GRACE_S + 1)
        assert set(key_supply.load_signing_keys("token")) == {kid2}
        assert key_supply.KEY_ROTATION_FAILED == "KEY_ROTATION_FAILED"

    def test_rotation_failure_keeps_window_and_refuses_sign(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv("QUANT_AGENT_KEY_DIR", str(tmp_path))
        key_supply._FAILED_ROTATIONS.clear()
        kid1 = key_supply.rotate_signing_key("audit_chain")
        with caplog.at_level(logging.ERROR):
            # 破坏版本表 → 轮换失败，旧窗口保留、拒签新签发
            (tmp_path / "audit_chain" / "versions.json").write_text("{broken", encoding="utf-8")
            with pytest.raises(ApiErrorBase) as ei:
                key_supply.rotate_signing_key("audit_chain")
        assert ei.value.code == "FAIL_CLOSED"
        assert key_supply.KEY_ROTATION_FAILED in caplog.text
        assert kid1 not in caplog.text  # 失败日志不含密钥材料
        with pytest.raises(ApiErrorBase) as ei2:
            key_supply.active_signing_key("audit_chain")
        assert ei2.value.code == "FAIL_CLOSED"
        key_supply._FAILED_ROTATIONS.clear()


class TestTokenBroker:
    def test_first_round_chain_and_two_idempotent_domains(self, broker):
        token, ref, handle, cred, digest = _chain(broker)
        # 兑换域重放：409 语义 reason=CREDENTIAL_REPLAY
        replay = broker.exchange_for_handle(PEER_CLIENT, "agent-token-broker.sock", "POST", token, ref)
        assert isinstance(replay, UdsFailure) and replay.reason == vocab.CREDENTIAL_REPLAY_REASON
        # 目标消费域首次成功
        check = broker.verify_credential(PEER_ENTRY_SERVER, "agent-token-broker.sock", "POST",
                                         cred, "agent-p02-target.sock", "POST", None)
        assert check["reason"] is None
        assert check["cred_claims"]["sub"] == "7"
        assert check["session_anchor"]["tools_digest_hash"] == digest_hash(digest)
        # 目标消费域重放（独立幂等域）
        again = broker.verify_credential(PEER_ENTRY_SERVER, "agent-token-broker.sock", "POST",
                                         cred, "agent-p02-target.sock", "POST", None)
        assert isinstance(again, dict) and again.get("reason") == vocab.CREDENTIAL_REPLAY_REASON
        keys = set(broker.namespace.data)
        assert any(k.startswith("agent:redeem:epoch-A:") for k in keys)
        assert any(k.startswith("agent:consume:epoch-A:") for k in keys)

    def test_restart_handle_fail_closed(self, broker):
        token, ref, handle, cred, _digest = _chain(broker)
        restarted = token_broker.TokenBroker(signing_key=TOKEN_KEY, namespace=broker.namespace,
                                             epoch="epoch-B", now=broker.now)
        res = restarted.verify_credential(PEER_ENTRY_SERVER, "agent-token-broker.sock", "POST",
                                          cred, "agent-p02-target.sock", "POST", None)
        assert isinstance(res, dict) and res.get("reason") == "handle_invalid"

    def test_cred_target_intersection_and_peer_deny(self, broker):
        _token, _ref, handle, _cred, _digest = _chain(broker)
        bad = broker.mint_credential(PEER_CLIENT, "agent-token-broker.sock", "POST", handle,
                                     ("other.sock", "POST", None))
        assert isinstance(bad, UdsFailure) and bad.reason == "target_not_allowed"
        denied = broker.mint_credential(peer_auth.PeerContext(1, "quant-agent.service"),
                                        "agent-token-broker.sock", "POST", handle,
                                        ("agent-p02-target.sock", "POST", None))
        assert isinstance(denied, UdsFailure) and denied.reason == vocab.PEER_DENIED_REASON

    def test_exp_and_handle_ref_mismatch(self, broker):
        now_fn = broker.now
        broker.now = lambda: now_fn() - 1000
        token = broker.issue_user_request_token(_ctx(), "web", "conv_1")
        broker.now = lambda: now_fn() + 1000
        bad = broker.exchange_for_handle(PEER_CLIENT, "agent-token-broker.sock", "POST", token, "wrong")
        assert isinstance(bad, UdsFailure) and bad.reason == "token_expired"

    def test_dispatch_uds_self_report_and_strict_mode_passthrough(self, broker, monkeypatch):
        denial = token_broker.dispatch_uds(PEER_ENTRY_SERVER, "agent-token-broker.sock", "POST", {
            "op": "exchange_for_handle", "params": {"peer_pid": 999},
        })
        assert denial["reason"] == vocab.SELF_REPORTED_FIELD_REASON
        # M03 严格模式异常经 M01 信封原码直编，不降级为 403
        def _strict(_sub):
            raise ApiErrorBase(503, "FAIL_CLOSED", "permission 表读取失败")
        monkeypatch.setattr(token_broker, "permissions_for_user_id", _strict)
        token = broker.issue_user_request_token(_ctx(), "web", "conv_1")
        ref = broker.derive_handle_ref(token)
        env = token_broker.dispatch_uds(PEER_CLIENT, "agent-token-broker.sock", "POST", {
            "op": "exchange_for_handle", "params": {"token": token, "handle_ref": ref},
        })
        assert env == {"status_code": 503, "code": "FAIL_CLOSED", "detail": "permission 表读取失败"}
        assert "reason" not in env


class TestEntryGate:
    def test_peer_deny_and_reason_mapping(self, broker, monkeypatch):
        entry_gate.configure(verifier=lambda *a: {"ok": True, "result": {
            "credential": None, "cred_claims": {}, "session_anchor": None,
            "reason": vocab.CREDENTIAL_REPLAY_REASON}})
        with pytest.raises(ApiErrorBase) as ei:
            entry_gate.authorize_entry(peer_auth.PeerContext(1, "quant-agent.service"),
                                       "cred", "agent-p02-target.sock", "POST", None)
        assert (ei.value.status_code, ei.value.code) == (403, "TOOL_DENIED")

        with pytest.raises(ApiErrorBase) as ei2:
            entry_gate.authorize_entry(PEER_ENTRY_CLIENT, "cred", "agent-p02-target.sock", "POST", None)
        assert (ei2.value.status_code, ei2.value.code) == (401, "CREDENTIAL_REPLAY")

    def test_strict_mode_passthrough_and_success(self, broker, monkeypatch):
        _tok, _ref, _handle, cred, _digest = _chain(broker)
        sent = {}

        def _verifier(cred_token, aud, endpoint, rpc):
            sent.update(cred_token=cred_token, aud=aud, endpoint=endpoint, rpc=rpc)
            return token_broker.dispatch_uds(PEER_ENTRY_SERVER, "agent-token-broker.sock", "POST", {
                "op": "verify_credential",
                "params": {"cred_token": cred_token, "expected_aud": aud,
                           "expected_target_endpoint": endpoint, "expected_rpc_method": rpc},
            })

        monkeypatch.setattr(entry_gate, "permissions_for_user_id", lambda sub: _ctx(sub))
        entry_gate.configure(verifier=_verifier)
        authorized = entry_gate.authorize_entry(PEER_ENTRY_CLIENT, cred,
                                                "agent-p02-target.sock", "POST", None)
        assert sent == {"cred_token": cred, "aud": "agent-p02-target.sock",
                        "endpoint": "POST", "rpc": None}
        assert authorized.ctx.user_id == "7" and authorized.cred_claims["sub"] == "7"

        # 严格模式原码透传
        entry_gate.configure(verifier=lambda *a: {"status_code": 401, "code": "AUTH_UNAVAILABLE",
                                                  "detail": "暂不可用"})
        with pytest.raises(ApiErrorBase) as ei:
            entry_gate.authorize_entry(PEER_ENTRY_CLIENT, cred, "agent-p02-target.sock", "POST", None)
        assert (ei.value.status_code, ei.value.code) == (401, "AUTH_UNAVAILABLE")

        # 半截信封 fail-closed
        entry_gate.configure(verifier=lambda *a: {"status_code": 403, "detail": "半截"})
        with pytest.raises(ApiErrorBase) as ei2:
            entry_gate.authorize_entry(PEER_ENTRY_CLIENT, cred, "agent-p02-target.sock", "POST", None)
        assert ei2.value.code == "FAIL_CLOSED"
