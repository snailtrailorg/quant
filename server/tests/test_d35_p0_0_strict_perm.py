"""D35 P0-0 / 批252：全站权限严格模式与层0错误类——契约断言 + 真 HTTP 反向注入。"""
import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import jwt
import pytest
from fastapi.testclient import TestClient

from src.quant_common.errors import ApiErrorBase, api_error_response
from src.web_api.auth import create_jwt
from src.web_api.errors import ApiError

SERVER_DIR = Path(__file__).resolve().parents[1]
SEED = json.loads((SERVER_DIR / "src/data_platform/role_permission_seed.json").read_text(encoding="utf-8"))


def _client():
    from src.web_api.main import app
    return TestClient(app)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_seed_derivations_and_order():
    from src.data_platform import perm_registry as PR
    from src.data_platform import perms as P
    assert list(PR.API_PERM_KEYS) == SEED["api_keys"]
    assert PR.API_PERM_KEYS[0] == "read" and len(PR.API_PERM_KEYS) == 16
    assert P.PERMISSIONS == {k: set(v) for k, v in SEED["roles"].items()} | {"admin": set(SEED["api_keys"])}
    assert P.LOCKED_PERM_KEYS == set(SEED["locked_keys"])
    assert P.ADMIN_ROLE_FLOOR == set(SEED["admin_floor"])
    assert P.LOCKED_PERM_KEYS <= P.ADMIN_ROLE_FLOOR


def test_layer0_error_purity_and_detail_field():
    code = (
        "import sys; from src.quant_common.errors import ApiErrorBase, api_error_response; "
        "assert 'fastapi' not in sys.modules; "
        "e = ApiErrorBase(503, 'FAIL_CLOSED', 'x'); "
        "assert e.detail == 'x' and api_error_response(e) == {'detail': 'x', 'code': 'FAIL_CLOSED'}"
    )
    subprocess.run([sys.executable, "-c", code], cwd=str(SERVER_DIR), check=True)
    a = ApiError(403, "PERM_DENIED", "denied")
    b = ApiErrorBase(503, "FAIL_CLOSED", "down")
    assert isinstance(a, ApiErrorBase) and a.detail == "denied" and b.detail == "down"
    assert api_error_response(a) == {"detail": "denied", "code": "PERM_DENIED"}


def test_get_permissions_admin_seed_shape():
    token = create_jwt("1", "admin", "admin")
    r = _client().get("/api/permissions", headers=_bearer(token))
    assert r.status_code == 200
    assert r.json()["keys"] == SEED["api_keys"]

    viewer = create_jwt("6", "viewer1", "viewer")
    r2 = _client().get("/api/permissions", headers=_bearer(viewer))
    assert r2.status_code == 403 and r2.json()["code"] == "PERM_DENIED"


def test_reverse_injection_permission_read_failure_is_503_fail_closed():
    """仅 permission 表读取抛 ConnectionError，users 正常 → 真 HTTP 503 FAIL_CLOSED。"""
    from src.data_platform.db import get_conn as real_get_conn
    from src.data_platform.perms import invalidate_perm_cache

    invalidate_perm_cache()   # 避免同进程前例缓存掩盖反向注入
    token = create_jwt("1", "admin", "admin")

    def selective_conn():
        real = real_get_conn()

        class Proxy:
            def __enter__(self):
                self._c = real.__enter__()
                return self

            def __exit__(self, *a):
                return real.__exit__(*a)

            def execute(self, sql, *a, **k):
                if "FROM permission" in sql:
                    raise ConnectionError("permission down")
                return self._c.execute(sql, *a, **k)
        return Proxy()

    try:
        with patch("src.data_platform.db.get_conn", side_effect=selective_conn):
            r = _client().get("/api/strategy", headers=_bearer(token))
        assert r.status_code == 503 and r.json()["code"] == "FAIL_CLOSED"
    finally:
        invalidate_perm_cache()


def test_reverse_injection_valkey_and_account_codes():
    token = create_jwt("1", "admin", "admin")
    with patch("src.web_api.redis_pool.redis_client", side_effect=ConnectionError("valkey down")):
        r = _client().get("/api/strategy", headers=_bearer(token))
    assert r.status_code == 401 and r.json()["code"] == "AUTH_UNAVAILABLE"

    expired = jwt.encode(
        {"sub": "1", "username": "admin", "role": "admin",
         "exp": int(time.time()) - 10, "iat": int(time.time()) - 100, "jti": "expired-test"},
        __import__("src.web_api.auth", fromlist=["JWT_SECRET"]).JWT_SECRET, algorithm="HS256",
    )
    r = _client().get("/api/strategy", headers=_bearer(expired))
    assert r.status_code == 401 and r.json()["code"] == "ACCOUNT_UNAVAILABLE"

    class DisabledConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, *a, **k):
            class Cur:
                def fetchone(self):
                    return ("admin", "admin", False, None) if "FROM users" in sql else None

                def fetchall(self):
                    return []
            return Cur()

    with patch("src.data_platform.db.get_conn", side_effect=lambda: DisabledConn()):
        r = _client().get("/api/strategy", headers=_bearer(token))
    assert r.status_code == 401 and r.json()["code"] == "ACCOUNT_UNAVAILABLE"
