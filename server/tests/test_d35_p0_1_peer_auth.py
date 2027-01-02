"""批253 / D35 P0-1：M07 peer_auth 与 M08 uds_launcher 契约与反向注入自证。"""
from __future__ import annotations

import ast
import ctypes
import errno
import grp
import os
import socket
import struct
from pathlib import Path

import pytest

from src.agent_platform import peer_auth, uds_launcher
from src.quant_common.errors import ApiErrorBase

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
_PEER_SRC = _SRC_ROOT / "agent_platform" / "peer_auth.py"
_LAUNCH_SRC = _SRC_ROOT / "agent_platform" / "uds_launcher.py"


def _imported_modules(source: str) -> set[str]:
    tree = ast.parse(source)
    mods: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                mods.add(a.name)
        elif isinstance(n, ast.ImportFrom):
            if n.module:
                mods.add(n.module)
    return mods


def _forbidden_m07_imports(source: str) -> set[str]:
    allowed_std = {"__future__", "ctypes", "logging", "os", "socket", "struct", "dataclasses", "typing"}
    bad = set()
    for mod in _imported_modules(source):
        if mod in allowed_std or mod == "src.quant_common.errors":
            continue
        bad.add(mod)
    return bad


def _m08_ctor_peercontext(source: str) -> bool:
    return "PeerContext(" in source


def _m08_calls_bind_peer(source: str) -> bool:
    tree = ast.parse(source)
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "accept_with_peer":
            for c in ast.walk(n):
                if isinstance(c, ast.Attribute) and c.attr == "bind_peer":
                    return True
    return False


def test_m07_import_boundary_and_reverse_injection():
    assert _forbidden_m07_imports(_PEER_SRC.read_text(encoding="utf-8")) == set()
    bad = "import src.data_platform.agent_event_vocab\nfrom src.quant_common.agent_dto import X\n"
    assert _forbidden_m07_imports(bad) == {"src.data_platform.agent_event_vocab", "src.quant_common.agent_dto"}


def test_m08_no_second_peercontext_producer_and_uses_bind_peer():
    src = _LAUNCH_SRC.read_text(encoding="utf-8")
    assert not _m08_ctor_peercontext(src)
    assert _m08_ctor_peercontext("x = PeerContext(1, 'u')\n")
    assert _m08_calls_bind_peer(src)
    broken = "def accept_with_peer(sock_fd, handler):\n    handler(None, sock_fd)\n"
    assert not _m08_calls_bind_peer(broken)


