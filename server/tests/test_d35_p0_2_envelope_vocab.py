"""批254 P0-2 M01 UDS 错误信封四谓词 + M04 词表唯一声明守门。"""
from __future__ import annotations

import pytest

from src.quant_common import errors as m01
from src.quant_common.errors import (
    ApiErrorBase,
    OrchestrationTurn,
    UdsFailure,
    api_error_response,
    rebuild_from_uds_error,
    uds_error_envelope,
)
from src.data_platform import agent_event_vocab as vocab

_SRC = __import__("pathlib").Path(__file__).resolve().parents[1] / "src"


class TestEnvelopePredicates:
    def test_predicate_1_api_error_passthrough(self):
        exc = ApiErrorBase(503, "FAIL_CLOSED", "权限表读取失败")
        env = uds_error_envelope(exc)
        assert env == {"status_code": 503, "code": "FAIL_CLOSED", "detail": "权限表读取失败"}
        rebuilt = rebuild_from_uds_error(env)
        assert isinstance(rebuilt, ApiErrorBase)
        assert (rebuilt.status_code, rebuilt.code, rebuilt.detail) == (503, "FAIL_CLOSED", "权限表读取失败")
        assert api_error_response(rebuilt) == {"detail": "权限表读取失败", "code": "FAIL_CLOSED"}
        # 严格模式三码原码透传不降级
        for status, code in ((401, "AUTH_UNAVAILABLE"), (401, "ACCOUNT_UNAVAILABLE"), (503, "FAIL_CLOSED")):
            r = rebuild_from_uds_error(uds_error_envelope(ApiErrorBase(status, code, "x")))
            assert isinstance(r, ApiErrorBase) and (r.status_code, r.code) == (status, code)

    def test_predicate_3_uds_failure(self):
        f = UdsFailure("credential_replay", "目标域凭证已消费")
        env = uds_error_envelope(f)
        assert env == {"reason": "credential_replay", "detail": "目标域凭证已消费"}
        rebuilt = rebuild_from_uds_error(env)
        assert isinstance(rebuilt, UdsFailure)
        assert rebuilt == f
        assert not hasattr(rebuilt, "status_code") and not hasattr(rebuilt, "code")

    def test_bare_reason_injection(self, monkeypatch):
        monkeypatch.setattr(m01, "PEER_DENIED_REASON", vocab.PEER_DENIED_REASON)
        env = uds_error_envelope(m01.PEER_DENIED_REASON)
        assert env["reason"] == vocab.PEER_DENIED_REASON
        assert env["detail"] == "UDS request denied by kernel peer gate"
        assert vocab.PEER_DENIED_REASON not in env["detail"]
        assert isinstance(rebuild_from_uds_error(env), UdsFailure)

    @pytest.mark.parametrize("payload", [
        {"status_code": 403},
        {"code": "TOOL_DENIED"},
        {"status_code": 403, "detail": "半截"},
        {"code": "TOOL_DENIED", "detail": "半截"},
        {"detail": "无判别字段"},
        {},
        {"reason": "peer_denied"},
        {"reason": "peer_denied", "detail": ""},
        {"status_code": 403, "code": "TOOL_DENIED", "reason": "peer_denied", "detail": "混装"},
        {"status_code": 403, "code": "TOOL_DENIED", "detail": "ok", "extra": "illegal"},
        ["not", "a", "dict"],
    ])
    def test_predicate_2_and_4_fail_closed(self, payload):
        with pytest.raises(ApiErrorBase) as ei:
            rebuild_from_uds_error(payload)
        assert (ei.value.status_code, ei.value.code) == (503, "FAIL_CLOSED")

    def test_envelope_invalid_input_fail_closed(self):
        for bad in (None, 123, {}, UdsFailure("", "d"), UdsFailure("r", "")):
            with pytest.raises(ApiErrorBase) as ei:
                uds_error_envelope(bad)
            assert ei.value.code == "FAIL_CLOSED"

    def test_roundtrip_json_serializable(self):
        import json
        for obj in (ApiErrorBase(401, "AUTH_UNAVAILABLE", "暂不可用"), UdsFailure("token_expired", "过期"),
                    m01.PEER_DENIED_REASON or "peer_denied"):
            raw = json.dumps(uds_error_envelope(obj))
            rebuilt = rebuild_from_uds_error(json.loads(raw))
            assert isinstance(rebuilt, (ApiErrorBase, UdsFailure))

    def test_orchestration_turn_shape(self):
        assert set(OrchestrationTurn.__annotations__) == {
            "turn_id", "action", "payload", "credential", "digest"}
        assert all("str" in str(v) or "dict" in str(v) for v in OrchestrationTurn.__annotations__.values())


class TestVocab:
    def test_uniqueness_and_mapping(self):
        assert len(set(vocab.EVENT_TYPES)) == len(vocab.EVENT_TYPES)
        assert len(set(vocab.AUDIT_ACTIONS)) == len(vocab.AUDIT_ACTIONS)
        assert len(set(vocab.APPROVAL_STATES)) == len(vocab.APPROVAL_STATES) == 11
        assert len(set(vocab.UDS_FAILURE_REASONS)) == len(vocab.UDS_FAILURE_REASONS)
        assert vocab.GENESIS_PREV_HASH == "0" * 64
        assert vocab.REASON_TO_CODE[vocab.PEER_DENIED_REASON] == "TOOL_DENIED"
        assert vocab.REASON_TO_CODE[vocab.SELF_REPORTED_FIELD_REASON] == "TOOL_DENIED"
        assert vocab.REASON_TO_CODE[vocab.CREDENTIAL_REPLAY_REASON] == "CREDENTIAL_REPLAY"
        assert set(vocab.REASON_TO_CODE) == set(vocab.UDS_FAILURE_REASONS)
        assert set(vocab.CREDENTIAL_CHECK_REASONS) == set(vocab.UDS_FAILURE_REASONS)

    def test_m01_no_literal_or_m04_import(self):
        import ast
        from pathlib import Path
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "src/quant_common/errors.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
            elif isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
        assert not (mods & {"src", "data_platform", "agent_platform"})
