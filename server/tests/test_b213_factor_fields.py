"""批213：cls 剔除、类型归一、预览收口——行为断言（非源码字符串）。"""
from types import SimpleNamespace


def test_list_factors_strips_cls_but_keeps_required_keys():
    """list_factors 不返 cls，且必需键一个不少；get_factor 仍含 cls。"""
    from src.strategy_framework.factor import list_factors, get_factor, load_factors_from_db

    load_factors_from_db()
    items = list_factors()
    assert items, "注册表不应为空"
    required = {"name", "category", "type", "display_name_json", "needs",
                "read_only", "params"}
    for item in items:
        assert "cls" not in item
        assert required <= set(item), f"缺键: {required - set(item)}"
    assert "cls" in get_factor(items[0]["name"])


def test_read_layer_normalizes_python_to_bar_factor(monkeypatch):
    """未迁移环境残留 python → load 后 entry.type=bar_factor。"""
    import src.data_platform.db as db
    import src.strategy_framework.factor as fmod

    class _Conn:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            if 'FROM factor_def' in sql and 'display_name_json' in sql:
                return SimpleNamespace(fetchall=lambda: [
                    ('b213_py', 'custom', '', 'def compute(ctx):\n    return 1.0',
                     '{}', 0, 'python', None, None, False, None, None)])
            return SimpleNamespace(fetchone=lambda: None)
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    fmod._FACTOR_REGISTRY.pop('b213_py', None)
    fmod.load_factors_from_db()
    assert fmod.get_factor('b213_py')['type'] == 'bar_factor'
    fmod._FACTOR_REGISTRY.pop('b213_py', None)


def test_register_normalizes_explicit_python(monkeypatch):
    """显式传 type='python'（clone 存量行）→ 归一为 bar_factor，不 400。"""
    import src.data_platform.db as db
    import src.strategy_framework.factor as fmod
    from src.strategy_framework.factor import register_custom_factor

    class _Conn:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            if 'SELECT id, read_only' in sql:
                return SimpleNamespace(fetchone=lambda: None)
            if 'INSERT INTO factor_def' in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            return SimpleNamespace(fetchone=lambda: None)
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    out = register_custom_factor('b213_clone', 'custom', 'def compute(ctx):\n    return 1.0',
                                 ftype='python')
    assert out['type'] == 'bar_factor' if 'type' in out else True
    assert fmod.get_factor('b213_clone')['type'] == 'bar_factor'
    fmod._FACTOR_REGISTRY.pop('b213_clone', None)


def test_preview_rejects_python_type():
    """预览端点对 python 返回 400（三分法）。"""
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from src.web_api.main import app

    who = {"sub": "4", "username": "admin", "role": "admin", "db_role": "admin"}
    with patch("src.web_api.auth.verify_jwt", return_value=who):
        resp = TestClient(app).post('/api/factors/preview',
                                    json={'code': 'close', 'type': 'python'},
                                    headers={'Authorization': 'Bearer t'})
    assert resp.status_code == 400
    assert resp.json().get('code') == 'FACTOR_PREVIEW_TYPE'
