"""平台化管理路由：限流参数（/api/datasource/*）/ 任务 / 账号权限 / 标的规格。

接口中心三表（数据源 / 行情接口 / 交易接口）的 CRUD 在 `routes/interfaces_api.py`。
注意 `/api/datasource/*`（单数）是限流/能力矩阵族，与 `/api/data-sources` 不同。
"""

import json
import logging

from fastapi import APIRouter, Body, Depends, HTTPException

from src.data_platform import config_store

from ..auth import audit_log, require_perm
from ..errors import ApiError
from ..models import AccountPermissionReq, RateLimitOverrideReq

logger = logging.getLogger("web_api")

router = APIRouter(tags=["mgmt"])


def _ds_cls(provider: str):
    """provider → 已注册 DataSource 类（未注册 404）。"""
    from src.data_platform.data_source import _REGISTRY
    cls = _REGISTRY.get(provider)
    if not cls:
        raise ApiError(404, "DS_NOT_REGISTERED", f"provider {provider} 未注册（需实现 DataSource 子类）")
    return cls


def _load_ds_params(provider: str) -> tuple[str, dict]:
    """读 provider 数据源配置行 → (code, params dict)；无配置 404（限流四层三消费方①）。

    批 83a：读表下沉 config_store（层 1）——本函数只做「无行 → 404」的错误码映射。
    0192 起数据源身份=code（ds-*）。
    """
    r = config_store.load_provider_params(provider)
    if r is None:
        raise ApiError(404, "DS_NOT_FOUND", f"数据源 {provider} 无配置")
    return r


def _save_ds_params(code: str, params: dict) -> None:
    """params 整体写回（读-改-写）——写路径下沉 config_store（按 code）。"""
    config_store.save_provider_params(code, params)


@router.get("/api/datasource/capabilities")
def get_capabilities(payload: dict = Depends(require_perm("read"))):
    """各数据源 adapter 的能力矩阵（24 号供给矩阵数据源：provider → 支持的 sync_id 列表）。"""
    from src.data_platform.adapters.base import _ADAPTERS
    return {"providers": {
        provider: sorted(cls.capabilities)
        for provider, cls in _ADAPTERS.items()
    }}


@router.get("/api/datasource/{provider}/rate-limits")
def get_rate_limits(provider: str,
                    payload: dict = Depends(require_perm("read"))):
    """限速覆写 + 熔断参数（24 号限速抽象聚合：去积分档，限速=类默认 + DB 覆写两级）。"""
    cls = _ds_cls(provider)
    _, params = _load_ds_params(provider)
    overrides = params.get("rate_limits") or {}
    ds = cls(params=json.dumps(params))
    apis = []
    for name in sorted(set(cls.DEFAULT_RATE_LIMITS) | set(overrides)):
        apis.append({
            "api": name,
            "default": float(cls.DEFAULT_RATE_LIMITS.get(name, 0.0)),   # 类默认
            "override": overrides.get(name),                            # DB 覆写（None=未覆写）
            "effective": ds.get_rate_limit(name),                       # 当前生效值
        })
    return {
        "provider": provider,
        "apis": apis,
        "circuit_breaker": {
            "fail_threshold": ds.get_param_float(
                "circuit_breaker", "fail_threshold", default=5.0, lo=1.0, hi=1000.0),
            "reset_timeout": ds.get_param_float(
                "circuit_breaker", "reset_timeout", default=60.0, lo=1.0, hi=86400.0),
        },
    }


