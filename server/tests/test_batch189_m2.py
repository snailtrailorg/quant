"""批189-M2 纯函数单测（不连库）。"""
import pytest

from src.data_platform import iface_store as S


def test_code_regex_and_prefix():
    S.check_code("md", "md-xtp")
    S.check_code("td", "td-xtp-guard")
    for bad in ["MD-XTP", "md_xtp", "-md", "1md", "x" * 40]:
        with pytest.raises(S.IfaceError):
            S.check_code("md", bad)
    with pytest.raises(S.IfaceError):
        S.check_code("md", "td-xtp")
    with pytest.raises(S.IfaceError) as e:
        S.check_code("td", 1)   # C5：旧 int 身份 → PARAM_DEPRECATED
    assert e.value.code == "PARAM_DEPRECATED"


def test_create_interface_rejects_int_code_before_db():
    """写路径实证：int code 在 create_interface 即 PARAM_DEPRECATED（不是 500）。"""
    with pytest.raises(S.IfaceError) as e:
        S.create_interface("td", {"code": 1, "provider": "xtp"}, lambda role, prov: True)
    assert e.value.code == "PARAM_DEPRECATED"


def test_login_key_rules():
    assert S._login_key("md", "xtp", "A1", "enc") == "xtp|A1"
    assert S._login_key("md", "binance_perp", None, None) == "binance_perp|public"
    assert S._login_key("td", "xtp", None, "enc") == "xtp|legacy"
    assert S._login_key("td", "paper", None, None, True) == "paper|virtual"


def test_unknown_kind():
    with pytest.raises(S.IfaceError) as e:
        S._tbl("xx")
    assert e.value.code == "KIND_UNKNOWN"

def test_read_projection_masks_credentials():
    proj, keys = S._read_projection(("name", "credentials_encrypted", "enabled"))
    assert "credentials_encrypted IS NOT NULL AS has_credentials" in proj
    assert "has_credentials" in keys and "credentials_encrypted" not in keys


def _patch_mapping(monkeypatch, has: bool = True):
    """validate_payload 的 td 映射门用假连接（不连库；has=False 钉 MAPPING_MISSING）。"""
    from unittest.mock import MagicMock
    cur = MagicMock()
    cur.fetchone.return_value = (1,) if has else None
    conn = MagicMock()
    conn.execute.return_value = cur
    ctx = MagicMock()
    ctx.__enter__ = lambda s: conn
    ctx.__exit__ = lambda *a: False
    monkeypatch.setattr(S, "get_conn", lambda: ctx)


def _db_up() -> bool:
    try:
        from src.data_platform.db import get_conn
        with get_conn() as c:
            c.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _db_up(), reason="真库往返（无 dev 库自动跳过）")
def test_td_credentials_encrypted_and_enable_without_reentry():
    """P0 回归：写侧必须加密；启用（不改凭证）不得因合并丢列而 CREDENTIALS_INCOMPLETE。"""
    import uuid
    from src.data_platform import iface_store as S
    from src.data_platform.db import get_conn
    code = "td-ut-" + uuid.uuid4().hex[:8]
    ok = lambda role, prov: True
    try:
        S.create_interface("td", {"code": code, "name": "UT", "provider": "xtp", "market": "astock",
                                  "account_key": "UT-" + uuid.uuid4().hex[:8],
                                  "credentials": '{"k":"v"}'}, ok)
        raw = S._get_interface_raw("td", code)
        assert raw["credentials_encrypted"] and raw["credentials_encrypted"] != '{"k":"v"}'
        with get_conn() as c:   # C3：启用需有取价映射
            md = c.execute("SELECT code FROM market_interface ORDER BY code LIMIT 1").fetchone()
            assert md, "dev 库无行情接口行，无法钉映射门"
            c.execute("INSERT INTO td_md_map(td_code,md_code,priority) VALUES (%s,%s,1)", (code, md[0]))
            c.commit()
        S.update_interface("td", code, {"enabled": True}, ok)   # 旧实现此处必炸
        row = S.get_interface("td", code)
        assert row["enabled"] is True and row["has_credentials"] is True
        assert row["login_key"].startswith("xtp|")
    finally:
        from src.data_platform.db import get_conn
        with get_conn() as c:
            c.execute("DELETE FROM td_md_map WHERE td_code=%s", (code,))
            c.execute("DELETE FROM trade_interface WHERE code=%s", (code,))
            c.commit()