def test_p0_2_probe_whitelist_exact_rows():
    """批256 同批重写：保留 P0-2 三条探针行（验收受控例外）+ P0-4 生产调用边整表冻结。"""
    probe_rows = [
        ("quant-p02-token-client.service", "agent-token-broker.sock", "POST", None),
        ("quant-p02-entry-server.service", "agent-token-broker.sock", "POST", None),
        ("quant-p02-entry-client.service", "agent-p02-target.sock", "POST", None),
    ]
    assert [(r.peer_unit, r.target, r.method, r.rpc_method) for r in peer_auth.WHITELIST][:3] == probe_rows
    # 探针行 allowed_targets 仅 agent-p02-target.sock，不含生产 socket/方法
    assert all(all(t[0] == "agent-p02-target.sock" for t in r.allowed_targets)
               for r in peer_auth.WHITELIST[:3])
    # 探针单元不对应任何生产单元名
    assert not set(r[0] for r in probe_rows) & set(peer_auth.UNIT_NAMES.values())
    assert [(r.peer_unit, r.target, r.method, r.rpc_method) for r in peer_auth.WHITELIST] == [
        *probe_rows,
        ("quant-web-api@quant.service", "agent-token-broker.sock", "POST", None),
        ("quant-web-api@quant.service", "agent-mcp-gateway.sock", "POST", None),
        ("quant-agent-launcher@session.service", "agent-token-broker.sock", "POST", None),
        ("quant-agent-launcher@llm-proxy.service", "agent-token-broker.sock", "POST", None),
        ("quant-agent-launcher@mcp-gateway.service", "agent-token-broker.sock", "POST", None),
        ("quant-web-api@quant.service", "agent-session.sock", "POST", "open_session"),
        ("quant-web-api@quant.service", "agent-session.sock", "POST", "continue_session"),
        ("quant-web-api@quant.service", "agent-session.sock", "POST", "sanitize_context"),
        ("quant-web-api@quant.service", "agent-orchestrator.sock", "POST", None),
        ("quant-web-api@quant.service", "agent-llm-proxy.sock", "POST", "proxy_reload_config"),
        ("quant-web-api@quant.service", "agent-llm-proxy.sock", "POST", "proxy_test_model"),
        ("quant-agent-orchestrator.service", "agent-llm-proxy.sock", "POST", "proxy_chat"),
        ("quant-agent-orchestrator.service", "agent-llm-proxy.sock", "POST", "proxy_chat_stream"),
        ("quant-agent-orchestrator.service", "agent-mcp-gateway.sock", "POST", "tools/list"),
        ("quant-agent-orchestrator.service", "agent-mcp-gateway.sock", "POST", "tools/call"),
    ]
    assert set(peer_auth._PROD_TARGETS) == {
        ("agent-session.sock", "POST", "open_session"),
        ("agent-session.sock", "POST", "continue_session"),
        ("agent-session.sock", "POST", "sanitize_context"),
        ("agent-llm-proxy.sock", "POST", "proxy_chat"),
        ("agent-llm-proxy.sock", "POST", "proxy_chat_stream"),
        ("agent-llm-proxy.sock", "POST", "proxy_reload_config"),
        ("agent-llm-proxy.sock", "POST", "proxy_test_model"),
        ("agent-mcp-gateway.sock", "POST", "tools/list"),
        ("agent-mcp-gateway.sock", "POST", "tools/call"),
    }
    assert not peer_auth.authorize_peer(
        peer_auth.PeerContext(1, "quant-peer-probe.service"), "agent-token-broker.sock", "POST")


def test_p0_2_whitelist_reverse_rejection():
    """反向拒放自证：非白名单单元/错 target/错 rpc_method 均零命中。"""
    for unit, target, method, rpc in (
        ("quant-agent.service", "agent-token-broker.sock", "POST", None),
        ("quant-p02-token-client.service", "agent-p02-target.sock", "POST", None),
        ("quant-p02-token-client.service", "agent-token-broker.sock", "GET", None),
        ("quant-p02-entry-client.service", "agent-p02-target.sock", "POST", "tools_call"),
    ):
        assert peer_auth.authorize_peer(peer_auth.PeerContext(1, unit), target, method, rpc) is False


def test_normalize_target_triple_mapping_and_idempotent():
    a = peer_auth.normalize_target_triple(" quant.aud ", " GET ", None)
    assert a == ("quant.aud", "GET", None)
    b = peer_auth.normalize_target_triple(" quant.aud ", " GET ", "  ")
    assert b == a
    c = peer_auth.normalize_target_triple(*a)
    assert c == a
    d = peer_auth.normalize_target_triple("quant.aud", "POST", "tools/call")
    assert d == ("quant.aud", "POST", "tools/call")


def test_authorize_and_allowed_targets_with_fixture(monkeypatch, caplog):
    row = peer_auth.PeerWhitelistRow(
        peer_unit="quant-web-api@quant.service",
        target="llm",
        method="POST",
        rpc_method=None,
        allowed_targets=(("llm", "POST", None), ("mcp", "POST", "tools/call")),
    )
    monkeypatch.setattr(peer_auth, "WHITELIST", (row,))
    peer = peer_auth.PeerContext(peer_pid=1, peer_unit="quant-web-api@quant.service")
    assert peer_auth.authorize_peer(peer, "llm", "POST") is True
    assert peer_auth.allowed_targets_for_peer(peer, "llm", "POST") == frozenset({
        ("llm", "POST", None), ("mcp", "POST", "tools/call"),
    })
    assert peer_auth.authorize_peer(peer, "llm", "GET") is False
    assert peer_auth.authorize_peer(peer, "llm", "POST", "tools/call") is False  # rpc_method 精确匹配（None 非通配）
    with caplog.at_level("WARNING"):
        assert peer_auth.authorize_peer(peer, "mcp", "POST") is False
    assert "peer denied" in caplog.text
    assert peer_auth.authorize_peer(peer_auth.PeerContext(1, ""), "llm", "POST") is False
    assert peer_auth.allowed_targets_for_peer(peer_auth.PeerContext(1, ""), "llm", "POST") == frozenset()


