"""权限解析（批11C 下沉自 web_api/auth.py——服务层合法消费,IM 身份链同源）。

批33a（2026-09-17）：权限单源化——user 维退役（用户裁定：权限完全追随组；生产
permission 表 user 行复核=0；迁移 0082 CHECK 锁值域仅 role）。
D35 P0-0：字面量唯一真源 = role_permission_seed.json；全站严格模式，权限表/账号读失败
一律 fail-closed 503 FAIL_CLOSED，移除静态字典回退；身份解析链由 permissions_for_user_id 收口。
web_api/auth.py re-export 保持全部既有引用路径不变（函数内 import 每次解析,patch 兼容）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from src.quant_common.errors import ApiErrorBase

_logger = logging.getLogger("data_platform.perms")


# 批33b + D35 P0-0：唯一字面量真源 = role_permission_seed.json（经 perm_registry 单向加载）
from src.data_platform.perm_registry import API_PERM_KEYS as _API_KEYS  # noqa: E402
from src.data_platform.perm_registry import MARKET_OP_KEYS as _MKT_KEYS  # noqa: E402
from src.data_platform.perm_registry import _SEED_ADMIN_FLOOR, _SEED_LOCKED_KEYS, _SEED_ROLES  # noqa: E402

PERMISSIONS = {role: set(keys) for role, keys in _SEED_ROLES.items()}
PERMISSIONS["admin"] = set(_API_KEYS)   # admin=全键派生，不在 seed 重列

_PERM_CACHE: dict = {"at": 0.0, "roles": None}
_PERM_TTL = 60.0

LOCKED_PERM_KEYS = set(_SEED_LOCKED_KEYS)
ADMIN_ROLE_FLOOR = set(_SEED_ADMIN_FLOOR)


@dataclass(frozen=True)
class UserAuthContext:
    """验签后的唯一身份/角色/权限上下文（D35 L0 §2）。"""
    user_id: str
    username: str
    role: str
    enabled: bool
    deleted_at: object
    perms: set
    sources: dict


def permissions_for_user_id(user_id: str) -> UserAuthContext:
    """身份/角色解析链中 int(users.id) ↔ str(user_id) 的唯一转换处；读失败 fail-closed。

    层1 抛层0 ApiErrorBase，由层4 @app.exception_handler(ApiErrorBase) 统一转 HTTP 响应。
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError) as e:
        raise ApiErrorBase(401, "ACCOUNT_UNAVAILABLE", "账号身份无效") from e
    try:
        from src.data_platform.db import get_conn as _gc
        with _gc() as conn:
            row = conn.execute(
                "SELECT username, role, enabled, deleted_at FROM users WHERE id=%s", (uid,)
            ).fetchone()
    except Exception as e:
        _logger.error("users 表读取失败（认证依赖不可用，401 AUTH_UNAVAILABLE）: %s", e)
        raise ApiErrorBase(401, "AUTH_UNAVAILABLE", f"账号状态校验失败：{e}") from e
    if not row or not row[2] or row[3]:
        raise ApiErrorBase(401, "ACCOUNT_UNAVAILABLE", "账号已禁用或注销")
    username, role, enabled, deleted_at = row[0], row[1], row[2], row[3]
    perms, sources = load_effective_permissions(username, role)
    return UserAuthContext(user_id, username, role, enabled, deleted_at, perms, sources)

# 批15：市场操作权限（market_op 维）——市场键与实盘分项开关同键（risk._market_of 返回集）。
# 批33b：字面量层迁 perm_registry（本常量改派生 re-export——全部既有引用零改动，盲审 P1-5/P2-7 单源延续）。
_MARKET_OP_KEYS = _MKT_KEYS


def market_op_allowed(username: str, role: str, market: str) -> bool:
    """批15 market_op 维：role 行(effect)；无行 False。

    批33a：user 层退役——单层 role 判定（username 参数保留=调用方签名兼容，不再参与查询）。

    全链 fail-closed（2026-09-11 用户裁定）：
    - 无行=False——组未配置即拒（新市场键漏配=默认锁死；自定义新组零行=天然零权限）
    - 同 (role,market) allow+deny 双行并存时 deny 优先（对齐 api 维 deny 语义）
    读库失败=False（对齐 check_order 链上件：熔断态/快照/开关均 fail-closed）
    - 不做缓存：直读 PG——invalidate_perm_cache 是进程内的，永远到不了 strategy_runner
      子进程（check_order 调用方），缓存=权限收紧对运行中任务永不生效的 fail-open 面
      （盲审 A-P1-4/B-P1-5 同判）；下单=信号级低频（max_trades_per_day 默认 20），直读可忽略。
    """
    from src.data_platform.db import get_conn as _gc
    try:
        with _gc() as conn:
            cur = conn.execute(
                "SELECT effect FROM permission "
                "WHERE dimension='market_op' AND resource=%s "
                "AND subject_type='role' AND subject_id=%s",
                (market, role))
            rows = cur.fetchall()
    except Exception as e:
        _logger.warning("market_op 表读取失败（fail-closed 拒）: %s", e)
        return False

    effs = {eff for (eff,) in rows}
    if "deny" in effs:
        return False
    return "allow" in effs


