"""批232：策略/因子 API 事件源配置校验、频率白名单与快照字段。"""
import json
from unittest.mock import MagicMock, patch

import pytest

from src.web_api.errors import ApiError


@pytest.fixture(scope="module", autouse=True)
def _load_factors():
    from src.strategy_framework.factor import load_factors_from_db
    load_factors_from_db()


def _entry(name, *, source=None, weight=1.0, **kw):
    d = {"name": name, "weight": weight}
    if source is not None:
        d["source"] = source
    d.update(kw)
    return d


def test_validate_sources_required_invalid_and_normalized():
    from src.web_api.routes.strategy import _validate_strategy_event_sources as V
    with pytest.raises(ApiError) as e:
        V([_entry("preset_ma_dev")], None, "combo")
    assert e.value.code == "FACTOR_SOURCE_REQUIRED"
    with pytest.raises(ApiError) as e:
        V([_entry("preset_ma_dev", source="bar_30min")], None, "combo")
    assert e.value.code == "FACTOR_SOURCE_INVALID"
    with pytest.raises(ApiError) as e:
        V([_entry("preset_tick_price_momentum", source="tick_orderbook")], None, "combo")
    assert e.value.code == "FACTOR_SOURCE_INVALID"
    with pytest.raises(ApiError) as e:
        V([_entry("preset_ma_dev", source="tick_trade")], None, "combo")
    assert e.value.code == "FACTOR_SOURCE_INVALID"
    with pytest.raises(ApiError) as e:
        V([_entry("no_such_factor", source="bar_1min")], None, "combo")
    assert e.value.code == "FACTOR_SOURCE_INVALID"
    # bar_minute 归一 + max_age 合法保留
    out, trig = V([_entry("preset_ma_dev", source="bar_minute", max_age_ms=5000)], None, "combo")
    assert out[0]["source"] == "bar_1min" and out[0]["max_age_ms"] == 5000
    assert trig is None
    # 重复 (name,source)
    with pytest.raises(ApiError) as e:
        V([_entry("preset_ma_dev", source="bar_1min"),
           _entry("preset_ma_dev", source="bar_1min")], None, "combo")
    assert e.value.code == "FACTOR_SOURCE_INVALID"
    for bad in (0, -1, 7 * 24 * 3600 * 1000 + 1, "10"):
        with pytest.raises(ApiError) as e:
            V([_entry("preset_ma_dev", source="bar_1min", max_age_ms=bad)], None, "combo")
        assert e.value.code == "FACTOR_SOURCE_INVALID"


def test_validate_trigger_on_rules():
    from src.web_api.routes.strategy import _validate_strategy_event_sources as V
    two = [{"name": "preset_ma_dev", "source": "bar_1min", "weight": 1},
           {"name": "preset_ma_dev", "source": "bar_5min", "weight": 1}]
    with pytest.raises(ApiError) as e:
        V(two, None, "combo")
    assert e.value.code == "STRATEGY_TRIGGER_REQUIRED"
    with pytest.raises(ApiError) as e:
        V(two, "bar_daily", "combo")
    assert e.value.code == "STRATEGY_TRIGGER_INVALID"
    with pytest.raises(ApiError) as e:
        V(two, "bogus", "combo")
    assert e.value.code == "STRATEGY_TRIGGER_INVALID"
    out, trig = V(two, "bar_minute", "combo")
    assert trig == "bar_1min" and [x["source"] for x in out] == ["bar_1min", "bar_5min"]
    _, trig_any = V(two, "any", "combo")
    assert trig_any == "any"
    # Python 忽略 trigger_on 并保留 factors 原样
    out_py, tr_py = V([], "bar_1min", "python")
    assert tr_py is None and out_py == []


def test_valid_freqs_whitelist_and_bar_30min_rejected():
    from src.web_api.routes.strategy import _valid_freqs
    assert _valid_freqs(["bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h"]) == [
        "bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h"]
    assert _valid_freqs(["bar_minute", "bar_5min", "bar_5min"]) == ["bar_1min", "bar_5min"]
    with pytest.raises(ApiError) as e:
        _valid_freqs(["bar_30min"])
    assert e.value.code == "FREQ_INVALID"
    with pytest.raises(ApiError) as e:
        _valid_freqs(["bar_daily"])
    assert e.value.code == "FREQ_INVALID"
    with pytest.raises(ApiError) as e:
        _valid_freqs(["bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_minute", "bar_4h"])
    assert e.value.code == "TOO_MANY_FREQS"


