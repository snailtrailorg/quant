"""数据源/交易接口配置的数据访问（层 1）——SQL 从路由层下沉。

现行职责：
- 数据源 provider 限流参数（params jsonb）读写：`load_provider_params` / `save_provider_params`（身份=code）；
- 交易接口/任务联合读：`trading_accounts_with_flags` / `exec_interface_codes` / `live_running_tasks` / `exposure_snapshots`；
- `account_permission` 品种权限读写与 `strategy_schedule` 放大任务的策略定时声明 CRUD。

接口中心三表（data_source / market_interface / trade_interface）的 CRUD 与校验在 `iface_store.py`。
"""
from __future__ import annotations

import json
import logging

from src.data_platform.db import get_conn
from src.data_platform.jsonb import dumps_jsonb

logger = logging.getLogger("data_platform.config_store")


def trading_accounts_with_flags() -> list[tuple]:
    """批 171q：交易账号真源 [(id, name, provider, enabled, is_virtual)]。

    交易接口真源清单（含 is_virtual 标记）——紧急处置页据此判定可处置账号，按 is_virtual
    分轨（虚拟=纸交易，不涉真实资金，处置页不展示）。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        return conn.execute(
            "SELECT code, name, provider, enabled, is_virtual FROM trade_interface "
            "ORDER BY enabled DESC, code").fetchall()


def exec_interface_codes() -> list[str]:
    """批189 M5：有 execution 载体的交易接口 code 集（D9——不看 enabled）。

    与 SA4 第四源同源（registry.active_exec_providers，批193：declared 不激活），保证「下发覆盖的接口 = SA4 拉起
    td_exec 的接口」。enabled 只决定干活/空转（进程常驻），停用接口仍在集内——下发命中后由
    td_exec 按 IFACE_IDLE 明确拒（I7）。返回 code（平台唯一身份），非 int id。

    provider 集来自 registry 交易域「有 execution 端口」的载体（I4）；不看 enabled/impl——
    形态不是就绪。无载体的行（如 EMT 端口未落地）不在此集，命令不会写进无人消费的队列。
    """
    from src.registry import active_exec_providers
    provs = sorted(active_exec_providers())
    if not provs:
        return []
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        return [r[0] for r in conn.execute(
            "SELECT code FROM trade_interface WHERE provider = ANY(%s) ORDER BY code",
            (provs,)).fetchall()]


def exposure_snapshots() -> dict:
    """批 171o：紧急处置 exposure 的 PG 真相表读（路由层禁内联 SQL 铁律下沉）。
    返回 {account_id: {"pos_ts": ts, "pos_value": float, "snap": (tv, pnl, ts)}}。"""
    from src.data_platform.db import get_conn
    out: dict = {}
    with get_conn() as conn:
        for acct_id, ts in conn.execute(
                "SELECT DISTINCT ON (account_code) account_code, ts FROM position_snapshot "
                "ORDER BY account_code, ts DESC").fetchall():
            out.setdefault(acct_id, {})["pos_ts"] = ts
        for acct_id, val in conn.execute(
                "SELECT account_code, sum(volume*cost_price) FROM position_snapshot "
                "GROUP BY 1").fetchall():
            out.setdefault(acct_id, {})["pos_value"] = float(val or 0)
        for acct_id, tv, pnl, ts in conn.execute(
                "SELECT DISTINCT ON (account_code) account_code, total_value, daily_pnl, ts "
                "FROM account_snapshot ORDER BY account_code, ts DESC").fetchall():
            out.setdefault(acct_id, {})["snap"] = (float(tv or 0), float(pnl or 0), ts)
    return out


def live_running_tasks() -> list[tuple]:
    """批 171n：status='running' 的 (id, account_id) 行集（急停命令下发对象枚举——
    路由层禁内联 SQL 铁律，下沉本层）。"""
    from src.data_platform.db import get_conn
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, account_code FROM live_task WHERE status='running'").fetchall()


def load_provider_params(provider: str) -> tuple[str, dict] | None:
    """读数据源 provider 的配置行（enabled 优先，表内 position 序）→ (code, params dict)；无=None。

    直接读 `data_source` 表（数据源域）；限流四层（rate_limits/熔断/pacer）经此读写；身份=code。
    """
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT code, params FROM data_source WHERE provider=%s "
            "ORDER BY enabled DESC, position, code LIMIT 1", (provider,))
        r = cur.fetchone()
    if not r:
        return None
    if r[1] is None:              # SQL NULL 合法（无覆写）——非损坏，不走 ERROR 分支
        return r[0], {}
    if isinstance(r[1], dict):
        return r[0], r[1]          # params=jsonb（psycopg 读侧已 dict）
    # ↓ 只有「jsonb 字符串」才走到这里（正常是 object）。**必须响亮**：本兜底原先只静默
    #   `json.loads` 治愈，正是这层静默让双重编码损坏能长期潜伏——写端全绿、读端自愈，
    #   只有「在 SQL 里 params->>'k'」的消费方悄悄取不到值。CHECK 约束本应
    #   让此分支**不可达**；一旦可达即说明有写者绕过约束（或约束被 DROP），要立刻可见。
    logger.error(
        "data_source(%s, code=%s) params 是 jsonb **字符串**而非对象——双重编码损坏。"
        "ck_data_source_params_object（迁移 0120/0192）本应拦住它，请核查该行的写入路径；"
        "本次按 json.loads 兜底治愈（原值 %r）", provider, r[0], r[1])
    try:
        return r[0], (json.loads(r[1]) if r[1] else {})
    except (TypeError, ValueError):
        logger.error(
            "data_source(%s, code=%s) params 内层亦非合法 JSON（ck_data_source_params_object 约束外损坏），按空处理",
            provider, r[0])
        return r[0], {}


def _param_jsonb(v):
    """`params` 值统一出口：入参契约 = dict，序列化由本模块完成（`dumps_jsonb` 单出口）。

    str 或非 dict 一律响亮拒绝（防 json.dumps(json.dumps(x)) 把对象静默降级成 jsonb 字符串）；
    None → SQL NULL（显式清空）。存储层 CHECK ck_<tbl>_params_object 兜底所有写者
    （迁移 0120/0192）。
    """
    if v is None:
        return None
    if isinstance(v, str):
        raise TypeError(
            "params 入参契约 = dict（序列化由 config_store 内部完成）；收到**已序列化字符串**"
            f" {v[:40]!r}——疑似双重编码（json.dumps(json.dumps(x)) 会把对象静默降级存成 "
            "jsonb 字符串、且不报错），请传 dict")
    if not isinstance(v, dict):
        raise TypeError(
            f"params 入参契约 = dict（存 jsonb 对象）；收到 {type(v).__name__} {v!r}"
            "——存储层有 CHECK jsonb_typeof(params)='object'（迁移 0120）兜底，"
            "但在入口抛比落库时吃 23514 更贴病根")
    return dumps_jsonb(v)


def save_provider_params(code: str, params: dict) -> None:
    """数据源行 params 整体写回（读-改-写；身份=code）。

    入参契约 = dict，`_param_jsonb` 单出口（非 dict 响亮拒绝；None→SQL NULL）。
    """
    with get_conn() as conn:
        try:
            conn.execute("UPDATE data_source SET params=%s::jsonb, updated_at=now() "
                         "WHERE code=%s", (_param_jsonb(params), code))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# --- account_permission（D1：account 侧品种权限） ---

_PERM_COLS = ("login_key, allowed_categories, allowed_exchanges, allowed_boards, "
              "is_st_allowed, convertible_allowed")


def get_account_permission(account: str) -> tuple | None:
    """权限读（无行=None——权限人工配置，未配置不猜默认）。account=接口 code，内部解析 login_key。"""
    from src.data_platform.iface_store import resolve_login_key
    lk = resolve_login_key(account)
    with get_conn() as conn:
        cur = conn.execute(
            f"SELECT {_PERM_COLS} FROM account_permission WHERE login_key=%s", (lk,))
        return cur.fetchone()


def upsert_account_permission(account: str, categories, exchanges, boards,
                              is_st_allowed: bool, convertible_allowed: bool) -> None:
    """权限写（upsert）。account=接口 code，内部解析 login_key（account_permission 归属键）。"""
    from src.data_platform.iface_store import resolve_login_key
    account_id = resolve_login_key(account)
    with get_conn() as conn:
        try:
            conn.execute(
                "INSERT INTO account_permission (login_key, allowed_categories, allowed_exchanges, "
                "allowed_boards, is_st_allowed, convertible_allowed) "
                "VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (login_key) DO UPDATE SET "
                "allowed_categories=EXCLUDED.allowed_categories, "
                "allowed_exchanges=EXCLUDED.allowed_exchanges, "
                "allowed_boards=EXCLUDED.allowed_boards, "
                "is_st_allowed=EXCLUDED.is_st_allowed, "
                "convertible_allowed=EXCLUDED.convertible_allowed, updated_at=now()",
                (account_id, list(categories), list(exchanges), list(boards),
                 is_st_allowed, convertible_allowed))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# ——— 批203 B-P1-2：策略 cron 声明（strategy_schedule）数据访问（SQL 下沉，路由层零 SQL）———

def strategy_exists(strategy_id: str) -> bool:
    with get_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM strategy_config WHERE id=%s", (strategy_id,)).fetchone() is not None


def strategy_references(strategy_id: str) -> dict:
    """策略被引用统计（有引用禁止删除）：回测 run / 实盘测试(paper) / 实盘交易(live)。"""
    with get_conn() as conn:
        bt = conn.execute(
            "SELECT count(*) FROM backtest_runs WHERE strategy_config_id=%s", (strategy_id,)).fetchone()[0]
        paper = conn.execute(
            "SELECT count(*) FROM live_task WHERE strategy_id=%s AND mode='paper'", (strategy_id,)).fetchone()[0]
        live = conn.execute(
            "SELECT count(*) FROM live_task WHERE strategy_id=%s AND mode='live'", (strategy_id,)).fetchone()[0]
    return {"backtest": bt, "paper": paper, "live": live, "total": bt + paper + live}


def strategy_reference_counts() -> dict[str, dict]:
    """批量策略引用统计（列表列展示用，一次查询）。"""
    out: dict[str, dict] = {}

    def _slot(sid: str) -> dict:
        return out.setdefault(sid, {"backtest": 0, "paper": 0, "live": 0, "total": 0})

    with get_conn() as conn:
        for sid, cnt in conn.execute(
                "SELECT strategy_config_id, count(*) FROM backtest_runs "
                "WHERE strategy_config_id IS NOT NULL GROUP BY strategy_config_id").fetchall():
            _slot(sid)["backtest"] = cnt
        for sid, mode, cnt in conn.execute(
                "SELECT strategy_id, mode, count(*) FROM live_task "
                "WHERE strategy_id IS NOT NULL GROUP BY strategy_id, mode").fetchall():
            _slot(sid)["paper" if mode == "paper" else "live"] = cnt
    for v in out.values():
        v["total"] = v["backtest"] + v["paper"] + v["live"]
    return out


def list_strategy_schedules(strategy_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, strategy_id, tid, cron, tz, callback, enabled, last_fire "
            "FROM strategy_schedule WHERE strategy_id=%s ORDER BY id", (strategy_id,)).fetchall()
    return [{"id": r[0], "strategy_id": r[1], "tid": r[2], "cron": r[3], "tz": r[4],
             "callback": r[5], "enabled": r[6], "last_fire": r[7]} for r in rows]


def get_strategy_schedule(sch_id: int) -> dict | None:
    with get_conn() as conn:
        r = conn.execute(
            "SELECT id, strategy_id, tid FROM strategy_schedule WHERE id=%s", (sch_id,)).fetchone()
    return {"id": r[0], "strategy_id": r[1], "tid": r[2]} if r else None


def create_strategy_schedule(strategy_id: str, tid: str, cron: str, tz: str,
                             callback: str, enabled: bool) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO strategy_schedule (strategy_id, tid, cron, tz, callback, enabled) "
            "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
            (strategy_id, tid, cron, tz, callback, bool(enabled)))
        new_id = cur.fetchone()[0]
        conn.commit()
    return new_id


def update_strategy_schedule(strategy_id: str, sch_id: int, tid: str, cron: str,
                             tz: str, callback: str, enabled: bool) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE strategy_schedule SET tid=%s, cron=%s, tz=%s, callback=%s, enabled=%s "
            "WHERE id=%s AND strategy_id=%s RETURNING id",
            (tid, cron, tz, callback, bool(enabled), sch_id, strategy_id))
        ok = cur.fetchone() is not None
        conn.commit()
    return ok


def delete_strategy_schedule(strategy_id: str, sch_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM strategy_schedule WHERE id=%s AND strategy_id=%s RETURNING id",
            (sch_id, strategy_id))
        ok = cur.fetchone() is not None
        conn.commit()
    return ok
