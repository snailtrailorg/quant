"""批 83a：配置面（数据源/交易账号两族）数据访问——SQL 自路由层下沉（层 1）。

立法（2026-09-29 用户裁定·抽象判据）：行的边界=账号，**域=表**。
  `data_source`      = 数据源域（拉取侧：token/rate_limits/熔断；**无** exchanges/account_key）
  `trading_account`  = 交易账号域（下单/行情侧：exchanges/account_key/连接参数/交易所覆盖）

两族的 CRUD、拖拽重排、限流参数读写、account_permission 存在性判据与读写全在本模块；
路由层（`web_api/routes/mgmt.py`，层 4）只做参数校验/错误码映射/审计——故该文件 SQL 计数
降为 0（守门 `tests/test_no_sql_in_new_routes.py` 基线同步下调；CLAUDE.md 分层铁律：
SQL 下沉 `data_platform` 等层 1-2）。

**跨表禁按 id 推断**：两表 id 各自独立序列（拆表后同值可能同时存在于两表），
任何「这行是不是...」的判断必须带 kind/表名，禁 `WHERE account_id=%s` 式跨表猜。
"""
from __future__ import annotations

import json
import logging

from src.data_platform.db import get_conn
from src.data_platform.jsonb import dumps_jsonb
from src.quant_common.markets import DOMAIN_DATA, DOMAIN_TRADING

logger = logging.getLogger("data_platform.config_store")

KIND_DATA = DOMAIN_DATA          # 数据源（拉取侧）
KIND_TRADING = DOMAIN_TRADING    # 交易账号（下单/行情侧）
KINDS = (KIND_DATA, KIND_TRADING)
LABEL = {KIND_DATA: "数据源", KIND_TRADING: "交易账号"}

# 写入白名单列序（唯一真源：`_write_cols` 按 values 的键取子集，INSERT/UPDATE 共用）。
# 数据源域**无** exchanges/account_key——合表两列随交易侧迁走（83a 表结构立法）。
_WRITE_COLS = {
    KIND_DATA: ("name", "provider", "market", "credentials_encrypted", "params",
                "capabilities", "enabled"),
    KIND_TRADING: ("name", "provider", "market", "exchanges", "account_key",
                   "credentials_encrypted", "params", "capabilities", "enabled"),
}

# 读侧列（顺序与 row_dict 解包一致；两族差 exchanges/account_key 两列）
_READ_COLS = {
    KIND_DATA: ("id, name, provider, market, credentials_encrypted IS NOT NULL, "
                "params, capabilities, position, enabled, updated_at"),
    KIND_TRADING: ("id, name, provider, market, exchanges, credentials_encrypted IS NOT NULL, "
                   "params, capabilities, position, enabled, updated_at, account_key"),
}


def _tbl(kind: str) -> str:
    """域 → 表名（83a 立法：域=表，无第二字面量）。未知域=编程错误，硬失败（防拼接越界）。"""
    if kind not in KINDS:
        raise ValueError(f"未知配置域 {kind!r}（仅 {KINDS}）")
    return kind


def is_unique_violation(e: Exception) -> bool:
    """psycopg3 唯一约束冲突（SQLSTATE 23505）——account_key UNIQUE(provider,account_key) 判重。"""
    return getattr(e, "sqlstate", None) == "23505"


def is_fk_violation(e: Exception) -> bool:
    """psycopg3 外键约束冲突（SQLSTATE 23503）——delete 守卫兜底。"""
    return getattr(e, "sqlstate", None) == "23503"


# --- 读 ---

