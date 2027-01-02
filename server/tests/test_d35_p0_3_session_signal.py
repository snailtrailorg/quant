"""批255 P0-3：M12 会话服务真库归属/跨通道映射/脱敏与层2 AuthorizedCall 构造守门。"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.agent_platform import entry_gate, peer_auth, session_service
from src.quant_common.agent_dto import ConversationRef
from src.quant_common.errors import ApiErrorBase
from src.data_platform.db import get_conn

_SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def authorized_factory(monkeypatch):
    """仅经 M25.authorize_entry 产出 AuthorizedCall（fake verifier + 进程内单测打桩）。"""
    monkeypatch.setattr(entry_gate, "permissions_for_user_id",
                        lambda uid: SimpleNamespace(user_id=uid))
    monkeypatch.setattr(peer_auth, "authorize_peer", lambda *a, **k: True)

    def _make(sub="7", channel="web", cid=None, claims_sub=None, ctx_uid=None):
        anchor = {
            "sub": sub, "channel": channel, "conversation_id": cid,
            "allowed_targets": [], "tools_digest_hash": None,
        }
        claims = {"sub": claims_sub if claims_sub is not None else sub,
                  "handle_ref": "handle_p03_abc"}
        ctx_uid = sub if ctx_uid is None else ctx_uid
        entry_gate.configure(lambda *a, **k: {
            "ok": True,
            "result": {"cred_claims": claims, "session_anchor": anchor},
        })
        # 通过可注入 ctx 的 M25 产出路径包装：M25 自身经 M03 解析 ctx，单测打桩返回指定 ctx
        monkeypatch.setattr(entry_gate, "permissions_for_user_id",
                            lambda uid, _u=ctx_uid: SimpleNamespace(user_id=_u))
        return entry_gate.authorize_entry(
            SimpleNamespace(peer_pid=1, peer_unit="quant-p03-test.service"),
            "cred_p03", "agent-p03.sock", "POST", None,
        )

    yield _make
    entry_gate.configure()


@pytest.fixture
def clean_db():
    for sub in ("7", "8"):
        with get_conn() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM agent_channel_session_ref WHERE actor_user_id = %s", (sub,))
                conn.execute("DELETE FROM agent_conversation WHERE actor_user_id = %s", (sub,))
    yield
    for sub in ("7", "8"):
        with get_conn() as conn:
            with conn.transaction():
                conn.execute("DELETE FROM agent_channel_session_ref WHERE actor_user_id = %s", (sub,))
                conn.execute("DELETE FROM agent_conversation WHERE actor_user_id = %s", (sub,))


def _create_pinned_conversation(cid: str = "conv_p03", actor: str = "7", origin: str = "web"):
    with get_conn() as conn:
        with conn.transaction():
            conn.execute(
                "INSERT INTO agent_conversation (conversation_id, actor_user_id, origin_channel) "
                "VALUES (%s, %s, %s)", (cid, actor, origin),
            )


def _row(cid: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT conversation_id, actor_user_id, origin_channel FROM agent_conversation "
            "WHERE conversation_id = %s", (cid,),
        ).fetchone()


def _refs(cid: str):
    with get_conn() as conn:
        return conn.execute(
            "SELECT channel, channel_ref FROM agent_channel_session_ref "
            "WHERE conversation_id = %s ORDER BY channel, channel_ref", (cid,),
        ).fetchall()


class TestM12Session:
    def test_open_session_creates_with_anchor_channel(self, authorized_factory, clean_db):
        ref = session_service.open_session(authorized_factory(sub="7", channel="web"))
        assert ref.actor_user_id == "7" and ref.origin_channel == "web"
        assert _row(ref.conversation_id) == (ref.conversation_id, "7", "web")

    def test_cross_channel_continuation_pointer_no_origin_rewrite(
            self, authorized_factory, clean_db):
        _create_pinned_conversation()
        ref = ConversationRef("conv_p03", "7", "web")
        auth = authorized_factory(sub="7", channel="feishu:oc_123", cid="conv_p03")
        out = session_service.continue_session(auth, ref)
        assert out.origin_channel == "web"
        assert _row("conv_p03") == ("conv_p03", "7", "web")
        assert _refs("conv_p03") == [("feishu", "feishu:oc_123")]

    @pytest.mark.parametrize("kwargs", [
        {"claims_sub": "8"},
        {"ctx_uid": "8"},
        {"cid": "conv_p03_other"},
        {"ref_origin": "feishu"},
    ])
    def test_ownership_mismatch_denied(self, authorized_factory, clean_db, kwargs):
        _create_pinned_conversation()
        ref_origin = kwargs.pop("ref_origin", "web")
        ref = ConversationRef("conv_p03", "7", ref_origin)
        cid = kwargs.pop("cid", "conv_p03")
        auth = authorized_factory(sub="7", channel="web", cid=cid, **kwargs)
        with pytest.raises(ApiErrorBase) as ei:
            session_service.continue_session(auth, ref)
        assert ei.value.status_code == 403 and ei.value.code == "PERM_DENIED"

    def test_sanitize_context_pinned_vectors(self):
        msgs = [{
            "role": "user",
            "content": ("用户 7 来自 oc_123，密钥 sk-secret，令牌 token-xxxx，"
                        "句柄 handle_p03_abc，堆栈 Traceback (most recent call last)，"
                        "SQL SELECT * FROM users，路径 /data/websites/snailtrail.cc/，"
                        "今天天气不错"),
            "user_id": "7", "open_id": "oc_123",
        }]
        out = session_service.sanitize_context(msgs, ["7", "oc_123", "sk-secret"])
        assert len(out) == 1 and set(out[0]) == {"role", "content"}
        text = out[0]["content"]
        for secret in ("7", "oc_123", "sk-secret", "token-xxxx", "handle_p03_abc",
                       "Traceback (most recent call last)", "SELECT * FROM",
                       "/data/websites/snailtrail.cc/"):
            assert secret not in text
        assert text.count("[REDACTED]") == 8
        assert "今天天气不错" in text

    def test_sanitize_context_fail_closed_and_broad_patterns(self):
        msg = [{"role": "user", "content": (
            "用户 7 来自 oc_123，sk-中文密钥 token-中文 handle_中文；"
            "SELECT id FROM users；/home/bernard/Projects/quant/server/.env；"
            "Traceback  (most recent call last):；token-abc.def")}]
        with pytest.raises(ApiErrorBase) as ei:
            session_service.sanitize_context(msg, [])
        assert ei.value.code == "PERM_DENIED"
        with pytest.raises(ApiErrorBase):
            session_service.sanitize_context(msg, None)
        out = session_service.sanitize_context(msg, [7, "oc_123"])
        text = out[0]["content"]
        for leaked in ("7", "oc_123", "sk-中文密钥", "token-中文", "handle_中文",
                       "SELECT id FROM users", "/home/bernard/Projects/quant/server/.env",
                       "Traceback  (most recent call last)", "token-abc.def"):
            assert leaked not in text, leaked
        bypass = [{"role": "sk-secret", "content": (
            '{"token": "eyJhbGciOiJ", "password": "hunter2"}; '
            "Authorization: Bearer eyJhbGciOiJ; SK-CASE123; Token-Case; HANDLE_Case; "
            "traceback (most recent call last); DROP TABLE agent_conversation; "
            "SELECT\n* FROM users; /var/lib/quant/.env; /tmp/secret.txt")}]
        cleaned = session_service.sanitize_context(bypass, ["7", "oc_123"])
        joined = cleaned[0]["role"] + " " + cleaned[0]["content"]
        for leaked in ("sk-secret", "eyJhbGciOiJ", "hunter2", "SK-CASE123",
                       "Token-Case", "HANDLE_Case", "traceback (most recent call last)",
                       "DROP TABLE", "SELECT\n* FROM", "/var/lib/quant/.env", "/tmp/secret.txt"):
            assert leaked not in joined, leaked
        benign = session_service.sanitize_context([{"role": "user", "content": "今天天气不错"}],
                                                  ["7", "oc_123"])
        assert benign == [{"role": "user", "content": "今天天气不错"}]

    def test_malformed_authorized_call_denied_403(self, clean_db):
        bad = SimpleNamespace(cred_claims=None, session_anchor=None,
                              ctx=SimpleNamespace(user_id="7"))
        with pytest.raises(ApiErrorBase) as ei:
            session_service.open_session(bad)
        assert ei.value.status_code == 403 and ei.value.code == "PERM_DENIED"


class TestP03Guards:
    def test_no_sql_no_socket_in_m12(self):
        src = (_SRC / "agent_platform/session_service.py").read_text(encoding="utf-8")
        assert "socket" not in src
        assert "AuthorizedCall(" not in src
        for tbl in ("agent_conversation", "agent_message", "agent_channel_session_ref",
                    "agent_approval", "agent_audit"):
            assert tbl not in src

    @staticmethod
    def _construct_calls(src: str) -> list[str]:
        """别名感知 AST：检出 AuthorizedCall 的任何构造调用（含别名/属性链/getattr）。"""
        tree = ast.parse(src)
        aliases: set[str] = {"AuthorizedCall"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("entry_gate"):
                for a in node.names:
                    if a.name == "AuthorizedCall":
                        aliases.add(a.asname or a.name)
        hits = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in aliases:
                hits.append(fn.id)
            elif isinstance(fn, ast.Attribute) and fn.attr == "AuthorizedCall":
                hits.append(ast.unparse(fn))
            elif any(isinstance(n, ast.Constant) and n.value == "AuthorizedCall"
                     for n in ast.walk(fn)):
                hits.append("getattr:" + ast.unparse(fn))
        return hits

    def test_repo_wide_authorized_call_construction_banned_outside_entry_gate(self):
        for path in sorted(_SRC.rglob("*.py")):
            if path.name == "entry_gate.py":
                continue
            assert self._construct_calls(path.read_text(encoding="utf-8")) == [], str(path)
        # 反向注入：四种别名/属性链/getattr 绕过均必被检出
        base = (_SRC / "agent_platform/session_service.py").read_text(encoding="utf-8")
        for snippet in (
            "from src.agent_platform.entry_gate import AuthorizedCall as AC\n"
            "x = AC(credential='c', cred_claims={}, ctx=None, session_anchor={})\n",
            "import src.agent_platform.entry_gate as eg\n"
            "x = eg.AuthorizedCall(credential='c', cred_claims={}, ctx=None, session_anchor={})\n",
            "x = src.agent_platform.entry_gate.AuthorizedCall(credential='c')\n",
            "x = getattr(eg, 'AuthorizedCall')(credential='c')\n",
        ):
            assert self._construct_calls(base + "\n" + snippet), snippet