def test_mapping_items_normalization():
    """M6b 映射写侧：唯一 md、priority 1..99 整数（防 PK 裸 500 与主源不确定）。"""
    assert S.norm_mapping_items([{"md_code": "md-a", "priority": "2"}]) == [
        {"md_code": "md-a", "priority": 2}]
    for bad in ([{"md_code": "md-a", "priority": 1}, {"md_code": "md-a", "priority": 2}],
                [{"md_code": "md-a", "priority": 1}, {"md_code": "md-b", "priority": 1}],
                [{"md_code": "", "priority": 1}],
                [{"md_code": "md-a", "priority": 0}]):
        with pytest.raises(S.IfaceError):
            S.norm_mapping_items(bad)


def test_virtual_enable_skips_mapping_and_db(monkeypatch):
    """virtual（paper）走 paper 通道：不查载体/映射，配置轴显示「—」。"""
    def _boom(*a, **k):
        raise AssertionError("virtual 不应查库")
    monkeypatch.setattr(S, "get_conn", _boom)
    S.validate_payload("td", {"provider": "paper", "is_virtual": True,
                              "login_key": "paper|virtual"}, lambda role, prov: False)


def _fake_map_conn(md_market="astock"):
    from unittest.mock import MagicMock
    cur = MagicMock()
    cur.fetchone.return_value = (md_market,)
    conn = MagicMock()
    conn.execute.return_value = cur
    ctx = MagicMock()
    ctx.__enter__ = lambda s: conn
    ctx.__exit__ = lambda *a: False
    return ctx


def test_set_mappings_cross_market_rejected(monkeypatch):
    monkeypatch.setattr(S, "_get_interface_raw",
                        lambda kind, code: {"code": code, "market": "astock", "enabled": False})
    monkeypatch.setattr(S, "get_conn", lambda: _fake_map_conn("crypto"))
    with pytest.raises(S.IfaceError) as e:
        S.set_mappings("td-x", [{"md_code": "md-crypto", "priority": 1}])
    assert "跨市场" in str(e.value)


def test_set_mappings_unknown_td_404(monkeypatch):
    monkeypatch.setattr(S, "_get_interface_raw",
                        lambda kind, code: (_ for _ in ()).throw(S.IfaceError("IFACE_NOT_FOUND", 404, code)))
    with pytest.raises(S.IfaceError) as e:
        S.set_mappings("td-none", [])
    assert e.value.status == 404


def test_set_mappings_rejects_clear_when_enabled(monkeypatch):
    monkeypatch.setattr(S, "_get_interface_raw",
                        lambda kind, code: {"code": code, "market": "astock", "enabled": True})
    with pytest.raises(S.IfaceError) as e:
        S.set_mappings("td-x", [])
    assert "不可清空" in str(e.value)


def test_config_axis_two_axis_status():
    """M6b 配置轴：td 缺载体/缺凭证/缺映射三类；virtual 不判；md 不要求映射。"""
    from src.web_api.routes.interfaces_api import _config_axis
    rows = [{"code": "td-a", "provider": "xtp", "has_credentials": True},
            {"code": "td-b", "provider": "emt_emq", "has_credentials": False},
            {"code": "td-v", "provider": "paper", "is_virtual": True}]
    ax = _config_axis("td", rows, {"xtp": True, "emt_emq": False}, {"td-a"})
    assert ax["td-a"]["config_ok"] and ax["td-a"]["config_missing"] == []
    assert ax["td-b"]["config_missing"] == ["carrier", "credentials", "mapping"]
    assert ax["td-v"]["virtual"] and ax["td-v"]["config_ok"]
    md = _config_axis("md", [{"code": "md-x", "provider": "binance_perp"}],
                      {"binance_perp": True}, set())
    assert md["md-x"]["config_ok"]


def test_provider_directory_marks_carrier_readiness():
    """目录带就绪态：xtp 交易就绪；emt_emq 交易无端口=待接入（可存草稿不可启用）。"""
    from src.web_api.routes.interfaces_api import _providers
    trade = {x["provider"]: x["ready"] for x in _providers("trade")}
    assert trade["xtp"] is True
    assert trade.get("emt_emq") is False
    assert all(x["ready"] for x in _providers("market"))


def test_iface_status_projection(monkeypatch):
    """状态卡读侧：键在=运行；working/connected 原样投影；缺键不算错。"""
    import src.data_platform.iface_status as S

    class _R:
        def hgetall(self, k):
            return {"working": "1", "connected": "1", "enabled": "1", "provider": "xtp"} \
                if k.endswith("md-ok") else {}
        def ttl(self, k):
            return 60 if k.endswith("md-ok") else -2

    monkeypatch.setattr(S, "business_redis", lambda **kw: _R())
    out = S.status_of("md", ["md-ok", "md-dead"])
    assert out[0]["running"] and out[0]["working"] and out[0]["connected"]
    assert out[0]["provider"] == "xtp"
    assert not out[1]["running"] and out[1]["enabled"] is None


