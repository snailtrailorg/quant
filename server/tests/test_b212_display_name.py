"""批212：因子可读显示名——JSONB 写入/固定序回退/预装底座/clone/端点透传。"""
import json
from types import SimpleNamespace


def test_pick_order_fixed_despite_jsonb_key_reorder():
    """固定 zh,en,zh-tw 顺序——PG jsonb 重排键不影响回退值。"""
    from pathlib import Path
    s = (Path(__file__).resolve().parents[2] / 'web/src/utils/localized.js').read_text(encoding='utf-8')
    assert "PICK_ORDER = ['zh', 'en', 'zh-tw']" in s
    assert 'for (const k of PICK_ORDER)' in s
    assert 'Object.keys(obj)' not in s and 'Object.entries' not in s


def test_factor_label_base_three_languages():
    from src.strategy_framework.factor import FACTOR_LABEL_BASE
    for name, labels in FACTOR_LABEL_BASE.items():
        assert set(labels) == {'zh', 'en', 'zh-tw'}, name
        assert all(labels.values())


def test_register_writes_display_name_json(monkeypatch):
    import src.strategy_framework.factor as fmod
    from src.strategy_framework.factor import register_custom_factor

    seen = {}
    class _Conn:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            if 'SELECT id, read_only' in sql:
                return SimpleNamespace(fetchone=lambda: None)
            if 'INSERT INTO factor_def' in sql:
                seen['sql'] = sql
                seen['params'] = params
                return SimpleNamespace(fetchone=lambda: (1,))
            return SimpleNamespace(fetchone=lambda: None)
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(fmod, 'get_conn', lambda: _Conn(), raising=False)
    # register 内 from ..data_platform.db import get_conn —— monkeypatch 源模块
    import src.data_platform.db as db
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    dn = {'zh': '均线偏离', 'en': 'MA Deviation'}
    register_custom_factor('b212_probe', 'custom', 'def compute(ctx):\n    return 1.0',
                           ftype='bar_factor', display_name_json=dn)
    assert 'display_name_json' in seen['sql'] and '::jsonb' in seen['sql']
    assert json.loads(seen['params'][-1]) == dn
    assert fmod.get_factor('b212_probe')['display_name_json'] == dn
    fmod._FACTOR_REGISTRY.pop('b212_probe', None)


def test_display_name_unset_preserves_existing(monkeypatch):
    """update 缺 display_name_json（哨兵）→ 读存量，不清空。"""
    import src.data_platform.db as db
    import src.strategy_framework.factor as fmod
    from src.strategy_framework.factor import _DN_UNSET, register_custom_factor

    existing_dn = {'zh': '旧名'}
    class _Cur:
        def fetchone(self): return (1, False)
    class _Conn:
        def execute(self, sql, params=None):
            if 'SELECT id, read_only' in sql: return _Cur()
            if 'SELECT display_name_json' in sql:
                return SimpleNamespace(fetchone=lambda: (existing_dn,))
            if 'UPDATE factor_def' in sql:
                assert 'display_name_json' not in sql   # 哨兵不写列
                return SimpleNamespace()
            return SimpleNamespace(fetchone=lambda: None)
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    register_custom_factor('b212_probe2', 'custom', 'def compute(ctx):\n    return 1.0',
                           ftype='bar_factor', display_name_json=_DN_UNSET)
    assert fmod.get_factor('b212_probe2')['display_name_json'] == existing_dn
    fmod._FACTOR_REGISTRY.pop('b212_probe2', None)


def test_clone_source_includes_display_name(monkeypatch):
    import src.data_platform.factor_store as fs
    seen = {}
    class _Conn:
        def execute(self, sql, params=None):
            seen['sql'] = sql
            return SimpleNamespace(fetchone=lambda: None)
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(fs, 'get_conn', lambda: _Conn())
    fs.factor_clone_source('x')
    assert 'display_name_json' in seen['sql']


def test_clone_preset_falls_back_to_label_base(monkeypatch):
    """预装因子 DB 列为 NULL，clone 带回 FACTOR_LABEL_BASE 三语言底座。"""
    import src.data_platform.db as db
    import src.web_api.routes.strategy as sr
    from src.strategy_framework.factor import FACTOR_LABEL_BASE

    seen = {}
    class _Cur:
        def fetchone(self): return ('custom', '', 'code', '{}', 0, 'bar_factor', None, None, None)
    class _Conn:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql: return SimpleNamespace(fetchone=lambda: (1,))
            if 'SELECT 1 FROM factor_def' in sql: return SimpleNamespace(fetchone=lambda: None)
            if 'SELECT id, read_only' in sql: return SimpleNamespace(fetchone=lambda: None)
            if 'FROM factor_def WHERE name' in sql and 'SELECT category' in sql:
                return SimpleNamespace(fetchone=lambda: (
                    'custom', '', 'def compute(ctx):\n    return 1.0', '{}', 0, 'bar_factor', '{}', None, None))
            if 'INSERT INTO factor_def' in sql:
                seen['dn'] = params[-1]
                return SimpleNamespace(fetchone=lambda: (1,))
            return SimpleNamespace(fetchone=lambda: None)
        def commit(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    import src.data_platform.factor_store as fs
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    monkeypatch.setattr(fs, 'get_conn', lambda: _Conn())
    monkeypatch.setattr(sr, 'audit_log', lambda *a, **kw: None)
    monkeypatch.setattr(sr, 'factor_exists', lambda name: False)
    monkeypatch.setattr(sr, 'factor_read_only', lambda name: True)
    sr.clone_factor_api('ma_dev', {'name': 'ma_dev_copy'}, payload={'username': 'u'})
    assert json.loads(seen['dn']) == FACTOR_LABEL_BASE['ma_dev']


def test_load_injects_preset_label_base(monkeypatch):
    """重载：预装因子 DB 列 NULL → 注入 FACTOR_LABEL_BASE 三语言底座。"""
    import src.data_platform.db as db
    import src.strategy_framework.factor as fmod
    from src.strategy_framework.factor import FACTOR_LABEL_BASE

    class _Conn:
        def execute(self, sql, params=None):
            if 'information_schema.columns' in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            if 'FROM factor_def' in sql and 'display_name_json' in sql:
                return SimpleNamespace(fetchall=lambda: [
                    ('ma_dev', 'custom', '', 'def compute(ctx):\n    return 1.0', '{}', 0,
                     'bar_factor', None, None, True, None, None)])
            return SimpleNamespace(fetchone=lambda: None)
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(db, 'get_conn', lambda: _Conn())
    fmod._FACTOR_REGISTRY.pop('ma_dev', None)
    fmod.load_factors_from_db()
    assert fmod.get_factor('ma_dev')['display_name_json'] == FACTOR_LABEL_BASE['ma_dev']
    fmod._FACTOR_REGISTRY.pop('ma_dev', None)
