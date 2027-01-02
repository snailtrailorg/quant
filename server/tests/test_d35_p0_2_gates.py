"""批254 P0-2 守门与本批反向注入自证：SQL 归属、import DAG、Namespace 与 M28 失败态。"""
from __future__ import annotations

import ast
import json
import logging
import secrets
import time
from pathlib import Path

import pytest

from src.agent_platform import key_supply, peer_auth, token_broker
from src.quant_common.errors import ApiErrorBase

_SRC = Path(__file__).resolve().parents[1] / "src"

# D35 模块契约 §1 本批模块集内 import DAG（唯一真源 = docs/design/D35-模块分解与接口契约.md §1）
DAG = {
    "quant_common/agent_dto.py": set(),
    "quant_common/errors.py": set(),
    "quant_common/jcs.py": {"quant_common/agent_dto.py"},
    "data_platform/agent_event_vocab.py": set(),
    "data_platform/agent_store.py": {
        "quant_common/agent_dto.py", "quant_common/errors.py",
        "data_platform/agent_event_vocab.py", "data_platform/agent_audit.py",
    },
    "data_platform/agent_audit.py": {
        "quant_common/agent_dto.py", "quant_common/errors.py",
        "quant_common/jcs.py", "data_platform/agent_event_vocab.py",
    },
    "agent_platform/key_supply.py": {"quant_common/errors.py"},
    "agent_platform/peer_auth.py": {"quant_common/errors.py"},
    "agent_platform/uds_launcher.py": {"quant_common/errors.py", "agent_platform/peer_auth.py"},
    "agent_platform/token_broker.py": {
        "quant_common/agent_dto.py", "quant_common/errors.py", "quant_common/jcs.py",
        "data_platform/agent_event_vocab.py", "data_platform/perms.py",
        "agent_platform/peer_auth.py", "agent_platform/uds_launcher.py",
        "quant_common/redis_client.py",  # 既有层0 Valkey 连接工厂（非 D35 模块集内边）
    },
    "agent_platform/entry_gate.py": {
        "quant_common/agent_dto.py", "quant_common/errors.py",
        "data_platform/agent_event_vocab.py", "data_platform/perms.py",
        "agent_platform/peer_auth.py", "agent_platform/token_broker.py",
    },
    # M12（P0-3）：§1 M12 允许边集合；本批实际只 import M00/M01/M05/M25（严格子集，不启 M08）
    "agent_platform/session_service.py": {
        "quant_common/agent_dto.py", "quant_common/errors.py",
        "data_platform/perms.py", "data_platform/agent_store.py",
        "agent_platform/uds_launcher.py", "agent_platform/entry_gate.py",
    },
}
_SQL_OWNERS = {
    "data_platform/agent_store.py": ("agent_conversation", "agent_message",
                                     "agent_channel_session_ref", "agent_approval"),
    "data_platform/agent_audit.py": ("agent_audit",),
}


_REPO_PKGS = {"quant_common", "data_platform", "agent_platform"}


def _mod_refs(src: str, rel: str) -> set[str]:
    """解析同仓模块引用（含 from pkg import module 与相对 import），忽略 stdlib/第三方。"""
    tree = ast.parse(src)
    out = set()
    own_pkg = rel.split("/", 1)[0]

    def _record(parts: list[str], imported: tuple[str, ...] = ()):
        if not parts or parts[0] not in _REPO_PKGS:
            return
        if len(parts) >= 2:
            out.add("/".join(parts[:2]) + ".py")
        else:
            pkg = parts[0]
            for name in imported:
                if (_SRC / pkg / f"{name}.py").is_file():
                    out.add(f"{pkg}/{name}.py")

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            parts = (node.module or "").split(".") if node.module else []
            if node.level and parts == []:
                parts = [own_pkg]
            if parts and parts[0] == "src":
                parts = parts[1:]
            _record(parts, tuple(a.name for a in node.names))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                _record(parts[1:] if parts[0] == "src" else parts)
    return out


def _dag_violations(sources: dict[str, str]) -> list[str]:
    out = []
    for rel, allowed in DAG.items():
        for ref in sorted(_mod_refs(sources[rel], rel)):
            if ref != rel and ref not in allowed:
                out.append(f"{rel} -> {ref} 越出 §1 DAG")
    return out


def _sql_violations(sources: dict[str, str]) -> list[str]:
    out = []
    for rel, src in sources.items():
        tables = set(_SQL_OWNERS.get(rel, ()))
        for raw in src.splitlines():
            line = raw.strip()
            if line.startswith("#") or line.startswith("//"):
                continue
            if line.startswith("from ") or line.startswith("import "):
                continue
            up = line.upper()
            if any(kw in up for kw in ("SELECT ", "INSERT ", "UPDATE ", "DELETE ", "FROM ",
                                       "JOIN ", "INTO ", "TRUNCATE ")):
                for tbl in ("agent_conversation", "agent_message", "agent_channel_session_ref",
                            "agent_approval", "agent_audit"):
                    if tbl in line and tbl not in tables:
                        out.append(f"{rel} 越权 SQL 归属: {tbl}")
    return out


@pytest.fixture
def sources():
    return {rel: (_SRC / rel).read_text(encoding="utf-8") for rel in DAG}


