"""`params` 入参契约统一钉（2026-09-30 顺手裁定；批216 迁 code 身份）。

**背景**：同一模块（`config_store`）内 params 写路径契约统一为 **dict 入参 + 内部 dumps
（`_param_jsonb` 单出口）**；0192 之后数据源身份=code（`ds-*`），`load_provider_params` /
`save_provider_params` 全链按 code 读写（无 id 列、无 trading_account 表）。

**本文件钉什么**（5 段）：
- 单出口语义：`_param_jsonb` 的 dict/None/空 dict/中文保真 + str/非 dict 响亮拒绝；
- 双重编码反证（写端全绿、读端自愈的静默损坏）；
- 单出口防漂移（AST 扫描：模块内 json.dumps 零处；三写者经 `_param_jsonb`/`_row_values`）；
- 真库往返/边界（data_source 单表 + code 身份；NULL params、同 provider 多行排序）；
- 读层不沉默（损坏自愈层必须 ERROR 且点名 `code=` 与约束名）+ 存储层 CHECK（裸 SQL 23514）。
"""
import ast
import json
import logging
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.data_platform import config_store as cs

_SRC = Path(__file__).resolve().parents[1] / "src"


def _db_up() -> bool:
    try:
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def _calls_in(path: Path, fn_name: str | None = None) -> list[str]:
    """收集调用名（`json.dumps` / `_param_jsonb` …）——**按 AST 而非文本**。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    scopes = [n for n in ast.walk(tree)
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name] \
        if fn_name else [tree]
    if not scopes:
        raise AssertionError(f"{path.name} 内找不到函数 {fn_name}")
    stack, out = list(scopes), []
    while stack:
        for sub in ast.walk(stack.pop()):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            if isinstance(f, ast.Attribute):
                out.append(f"{getattr(f.value, 'id', '')}.{f.attr}")
            elif isinstance(f, ast.Name):
                out.append(f.id)
    return out


# ───────────────────────── 一、单出口语义 ─────────────────────────


class TestParamJsonbOutlet:
    """`_param_jsonb`：dict 进、JSON 字符串出；None 进、SQL NULL 出；str 进、响亮拒绝。"""

    def test_dict_dumps_to_json_string(self):
        assert cs._param_jsonb({"a": 1, "b": [1, 2]}) == '{"a": 1, "b": [1, 2]}'

    def test_non_ascii_preserved(self):
        assert cs._param_jsonb({"备注": "限速"}) == '{"备注": "限速"}'

    def test_empty_dict_is_json_empty_object(self):
        assert cs._param_jsonb({}) == "{}"

    def test_none_is_sql_null(self):
        assert cs._param_jsonb(None) is None

    def test_serialized_string_loudly_rejected(self):
        with pytest.raises(TypeError) as ei:
            cs._param_jsonb('{"a": 1}')
        assert "双重编码" in str(ei.value)
        assert "dict" in str(ei.value)

    def test_even_json_null_string_rejected(self):
        with pytest.raises(TypeError):
            cs._param_jsonb("null")

    @pytest.mark.parametrize("bad", [[1, 2], 42, 3.5, True, ("a",)])
    def test_non_dict_types_rejected(self, bad):
        with pytest.raises(TypeError):
            cs._param_jsonb(bad)

    def test_list_would_pass_json_dumps_but_is_still_rejected(self):
        assert json.dumps([1, 2]) == "[1, 2]"
        with pytest.raises(TypeError):
            cs._param_jsonb([1, 2])

    def test_double_encoding_is_the_hazard_it_guards(self):
        good = json.dumps({"a": 1}, ensure_ascii=False)
        double = json.dumps(good, ensure_ascii=False)
        assert json.loads(double) == good
        assert isinstance(json.loads(double), str)
        assert not isinstance(json.loads(double), dict)
        with pytest.raises(TypeError):
            cs._param_jsonb(good)


# ───────────────────────── 二、单出口防漂移（源码扫描） ─────────────────────────


class TestSingleOutletNoDrift:
    """防回退：三函数共用一处 dumps；路由层不再承担序列化。"""

    def test_no_dumps_left_in_module(self):
        hits = [c for c in _calls_in(_SRC / "data_platform" / "config_store.py")
                if c == "json.dumps"]
        assert hits == [], f"config_store 仍有 json.dumps 出口 {hits}——应经 quant_common.jsonb 单出口"

    def test_param_jsonb_delegates_to_shared_outlet(self):
        calls = _calls_in(_SRC / "data_platform" / "config_store.py", "_param_jsonb")
        assert "dumps_jsonb" in calls

    @pytest.mark.parametrize("fn", ["insert_row", "update_row", "save_provider_params"])
    def test_every_writer_routes_through_outlet(self, fn):
        calls = _calls_in(_SRC / "data_platform" / "config_store.py", fn)
        assert {"_param_jsonb", "_row_values"} & set(calls), f"{fn} 未经 params 单出口"

    def test_mgmt_layer_no_longer_dumps(self):
        calls = _calls_in(_SRC / "web_api" / "routes" / "mgmt.py", "_write_values")
        assert "json.dumps" not in calls
        assert "_normalize_params" in calls

    def test_write_values_hands_over_a_dict(self):
        from src.web_api.routes import mgmt
        req = SimpleNamespace(name="T", provider="tushare", market="astock",
                              params='{"rate_limits": {"a": 1}}',
                              capabilities=["hist_quote"], enabled=True, credentials=None)
        values = mgmt._write_values(cs.KIND_DATA, req, ["hist_quote"])
        assert values["params"] == {"rate_limits": {"a": 1}}
        assert isinstance(values["params"], dict)


# ───────────────────────── 三、真库往返钉（data_source / code 身份） ─────────────────────────


def _mk_ds_row(tag: str, *, provider: str | None = None, position: int = 999,
               enabled: bool = True, params: dict | None = None) -> tuple[str, str]:
    """裸 SQL 建临时 data_source 行（满足 CHECK code LIKE 'ds-%' 与 NOT NULL 列）。"""
    code = f"ds-pc-{tag}"[:32]
    prov = provider or f"pc-{tag}"
    with cs.get_conn() as conn:
        conn.execute(
            "INSERT INTO data_source (code, name, provider, market, params, capabilities, "
            "impl, position, enabled) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)",
            (code, f"PC-{tag}", prov, "astock",
             json.dumps(params) if params is not None else None,
             ["hist_quote"], "legacy", position, enabled))
        conn.commit()
    return code, prov


def _cleanup_ds(code: str) -> None:
    with cs.get_conn() as conn:
        conn.execute("DELETE FROM data_source WHERE code=%s", (code,))
        conn.commit()


def _da_jsonb_typeof(code: str):
    with cs.get_conn() as conn:
        return conn.execute(
            "SELECT jsonb_typeof(params) FROM data_source WHERE code=%s", (code,)).fetchone()[0]


@pytest.mark.skipif(not _db_up(), reason="真库行为级（无 dev 库自动跳过）")
class TestRealDbParamsContract:
    """真库钉：数据源 params 写契约（code 身份）在库里成立（对象而非字符串）。"""

    def test_save_provider_params_roundtrip(self):
        tag = uuid.uuid4().hex[:8]
        code, prov = _mk_ds_row(tag)
        try:
            cs.save_provider_params(code, {"rate_limits": {"per_min": 60}, "cb": {"errors": 5}})
            assert _da_jsonb_typeof(code) == "object"
            assert cs.load_provider_params(prov) == (
                code, {"rate_limits": {"per_min": 60}, "cb": {"errors": 5}})
            with pytest.raises(TypeError):
                cs.save_provider_params(code, '{"a": 1}')
        finally:
            _cleanup_ds(code)

    def test_none_clears_to_sql_null(self):
        tag = uuid.uuid4().hex[:8]
        code, _ = _mk_ds_row(tag, params={"a": 1})
        try:
            cs.save_provider_params(code, None)
            assert _da_jsonb_typeof(code) is None
        finally:
            _cleanup_ds(code)

    def test_null_params_returns_empty_without_error(self, caplog):
        tag = uuid.uuid4().hex[:8]
        code, prov = _mk_ds_row(tag, params=None)
        try:
            with caplog.at_level(logging.ERROR, logger="data_platform.config_store"):
                assert cs.load_provider_params(prov) == (code, {})
            assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        finally:
            _cleanup_ds(code)

    def test_same_provider_ordering_enabled_position_code(self):
        tag = uuid.uuid4().hex[:8]
        prov = f"pc-{tag}"
        c_pos2, _ = _mk_ds_row(tag + "d", provider=prov, position=2, params={"from": "d"})
        c_small, _ = _mk_ds_row(tag + "a", provider=prov, position=1, params={"from": "a"})
        c_big, _ = _mk_ds_row(tag + "b", provider=prov, position=1, params={"from": "b"})
        c_off, _ = _mk_ds_row(tag + "c", provider=prov, position=0, enabled=False,
                              params={"from": "c"})
        try:
            # enabled DESC 先于 position；同为 enabled+position 时按 code 升序决胜
            assert cs.load_provider_params(prov) == (c_small, {"from": "a"})
            cs.save_provider_params(c_small, {"from": "a2"})
            with cs.get_conn() as conn:
                assert conn.execute(
                    "SELECT params FROM data_source WHERE code=%s", (c_small,)).fetchone()[0] \
                    == {"from": "a2"}
        finally:
            for code in (c_pos2, c_small, c_big, c_off):
                _cleanup_ds(code)


# ─────────────── 四、读层不再静默（自愈层必须可见） ───────────────


class _StubConn:
    """只喂一行给 `load_provider_params`——本类测**日志行为**，SQL 层真库钉在第五段。"""

    def __init__(self, row):
        self._row = row

    def execute(self, *a, **k):
        return self

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestReadPathNotSilent:
    """`load_provider_params` 的 json.loads 兜底必须可见（ERROR 点名 code 与约束名）。"""

    _LOGGER = "data_platform.config_store"

    def test_dict_row_does_not_log(self, monkeypatch, caplog):
        monkeypatch.setattr(cs, "get_conn", lambda: _StubConn(("ds-tushare", {"a": 1})))
        with caplog.at_level(logging.ERROR, logger=self._LOGGER):
            assert cs.load_provider_params("tushare") == ("ds-tushare", {"a": 1})
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_null_row_returns_empty_without_error(self, monkeypatch, caplog):
        monkeypatch.setattr(cs, "get_conn", lambda: _StubConn(("ds-tushare", None)))
        with caplog.at_level(logging.ERROR, logger=self._LOGGER):
            assert cs.load_provider_params("tushare") == ("ds-tushare", {})
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_string_row_heals_but_logs_error(self, monkeypatch, caplog):
        corrupted = '{"a": 1}'
        monkeypatch.setattr(cs, "get_conn", lambda: _StubConn(("ds-tushare", corrupted)))
        with caplog.at_level(logging.ERROR, logger=self._LOGGER):
            assert cs.load_provider_params("tushare") == ("ds-tushare", {"a": 1})
        errs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errs
        assert "code=ds-tushare" in errs[0] and "ck_data_source_params_object" in errs[0]

    def test_heal_is_exactly_one_level(self):
        assert json.loads(json.dumps(json.dumps({"a": 1}))) == '{"a": 1}'
        assert isinstance(json.loads(json.dumps(json.dumps({"a": 1}))), str)
        assert json.loads('{"a": 1}') == {"a": 1}

    def test_unparseable_inner_logs_error_and_falls_back_empty(self, monkeypatch, caplog):
        monkeypatch.setattr(cs, "get_conn", lambda: _StubConn(("ds-tushare", "not json at all")))
        with caplog.at_level(logging.ERROR, logger=self._LOGGER):
            assert cs.load_provider_params("tushare") == ("ds-tushare", {})
        errs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errs and "code=ds-tushare" in errs[0] and "ck_data_source_params_object" in errs[0]

    def test_no_match_still_returns_none(self, monkeypatch):
        monkeypatch.setattr(cs, "get_conn", lambda: _StubConn(None))
        assert cs.load_provider_params("nope") is None


# ─────────────── 五、存储层守卫（真库：唯一能看见「所有写者」的一层） ───────────────


@pytest.mark.skipif(not _db_up(), reason="真库行为级（无 dev 库自动跳过）")
class TestStorageGuard:
    """CHECK ck_data_source_params_object：把「静默降级」变成 SQLSTATE 23514。"""

    CHECK_VIOLATION = "23514"

    @staticmethod
    def _constraint_def():
        with cs.get_conn() as conn:
            r = conn.execute(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid='data_source'::regclass AND conname='ck_data_source_params_object'"
            ).fetchone()
        return r[0] if r else None

    @staticmethod
    def _raw_write(code: str, payload_text):
        with cs.get_conn() as conn:
            try:
                conn.execute("UPDATE data_source SET params=%s::jsonb WHERE code=%s",
                             (payload_text, code))
                conn.commit()
            except Exception as e:
                conn.rollback()
                return getattr(e, "sqlstate", None)
        return None

    def _probe(self):
        return _mk_ds_row(uuid.uuid4().hex[:6], params={"a": 1})

    def test_constraint_exists_and_is_object_only(self):
        d = self._constraint_def()
        assert d is not None, "data_source 缺少 ck_data_source_params_object"
        assert "jsonb_typeof(params) = 'object'" in d, d
        assert "params IS NULL" in d, d

    def test_raw_double_encoded_write_rejected(self):
        code, _ = self._probe()
        try:
            assert self._raw_write(code, json.dumps(json.dumps({"a": 1}))) == self.CHECK_VIOLATION
            assert _da_jsonb_typeof(code) == "object"
        finally:
            _cleanup_ds(code)

    @pytest.mark.parametrize("payload", ["[1, 2]", "42", "3.5", '"x"', "true", "null"])
    def test_raw_non_object_write_rejected(self, payload):
        code, _ = self._probe()
        try:
            assert self._raw_write(code, payload) == self.CHECK_VIOLATION
            assert _da_jsonb_typeof(code) == "object"
        finally:
            _cleanup_ds(code)

    def test_raw_object_and_null_still_accepted(self):
        code, _ = self._probe()
        try:
            assert self._raw_write(code, '{"cb": {"errors": 5}, "备注": "限速"}') is None
            assert _da_jsonb_typeof(code) == "object"
            assert self._raw_write(code, None) is None      # SQL NULL 放行（jsonb null 标量在上表被拒）
            assert _da_jsonb_typeof(code) is None
        finally:
            _cleanup_ds(code)

    def test_repaired_legacy_rows_are_clean(self):
        with cs.get_conn() as conn:
            bad = conn.execute(
                "SELECT count(*) FROM data_source "
                "WHERE params IS NOT NULL AND jsonb_typeof(params) <> 'object'").fetchone()[0]
        assert int(bad or 0) == 0