@router.post("/api/datasource/{provider}/rate-limit-override")
def set_rate_limit_override(provider: str, req: RateLimitOverrideReq,
                            payload: dict = Depends(require_perm("system_config"))):
    """单 API 限速覆写（L2）或熔断参数写入（params.circuit_breaker）。

    - {"api_name": "stk_mins", "value": 0.25}：覆写；value=null 删除覆写回落预设
    - {"circuit_breaker": {"fail_threshold": 8, "reset_timeout": 120}}：熔断参数（部分更新）
    后端范围校验：value ∈ [0, 86400]；fail_threshold ∈ [1,1000]；reset_timeout ∈ [1,86400]。
    """
    cls = _ds_cls(provider)
    code, params = _load_ds_params(provider)
    if req.circuit_breaker is not None:
        cb_in = req.circuit_breaker or {}
        try:
            ft = int(cb_in["fail_threshold"]) if cb_in.get("fail_threshold") is not None else None
            rt = float(cb_in["reset_timeout"]) if cb_in.get("reset_timeout") is not None else None
        except (TypeError, ValueError):
            raise ApiError(400, "CB_VALUE_INVALID", "熔断参数须为数字")
        if ft is not None and not 1 <= ft <= 1000:
            raise ApiError(400, "CB_VALUE_INVALID", "fail_threshold 须在 [1, 1000]")
        if rt is not None and not 1.0 <= rt <= 86400.0:
            raise ApiError(400, "CB_VALUE_INVALID", "reset_timeout 须在 [1, 86400] 秒")
        cb = dict(params.get("circuit_breaker") or {})
        if ft is not None:
            cb["fail_threshold"] = ft
        if rt is not None:
            cb["reset_timeout"] = rt
        params = {**params, "circuit_breaker": cb}
        _save_ds_params(code, params)
        audit_log(payload["username"], "data_source_cb_update", f"{provider} {cb}")
        return {"ok": True, "circuit_breaker": cb}
    if req.pacer is not None:   # 批 73：provider 总闸（params.pacer.min_interval——0=关/默认）
        if not 0 <= req.pacer <= 30:
            raise ApiError(400, "PACER_VALUE_INVALID", "总闸间隔须在 [0, 30] 秒（等待上限对齐）")
        params = {**params, "pacer": {"min_interval": req.pacer}}
        _save_ds_params(code, params)
        audit_log(payload["username"], "data_source_pacer_update", f"{provider} min_interval={req.pacer}s")
        return {"ok": True, "pacer": {"min_interval": req.pacer}}
    if not req.api_name:
        raise ApiError(400, "OVERRIDE_VALUE_INVALID", "api_name 不能为空")
    overrides = dict(params.get("rate_limits") or {})
    if req.value is None:   # null = 删除覆写（回落预设）
        overrides.pop(req.api_name, None)
        action = "删除覆写"
    else:
        if not 0 <= req.value <= 86400:
            raise ApiError(400, "OVERRIDE_VALUE_INVALID", "覆写值须在 [0, 86400] 秒")
        overrides[req.api_name] = req.value
        action = f"覆写 {req.value}s"
    params = {**params, "rate_limits": overrides}
    _save_ds_params(code, params)
    ds = cls(params=json.dumps(params))
    audit_log(payload["username"], "data_source_rate_override", f"{provider} {req.api_name} {action}")
    return {"ok": True, "api": req.api_name, "value": req.value,
            "effective": ds.get_rate_limit(req.api_name)}


# --- 后台任务管理（PT1 平台化核心） ---


@router.get("/api/tasks")
def list_tasks_api(status: str | None = None, limit: int = 100,
                   payload: dict = Depends(require_perm("read"))):
    from src.task_manager import TASK_STATUSES, list_task_types, list_tasks
    return {"items": list_tasks(status=status, limit=limit),
            "types": list_task_types(), "statuses": list(TASK_STATUSES)}


@router.get("/api/tasks/{task_id}")
def get_task_api(task_id: str,
                 payload: dict = Depends(require_perm("read"))):
    from src.task_manager import get_task
    t = get_task(task_id)
    if not t:
        raise HTTPException(404, "任务不存在")
    return t


@router.post("/api/tasks/{task_id}/terminate")
def terminate_task_api(task_id: str,
                       payload: dict = Depends(require_perm("trade"))):
    from src.task_manager import log_task, terminate_task
    terminate_task(task_id)
    try:
        from src.data_platform.backtest_store import cancel_backtest_run_by_task
        cancel_backtest_run_by_task(task_id)
    except Exception:
        logger.warning("回测 run 终止收口失败（task_id=%s）", task_id, exc_info=True)
    log_task(task_id, "WARN", f"用户 {payload['username']} 终止任务")
    audit_log(payload["username"], "task_terminate", task_id)
    return {"ok": True}


