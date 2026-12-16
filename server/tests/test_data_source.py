"""数据源单测：TushareDataSource（token 解密 + .env fallback + get_client）。"""
import os

import pytest
from unittest.mock import patch


def test_tushare_env_fallback():
    """无 DB 配置，token 从 .env 读"""
    from src.data_platform.data_source import TushareDataSource
    ds = TushareDataSource(credentials_encrypted=None)
    with patch.dict(os.environ, {"TUSHARE_TOKEN": "env-token"}):
        assert ds._get_token() == "env-token"


def test_tushare_db_token_decrypt():
    """有 DB 配置，token 解密"""
    from src.data_platform.data_source import TushareDataSource
    with patch("src.quant_common.crypto.decrypt", return_value="db-token"):
        ds = TushareDataSource(credentials_encrypted="enc-blob")
        assert ds._get_token() == "db-token"


def test_tushare_get_client():
    """get_client 调 ts.pro_api(token)"""
    from src.data_platform.data_source import TushareDataSource
    ds = TushareDataSource(credentials_encrypted=None)
    with patch.dict(os.environ, {"TUSHARE_TOKEN": "t"}), patch("tushare.pro_api") as m:
        ds.get_client()
        m.assert_called_once_with("t")


def test_get_data_source_unknown_provider():
    """未注册 provider 返回 None（不查 DB）"""
    from src.data_platform.data_source import get_data_source
    assert get_data_source("unknown_provider_xyz") is None

# ─────────── 批216：DataSource 配置读取链按 code（0192 身份） ───────────


class _FakeConn:
    def __init__(self, row=None, sqls=None):
        self._row = row
        self._sqls = sqls if sqls is not None else []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=()):
        self._sqls.append((sql, args))
        cur = type("CUR", (), {"fetchone": staticmethod(lambda: self._row)})()
        return cur

    def commit(self):
        pass

    def rollback(self):
        pass


def test_get_data_source_reads_by_code_and_returns_interface_code():
    from src.data_platform import data_source as D
    sqls = []
    row = ("ds-tushare", "enc", {"rate_limits": {"daily": 0.1}})
    with patch("src.data_platform.db.get_conn", return_value=_FakeConn(row, sqls)):
        ds = D.get_data_source("tushare")
    assert ds is not None
    assert ds.interface_code == "ds-tushare"
    assert ds.get_param("rate_limits", "daily") == 0.1
    assert len(sqls) == 1
    assert "SELECT code, credentials_encrypted, params FROM data_source" in sqls[0][0]
    assert "ORDER BY position, code" in sqls[0][0]
    assert "WHERE id=" not in sqls[0][0] and "position, id" not in sqls[0][0]


def test_record_usage_writes_interface_code():
    from src.data_platform.data_source import TushareDataSource
    ds = TushareDataSource(params="{}", interface_code="ds-tushare")
    sqls = []
    with patch("src.data_platform.db.get_conn", return_value=_FakeConn(None, sqls)):
        ds.record_usage(api_name="daily", api_calls=2)
    sql, args = sqls[0]
    assert "interface_code" in sql and "interface_id" not in sql
    assert args == ("tushare", "daily", 2, True, 0, "ds-tushare")


def test_get_rate_limit_refreshes_by_code_with_dict_params():
    from src.data_platform.data_source import TushareDataSource
    ds = TushareDataSource(params="{}", interface_code="ds-tushare")
    sqls = []
    row = ({"rate_limits": {"daily": 0.25}},)
    with patch("src.data_platform.db.get_conn", return_value=_FakeConn(row, sqls)):
        assert ds.get_rate_limit("daily") == 0.25
        assert ds.get_rate_limit("daily") == 0.25      # TTL 内命中缓存，不再查 DB
    assert len(sqls) == 1
    assert "SELECT params FROM data_source WHERE code=%s" in sqls[0][0]
    assert sqls[0][1] == ("ds-tushare",)

def test_get_rate_limit_refresh_null_resets_to_defaults():
    from src.data_platform.data_source import TushareDataSource
    ds = TushareDataSource(params="{}", interface_code="ds-tushare")
    sqls = []
    with patch("src.data_platform.db.get_conn", return_value=_FakeConn(({"rate_limits": {"daily": 0.25}},), sqls)):
        assert ds.get_rate_limit("daily") == 0.25
    ds._policy_ttl = 0.0        # 强制下一拍刷新
    with patch("src.data_platform.db.get_conn", return_value=_FakeConn((None,), sqls)):
        assert ds.get_rate_limit("daily") == 0.5      # NULL 参数 → 回落类默认


def test_record_usage_real_db_interface_code():
    import uuid
    from src.data_platform.data_source import TushareDataSource
    from src.data_platform.db import get_conn
    try:
        with get_conn() as c:
            c.execute("SELECT 1")
    except Exception:
        pytest.skip("无 dev 库自动跳过")
    api = f"pytest-{uuid.uuid4().hex[:8]}"
    ds = TushareDataSource(params="{}", interface_code="ds-tushare")
    try:
        ds.record_usage(api_name=api, api_calls=3)
        with get_conn() as c:
            r = c.execute(
                "SELECT interface_code, provider, calls FROM data_source_usage "
                "WHERE api_name=%s ORDER BY id DESC LIMIT 1", (api,)).fetchone()
        assert r == ("ds-tushare", "tushare", 3)
    finally:
        with get_conn() as c:
            c.execute("DELETE FROM data_source_usage WHERE api_name=%s", (api,))
            c.commit()
