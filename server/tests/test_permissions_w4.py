"""W4 权限三维化 C 阶段测试（2026-09-01）。

分层（批33a 单源化后）：①基线锁（现行为先钉死再重构的防线）②effective=角色单源
（签名/形状契约钉）③锁键组层单锁 ④user override 端点退役 ⑤GET 三维形状。
"""
import importlib
from unittest.mock import patch, MagicMock

import src.web_api.auth as auth_mod
import src.data_platform.perms as perms_mod


def _conn_rows(rows):
    conn = MagicMock(); conn.__enter__.return_value = conn
    conn.execute.return_value.fetchall.return_value = rows
    return conn


def _reset_cache():
    auth_mod.invalidate_perm_cache()


class TestBaseline:
    """先锁现行为（重构防线）。"""

    def test_role_fallback_dict_on_db_fail(self):
        """D35 P0-0 / 批252：全站严格模式——权限表读失败 503 FAIL_CLOSED，禁字典回退。"""
        import pytest
        with patch("src.data_platform.db.get_conn", side_effect=RuntimeError("db")):
            perms_mod._PERM_CACHE.update(at=0.0, roles=None)
            with pytest.raises(Exception) as ei:
                auth_mod.load_role_permissions()
        assert ei.value.status_code == 503 and ei.value.code == "FAIL_CLOSED"

    def test_role_table_overrides_dict(self):
        # 表有 role 行 → 全量以表为准（现 P1-4 语义）
        perms_mod._PERM_CACHE.update(at=0.0, roles=None)   # 批33a：users 槽随 user 维退役删
        rows = [("trader", "read", "allow"), ("trader", "trade", "allow")]
        with patch("src.data_platform.db.get_conn", return_value=_conn_rows(rows)):
            roles = auth_mod.load_role_permissions()
        assert roles["trader"] == {"read", "trade"}    # 不含字典的 halt 等


class TestEffective:
    """批33a 单源化：有效权限=角色 base（user 维退役——恒 role-base/__denied__=[]）。
    签名与返回形状保持（玻璃盒/IM 链/5 文件 patch 零改动的契约钉）。"""

    def test_role_base_effective(self):
        perms_mod._PERM_CACHE.update(at=0.0, roles=None)
        role_rows = [("trader", "read", "allow"), ("trader", "trade", "allow")]
        with patch("src.data_platform.db.get_conn", side_effect=lambda: _conn_rows(role_rows)):
            perms, src = auth_mod.load_effective_permissions("bob", "trader")
        assert perms == {"read", "trade"}
        assert src["read"] == "role-base" and src["trade"] == "role-base"
        assert src["__denied__"] == []   # 形状键保留恒空（前端玻璃盒零逻辑改动）

    def test_unknown_role_empty_base(self):
        perms_mod._PERM_CACHE.update(at=0.0, roles=None)
        with patch("src.data_platform.db.get_conn",
                   side_effect=lambda: _conn_rows([])):   # 表空 → 字典兜底；未知组不在字典 → 空
            perms, _ = auth_mod.load_effective_permissions("bob", "ghost_group")
        assert perms == set()

    def test_empty_username_same_as_named(self):
        """空 username 与实名同构（签名保留——不再有 user 维分支差异）。"""
        perms_mod._PERM_CACHE.update(at=0.0, roles=None)
        rows = [("viewer", "read", "allow")]
        with patch("src.data_platform.db.get_conn", side_effect=lambda: _conn_rows(rows)):
            a, sa = auth_mod.load_effective_permissions("", "viewer")
            b, sb = auth_mod.load_effective_permissions("anyone", "viewer")
        assert a == b == {"read"} and sa == sb

    def test_no_user_query_issued(self):
        """user 维退役=零 user 查询：解析只读 role 面（load_nav_map 同——单条 role SQL）。"""
        import inspect
        src = inspect.getsource(perms_mod)
        assert "subject_type='user'" not in src   # 单源钉：全模块无 user 维查询


class TestLockedKeys:
    def test_locked_consts(self):
        assert auth_mod.LOCKED_PERM_KEYS == {"user_mgmt", "resume"}   # 批55b:account_keys 退役
        assert "system_config" in auth_mod.ADMIN_ROLE_FLOOR


