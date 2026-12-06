"""批214 expand：迁移合规声明 + 双写同值 + 旧列权威。"""
from pathlib import Path


def test_migration_declaration_is_expand():
    p = Path(__file__).resolve().parents[1] / "migrations/versions/0206_factor_identifier_expand.py"
    src = p.read_text(encoding="utf-8")
    assert src.startswith("# EXPAND-CONTRACT: phase=expand pair=0207")
    assert "SET LOCAL quant.allow_template_write='on'" in src
    assert "identifier=name" in src and "domain=category" in src
    assert "name_json=display_name_json" in src
    # expand 不得携带破坏性 op
    assert "DROP COLUMN" not in src.upper()
    assert "RENAME COLUMN" not in src.upper()


def test_dual_write_insert_includes_new_columns(monkeypatch):
    """INSERT 同时写旧列与新列，且同源同值。"""
    import src.data_platform.db as db
    import src.strategy_framework.factor as fmod
    from src.strategy_framework.factor import register_custom_factor

    seen = {}
    class _Conn:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql:
                return __import__('types').SimpleNamespace(fetchone=lambda: (1,))
            if 'SELECT id, read_only' in sql:
                return __import__('types').SimpleNamespace(fetchone=lambda: None)
            if 'INSERT INTO factor_def' in sql:
                seen['sql'], seen['params'] = sql, params
                return __import__('types').SimpleNamespace(fetchone=lambda: (1,))
            return __import__('types').SimpleNamespace(fetchone=lambda: None)
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    dn = {'zh': '测试'}
    register_custom_factor('b214_probe', 'custom', 'def compute(ctx):\n    return 1.0',
                           ftype='bar_factor', display_name_json=dn)
    sql = seen['sql']
    assert 'identifier' in sql and 'domain' in sql and 'name_json' in sql
    params = seen['params']
    # name/identifier 同值；category/domain 同值；display_name_json/name_json 同值
    assert params[0] == params[1] == 'b214_probe'
    assert params[2] == params[3] == 'custom'
    assert params[-1] == params[-2]
    fmod._FACTOR_REGISTRY.pop('b214_probe', None)


def test_legacy_read_path_unchanged():
    """代码仍读旧列：entry 键与 list_factors 白名单仍是 name/category/display_name_json。"""
    from src.strategy_framework.factor import _LIST_DATA_KEYS, list_factors, load_factors_from_db
    assert {'name', 'category', 'display_name_json'} <= set(_LIST_DATA_KEYS)
    load_factors_from_db()
    item = list_factors()[0]
    assert 'name' in item and 'category' in item and 'display_name_json' in item


def test_real_db_dual_write_roundtrip():
    """真库双写往返：create/update 后新旧三对值逐字一致（expand 已迁移环境）。"""
    import uuid
    from src.data_platform.db import get_conn
    from src.strategy_framework.factor import register_custom_factor, delete_custom_factor

    name = f"b214_rt_{uuid.uuid4().hex[:6]}"
    dn = {'zh': '往返测试'}
    try:
        register_custom_factor(name, 'custom', 'def compute(ctx):\n    return 1.0',
                               ftype='bar_factor', display_name_json=dn)
        with get_conn() as conn:
            row = conn.execute(
                "SELECT name, identifier, category, domain, "
                "display_name_json, name_json FROM factor_def WHERE name=%s", (name,)
            ).fetchone()
        assert row[0] == row[1] == name
        assert row[2] == row[3] == 'custom'
        assert row[4] == row[5]
        # update 也双写
        register_custom_factor(name, 'trend', 'def compute(ctx):\n    return 2.0',
                               ftype='bar_factor', display_name_json={'zh': '改后'})
        with get_conn() as conn:
            row = conn.execute(
                "SELECT name, identifier, category, domain, "
                "display_name_json, name_json FROM factor_def WHERE name=%s", (name,)
            ).fetchone()
        assert row[0] == row[1] == name and row[2] == row[3] == 'trend'
        assert row[4] == row[5] == {'zh': '改后'}
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM factor_def WHERE name=%s", (name,))
            conn.commit()