def account_allows(account_id: int, symbol: str) -> bool:
    """D1：account 级品种权限（三维 category/exchange/board + ST 子布尔 + 可转债权限）。

    判定顺序 category → exchange → board →（board=main 且 is_st）ST → convertible。
    perp 分项 gate（market_op，role 级）不在此函数——check_order 单独查（现有链）。
    方向无关（SELL 豁免由 ③时点调用方 check_order 只对 BUY 调用本函数实现）。

    全链 fail-closed：account 无权限行 / 标的无档 / board 无档 / 读库失败 → False（宁拒勿错）。
    board↔exchange 一致性：board=star 必 SHSE、chinext 必 SZSE、bse 必 BSE（矛盾数据 fail-closed）。
    批 117：ST 判定切 st_list 官方快照——表空（冷启动）=fail-open 例外；表非空标的无档 /
    读库失败 = fail-closed 拒（原 namechange 派生「无档=非 ST」fail-open 已退役）。
    """
    from src.data_platform.db import get_conn as _gc
    from src.data_platform.security_master import SMClient

    try:
        attr = SMClient().get(symbol)
    except Exception as e:
        _logger.warning("security_master 读取失败（fail-closed 拒）: %s", e)
        return False
    if attr is None:
        return False                       # 标的无档 → fail-closed（SM 未回填 ≠ 可交易）
    from src.data_platform.iface_store import resolve_login_key
    _lk = resolve_login_key(account_id)
    try:
        with _gc() as conn:
            cur = conn.execute(
                "SELECT allowed_categories, allowed_exchanges, allowed_boards, "
                "is_st_allowed, convertible_allowed "
                "FROM account_permission WHERE login_key=%s", (_lk,))
            row = cur.fetchone()
    except Exception as e:
        _logger.warning("account_permission 读取失败（fail-closed 拒）: %s", e)
        return False
    if row is None:
        return False                       # account 无权限行 → fail-closed（新组零权限起步同哲学）

    cats, exchs, boards, is_st_ok, conv_ok = row

    # 1. category（全品种）
    if attr.category not in (cats or []):
        return False
    # 2. exchange + board（仅 stock；etf/fund/reits/convertible/perp 跳过）
    if attr.category == "stock":
        if attr.exchange not in (exchs or []):
            return False
        board = attr.board
        if board is None:
            return False                   # board 无档 → fail-closed
        if board not in (boards or []):
            return False
        # board↔exchange 一致性（矛盾数据 fail-closed）
        if (board == "star" and attr.exchange != "XSHG") or \
           (board == "chinext" and attr.exchange != "XSHE") or \
           (board == "bse" and attr.exchange != "BJSE"):
            return False
        # 3. ST 子布尔（仅 board=main）。批 117 起真源=st_list 官方名单快照：
        #    ⚠ 语义（prod 2026-10-10 首部署实证修正）：stock_st 是 **ST-only 单态名单**
        #    （当日全市场 ST 股 ~200 行，非 ST 股不在档是**正常态**，不是数据漂移）——
        #    原初版把「不在档」当 fail-closed 拒 ⇒ 表非空瞬间 5000+ 非 ST 股全拒 ⇒
        #    live-task 78/CONFIG、部署 dwell 判死自动回滚（管道安全网首次实战成功）。
        #    现语义：在档=ST（按 account is_st_allowed 判）；不在档=**非 ST 放行**；
        #    表空/表缺=冷启动 fail-open（同放行）；读库失败仍 fail-closed 拒（不变量）。
        if board == "main":
            try:
                # account_allows 收 vt_symbol（600000.SHSE——SM 主档键、三调用方全 vt），
                # st_list.ts_code 是 tushare 形态（600000.SH）⇒ 读侧须归一
                # （对偶 schema.vt_to_ts，与 pool_data/stock_detail 既有惯例一致）。
                from src.data_platform.schema import vt_to_ts
                ts = vt_to_ts(symbol)
                with _gc() as conn:
                    cur = conn.execute(
                        "SELECT to_regclass('st_list')")   # 表未建（迁移未跑）=冷启动态
                    if cur.fetchone()[0] is None:
                        _logger.warning("st_list 表不存在（冷启动 fail-open，非 ST 处理）")
                    else:
                        cur = conn.execute(
                            "SELECT 1 FROM st_list WHERE ts_code=%s "
                            "ORDER BY trade_date DESC LIMIT 1", (ts,))
                        if cur.fetchone() is not None and not is_st_ok:
                            return False       # 官方 ST 名单在档=ST，账户不许 ST ⇒ 拒
                        # 不在档=非 ST（单态名单语义）⇒ 放行，继续后续判定
            except Exception as e:
                _logger.warning("st_list 读取失败（fail-closed 拒）: %s", e)
                return False
    # 4. convertible 权限（10 万+2 年）
    if attr.category == "convertible" and not conv_ok:
        return False
    return True