class TestOverrideEndpointRetired:
    """批33a：POST /api/permissions/user/{username} 整端点退役——唯一 user 写点随删。"""

    def test_route_removed(self):
        from src.web_api.routes import auth_routes
        paths = {getattr(r, "path", "") for r in auth_routes.router.routes}
        assert "/api/permissions/user/{username}" not in paths
        assert "/api/permissions" in paths   # GET/role POST 保留

    def test_get_no_user_overrides_key(self):
        """GET /api/permissions 返回键退役（user_overrides 不再下发）。"""
        import inspect
        from src.web_api.routes import auth_routes
        src = inspect.getsource(auth_routes.get_permissions)
        assert "user_overrides" not in src


class TestAuthMatrixW5:
    """W5 迁移矩阵测（盲审 B-P2）：全 GET 端点 × 三角色 403/200 断言——
    verify_jwt 打桩（身份层，含 UserAuthContext），按角色门验全 GET 端点矩阵。"""

    def _matrix_get(self, role):
        """OpenAPI 规范枚举全部 GET 端点（app.routes 惰性壳不含 include 路由）。"""
        from unittest.mock import patch, MagicMock
        from fastapi.testclient import TestClient
        conn = MagicMock(); conn.__enter__.return_value = conn
        conn.execute.return_value.fetchall.return_value = []   # permission 表空→字典回退
        conn.execute.return_value.fetchone.return_value = None
        perms_mod._PERM_CACHE.update(at=0.0, roles=None)   # 批33a：users 槽随 user 维退役删
        out = {}
        import os as _os
        _os.environ["SHOW_DOCS"] = "1"   # 权限矩阵从 openapi.json 枚举端点——安全评估#1 关闭后须显式开（仅测试进程内）
        import src.web_api.main as _m
        importlib.reload(_m)
        from tests.conftest import auth_payload
        with patch("src.web_api.auth.verify_jwt",
                   return_value=auth_payload(role, user_id="1", username="bob")), \
             patch("src.data_platform.db.get_conn", return_value=conn):
            c = TestClient(_m.app)
            spec = c.get("/openapi.json").json()
            assert spec.get("paths"), "openapi 不可达——SHOW_DOCS 未生效"
            for path, methods in spec.get("paths", {}).items():
                if "get" not in methods or "{" in path:
                    continue
                if path == "/api/events":
                    continue   # 批14：SSE 无限流——同步 c.get 必挂死，不适用状态码矩阵语义
                try:
                    resp = c.get(path, headers={"Authorization": "Bearer t"})
                    out[path] = resp.status_code
                except Exception:
                    out[path] = -1
        _os.environ.pop("SHOW_DOCS", None)
        importlib.reload(_m)   # 还原无文档态（后续测试默认面）
        return out

    def test_viewer_blocked_on_admin_perm_endpoints(self):
        """viewer 对 system_config/user_mgmt/llm_config 域端点=403（迁移后仍拒）。"""
        m = self._matrix_get("viewer")
        blocked = [p for p, code in m.items() if code == 403]
        assert any("/permissions" in p for p in blocked), "权限管理端点须拒 viewer"
        # admin-GET 域(迁移前 require_role(admin) 的读端点):health 组件/用户列表
        assert "/api/health/components" in blocked, "health 组件(admin→system_config)须拒 viewer"
        assert "/api/user" in blocked, "用户列表(admin→user_mgmt)须拒 viewer"


    def test_analyst_blocked_on_system_config_gates(self):
        """W5-P0 盲区补：analyst 不得过 system_config 域（字典删键后 16 门归位 admin-only）。"""
        m = self._matrix_get("analyst")
        # health 组件=admin→system_config 门(字典删键后 analyst 拒);data-sources GET
        # 是 read 门(列表全员可见=迁移前即如此,非扩权)
        assert m.get("/api/health/components") == 403, m.get("/api/health/components")

    def test_admin_passes_admin_domain(self):
        m = self._matrix_get("admin")
        for p, code in m.items():
            if "/api/permissions" in p:
                assert code in (200, 422), (p, code)   # 422=路径参数端点占位

    def test_viewer_read_endpoints_pass(self):
        """read 域（viewer 有 read 键）核心端点 200/422 而非 403。"""
        m = self._matrix_get("viewer")
        for p in ["/api/strategy", "/api/factors", "/api/backtest", "/api/notifications"]:
            assert m.get(p, -1) in (200, 422), (p, m.get(p))
