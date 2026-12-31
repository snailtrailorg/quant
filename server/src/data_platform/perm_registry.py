"""批33b + D35 P0-0：权限资源注册表——api 键/角色/锁键/地板字面量真源为同目录
role_permission_seed.json，本模块单向派生；nav 条目/market 键/路由别名仍由本模块声明单源。

收编前的三份平行清单（勘察病根）：auth_routes.NAV_ITEMS 17 / auth_routes.all_keys 14（+
perms.PERMISSIONS admin 集第二份）/ perms._MARKET_OP_KEYS 5（已单源）+前端
ROUTE_TO_NAV 10 别名（MainLayout 硬编码）。本模块成为唯一字面量层，perms.py 单向
import（禁反向——循环 import）；DB 覆盖层 perm_resource 表（迁移 0084）只改显示
四字段（group/order/label/enabled），条目集恒代码单源（阶段二红线：不可增删）。

全站严格模式（D35 P0-0 / 批252）：perm_resource 读失败一律抛
ApiErrorBase(503, "FAIL_CLOSED") 并留痕，禁回退代码底座；失败结果不缓存。
注册表显示缓存与 _PERM_CACHE（鉴权）两套独立互不失效（A-P1-8）。

绑定扫描（A-P0-1）：FastAPI 0.141.1 include_router 懒加载——app.routes 是
_IncludedRouter 占位（实测 0 APIRoute），必须扫 APIRouter 实例（sys.modules 收集）。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from src.quant_common.errors import ApiErrorBase

_logger = logging.getLogger("data_platform.perm_registry")

# ——— 权限字面量唯一真源：role_permission_seed.json（D35 P0-0） ———
_SEED = json.loads(Path(__file__).with_name("role_permission_seed.json").read_text(encoding="utf-8"))
_SEED_ROLES: dict[str, list[str]] = _SEED["roles"]
_SEED_LOCKED_KEYS = tuple(_SEED["locked_keys"])
_SEED_ADMIN_FLOOR = tuple(_SEED["admin_floor"])
assert set(_SEED_LOCKED_KEYS) <= set(_SEED_ADMIN_FLOOR), "seed 锁键须为 admin 地板子集"

# ——— 代码底座（nav / market_op / 路由别名字面量层） ———

# api 权限键 16（顺序=seed 声明序——GET /permissions 保序等价）
# 批 77 增 `live_control`（实盘面：起停实盘任务/策略进程、解冻）——从 `strategy_control` 拆出。
# 起因：`strategy_control` 一键两域（研究面=写策略/因子/回测；实盘面=起 systemd 进程/解冻），
# analyst 持该键即越界（「analyst 只能回测与实盘测试，不执行实盘交易」）。权限矩阵见
# `flow/任务/批77-权限矩阵与实盘面分离.md` §四。
# 批 86-B 增 `paper_trade`（纸上交易面）——**新增的第三个维**：
#   跑**纸上任务**（paper mode：实时数据 + 完整风控 + 不下单）的能力。
#   同时承载批 77 那句「analyst 只能回测和实盘测试」里的「实盘测试」职能（见下）。
# 命名依据（业界规范，非自造词）：`flow/任务/批86B-命名裁决.md`。原拟名 `live_test` 已废
# （`test` 无出处；且「实盘」修饰一个不下单的东西自相矛盾）。
#
# ⚠️ **曾拟增设第二个键 `strategy_pretest`（「策略前测」职能名），落码时撤销**：
#    覆盖性闸门实测证明它是**零消费者的死键**（16 键里唯独它无端点绑定）——
#    正是本仓在录的「声明有·真源无」缺陷家族（批 76/77 同型病第三形态）。
#    按「不留死构件」立法，**职能标注不配拥有独立的 api 键**：键=端点准入，不是职责说明。
#    ⇒ analyst 的「前测职责」由 `paper_trade` 这一个键承载（有端点为证），
#      职责语义写在文档与界面文案里，不写进权限键表。
# ⚠️ **加键必补表行**（批 77 P0）：迁移补 `permission` 表 api 维行；seed 的角色字典
# 供新环境读侧派生，运行期一律以 `permission` 表 role 维为准（读失败 503 FAIL_CLOSED）。
API_PERM_KEYS: list[str] = list(_SEED["api_keys"])   # 顺序=seed 声明序（GET /permissions 保序）

# nav 条目 20（id+分组码+序——批 88 起 routing 退册：页面降为数据管理页 tab，tab 不走路由 ⇒
# nav 维管不到（86-B 同款立法）；group 字段名保留原样：PermMatrix 列 prop="group" 直绑，改名即列空）
NAV_ITEMS_BASE: list[dict] = [
    {"id": "dashboard", "group": "base", "order": 1},
    # 批 87：数据中心迁组（用户 2026-10-03 裁决）——数据获取=研究链第一环（业务面），
    # 不再寄居 ops（系统管理）。独立一级组 `data`（总揽下、策略研究上）；
    # 可见性/路由门/写 API 三层同锚 `data_sync`（方案 A）。DB perm_resource 无 dataops 行 ⇒ 挪组零数据迁移。
    {"id": "dataops", "group": "data", "order": 1},
    {"id": "screener", "group": "research", "order": 1},
    {"id": "pool", "group": "research", "order": 2},
    {"id": "factors", "group": "research", "order": 3},
    {"id": "strategy", "group": "research", "order": 4},
    {"id": "backtest", "group": "research", "order": 5},
    {"id": "analysis", "group": "research", "order": 6},
    # 批 86-B：纸上交易（paper-trade）**独立菜单项**，非实盘任务页的 tab。
    # 理由（设计文档 §2.2.1）：tab 切换不经过路由 ⇒ nav 维管不到 tab 级 ⇒
    # analyst 会陷入「设 hidden 连测试 tab 也进不去 / 保留则菜单名与内容不符」的两难。
    # 独立页后：`live-task` 对 analyst hidden、`paper-trade` readwrite，
    # analyst 的「实盘」组只剩纸上交易一项（达成「一个角色功能集中一组」）。
    {"id": "live-task", "group": "live", "order": 1},
    {"id": "paper-trade", "group": "live", "order": 2},
    {"id": "trading", "group": "live", "order": 3},   # 批86-B：原 order 2，随 paper-trade 入册顺延
    {"id": "risk", "group": "riskgrp", "order": 1},
    {"id": "reconcile", "group": "riskgrp", "order": 2},
    {"id": "risk-rules", "group": "riskgrp", "order": 3},
    # 批 171o：紧急处置页（用户裁定组内末位——低频页不占常驻视线；入口主为顶栏红钮）。
    # 菜单显隐走 halt 键（admin 独占——FE 路由 meta.perm 同键）。
    {"id": "emergency", "group": "riskgrp", "order": 4},
    {"id": "users", "group": "ops", "order": 1},
    {"id": "integrations", "group": "ops", "order": 4},   # 批 88：原 order 3 的 routing 退册（降 tab），order 值不重排仅排序键
    {"id": "observe", "group": "ops", "order": 5},
    {"id": "perm-resources", "group": "ops", "order": 6},   # 批33b 入册；批37 组内序=系统权限前系统设置底
    {"id": "settings", "group": "ops", "order": 7},
]

# 市场操作键 5（原 perms._MARKET_OP_KEYS 字面量迁此——perms 改派生 re-export 保调用方零改动）
MARKET_OP_KEYS: tuple[str, ...] = ("convertible", "listed_fund", "astock", "binance_perp", "okx_perp")   # 批 127 Step3：正名单键（etf 0153 清）

# 路由别名（原 MainLayout ROUTE_TO_NAV 硬编码 10 条实测——批33a 删 permissions 后；
# 批38：8 条死别名已清（见下））
NAV_ALIASES: dict[str, str] = {
    # 批38 死别名清理（快审 A-P2-1：仅参数路由别名活——redirect 类别名在 vue-router 解析后
    # 永不进守卫，删除零影响；活别名=stock（/stock/:symbol）+data-manage（/data-manage/:syncId））
    "data-manage": "dataops",
    "stock": "analysis",
}
# /chat 有路由无菜单不入 nav 维（A-P2-2 豁免注记——菜单本就不列，nav 权限管不到属预期）

_REGISTRY_CACHE: dict = {"at": 0.0, "data": None}
_REGISTRY_TTL = 60.0


def invalidate_registry_cache() -> None:
    """perm_resource 写后即刻生效（与 _PERM_CACHE 互不失效——A-P1-8 两缓存独立）。"""
    _REGISTRY_CACHE.update(at=0.0, data=None)


def load_registry() -> dict:
    """代码底座 ⊕ DB 覆盖层（perm_resource 四字段）。零行=纯底座；读失败 503 FAIL_CLOSED，失败不缓存。

    返回 {api: [key...], nav: [{id,group,order,aliases?,label?,enabled?}...],
    market_op: [key...]}——nav 条目下发 shape：id/group 原名保留（A-P1-3），
    aliases/label/enabled 只增不改；api/market 键序恒底座序（覆盖层不改键集）。
    孤儿覆盖行（代码已删条目的残留）忽略+告警（A-P1-7）。"""
    now = time.time()
    if _REGISTRY_CACHE["data"] is not None and now - _REGISTRY_CACHE["at"] < _REGISTRY_TTL:
        return _REGISTRY_CACHE["data"]
    nav = [dict(e, aliases=[]) for e in NAV_ITEMS_BASE]
    for e in nav:
        e["aliases"] = [a for a, tgt in NAV_ALIASES.items() if tgt == e["id"]]
    registry = {"api": list(API_PERM_KEYS), "nav": nav, "market_op": list(MARKET_OP_KEYS)}
    try:
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT kind, res_id, group_key, sort_order, label_json, enabled "
                "FROM perm_resource").fetchall()
    except Exception as e:
        _logger.error("perm_resource 读失败（fail-closed，503 FAIL_CLOSED）: %s", e)
        raise ApiErrorBase(503, "FAIL_CLOSED", f"权限资源表读取失败：{e}") from e
    nav_by_id = {e["id"]: e for e in registry["nav"]}
    for kind, res_id, group_key, sort_order, label_json, enabled in rows:
        if kind != "nav" or res_id not in nav_by_id:
            if kind == "nav":
                _logger.warning("perm_resource 孤儿覆盖行（代码已删条目）: %s/%s 忽略", kind, res_id)
            continue   # api/market 键集不可覆盖（红线）；未知 id 忽略
        e = nav_by_id[res_id]
        if group_key:
            e["group"] = group_key
        if sort_order is not None:
            e["order"] = sort_order
        if label_json:
            try:
                import json as _json
                e["label"] = _json.loads(label_json) if isinstance(label_json, str) else label_json
            except (ValueError, TypeError):
                pass
        if enabled is not None:
            e["enabled"] = bool(enabled)
    # A-P1-2 修：组序=底座声明序组秩（非字母序——声明序 base→data→research→live→riskgrp→ops，
    # 批 87 data 入列）；未知覆盖组（管理页新造组名）排末尾组内按 order
    _rank = {g: i for i, g in enumerate(dict.fromkeys(e["group"] for e in NAV_ITEMS_BASE))}
    registry["nav"].sort(key=lambda e: (_rank.get(e["group"], 999), e["order"], e["id"]))
    _REGISTRY_CACHE.update(at=now, data=registry)
    return registry


# ——— 绑定扫描（阶段二可读+校验；A-P0-1 router-walk） ———

def scan_perm_bindings(routers: list | None = None) -> list[dict]:
    """扫描全部 APIRouter 的 require_perm 绑定 → [{path, methods, key}]。

    A-P0-1：FastAPI 0.141.1 app.routes 懒 include（_IncludedRouter 占位，实测 0 APIRoute）
    ——必须扫 APIRouter 实例。routers 参数供测试喂临时路由（造未注册键断言违例），
    缺省 sys.modules 收集（实测 14 只 router、175 处绑定[173+本批两端点]、14 键全量提取）。
    _perm_key 挂在 require_perm 返回的 checker 闭包上（web_api/auth.py 消费方约定）。"""
    if routers is None:
        import sys as _sys

        from fastapi import APIRouter as _AR
        try:
            mods = list(_sys.modules.values())   # 并发 import 期理论竞态——A-P2-5 兜
        except RuntimeError:
            mods = []
        routers = []
        seen = set()
        for mod in mods:
            try:
                attrs = vars(mod).values()
            except TypeError:
                continue
            for attr in attrs:
                if isinstance(attr, _AR) and id(attr) not in seen:
                    seen.add(id(attr))
                    routers.append(attr)
    out: list[dict] = []
    for r in routers:
        for route in getattr(r, "routes", []):
            key = _extract_perm_key(getattr(route, "dependant", None))
            if not key:
                continue
            # 批 86-B：多键绑定（`require_perm_any`）**展开成多条记录**，每条 `key` 仍是 str。
            # 为什么不让 key 保持 list：本函数的消费者（`GET /permissions` 的绑定视图、
            # 测试里的 `{x["key"] for x in b}` 集合化、drift 检查）**全都假定 key 是 str**
            # ——返回 list 会直接抛 `TypeError: unhashable type: 'list'`（实测踩到）。
            # 展开是**对外零契约变更**的解法：调用方看到的是「同一 path 有两条绑定」，语义正确。
            keys = key if isinstance(key, list) else [key]
            for k in keys:
                out.append({"path": getattr(route, "path", ""),
                            "methods": sorted(getattr(route, "methods", None) or []),
                            "key": k})
    return out


def _extract_perm_key(dependant) -> str | list[str] | None:
    """递归依赖树找 checker._perm_key（Dependant.call=闭包；Depends 对象在图中不保留）。

    批 86-B：`_perm_key` **可为 list**（`require_perm_any` 牵涉多键时）——
    原实现只认 str，list 会被当作 truthy 直接返回而下游 `not in known` 抛
    `TypeError: unhashable type: 'list'`；drift 检查侧已按 list 展开处理。
    """
    if dependant is None:
        return None
    call = getattr(dependant, "call", None)
    key = getattr(call, "_perm_key", None)
    if key:
        return key
    for sub in getattr(dependant, "dependencies", None) or []:
        found = _extract_perm_key(sub)
        if found:
            return found
    return None


def check_binding_drift(routers: list | None = None) -> list[str]:
    """防漂移闸：绑定键集 ⊆ 注册表 api 键集——违例清单（启动告警+测试断言共用）。

    批 86-B：多键绑定已在 `scan_perm_bindings` 内展开成多条 str 记录，
    故此处无需特判（key 恒为 str）。
    """
    reg = load_registry()
    known = set(reg["api"])
    return [f"{b['path']} → {b['key']}" for b in scan_perm_bindings(routers)
            if b["key"] not in known]