def row_dict(r, kind: str, with_code_caps: bool = True) -> dict:
    """DB 行 → API 形状（params=jsonb 读侧已是 dict；附 code_capabilities=能力真源）。

    两族列集不同（交易族多 exchanges/account_key）——按 kind 取值，另一族键给 None
    （前端表格/弹窗按 kind 决定是否渲染，形状统一免分叉）。
    """
    provider = r[2]
    if kind == KIND_TRADING:
        d = {"id": r[0], "name": r[1], "provider": provider, "market": r[3],
             "exchanges": list(r[4]) if r[4] else None,
             "has_credentials": bool(r[5]), "params": r[6],
             "capabilities": list(r[7]), "position": r[8], "enabled": r[9],
             "updated_at": str(r[10]) if r[10] else None,
             "account_key": r[11]}
    else:
        d = {"id": r[0], "name": r[1], "provider": provider, "market": r[3],
             "exchanges": None, "has_credentials": bool(r[4]), "params": r[5],
             "capabilities": list(r[6]), "position": r[7], "enabled": r[8],
             "updated_at": str(r[9]) if r[9] else None, "account_key": None}
    if with_code_caps:
        from src.data_platform.capabilities import provider_capabilities
        d["code_capabilities"] = sorted(provider_capabilities(provider))
    return d


def list_rows(kind: str, cap: str | None = None) -> list:
    """本域行原始元组列表（cap=GIN 包含式过滤；值域校验在路由层做，避免静默空表）。

    批 86-B：**交易域过滤虚拟账户**（`is_virtual = true` 的行不出列表）。
    虚拟账户（纸上交易用）不是用户可管理的账号——它出现在「建任务绑账号」下拉里，
    管理员可能给一个**实盘任务**选上它 ⇒ 该实盘任务的风控预算变成空虚拟账户 ⇒
    **风控形同关闭**。⇒ 从源头（列表）就不可见，比在前端过滤更可靠
    （前端过滤只挡 UI，直连 API 仍可读；且后端 `create_live_task` 也须拒绝，见 trading.py）。
    `data_source` 表无该列，故按 kind 判定。
    """
    sql = f"SELECT {_READ_COLS[kind]} FROM {_tbl(kind)}"
    args: tuple = ()
    conds: list[str] = []
    if cap:
        conds.append("capabilities @> ARRAY[%s]::text[]")
        args = (cap,)
    if kind == KIND_TRADING:
        conds.append("is_virtual = false")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY position, id"
    with get_conn() as conn:
        return conn.execute(sql, args).fetchall()


def get_conn_row(kind: str, iid: int) -> tuple | None:
    """本域单行（provider, credentials_encrypted, params, capabilities）——连接测试用。"""
    with get_conn() as conn:
        cur = conn.execute(
            f"SELECT provider, credentials_encrypted, params, capabilities "
            f"FROM {_tbl(kind)} WHERE id=%s", (iid,))
        return cur.fetchone()


def row_exists(kind: str, iid: int) -> bool:
    """本域是否存在该 id 行（改前存在性检查）。"""
    with get_conn() as conn:
        cur = conn.execute(f"SELECT id FROM {_tbl(kind)} WHERE id=%s", (iid,))
        return cur.fetchone() is not None


def all_ids(kind: str) -> set[int]:
    """本表全部 id（拖拽全量校验用——防并发丢行/幽灵 id）。"""
    with get_conn() as conn:
        cur = conn.execute(f"SELECT id FROM {_tbl(kind)}")
        return {r[0] for r in cur.fetchall()}


def trading_accounts_with_flags() -> list[tuple]:
    """批 171q：交易账号真源 [(id, name, provider, enabled, is_virtual)]。

    谓词与**交易域等价**（批 86-B 立法：虚拟账户 is_virtual=true 不进交易域列表，
    见本文件 list_rows 注释）——紧急处置页据此判定可处置账号，保证与「建任务绑账号」
    下拉、交易 API 看到的账号集合同一真源。调用方按 is_virtual 分轨（虚拟=纸交易，
    不涉真实资金，处置页不展示）。"""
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