class TestOwnershipAndDag:
    def test_dag_and_sql_ownership(self, sources):
        assert _dag_violations(sources) == []
        assert _sql_violations(sources) == []

    def test_m09_handle_state_non_sql(self, sources):
        assert "business_redis" in sources["agent_platform/token_broker.py"]
        assert "CREATE TABLE" not in sources["agent_platform/token_broker.py"]
        assert "agent:handle:" in sources["agent_platform/token_broker.py"]

    def test_reverse_injection_forbidden_edges_red(self, sources):
        cases = [
            ("quant_common/jcs.py", "from src.data_platform.agent_store import controlled_transaction"),
            ("agent_platform/key_supply.py", "from src.data_platform.perms import permissions_for_user_id"),
            ("data_platform/agent_audit.py", "from src.data_platform.agent_store import controlled_transaction"),
            ("agent_platform/peer_auth.py", "from src.data_platform.agent_event_vocab import PEER_DENIED_REASON"),
            ("agent_platform/session_service.py", "from src.data_platform.agent_event_vocab import MESSAGE_ROLES"),
            ("agent_platform/session_service.py", "from src.quant_common.redis_client import get_redis"),
        ]
        for rel, line in cases:
            mutated = dict(sources)
            mutated[rel] = line + "\n" + mutated[rel]
            assert _dag_violations(mutated), f"反向注入 {rel} 未被 DAG 守门检出"

    def test_reverse_injection_sql_ownership_red(self, sources):
        mutated = dict(sources)
        mutated["agent_platform/token_broker.py"] += "\nq = 'SELECT * FROM agent_audit'\n"
        assert _sql_violations(mutated)
        mutated2 = dict(sources)
        mutated2["data_platform/agent_store.py"] += "\nq = 'SELECT * FROM agent_audit'\n"
        assert _sql_violations(mutated2)

    def test_m25_does_not_import_verify_credential_directly(self, sources):
        src = sources["agent_platform/entry_gate.py"]
        assert "import verify_credential" not in src
        assert "UdsCredentialVerifier" in src


class TestKeySupplyReverseInjection:
    def test_no_cross_purpose_or_default_key_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("QUANT_AGENT_KEY_DIR", str(tmp_path))
        key_supply._FAILED_ROTATIONS.clear()
        kid_token = key_supply.rotate_signing_key("token")
        kid_audit = key_supply.rotate_signing_key("audit_chain")
        assert kid_token != kid_audit
        assert key_supply.load_signing_keys("token") == {kid_token: key_supply.load_signing_keys("token")[kid_token]}
        assert set(key_supply.load_signing_keys("audit_chain")) == {kid_audit}
        # 删除版本号文件 → 禁默认密钥回退，fail-closed
        (tmp_path / "token" / f"{kid_token}.key").unlink()
        with pytest.raises(ApiErrorBase) as ei:
            key_supply.load_signing_keys("token")
        assert ei.value.code == "FAIL_CLOSED"
        key_supply._FAILED_ROTATIONS.clear()

    def test_rotation_failure_keeps_old_window_not_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("QUANT_AGENT_KEY_DIR", str(tmp_path))
        key_supply._FAILED_ROTATIONS.clear()
        kid = key_supply.rotate_signing_key("tools_digest")
        old = key_supply.load_signing_keys("tools_digest")
        assert set(old) == {kid}
        real_atomic_write = key_supply._atomic_write
        def fail_versions_write(path, text):
            if path.name == "versions.json":
                raise OSError("simulated versions write failure")
            return real_atomic_write(path, text)
        monkeypatch.setattr(key_supply, "_atomic_write", fail_versions_write)
        with pytest.raises(ApiErrorBase) as ei:
            key_supply.rotate_signing_key("tools_digest")
        assert ei.value.code == "FAIL_CLOSED"
        # 轮换失败立即拒签新签发；成功热重载恢复旧窗口并清拒签闸
        with pytest.raises(ApiErrorBase) as ei2:
            key_supply.active_signing_key("tools_digest")
        assert ei2.value.code == "FAIL_CLOSED"
        assert key_supply.load_signing_keys("tools_digest") == old
        assert key_supply.active_signing_key("tools_digest")[0] == kid
        key_supply._FAILED_ROTATIONS.clear()

    def test_hot_reload_failure_refuses_new_signing(self, tmp_path, monkeypatch, caplog):
        """热重载失败必须与 KEY_ROTATION_FAILED 同源置闸，禁记日志后仍签新 kid（A2 P1-1 反向注入）。"""
        monkeypatch.setenv("QUANT_AGENT_KEY_DIR", str(tmp_path))
        key_supply._FAILED_ROTATIONS.clear()
        kid1 = key_supply.rotate_signing_key("token")
        kid2 = key_supply.rotate_signing_key("token")
        # 老化 kid1 后删除其材料，令热重载在宽限窗内旧 kid 上失败
        vp = tmp_path / "token" / "versions.json"
        data = json.loads(vp.read_text(encoding="utf-8"))
        data["retired"] = [{"kid": kid1, "rotated_at": time.time()}]
        vp.write_text(json.dumps(data), encoding="utf-8")
        (tmp_path / "token" / f"{kid1}.key").unlink()
        with caplog.at_level(logging.ERROR, logger="agent_platform.key_supply"):
            with pytest.raises(ApiErrorBase) as ei:
                key_supply.load_signing_keys("token")
            assert ei.value.code == "FAIL_CLOSED"
            assert any(key_supply.KEY_ROTATION_FAILED in r.getMessage() for r in caplog.records)
            with pytest.raises(ApiErrorBase) as ei2:
                key_supply.active_signing_key("token")
            assert ei2.value.code == "FAIL_CLOSED"
        # 恢复材料后成功热重载清闸；且日志不含密钥材料
        (tmp_path / "token" / f"{kid1}.key").write_text(secrets.token_hex(32) + "\n", encoding="utf-8")
        assert set(key_supply.load_signing_keys("token")) == {kid1, kid2}
        assert key_supply.active_signing_key("token")[0] == kid2
        assert key_supply._FAILED_ROTATIONS.isdisjoint({"token"})
        key_supply._FAILED_ROTATIONS.clear()
