"""批204：TD 会话号段按角色分流——live_task 每任务一号，td-exec 账号级固定号。"""
from unittest.mock import MagicMock

import pytest


def test_build_runtime_passes_terminal_id(monkeypatch):
    from src.strategy_runner import td_registry as reg

    seen = {}

    def fake(ee, tid, td_code, boot_epoch, *, client_id=None, order_prefix=None, terminal_id=None):
        seen.update(tid=tid, terminal_id=terminal_id, client_id=client_id, prefix=order_prefix)
        return {k: None for k in reg._RT_KEYS}

    monkeypatch.setitem(reg.TD_BUILDERS, "b204test", fake)
    reg.build_td_runtime("b204test", MagicMock(), 20, "td-xtp", 123,
                         terminal_id=21, client_id=2, order_prefix="a2:")
    assert seen == {"tid": 20, "terminal_id": 21, "client_id": 2, "prefix": "a2:"}


def test_task_terminal_differs_from_account_terminal(monkeypatch):
    from src.data_platform import iface_store
    from src.strategy_runner.session_slot import _terminal_for
    from src.strategy_runner.td_registry import code_terminal

    monkeypatch.setattr(iface_store, "get_td_identity", lambda _: {"login_key": "xtp"})
    monkeypatch.setattr(iface_store, "td_sibling_codes", lambda _: ["td-xtp"])
    assert code_terminal("td-xtp") == 2                 # 常驻 td-exec 账号级号
    task_terminal = _terminal_for("td", 20, None)
    assert task_terminal == 22                          # live_task 20 任务号段（3..99）
    assert task_terminal != code_terminal("td-xtp")     # 不再抢号
    assert _terminal_for("td", 1, None) == 3            # tid=1 也不撞账号级 2


def test_builders_default_keeps_account_terminal():
    """未传 terminal_id 时两 builder 仍回落账号级号（存量 td-exec 兼容）。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "src/strategy_runner/td_registry.py").read_text(encoding="utf-8")
    assert src.count("terminal_id=terminal_id if terminal_id is not None else code_terminal(td_code))") == 2


def test_live_task_calls_with_task_terminal():
    """真路径：_run_hub_mode 调用的 td_terminal_for_task 产生任务号段。"""
    from src.strategy_runner.main import td_terminal_for_task
    assert td_terminal_for_task(20) == 22
    assert td_terminal_for_task(1) == 3
    assert td_terminal_for_task(20) != 2   # 账号级常驻 td-exec 号


def test_client_id_aligned_with_task_terminal():
    """SDK 登录键 client_id 与租约号同式：账号级 2 独占，任务号永不取 2。"""
    from src.strategy_framework.broker import runner_client_id
    assert runner_client_id(None) is None
    assert runner_client_id(1) == 3
    assert runner_client_id(20) == 22
    assert all(runner_client_id(t) != 2 for t in range(1, 100))


def test_legacy_builder_without_terminal_id_kwarg(monkeypatch):
    """缺省路径不向存量/外挂 builder 注入 terminal_id（批188 契约兼容）。"""
    from src.strategy_runner import td_registry as reg

    seen = {}

    def old_builder(ee, tid, td_code, boot_epoch, *, client_id=None, order_prefix=None):
        seen.update(tid=tid, client_id=client_id)
        return {k: None for k in reg._RT_KEYS}

    monkeypatch.setitem(reg.TD_BUILDERS, "b204legacy", old_builder)
    reg.build_td_runtime("b204legacy", MagicMock(), 1, "td-xtp", 1)
    assert seen == {"tid": 1, "client_id": None}


def test_two_terminals_coexist_for_same_login_key():
    """同 login_key 下账号级 2 与任务级 22 两槽可共存（真 DB 租约行为）。"""
    from src.data_platform.db import get_conn
    from src.strategy_runner.session_slot import SessionSlotAllocator

    key = "b204-coexist-test"
    with get_conn() as conn:
        conn.execute("DELETE FROM provider_session_slot WHERE login_key=%s", (key,))
        conn.commit()
    a = b = None
    try:
        a = SessionSlotAllocator.acquire(key, "b204provider", "td", 20, 1, True, terminal_id=22)
        b = SessionSlotAllocator.acquire(key, "b204provider", "td", 99, 1, True, terminal_id=2)
        assert (a.terminal_id, b.terminal_id) == (22, 2)
    finally:
        for slot in (a, b):
            if slot is not None:
                SessionSlotAllocator.release(slot)