def has_live_task(account_id: int) -> bool:
    """该 id 是否被 live_task 引用（**仅交易族可调**：live_task.account_id → trading_account.id）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT id FROM live_task WHERE account_code=%s LIMIT 1", (account_id,))
        return cur.fetchone() is not None


def load_provider_params(provider: str) -> tuple[str, dict] | None:
    """读数据源 provider 的配置行（enabled 优先，表内 position 序）→ (code, params dict)；无=None。

    批 83a：原 external_interface「数据域谓词」选行 → `data_source` 表直读（表本身即数据域）。
    限流四层（rate_limits/熔断/pacer）经此读写（终裁三消费方①）；0192 起数据源身份=code。
    """
    with get_conn() as conn:
        cur = conn.execute(
            f"SELECT code, params FROM {_tbl(KIND_DATA)} WHERE provider=%s "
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


# --- 写 ---

def _write_cols(kind: str, values: dict) -> list[str]:
    """写入列 = 白名单列序 ∩ values 键（省略的列不写——credentials 省略=不改，三段语义）。"""
    return [c for c in _WRITE_COLS[kind] if c in values]


def _ph(col: str) -> str:
    """**UPDATE SET** 占位符：`col=%s`（params 需 jsonb 转型）。"""
    return f"{col}=%s::jsonb" if col == "params" else f"{col}=%s"


def _val_ph(col: str) -> str:
    """**INSERT VALUES** 占位符：**裸占位符**（params 需 jsonb 转型）。

    与 `_ph` 必须分开：`_ph` 返回 `col=%s`（SET 语法），塞进 VALUES 会生成
    `VALUES (name=%s, ...)` → PG 报 `column "name" does not exist ... cannot be
    referenced from this part of the query`（批 83a 复审 P0——下沉时误复用 `_ph`）。
    列表内带列名只是语法错误、不是注入面，但两处共用同一函数=必然复发，故拆开。
    """
    return "%s::jsonb" if col == "params" else "%s"


def _param_jsonb(v):
    """`params` 值**唯一出口**——入参契约 = **dict**，序列化是本模块的存储细节。

    2026-09-30 顺手裁定「契约统一」（复审清单 §七 顺带发现：原单模块内两套相反契约——
    `save_provider_params` 收 dict 内部 dumps，`insert_row`/`update_row` 却收「已序列化
    JSON 字符串」、把序列化下放给 `mgmt.py`）。统一方向 = **dict 入参 + 内部 dumps**，理由：

    ① **读写对称**：读路径 `load_provider_params` 已 `json.loads` 返 dict，写路径同型
       → `config_store` 的 params 契约进出同型，值可盲传不透传序列化形态；
    ② **消灭白跑一趟**：路由侧 `_normalize_params` 刚把 str 归一成 dict，紧接着
       `json.dumps` 又变回 str——同一份数据在层间 parse→dump 一轮纯消耗；
    ③ **知识归属**：`%s::jsonb` 转型占位符（`_ph`/`_val_ph`）已在本模块，「params 是
       jsonb」这件事本模块已知，序列化不该外泄给调用方（存储细节随列走）。

    **唯一入口守卫（`str` / 非 dict 一律响亮拒绝）**——本契约最危险的失败模式是**静默**的：
    `json.dumps(json.dumps(x))` **不报错**，只会把对象降级存成 JSON **字符串**（库里
    `"{\\"a\\":1}"` 而非 `{"a":1}`）；下游 `params->>'k'` 取不到值而写入端全绿，
    报错点离病根很远。宁可在此抛。

    **守卫面 = dict-only**，与另两层表达**同一条律**：HTTP 边界 `mgmt._normalize_params`
    （合法 JSON 但非对象 → 400）与存储层 CHECK（迁移 0120 `ck_<tbl>_params_object`：
    `jsonb_typeof(params)='object'`）。两层缺一不可——应用层报错近，存储层覆盖**所有**写者
    （未来新代码 / 手工 SQL / 运维脚本 / 一次性数据搬运都绕过本函数）。
    `None` → SQL NULL（显式清空 params），与「键缺席=不改」的三段语义互补。

    **序列化落 `quant_common.jsonb` 单出口**（2026-09-30 全仓收口 jsonb 写路径）：
    本函数只保留「params 专属的 dict-only 判据与错误消息」，真正的 `json.dumps` 实现
    全仓唯一（`dumps_jsonb`）。本仓另有驱动级包装 `jsonb()` 供「直接绑参」的写点使用
    ——两者**线表示不同（文本经 `%s::jsonb` / 驱动 `Jsonb` 参数）、契约律相同**
    （对象进、单出口序列化、`str` 拒收）。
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