def test_resolve_peer_unit_failure_modes(monkeypatch):
    monkeypatch.setattr(peer_auth, "_load_sd_pid_get_unit", lambda: None)
    assert peer_auth.resolve_peer_unit(1234) == ""

    class _NoSym:
        pass

    monkeypatch.setattr(peer_auth, "_load_sd_pid_get_unit", lambda: _NoSym())
    assert peer_auth.resolve_peer_unit(1234) == ""

    class _FakeFn:
        def __init__(self, rc, unit=None):
            self.rc = rc
            self.unit = unit

        def __call__(self, pid, out):
            if self.unit is not None:
                out._obj.value = self.unit
            return self.rc

    class _Lib:
        def __init__(self, fn):
            self.sd_pid_get_unit = fn

    monkeypatch.setattr(peer_auth, "_load_sd_pid_get_unit", lambda: _Lib(_FakeFn(1)))
    assert peer_auth.resolve_peer_unit(1234) == ""
    monkeypatch.setattr(peer_auth, "_load_sd_pid_get_unit", lambda: _Lib(_FakeFn(0, None)))
    assert peer_auth.resolve_peer_unit(1234) == ""
    assert peer_auth.resolve_peer_unit(0) == ""
    assert peer_auth.authorize_peer(peer_auth.PeerContext(1, ""), "x", "GET") is False


def test_lib_candidates_dynamic_probe(monkeypatch):
    assert len(peer_auth.LIB_CANDIDATES) >= 2
    attempted = []

    class _FakeLib:
        class sd_pid_get_unit:
            pass

    def fake_cdll(path):
        attempted.append(path)
        if len(attempted) < 2:
            raise OSError("not found")
        return _FakeLib()

    monkeypatch.setattr(peer_auth.ctypes, "CDLL", fake_cdll)
    monkeypatch.setattr(peer_auth, "_LIB_TRIED", False)
    monkeypatch.setattr(peer_auth, "_LIB_CACHE", None)
    lib = peer_auth._load_sd_pid_get_unit()
    assert lib is not None
    assert len(set(attempted)) >= 2
    assert peer_auth._load_sd_pid_get_unit() is lib  # 缓存


def test_peer_pid_from_fd_socketpair_and_bind_peer(monkeypatch):
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert peer_auth.peer_pid_from_fd(a.fileno()) == os.getpid()
        monkeypatch.setattr(peer_auth, "resolve_peer_unit", lambda pid: "quant-test.service")
        ctx = peer_auth.bind_peer(a.fileno())
        assert ctx.peer_pid == os.getpid()
        assert ctx.peer_unit == "quant-test.service"
    finally:
        a.close(); b.close()


def test_bind_uds_permissions_and_errors(tmp_path, monkeypatch):
    gname = grp.getgrgid(os.getgid()).gr_name
    p = str(tmp_path / "quant-test.sock")
    chown_calls = []
    real_chown = os.chown
    def spy_chown(path, uid, gid):
        chown_calls.append((path, uid, gid))
        return real_chown(path, uid, gid)
    monkeypatch.setattr(uds_launcher.os, "chown", spy_chown)
    fd = uds_launcher.bind_uds(p, gname, 0o660)
    assert chown_calls == [(p, -1, os.getgid())]
    try:
        st = os.stat(p)
        assert (st.st_mode & 0o777) == 0o660
        assert st.st_gid == os.getgid()
        assert os.fstat(fd) is not None
    finally:
        os.close(fd)
        os.unlink(p)
    with pytest.raises(ApiErrorBase):
        uds_launcher.bind_uds(str(tmp_path / "bad.sock"), "no-such-group-xyz")