def test_capabilities_must_belong_to_iface_kind(monkeypatch):
    """写侧三分类收窄：交易行挂 rt_quote / 行情行挂 trading / 数据源挂行情能力 → 一律拒。"""
    _patch_mapping(monkeypatch)
    ok = lambda role, prov: True
    base_td = {"provider": "xtp", "credentials_encrypted": "enc",
               "login_key": "xtp|A1", "account_key": "A1"}
    S.validate_payload("td", {**base_td, "capabilities": ["trading"]}, ok)   # 合法
    with pytest.raises(S.IfaceError) as e:
        S.validate_payload("td", {**base_td, "capabilities": ["rt_quote"]}, ok)
    assert e.value.code == "CAPABILITY_INVALID"
    with pytest.raises(S.IfaceError):
        S.validate_payload("md", {"provider": "xtp", "credentials_encrypted": None,
                                  "login_key": "xtp|public", "account_key": None,
                                  "capabilities": ["trading"]}, ok)
    with pytest.raises(S.IfaceError):
        S.validate_payload("ds", {"provider": "tushare", "capabilities": ["rt_quote"]}, ok)


def test_enable_requires_stable_login_key_not_account_key(monkeypatch):
    _patch_mapping(monkeypatch)
    ok = lambda role, prov: True
    # 迁移期行（0192 未回填 account_key）仍可启用——否则停用即不可逆（生产 td-xtp 形态）
    S.validate_payload("td", {"provider": "xtp", "credentials_encrypted": "enc",
                              "login_key": "xtp|legacy", "account_key": None}, ok)
    with pytest.raises(S.IfaceError) as e:
        S.validate_payload("td", {"provider": "xtp", "credentials_encrypted": "enc",
                                  "login_key": "", "account_key": "A1"}, ok)
    assert e.value.code == "CREDENTIALS_INCOMPLETE"
    # 公开行情（md 且无凭证）允许
    S.validate_payload("md", {"provider": "binance_perp", "credentials_encrypted": None,
                              "login_key": "binance_perp|public", "account_key": None}, ok)


def test_enable_requires_quote_mapping(monkeypatch):
    """C3：交易接口启用前必须能用 td_md_map 取价——无映射 → MAPPING_MISSING。"""
    _patch_mapping(monkeypatch, has=False)
    with pytest.raises(S.IfaceError) as e:
        S.validate_payload("td", {"code": "td-xtp", "provider": "xtp", "credentials_encrypted": "enc",
                                  "login_key": "xtp|A1", "account_key": "A1"},
                           lambda role, prov: True)
    assert e.value.code == "MAPPING_MISSING"


def test_quote_business_codes_distinguished():
    """C5/E1：无映射=MAPPING_MISSING、无 tick=NO_QUOTE（两码不得混用）。"""
    from src.strategy_runner.trading import _quote_business_code
    assert _quote_business_code("mapping_missing") == "MAPPING_MISSING"
    for reason in ("no_tick", "bad_json"):
        assert _quote_business_code(reason) == "NO_QUOTE"
    assert _quote_business_code("valkey_down") == ""   # 基础设施故障不占业务码（C5）

# ─────────── 批218：接口中心补齐 + 凭证防覆盖 ───────────


def test_provider_directory_data_includes_market_and_kind_filtered_caps():
    from src.web_api.routes.interfaces_api import _providers
    data = {x["provider"]: x for x in _providers("data")}
    assert {"tushare", "okx", "joinquant"} <= set(data)
    assert data["tushare"]["market"] == "astock" and data["okx"]["market"] == "crypto"
    assert data["tushare"]["ready"] is True
    assert set(data["tushare"]["capabilities"]) <= {"hist_quote", "ref_data", "inst_event"}
    md = {x["provider"]: x for x in _providers("market")}
    trade = {x["provider"]: x for x in _providers("trade")}
    assert md["xtp"]["market"] == "astock" and trade["xtp"]["market"] == "astock"
    assert all(set(x["capabilities"]) <= {"rt_quote"} for x in md.values())
    assert all(set(x["capabilities"]) <= {"trading"} for x in trade.values())


def test_cred_value_empty_dict_or_list_means_unchanged():
    assert S._cred_value({}) is None
    assert S._cred_value({"credentials": {}}) is None
    assert S._cred_value({"credentials": []}) is None
    assert S._cred_value({"credentials": "   "}) is None
    assert S._cred_value({"credentials": {"k": "v"}}) not in (None, "", '{"k": "v"}')


