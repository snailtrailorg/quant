"""2026-12-09 修复的回归测试：

1. sync_floor() 读 system_config.sync_floor_default（含 TTL 缓存 + 坏值 fail-open）。
   （格式归一已下沉到 adapter 边界，回归测试见 test_batch_adapter_boundary_normalization.py）
"""
from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# sync_floor 读取（TTL 缓存 + 坏值 fail-open）
# ---------------------------------------------------------------------------

def test_sync_floor_reads_config(monkeypatch):
    from src.data_platform import integrity
    integrity._FLOOR_CACHE = None
    rows = [("2020-01-01",)]
    conn = MagicMock()
    conn.execute.return_value.fetchone.side_effect = rows
    monkeypatch.setattr("src.data_platform.db.get_conn",
                        lambda: MagicMock(__enter__=lambda s: conn,
                                          __exit__=lambda s, *a: False))
    assert integrity.sync_floor() == date(2020, 1, 1)


def test_sync_floor_bad_value_fail_open(monkeypatch, caplog):
    from src.data_platform import integrity
    integrity._FLOOR_CACHE = None
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = ("garbage",)
    monkeypatch.setattr("src.data_platform.db.get_conn",
                        lambda: MagicMock(__enter__=lambda s: conn,
                                          __exit__=lambda s, *a: False))
    assert integrity.sync_floor() is None
    assert any("sync_floor_default" in r.getMessage() for r in caplog.records)


def test_sync_floor_ttl_cache(monkeypatch):
    from src.data_platform import integrity
    integrity._FLOOR_CACHE = None
    calls = []
    conn = MagicMock()
    def _fetch(sql, p=None):
        calls.append(sql)
        r = MagicMock(); r.fetchone.return_value = ("2020-01-01",); return r
    conn.execute.side_effect = _fetch
    monkeypatch.setattr("src.data_platform.db.get_conn",
                        lambda: MagicMock(__enter__=lambda s: conn,
                                          __exit__=lambda s, *a: False))
    assert integrity.sync_floor() == date(2020, 1, 1)
    assert integrity.sync_floor() == date(2020, 1, 1)
    assert len(calls) == 1  # TTL 内只读一次