@router.post("/api/tasks/{task_id}/force-delete")
def force_delete_task_api(task_id: str,
                          payload: dict = Depends(require_perm("system_config"))):
    from src.task_manager import force_delete_task
    force_delete_task(task_id)
    audit_log(payload["username"], "task_force_delete", task_id)
    return {"ok": True}


@router.post("/api/tasks/batch-delete")
def batch_delete_tasks_api(body: dict = Body(default_factory=dict),
                           payload: dict = Depends(require_perm("system_config"))):
    """批250/251：按类别/状态/时间段（AND）批量删除（dry_run=true 仅预览，谓词与执行共用）。"""
    from src.task_manager import BatchDeleteError, batch_delete_tasks
    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ApiError(400, "BATCH_DELETE_INVALID", "dry_run 须为布尔值")
    try:
        result = batch_delete_tasks(
            types=body.get("types"), statuses=body.get("statuses"),
            created_from=body.get("created_from"), created_to=body.get("created_to"),
            dry_run=dry_run)
    except BatchDeleteError as e:
        raise ApiError(409 if e.code == "BATCH_DELETE_RUNNING_TASKS" else 400,
                       e.code, str(e)) from e
    if not dry_run:
        audit_log(payload["username"], "task_batch_delete", "tasks",
                  detail=json.dumps(result["criteria"], ensure_ascii=False),
                  new_value=f"deleted={result['deleted']}")
    return result


@router.post("/api/tasks/detect-stuck")
def detect_stuck_api(payload: dict = Depends(require_perm("system_config"))):
    from src.task_manager import detect_stuck
    count = detect_stuck()
    return {"stuck_count": count}


# --- account_permission（D1：account 侧品种权限——权限人工配置，读/写侧） ---

_VALID_CATEGORIES = {"stock", "listed_fund", "convertible", "fund", "reits", "perp"}   # 批 127 Step3：正名单键
_VALID_EXCHANGES = {"XSHG", "XSHE", "BJSE", "XBIN", "XOKX", "SHSE", "SZSE", "BSE", "BINANCE", "OKX"}
_VALID_BOARDS = {"main", "star", "chinext", "bse"}


def _account_perm_row(r) -> dict:
    return {"account_id": r[0], "allowed_categories": list(r[1]), "allowed_exchanges": list(r[2]),
            "allowed_boards": list(r[3]), "is_st_allowed": r[4], "convertible_allowed": r[5]}


@router.get("/api/accounts/{account_id}/permission")
def get_account_permission(account_id: str, payload: dict = Depends(require_perm("read"))):
    """account 权限读（无行 404——权限人工配置，未配置不猜默认）。"""
    r = config_store.get_account_permission(account_id)
    if r is None:
        raise ApiError(404, "ACCOUNT_PERM_NOT_FOUND", f"account {account_id} 未配置权限")
    return _account_perm_row(r)


@router.put("/api/accounts/{account_id}/permission")
def put_account_permission(account_id: str, req: AccountPermissionReq, payload: dict = Depends(require_perm("system_config"))):
    """account 权限写（upsert）。校验：account 存在且为交易账号；值域 ⊆ 注册表（防拼写错）。

    批 83a：存在性判据从「external_interface 交易域行」改为「trading_account 行」
    （表本身即交易域，域谓词退役）。
    """
    bad_cats = set(req.allowed_categories) - _VALID_CATEGORIES
    bad_exch = set(req.allowed_exchanges) - _VALID_EXCHANGES
    bad_brds = set(req.allowed_boards) - _VALID_BOARDS
    if bad_cats or bad_exch or bad_brds:
        raise ApiError(400, "ACCOUNT_PERM_BAD_VALUE",
                       f"非法值：category={sorted(bad_cats)} exchange={sorted(bad_exch)} board={sorted(bad_brds)}")
    from src.data_platform.iface_store import get_td_identity
    if not get_td_identity(account_id):
        raise ApiError(404, "ACCOUNT_NOT_FOUND", f"account {account_id} 不存在或非交易账号")
    config_store.upsert_account_permission(
        account_id, req.allowed_categories, req.allowed_exchanges, req.allowed_boards,
        req.is_st_allowed, req.convertible_allowed)
    audit_log(payload["username"], "account_permission_update", f"account={account_id}")
    return {"account_id": account_id}