def test_ds_enable_route_delegates_to_store(monkeypatch):
    from src.web_api.routes import interfaces_api as IA
    calls = []
    monkeypatch.setattr(IA.S, "update_interface",
                        lambda kind, code, patch, probe: calls.append((kind, code, patch)) or {"code": code})
    out = IA.enable_ds("ds-x", {"enabled": True})
    assert out == {"code": "ds-x"}
    assert calls == [("ds", "ds-x", {"enabled": True})]


def test_ds_enable_validation_requires_capabilities(monkeypatch):
    _patch_mapping(monkeypatch)
    with pytest.raises(S.IfaceError) as e:
        S.validate_payload("ds", {"provider": "tushare", "capabilities": []}, lambda r, p: True)
    assert e.value.code == "CREDENTIALS_INCOMPLETE"


@pytest.mark.skipif(not _db_up(), reason="真库往返（无 dev 库自动跳过）")
def test_patch_name_or_empty_credentials_keeps_ciphertext():
    import uuid
    from src.data_platform.db import get_conn
    code = "ds-ut-" + uuid.uuid4().hex[:8]
    ok = lambda role, prov: True
    try:
        S.create_interface("ds", {"code": code, "name": "UT", "provider": "tushare",
                                  "market": "astock", "credentials": {"token": "abc"},
                                  "capabilities": ["hist_quote"], "enabled": False}, ok)
        before = S._get_interface_raw("ds", code)["credentials_encrypted"]
        assert before
        S.update_interface("ds", code, {"name": "UT2"}, ok)
        assert S._get_interface_raw("ds", code)["credentials_encrypted"] == before
        S.update_interface("ds", code, {"name": "UT3", "credentials": {}}, ok)
        raw = S._get_interface_raw("ds", code)
        assert raw["credentials_encrypted"] == before and raw["name"] == "UT3"
    finally:
        with get_conn() as c:
            c.execute("DELETE FROM data_source WHERE code=%s", (code,))
            c.commit()

@pytest.fixture
def admin_http_client():
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from src.web_api.main import app
    from src.web_api import auth as _auth
    with patch.object(_auth, "verify_jwt",
                      return_value={"sub": "1", "username": "admin", "role": "admin"}):
        c = TestClient(app)
        c.headers.update({"Authorization": "Bearer test-token"})
        yield c


def _fake_store_conn(captured=None):
    class _Cur:
        def fetchone(self):
            return None
    class _Ctx:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, args=()):
            if captured is not None:
                captured["sql"] = sql
                captured["args"] = args
            return _Cur()
        def commit(self):
            pass
        def rollback(self):
            pass
    return _Ctx()


def test_ds_enable_http_400_empty_caps_and_200_valid(admin_http_client, monkeypatch):
    row = {"code": "ds-x", "name": "x", "provider": "tushare", "market": "astock",
           "credentials_encrypted": None, "params": {}, "capabilities": [],
           "impl": "legacy", "position": 0, "enabled": False}
    monkeypatch.setattr(S, "_get_interface_raw", lambda k, c: dict(row))
    monkeypatch.setattr(S, "get_interface", lambda k, c: {"code": c, "name": "x", "enabled": True})
    monkeypatch.setattr(S, "get_conn", lambda: _fake_store_conn())
    monkeypatch.setattr(S, "_bump", lambda: None)
    r1 = admin_http_client.post("/api/data-sources/ds-x/enable", json={"enabled": True})
    assert r1.status_code == 400 and r1.json()["code"] == "CREDENTIALS_INCOMPLETE"

    monkeypatch.setattr(S, "_get_interface_raw",
                        lambda k, c: {**row, "capabilities": ["hist_quote"]})
    r2 = admin_http_client.post("/api/data-sources/ds-x/enable", json={"enabled": True})
    assert r2.status_code == 200, r2.text


def test_ds_patch_http_empty_or_missing_credentials_not_written(admin_http_client, monkeypatch):
    row = {"code": "ds-x", "name": "old", "provider": "tushare", "market": "astock",
           "credentials_encrypted": "CIPHER", "params": {}, "capabilities": ["hist_quote"],
           "impl": "legacy", "position": 0, "enabled": False}
    monkeypatch.setattr(S, "_get_interface_raw", lambda k, c: dict(row))
    monkeypatch.setattr(S, "get_interface", lambda k, c: {"code": c, "name": "new", "has_credentials": True})
    monkeypatch.setattr(S, "_bump", lambda: None)
    captured = {}
    monkeypatch.setattr(S, "get_conn", lambda: _fake_store_conn(captured))
    r = admin_http_client.patch("/api/data-sources/ds-x",
                                json={"name": "new", "credentials": {}})
    assert r.status_code == 200, r.text
    assert "credentials_encrypted" not in captured["sql"]
    assert "CIPHER" not in str(captured["args"])
