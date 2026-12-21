"""批214 expand/当前 schema：预置因子列契约（适配域已删除）。"""
from pathlib import Path


def test_migration_declaration_is_expand():
    p = Path(__file__).resolve().parents[1] / "migrations/versions/0206_factor_identifier_expand.py"
    src = p.read_text(encoding="utf-8")
    assert src.startswith("# EXPAND-CONTRACT: phase=expand pair=0207")
    assert "SET LOCAL quant.allow_template_write='on'" in src
    assert "identifier=name" in src and "domain=category" in src
    assert "name_json=display_name_json" in src
    assert "DROP COLUMN" not in src.upper()
    assert "RENAME COLUMN" not in src.upper()


def test_custom_factor_insert_has_no_domain_column(monkeypatch):
    import src.data_platform.db as db
    import src.strategy_framework.factor as fmod
    from src.strategy_framework.factor import register_custom_factor

    seen = {}
    class _Conn:
        def execute(self, sql, params=None):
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
    register_custom_factor('b214_probe', 'def compute(ctx):\n    return 1.0',
                           ftype='bar_factor', input='bar', window=1, name_val=dn)
    sql = seen['sql']
    assert 'identifier' in sql and 'domain' not in sql and 'name' in sql
    assert seen['params'][0] == 'b214_probe'
    assert seen['params'][-1]
    fmod._FACTOR_REGISTRY.pop('b214_probe', None)


def test_list_factors_has_no_domain_key():
    from src.strategy_framework.factor import _LIST_DATA_KEYS, list_factors, load_factors_from_db
    assert {'identifier', 'name'} <= set(_LIST_DATA_KEYS)
    assert 'domain' not in _LIST_DATA_KEYS
    load_factors_from_db()
    item = list_factors()[0]
    assert 'identifier' in item and 'domain' not in item and 'name' in item


def test_real_db_factor_roundtrip_without_domain():
    import uuid
    from src.data_platform.db import get_conn
    from src.strategy_framework.factor import register_custom_factor

    name = f"b214_rt_{uuid.uuid4().hex[:6]}"
    dn = {'zh': '往返测试'}
    try:
        register_custom_factor(name, 'def compute(ctx):\n    return 1.0',
                               ftype='bar_factor', input='bar', window=1, name_val=dn)
        with get_conn() as conn:
            row = conn.execute(
                "SELECT identifier, name FROM factor_def WHERE identifier=%s", (name,)
            ).fetchone()
        assert row[0] == name and row[1] == dn
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM factor_def WHERE identifier=%s", (name,))
            conn.commit()
