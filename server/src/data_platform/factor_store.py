"""因子模板/只读行的读侧（批197）。

路由层禁内联 SQL（test_no_sql_in_new_routes 守门）——所有 factor_def 的只读检查
与克隆源读取集中在此。
"""
from __future__ import annotations

from ..data_platform.db import get_conn


def factor_read_only(name: str) -> bool | None:
    """返回该因子是否只读；不存在返回 None。"""
    with get_conn() as conn:
        row = conn.execute("SELECT read_only FROM factor_def WHERE identifier=%s", (name,)).fetchone()
    return None if row is None else bool(row[0])


def factor_exists(name: str) -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM factor_def WHERE identifier=%s", (name,)).fetchone() is not None


def factor_clone_source(name: str):
    """克隆源行：category, description, code, params, needs_history, type, needs, template_key。"""
    with get_conn() as conn:
        return conn.execute(
            "SELECT domain, description, code, params, needs_history, type, needs, "
            "template_key, name_json FROM factor_def WHERE identifier=%s", (name,)).fetchone()
