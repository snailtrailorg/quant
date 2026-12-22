#!/usr/bin/env python
"""批233：部署前扫描既有 tick 策略 live 任务（只列出并以非零退出，不自动强杀）。

用法：cd server && venv/bin/python scripts/check_tick_live_tasks.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    from src.data_platform.db import get_conn
    from src.strategy_framework.tick_policy import uses_tick
    bad: list[tuple] = []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, name, strategy_id, status, strategy_snapshot FROM live_task "
            "WHERE mode='live' AND status <> 'stopped' ORDER BY id").fetchall()
    for tid, name, sid, status, snap_raw in rows:
        try:
            snap = snap_raw if isinstance(snap_raw, dict) else json.loads(snap_raw or "{}")
        except (ValueError, TypeError):
            snap = {}
        if uses_tick(snap):
            bad.append((tid, name, sid, status))
    if bad:
        print("TICK_LIVE_TASKS_FOUND（以下实盘任务含 tick 策略，请停机后改用 paper）：", file=sys.stderr)
        for tid, name, sid, status in bad:
            print(f"  task_id={tid} strategy={sid} status={status} name={name}", file=sys.stderr)
        return 1
    print("OK: 无运行/待运行 tick 策略实盘任务")
    return 0


if __name__ == "__main__":
    sys.exit(main())