def test_handoff_fd_validation_and_exec(monkeypatch):
    monkeypatch.setattr(os, "set_inheritable", lambda fd, flag: None)
    monkeypatch.setattr(os, "execv", lambda path, argv: None)
    fd = os.open(os.devnull, os.O_RDONLY)
    try:
        with pytest.raises(ApiErrorBase):
            uds_launcher.handoff_fd(fd, ["/bin/true", "--fd"])
        with pytest.raises(ApiErrorBase):
            uds_launcher.handoff_fd(fd, ["/bin/true", "--fd", str(fd + 99)])
        with pytest.raises(ApiErrorBase):
            uds_launcher.handoff_fd(fd, ["/bin/true", "--uds", "x.sock"])
        with pytest.raises(ApiErrorBase):
            uds_launcher.handoff_fd(fd, ["/bin/true", "--uds=/run/q.sock", "--fd", str(fd)])
        with pytest.raises(ApiErrorBase):
            uds_launcher.handoff_fd(fd, ["/bin/true", "--fd", str(fd), "--fd", str(fd)])
        called = {}
        monkeypatch.setattr(os, "set_inheritable", lambda f, flag: called.setdefault("inh", (f, flag)))
        monkeypatch.setattr(os, "execv", lambda path, argv: called.setdefault("exec", (path, argv)))
        uds_launcher.handoff_fd(fd, ["/usr/bin/python3.12", "-m", "uvicorn", "--fd", str(fd)])
        assert called["inh"] == (fd, True)
        assert called["exec"][1][-2:] == ["--fd", str(fd)]
        assert "--uds" not in called["exec"][1]
        # execv 抛错 -> M01 + 留痕
        def boom(path, argv):
            raise OSError("exec failed")
        monkeypatch.setattr(os, "execv", boom)
        with pytest.raises(ApiErrorBase):
            uds_launcher.handoff_fd(fd, ["/bin/true", "--fd", str(fd)])
    finally:
        os.close(fd)


def test_accept_with_peer_delegates_once(monkeypatch):
    calls = []
    monkeypatch.setattr(uds_launcher.os, "dup", lambda fd: fd)
    monkeypatch.setattr(uds_launcher.peer_auth, "bind_peer", lambda fd: calls.append(("bind", fd)) or peer_auth.PeerContext(7, "u"))

    class _FakeConn:
        def fileno(self):
            return 42

        def close(self):
            pass

    class _FakeSrv:
        def __init__(self):
            self.n = 0

        def accept(self):
            self.n += 1
            if self.n == 1:
                return _FakeConn(), None
            raise OSError(errno.EBADF, "closed")

        def close(self):
            pass

    monkeypatch.setattr(uds_launcher.socket, "socket", lambda *a, **k: _FakeSrv())
    got = []
    with pytest.raises(ApiErrorBase):
        uds_launcher.accept_with_peer(3, lambda peer, cfd: got.append((peer.peer_unit, cfd)))
    assert calls == [("bind", 42)]
    assert got == [("u", 42)]


def test_resolve_peer_unit_success_path(monkeypatch):
    import ctypes
    libc = ctypes.CDLL(None)
    libc.malloc.restype = ctypes.c_void_p
    libc.malloc.argtypes = [ctypes.c_size_t]
    def fake_fn(pid, out):
        raw = b"quant-test.service\x00"
        ptr = libc.malloc(len(raw))
        ctypes.memmove(ptr, raw, len(raw))
        out._obj.value = ptr
        return 0
    class _Lib:
        sd_pid_get_unit = staticmethod(fake_fn)
    monkeypatch.setattr(peer_auth, "_load_sd_pid_get_unit", lambda: _Lib())
    assert peer_auth.resolve_peer_unit(1234) == "quant-test.service"


def _parse_unit_table(wrapper_src):
    import re
    block = wrapper_src.split("declare -A UNIT_TABLE=(", 1)[1].split(chr(10) + ")", 1)[0]
    rows = dict(re.findall(r'\["([^"]+)"\]="([^"]+)"', block))
    return rows


