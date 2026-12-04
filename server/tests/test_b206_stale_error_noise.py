"""批206：券商历史委托回报 11000305 降噪——不刷 ERROR，其他错误码行为不变。"""
import logging

from vnpy.event import EventEngine

from src.providers.xtp import td as td_mod

LOGGER = "src.providers.xtp.td"


def _gateway():
    return td_mod.make_gateway(EventEngine())


def test_stale_error_is_not_error_log(caplog):
    td_mod._STALE_ORDER_ERR["count"] = 0
    gw = _gateway()
    seen = []
    gw.on_log = lambda data: seen.append(data)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        gw.write_error("撤单失败", {"error_id": 11000305,
                                    "error_msg": "Failed to find original order!"})
        gw.write_error("撤单失败", {"error_id": "11000305",
                                    "error_msg": "Failed to find original order!"})
        gw.write_error("撤单失败", {"error_id": 11000305.0,
                                    "error_msg": "Failed to find original order!"})
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert td_mod._STALE_ORDER_ERR["count"] == 3
    assert seen == []                                  # 历史回报不进 [gw] 通道
    noise = [r for r in caplog.records if "降噪" in r.message]
    assert [r.levelno for r in noise] == [logging.INFO, logging.DEBUG, logging.DEBUG]


def test_stale_error_info_repeats_every_20(caplog):
    td_mod._STALE_ORDER_ERR["count"] = 0
    gw = _gateway()
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for _ in range(21):
            gw.write_error("撤单失败", {"error_id": 11000305, "error_msg": "gone"})
    infos = [r for r in caplog.records if "降噪" in r.message and r.levelno == logging.INFO]
    assert len(infos) == 2                             # 首条 + 第 21 条聚合


def test_other_error_still_error(caplog):
    td_mod._STALE_ORDER_ERR["count"] = 0
    gw = _gateway()
    seen = []
    gw.on_log = lambda data: seen.append(data)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        gw.write_error("撤单失败", {"error_id": 99999, "error_msg": "real failure"})
    assert any(r.levelno >= logging.ERROR for r in caplog.records)
    assert "TD 报错" in caplog.text
    assert len(seen) == 1                              # 其他错误码仍进 [gw] 通道
    assert td_mod._STALE_ORDER_ERR["count"] == 0
