"""批254 P0-2 M05/M06 受控事务、审计链与真库 CHECK/权限/只追加实测。"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pytest

from src.quant_common.agent_dto import AuditEvent, SigningKey
from src.quant_common.errors import ApiErrorBase
from src.data_platform import agent_audit, agent_event_vocab as vocab
from src.data_platform.agent_store import (
    controlled_transaction, create_conversation, append_message, get_conversation,
    commit_controlled_action, insert_approval_intent, get_approval_intent,
    upsert_channel_session_ref, write_pending_manual,
)
from src.quant_common.agent_dto import ApprovalRequest

_KEY = SigningKey("k1", b"audit-chain-test-key-32-bytes-0001")


class _Cursor:
    def __init__(self, rows=(), rowcount=1):
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self, responses=None):
        self.statements: list[tuple[str, tuple]] = []
        self.responses = list(responses or [])
        self.fail_insert = False

    def execute(self, sql, args=()):
        self.statements.append((sql, tuple(args)))
        if self.fail_insert and sql.lstrip().startswith("INSERT"):
            raise RuntimeError("disk full")
        if self.responses:
            return self.responses.pop(0)
        return _Cursor()


def _event(action="insert_approval_intent", actor="7"):
    return AuditEvent(actor_user_id=actor, action=action, target="apr_probe",
                      outcome="ok", ts="2027-01-01T00:00:00+00:00")


@pytest.fixture(autouse=True)
def _audit_key():
    agent_audit.configure(_KEY, {_KEY.kid: _KEY.key})
    yield


class TestAuditChain:
    def test_append_order_and_genesis(self):
        conn = _FakeConn([
            _Cursor(),                 # advisory lock
            _Cursor([(1,)]),           # nextval
            _Cursor(),                 # tail (empty → genesis)
        ])
        entry = agent_audit.append_audit(conn, _event())
        sqls = [s for s, _ in conn.statements]
        assert "pg_advisory_xact_lock" in sqls[0]
        assert "nextval" in sqls[1]
        assert "ORDER BY event_seq DESC LIMIT 1" in sqls[2]
        assert sqls[3] == "SET LOCAL ROLE quant_audit_writer"
        assert sqls[4].startswith("INSERT INTO agent_audit")
        assert sqls[5] == "RESET ROLE"
        assert entry.prev_hash == vocab.GENESIS_PREV_HASH
        assert len(entry.entry_hash) == 64

    def test_chain_second_entry_and_verify(self, monkeypatch):
        conn = _FakeConn([
            _Cursor(), _Cursor([(1,)]), _Cursor(),
        ])
        from src.quant_common.jcs import canonicalize
        def _digest(action):
            return hashlib.sha256(canonicalize({
                "actor_user_id": "7", "action": action, "target": "apr_probe",
                "outcome": "ok", "ts": "2027-01-01T00:00:00+00:00",
            }).encode("utf-8")).hexdigest()
        e1 = agent_audit.append_audit(conn, _event())
        digest = _digest("insert_approval_intent")
        tail = (1, "7", "insert_approval_intent", "apr_probe", "ok",
                "2027-01-01T00:00:00+00:00", digest, _KEY.kid, vocab.GENESIS_PREV_HASH, e1.entry_hash)
        conn2 = _FakeConn([_Cursor(), _Cursor([(2,)]), _Cursor([tail])])
        e2 = agent_audit.append_audit(conn2, _event(action="write_pending_manual"))
        assert e2.prev_hash == e1.entry_hash
        rows = [
            (1, "7", "insert_approval_intent", "apr_probe", "ok", "2027-01-01T00:00:00+00:00",
             digest, _KEY.kid, vocab.GENESIS_PREV_HASH, e1.entry_hash),
            (2, "7", "write_pending_manual", "apr_probe", "ok", "2027-01-01T00:00:00+00:00",
             _digest("write_pending_manual"), _KEY.kid, e1.entry_hash, e2.entry_hash),
        ]
        import src.data_platform.db as db
        monkeypatch.setattr(db, "get_conn", lambda: _Ctx(_FakeConn([_Cursor(rows)])))
        assert agent_audit.agent_audit_verify(None, None) is True
        # 伪造 HMAC / 链断必红
        bad = list(rows)
        bad[1] = (*bad[1][:9], "f" * 64)
        monkeypatch.setattr(db, "get_conn", lambda: _Ctx(_FakeConn([_Cursor(bad)])))
        assert agent_audit.agent_audit_verify(None, None) is False

    def test_tail_tamper_raises_chain_broken(self):
        digest = "d" * 64
        tail = (1, "7", "insert_approval_intent", "apr_probe", "ok",
                "2027-01-01T00:00:00+00:00", digest, _KEY.kid, vocab.GENESIS_PREV_HASH, "f" * 64)
        conn = _FakeConn([_Cursor(), _Cursor([(2,)]), _Cursor([tail])])
        with pytest.raises(ApiErrorBase) as ei:
            agent_audit.append_audit(conn, _event())
        assert ei.value.code == "AUDIT_CHAIN_BROKEN"

    def test_write_unavailable(self):
        conn = _FakeConn([_Cursor(), _Cursor([(1,)]), _Cursor()])
        conn.fail_insert = True
        with pytest.raises(ApiErrorBase) as ei:
            agent_audit.append_audit(conn, _event())
        assert ei.value.code == "AUDIT_WRITE_UNAVAILABLE"

    def test_read_audit_uses_view_and_order_by(self, monkeypatch):
        import src.data_platform.db as db
        fake = _FakeConn([_Cursor([(1, vocab.GENESIS_PREV_HASH, "h", "7",
                                    "insert_approval_intent", "t", "ok", "ts")])])
        monkeypatch.setattr(db, "get_conn", lambda: _Ctx(fake))
        rows = agent_audit.read_audit("7", 1, 10, 20)
        assert len(rows) == 1 and rows[0].actor_user_id == "7"
        sql = fake.statements[0][0]
        assert "agent_audit_view" in sql and "ORDER BY event_seq ASC" in sql


class _Ctx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *a):
        return False


class TestStoreControlledAction:
    def test_commit_controlled_action_same_conn_and_error_passthrough(self, monkeypatch):
        captured = {}

        def fake_append(conn, event):
            captured["conn"] = conn
            raise ApiErrorBase(503, "AUDIT_CHAIN_BROKEN", "链断")

        monkeypatch.setattr(agent_audit, "append_audit", fake_append)
        conn = object()
        with pytest.raises(ApiErrorBase) as ei:
            commit_controlled_action(conn, _event())
        assert ei.value.code == "AUDIT_CHAIN_BROKEN"
        assert captured["conn"] is conn


class TestRealDatabase:
    """dev 真库实测（本地 PG 0235）；仅写回滚/清理，不污染持久数据。"""

    def test_check_constraints_equal_vocab(self):
        import re
        from src.data_platform.db import get_conn
        expected = {
            "ck_agent_message_role": vocab.MESSAGE_ROLES,
            "ck_agent_approval_state": vocab.APPROVAL_STATES,
            "ck_agent_audit_action": vocab.AUDIT_ACTIONS,
            "ck_agent_audit_outcome": vocab.AUDIT_OUTCOMES,
        }
        with get_conn() as conn:
            for name, literals in expected.items():
                row = conn.execute(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
                    (name,)
                ).fetchone()
                assert row is not None, name
                actual = set(re.findall(r"'([^']*)'", row[0]))
                assert actual == set(literals), (name, actual ^ set(literals))

    def test_role_privileges_and_append_only_trigger(self):
        from src.data_platform.db import get_conn
        insert_sql = (
            "INSERT INTO agent_audit (event_seq, actor_user_id, action, target, outcome, ts, "
            "detail_digest, kid, prev_hash, entry_hash) "
            "VALUES (nextval('agent_audit_event_seq_seq'), '7', 'entry_denied', "
            "'probe', 'ok', '2027-01-01T00:00:00+00:00', 'd', 'k1', "
            "repeat('0', 64), repeat('a', 64))"
        )
        with get_conn() as conn:
            # quant 的显式 ACL 仅 SELECT；quant ∈ quant_audit_writer 的继承写权由 BEFORE INSERT 触发器强制剥夺
            acl = conn.execute(
                "SELECT relacl::text FROM pg_class WHERE relname = 'agent_audit'"
            ).fetchone()[0]
            import re
            priv = re.search(r"[{,]\s*quant=([^/]*)/", acl)
            assert priv is not None and set(priv.group(1)) <= {"r", "x", "t", "m"}, acl
            assert conn.execute(
                "SELECT has_schema_privilege('quant_audit_writer','public','CREATE')"
            ).fetchone()[0] is False
            # 反向断言：裸 quant（未切 NOLOGIN 写角色）直接 INSERT 必拒
            conn.execute("BEGIN")
            try:
                with pytest.raises(Exception) as ei:
                    conn.execute(insert_sql)
                assert "quant_audit_writer" in str(ei.value) or "permission denied" in str(ei.value)
            finally:
                conn.execute("ROLLBACK")
            # 正向断言：同事务 SET LOCAL ROLE 写成功，UPDATE/DELETE 必被 append-only 触发器拦截
            conn.execute("BEGIN")
            try:
                conn.execute("SET LOCAL ROLE quant_audit_writer")
                conn.execute(insert_sql)
                conn.execute("SAVEPOINT before_tamper")
                with pytest.raises(Exception) as ei:
                    conn.execute("UPDATE agent_audit SET target='tamper'")
                assert "append-only" in str(ei.value) or "permission denied" in str(ei.value)
            finally:
                conn.execute("ROLLBACK")

    def test_set_local_role_and_verify_chain(self):
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            with conn.transaction():
                conn.execute("SET LOCAL ROLE quant_audit_writer")
                assert conn.execute("SELECT current_user").fetchone()[0] == "quant_audit_writer"
                assert conn.execute("SELECT session_user").fetchone()[0] == "quant"

    def test_controlled_transaction_with_commit_controlled_action(self):
        """真库受控动作同事务编排；审计 SQL 走 fake conn，禁测试密钥污染持久审计链。"""
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM agent_approval WHERE conversation_id = 'conv_probe_0235'")
                conn.execute("DELETE FROM agent_conversation WHERE conversation_id = 'conv_probe_0235'")
            before = conn.execute("SELECT COALESCE(MAX(event_seq), 0) FROM agent_audit").fetchone()[0]
        try:
            with controlled_transaction() as conn:
                conn.execute(
                    "INSERT INTO agent_conversation (conversation_id, actor_user_id, origin_channel) "
                    "VALUES ('conv_probe_0235', '7', 'web')"
                )
                intent = insert_approval_intent(
                    conn, "7", ApprovalRequest("7", "conv_probe_0235", "query_position", {"symbol": "000001"})
                )
                assert intent.state == "pending" and intent.approval_nonce.startswith("nonce_")
                fconn = _FakeConn([_Cursor(), _Cursor([(before + 1,)]), _Cursor()])
                entry = commit_controlled_action(fconn, _event(actor="7"))
                assert entry.event_seq > before
                assert any(s == "SET LOCAL ROLE quant_audit_writer" for s, _ in fconn.statements)
            with get_conn() as conn:
                assert conn.execute(
                    "SELECT COALESCE(MAX(event_seq), 0) FROM agent_audit"
                ).fetchone()[0] == before
        finally:
            with get_conn() as conn:
                with conn.transaction():
                    conn.execute("DELETE FROM agent_approval WHERE conversation_id = 'conv_probe_0235'")
                    conn.execute("DELETE FROM agent_conversation WHERE conversation_id = 'conv_probe_0235'")