def _effective_triple(unit_text):
    """算 systemd 生效 (User, Group, SupplementaryGroups)；∅ 严格为无该行。"""
    sec = None
    user = group = supp = None
    supp_cnt = 0
    for line in unit_text.splitlines():
        ls = line.strip()
        if ls.startswith("[") and ls.endswith("]"):
            sec = ls
            continue
        if sec != "[Service]":
            continue
        if ls.startswith("User="):
            user = ls[len("User="):].strip()
        elif ls.startswith("Group="):
            group = ls[len("Group="):].strip()
        elif ls.startswith("SupplementaryGroups="):
            supp_cnt += 1
            supp = ls[len("SupplementaryGroups="):].strip()
    if user and not group:
        import pwd
        group = grp.getgrgid(pwd.getpwnam(user).pw_gid).gr_name
    if supp_cnt > 1:
        return f"__DUP_SUPP_{supp_cnt}__", group or "", supp or ""
    if supp_cnt == 0:
        supp = ""
    return user, group, supp


def _validate_unit_table(wrapper_src, systemd_dir):
    errors = []
    rows = _parse_unit_table(wrapper_src)
    unit_files = sorted(p.name for p in Path(systemd_dir).glob("*.service"))
    if sorted(rows) != unit_files:
        errors.append(f"表键集 != 单元集: {sorted(rows)} vs {unit_files}")
    for name, want in rows.items():
        f = Path(systemd_dir) / name
        if not f.is_file():
            errors.append(f"表项无单元文件: {name}")
            continue
        got = _effective_triple(f.read_text(encoding="utf-8"))
        if got != tuple(want.split(":")):
            errors.append(f"{name}: 生效值 {got} != 表值 {want}")
        if name == "quant-agent-launcher@.service" and "EnvironmentFile=" not in f.read_text(encoding="utf-8"):
            errors.append(f"{name}: 缺 EnvironmentFile")
    return errors


def test_unit_table_covers_existing_units_without_extras():
    wrapper_path = _SRC_ROOT.parents[1] / "deploy" / "wrappers" / "quant-install-units"
    assert b"\r" not in wrapper_path.read_bytes()  # 禁裸 CR（文本往返会破坏 awk 正则）
    wrapper_src = wrapper_path.read_text(encoding="utf-8")
    systemd_dir = _SRC_ROOT.parent / "scripts" / "systemd"
    assert _validate_unit_table(wrapper_src, systemd_dir) == []
    rows = _parse_unit_table(wrapper_src)
    assert len(rows) == 12
    assert rows["quant-web-api@.service"] == "quant:quant:quant-agent"
    assert rows["quant-agent-launcher@.service"] == "quant:quant-agent:"
    assert rows["quant-agent-orchestrator.service"] == "quant-agent:quant-agent:"
    # 反向注入自证：删表项 / 改期望值 / ∅ 夹带额外组必红
    broken_missing = wrapper_src.replace('["quant-web-api@.service"]="quant:quant:quant-agent"' + chr(10), "")
    assert _validate_unit_table(broken_missing, systemd_dir)
    broken_value = wrapper_src.replace('["quant-web-api@.service"]="quant:quant:quant-agent"', '["quant-web-api@.service"]="quant:quant:"')
    assert _validate_unit_table(broken_value, systemd_dir)
    broken_supp = (systemd_dir / "quant-celery-risk@.service").read_text(encoding="utf-8").replace(
        "Group=quant", "Group=quant\nSupplementaryGroups=quant-agent", 1)
    assert _validate_unit_table(wrapper_src, systemd_dir) == []
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        for f in Path(systemd_dir).glob("*.service"):
            (Path(td) / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
        (Path(td) / "quant-celery-risk@.service").write_text(broken_supp, encoding="utf-8")
        assert _validate_unit_table(wrapper_src, td)
        # 重复 SupplementaryGroups= 必红（与 wrapper 一致）
        dup_supp = (systemd_dir / "quant-celery-risk@.service").read_text(encoding="utf-8").replace(
            "Group=quant", "Group=quant\nSupplementaryGroups=quant-agent\nSupplementaryGroups=quant-agent", 1)
        (Path(td) / "quant-celery-risk@.service").write_text(dup_supp, encoding="utf-8")
        assert _validate_unit_table(wrapper_src, td)