def load_role_permissions() -> dict:
    """角色→权限集（api 维）。读失败 fail-closed 503；表空=seed 基线、表有行以表为准。"""
    import time as _t
    now = _t.time()
    if _PERM_CACHE["roles"] is not None and now - _PERM_CACHE["at"] < _PERM_TTL:
        return _PERM_CACHE["roles"]
    try:
        from src.data_platform.db import get_conn as _gc
        with _gc() as conn:
            cur = conn.execute(
                "SELECT subject_id, resource, effect FROM permission "
                "WHERE subject_type='role' AND dimension='api'")
            roles: dict = {}
            for sid, res, eff in cur.fetchall():
                # W4 修沉疴：原 `grants, denies = setdefault(...)` 解包的是 dict 的键
                # （'allow'/'deny' 字符串）非值——表有行即 AttributeError 静默回退字典，
                # 管理页保存过的权限从未生效（产线表恒空所以从未暴露;W4 基线测试首触发）
                gd = roles.setdefault(sid, {"allow": set(), "deny": set()})
                (gd["deny"] if eff == "deny" else gd["allow"]).add(res)
        merged = {}
        for role, base in PERMISSIONS.items():
            tab = roles.get(role, {})
            # 终审 P1-4 修正：表有该 role 的 allow 行 → 全量以表为准（撤权/全量重写生效）；
            # 表无行（未管理过的角色）→ 字典兜底。deny 行始终从结果里减（10 §1 deny 优先）。
            # W4 修沉疴②：无表行的角色 tab={} → tab["allow"] KeyError 同被空表掩盖
            tab_allow = tab.get("allow") or set()
            allow = (tab_allow if tab_allow else base) - tab.get("deny", set())
            merged[role] = allow
        for role, gd in roles.items():
            if role not in PERMISSIONS:
                merged[role] = gd["allow"] - gd["deny"]
        _PERM_CACHE.update(at=now, roles=merged)
        return merged
    except Exception as e:
        _logger.error("permission 表读取失败（fail-closed，503 FAIL_CLOSED）: %s", e)
        raise ApiErrorBase(503, "FAIL_CLOSED", f"权限表读取失败：{e}") from e


def invalidate_perm_cache() -> None:
    """权限变更后即刻生效（10 §3：指纹重编译）。全局清（W4 保持现语义——单 worker
    写后即生效,勿改按键清留 role 脏键,盲审 B-P1）。"""
    _PERM_CACHE.update(at=0.0, roles=None)


def load_nav_map(username: str, role: str) -> dict:
    """W5：nav 维映射（resource=菜单id → hidden|readonly|readwrite）。

    批33a：user 覆盖层退役——纯 role 判定（username 参数保留=签名兼容）。
    批39 B-P2-3：nav 维幽灵行剥离（菜单改名/删除后 permission 表残留行——不滤则回显即
    回传，BAD_RESOURCE 卡死该组 nav 保存；读侧白名单=注册表 NAV 条目 id 集）。
    无配置={}（=readwrite 缺省，前端现行为）。
    """
    try:
        from src.data_platform.db import get_conn as _gc
        from src.data_platform.perm_registry import NAV_ITEMS_BASE
        with _gc() as conn:
            rows = conn.execute(
                "SELECT resource, effect FROM permission "
                "WHERE dimension='nav' AND subject_type='role' AND subject_id=%s", (role,)).fetchall()
        known = {e["id"] for e in NAV_ITEMS_BASE}
        out = {}
        for res, eff in rows:
            if res not in known:
                _logger.warning("nav 维幽灵行忽略（resource=%s 不在注册表——菜单改名/删除残留）", res)
                continue
            out[res] = eff
        return out
    except Exception as e:
        _logger.error("permission nav 维读取失败（fail-closed，503 FAIL_CLOSED）: %s", e)
        raise ApiErrorBase(503, "FAIL_CLOSED", f"权限 nav 维读取失败：{e}") from e


def load_effective_permissions(username: str, role: str) -> tuple[set, dict]:
    """W4 C 阶段（批33a 单源化）：用户有效权限 = 角色 base（user 维退役——用户裁定权限
    完全追随组，新组合=建新组）。

    返回 (perms, sources)：sources 供玻璃盒标注来源（api 维）——签名与返回形状保持
    （调用方/5 测试文件 patch 零改动）：批33a 后恒 {"<perm>": "role-base"} +
    {"__denied__": []}（user 维不存在，键保留=前端玻璃盒零逻辑改动）。
    """
    roles = load_role_permissions()
    base = set(roles.get(role, set()))
    sources = {p: "role-base" for p in base}
    sources["__denied__"] = []
    return base, sources