def test_factor_api_exposes_input_window_and_validates_contract():
    from src.web_api.routes import strategy as S
    items = S.list_factors_api({"username": "u"})["items"]
    ent = next(x for x in items if x["identifier"] == "preset_ma_dev")
    assert ent["input"] == "bar" and ent["window"] == 20 and "needs" not in ent
    code = "def compute(ctx):\n    return ctx.tick_stat('tick_orderbook', 10, 'obi')\n"
    ok = S.validate_factor_code_api(
        {"code": code, "type": "tick_factor", "input": "tick_orderbook", "window": 10},
        {"username": "u"})
    assert ok["valid"] is True and ok["input"] == "tick_orderbook" and ok["window"] == 10
    bad = S.validate_factor_code_api(
        {"code": code, "type": "tick_factor", "input": "tick_trade", "window": 10},
        {"username": "u"})
    assert bad["valid"] is False


def _cur(val):
    c = MagicMock()
    c.fetchone.return_value = val
    return c


def _conn():
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    return conn


def test_create_and_update_strategy_persist_trigger_on_and_source():
    from src.web_api.models import StrategyConfig
    from src.web_api.routes import strategy as S

    factors = [{"name": "preset_ma_dev", "source": "bar_minute", "weight": 1.0},
               {"name": "preset_ma_dev", "source": "bar_5min", "weight": 0.5, "max_age_ms": 3000}]
    req = StrategyConfig(id="api_es_tmp", name="es", type="combo", symbol="600000.XSHG",
                         adapter="xtp", factors=factors, trigger_on="bar_1min")
    conn = _conn()
    conn.execute.side_effect = [_cur(None), MagicMock()]   # readonly check + INSERT
    with patch.object(S, "get_conn", MagicMock(return_value=conn)), \
         patch.object(S, "audit_log"), \
         patch.object(S, "jsonb", side_effect=lambda v: v):
        res = S.create_strategy(req, {"username": "u"})
    assert res["status"] == "created"
    insert_call = [c for c in conn.execute.call_args_list if "INSERT INTO strategy_config" in c.args[0]][0]
    args = insert_call.args[1]
    assert args[7][0]["source"] == "bar_1min" and args[7][1]["source"] == "bar_5min"
    assert args[7][1]["max_age_ms"] == 3000
    assert args[18] == "bar_1min"    # trigger_on

    # update 路径
    conn2 = _conn()
    conn2.execute.side_effect = [_cur((False,)), _cur(([], {})), MagicMock()]
    with patch.object(S, "get_conn", MagicMock(return_value=conn2)), \
         patch.object(S, "audit_log"), \
         patch.object(S, "jsonb", side_effect=lambda v: v):
        res2 = S.update_strategy("api_es_tmp", req, {"username": "u"})
    assert res2["status"] == "updated"
    upd_call = [c for c in conn2.execute.call_args_list if "UPDATE strategy_config SET" in c.args[0]][0]
    uargs = upd_call.args[1]
    assert uargs[6][0]["source"] == "bar_1min"
    assert uargs[17] == "bar_1min"   # trigger_on


def test_create_live_task_snapshot_carries_trigger_on_and_sources():
    from src.web_api.routes import trading as T
    strat = ("s1", "s", "combo", "600000.XSHG", "xtp", True,
             [{"name": "preset_ma_dev", "source": "bar_1min", "weight": 1.0}],
             {"threshold_buy": 0.1, "threshold_sell": -0.1},
             {}, {}, "bar_minute", "", "", "pre_open", 240, [], False, True,
             "bar_1min")   # 19 列含 trigger_on
    acct = ("td-xtp", False)
    conn = _conn()
    conn.execute.side_effect = [_cur(strat), _cur(acct), _cur((101,))]
    body = {"name": "task", "strategy_id": "s1", "symbol": "600000.XSHG",
            "account_id": "td-xtp", "initial_capital": 100000, "mode": "live"}
    with patch.object(T, "get_conn", MagicMock(return_value=conn)), \
         patch("src.web_api.auth.load_effective_permissions", return_value=({"live_control"}, {})), \
         patch.object(T, "audit_log"), \
         patch("src.data_platform.perms.account_allows", return_value=True):
        res = T.create_live_task(body, {"username": "u", "role": "admin"})
    assert res["id"] == 101
    ins = [c for c in conn.execute.call_args_list if "INSERT INTO live_task" in c.args[0]][0]
    snap = json.loads(ins.args[1][4])
    assert snap["trigger_on"] == "bar_1min"
    assert snap["factors"][0]["source"] == "bar_1min"