def _row_values(cols: list[str], values: dict) -> tuple:
    """按列序取参数元组——`params` 列过 `_param_jsonb` 单出口，其余原样。"""
    return tuple(_param_jsonb(values[c]) if c == "params" else values[c] for c in cols)


def insert_row(kind: str, values: dict) -> int:
    """新增本域行，position=**本表** max+1（单表单序列），返回新 id。

    两表 id 各自独立序列；position 亦各表独立（原「全局单序列」随拆表退役）。
    异常显式 rollback（沿用路由层原语义：失败不留半事务）。

    **入参契约**（2026-09-30 裁定统一）：`values["params"]` 传 **dict**——本模块内部
    序列化（`_param_jsonb`），**已序列化字符串会响亮拒绝**（防双重编码静默损坏）；
    `capabilities` 传 list（PG 原生数组），`exchanges` 传 list 或 None。
    """
    tbl = _tbl(kind)
    cols = _write_cols(kind, values)
    sql = (f"INSERT INTO {tbl} ({', '.join(cols)}, position) "
           f"VALUES ({', '.join(_val_ph(c) for c in cols)}, "
           f"(SELECT coalesce(max(position),-1)+1 FROM {tbl})) RETURNING id")
    with get_conn() as conn:
        try:
            cur = conn.execute(sql, _row_values(cols, values))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return cur.fetchone()[0]


def update_row(kind: str, iid: int, values: dict) -> None:
    """改本域行（仅写 values 提供的列；credentials_encrypted 缺席=不改）。

    入参契约同 `insert_row`（`params` 传 **dict**，内部序列化；字符串响亮拒绝）。
    """
    tbl = _tbl(kind)
    cols = _write_cols(kind, values)
    sets = ", ".join(_ph(c) for c in cols)
    with get_conn() as conn:
        try:
            conn.execute(f"UPDATE {tbl} SET {sets}, updated_at=now() WHERE id=%s",
                         _row_values(cols, values) + (iid,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def delete_row(kind: str, iid: int) -> None:
    """删本域行（是否存在由调用方先查；FK 冲突由调用方映射错误码）。"""
    with get_conn() as conn:
        try:
            conn.execute(f"DELETE FROM {_tbl(kind)} WHERE id=%s", (iid,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def set_positions(kind: str, ids: list[int]) -> None:
    """按提交序重编号 position=0..n-1（单表内）。"""
    tbl = _tbl(kind)
    with get_conn() as conn:
        try:
            for pos, rid in enumerate(ids):
                conn.execute(f"UPDATE {tbl} SET position=%s, updated_at=now() WHERE id=%s", (pos, rid))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def save_provider_params(code: str, params: dict) -> None:
    """数据源行 params 整体写回（读-改-写；身份=code）。双盲补审修正：有 last-writer-wins 窗口
    （两 admin 并发、或 cb 与 rate_limits 两端点并发丢一边修改）——admin 低频可接受，
    根治需 SELECT FOR UPDATE 同事务。

    入参契约与 `insert_row`/`update_row` 一致（dict，`_param_jsonb` 单出口）——本函数原就是
    dict 口径，2026-09-30 契约统一是让另两个函数向它看齐，非反向。
    """
    with get_conn() as conn:
        try:
            conn.execute(f"UPDATE {_tbl(KIND_DATA)} SET params=%s::jsonb, updated_at=now() "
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