# ── 批 172c P2a：规格管理（SQL 在 data_platform/specs.py；本文件零 SQL）────

def _bump() -> None:
    from src.data_platform.routing import bump_config_version
    bump_config_version()


@router.get("/api/specs/instruments/{symbol}")
def get_spec_instrument(symbol: str, payload: dict = Depends(require_perm("read"))):
    from src.data_platform import specs
    row = specs.get_instrument_row(symbol)
    if not row:
        raise ApiError(404, "SPEC_NOT_FOUND", f"security_master 无行 {symbol}")
    return row


@router.patch("/api/specs/instruments/{symbol}")
def patch_spec_instrument(symbol: str, body: dict = Body(...),
                          payload: dict = Depends(require_perm("system_config"))):
    from src.data_platform import specs
    try:
        row = specs.update_instrument(symbol, body or {})
    except KeyError:
        raise ApiError(404, "SPEC_NOT_FOUND", f"security_master 无行 {symbol}")
    except ValueError as e:
        raise ApiError(400, "SPEC_BAD_VALUE", str(e))
    _bump()
    audit_log(payload["username"], "spec_instrument_update", symbol)
    return row


@router.get("/api/specs/band-rules/{exchange}/{board}")
def get_spec_band(exchange: str, board: str, payload: dict = Depends(require_perm("read"))):
    from src.data_platform import specs
    row = specs.get_band_rule(exchange, board)
    if not row:
        raise ApiError(404, "SPEC_NOT_FOUND", f"band_rules 无行 {exchange}/{board}")
    return row


@router.patch("/api/specs/band-rules/{exchange}/{board}")
def patch_spec_band(exchange: str, board: str, body: dict = Body(...),
                    payload: dict = Depends(require_perm("system_config"))):
    from src.data_platform import specs
    try:
        row = specs.update_band_rule(exchange, board, body or {})
    except ValueError as e:
        raise ApiError(400, "SPEC_BAD_VALUE", str(e))
    _bump()
    audit_log(payload["username"], "spec_band_update", f"{exchange}/{board}")
    return row


@router.get("/api/specs/accounts/{account_id}/close-policy")
def get_spec_close_policy(account_id: str, payload: dict = Depends(require_perm("read"))):
    from src.data_platform import specs
    try:
        return specs.get_close_policy(account_id)
    except KeyError:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", f"account {account_id} 不存在")


@router.patch("/api/specs/accounts/{account_id}/close-policy")
def patch_spec_close_policy(account_id: str, body: dict = Body(...),
                            payload: dict = Depends(require_perm("system_config"))):
    from src.data_platform import specs
    try:
        out = specs.update_close_policy(account_id, body or {})
    except KeyError:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", f"account {account_id} 不存在")
    except ValueError as e:
        raise ApiError(400, "SPEC_BAD_VALUE", str(e))
    _bump()
    audit_log(payload["username"], "spec_close_policy_update", f"account={account_id}")
    return out


@router.patch("/api/specs/accounts/{account_id}/impl")
def patch_spec_impl(account_id: str, body: dict = Body(...),
                    payload: dict = Depends(require_perm("system_config"))):
    """双轨开关（legacy/plugin）——审计记录，任务下次启动生效。"""
    from src.data_platform import specs
    try:
        out = specs.update_impl(account_id, str((body or {}).get("impl") or ""))
    except KeyError:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", f"account {account_id} 不存在")
    except ValueError as e:
        raise ApiError(400, "SPEC_BAD_VALUE", str(e))
    _bump()
    audit_log(payload["username"], "spec_impl_update", f"account={account_id} impl={out}")
    return {"account_id": account_id, "impl": out}


@router.patch("/api/specs/accounts/{account_id}/data-license")
def patch_spec_data_license(account_id: str, body: dict = Body(...),
                            payload: dict = Depends(require_perm("system_config"))):
    from src.data_platform import specs
    try:
        out = specs.update_data_license(account_id, str((body or {}).get("data_license") or ""))
    except KeyError:
        raise ApiError(404, "ACCOUNT_NOT_FOUND", f"account {account_id} 不存在")
    _bump()
    audit_log(payload["username"], "spec_data_license_update", f"account={account_id}")
    return {"account_id": account_id, "data_license": out}


