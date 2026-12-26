"""策略/因子/策略账户路由（从 main.py 提取）。"""

from __future__ import annotations

import json
import logging
import re
import subprocess

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from src.data_platform.config_store import (
    create_strategy_schedule, delete_strategy_schedule, get_strategy_schedule,
    list_strategy_schedules, strategy_exists, strategy_reference_counts, strategy_references,
    update_strategy_schedule,
)
from src.data_platform.db import get_conn
from src.data_platform.factor_store import factor_clone_source, factor_exists, factor_read_only
from src.data_platform.jsonb import jsonb
from src.strategy_framework.execution_policy import normalize_exec_timing, normalize_exec_vwap_min
from src.strategy_framework.execution_rules import effective_execution_rules
from src.strategy_framework.strategy import MAX_FREQS

from ..auth import audit_log, require_perm
from ..errors import ApiError
from ..models import StrategyConfig

logger = logging.getLogger("web_api")

router = APIRouter(tags=["strategy"])


STRATEGY_ID_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{1,63}$")
STRATEGY_TYPES = ("combo", "python")


def _validate_strategy_id(sid: str) -> None:
    if not isinstance(sid, str) or not STRATEGY_ID_RE.fullmatch(sid):
        raise ApiError(400, "STRATEGY_ID_INVALID",
                       "策略标识仅允许 ASCII：小写字母/数字/下划线开头，且只含小写字母/数字/下划线/连字符，长度 2-64")


def _validate_strategy_type(stype: str) -> None:
    if stype not in STRATEGY_TYPES:
        raise ApiError(400, "STRATEGY_TYPE_INVALID", "策略类型仅支持 combo（因子组合）/ python（Python 代码）")


def _validate_factor_id(name: str) -> None:
    from src.strategy_framework.factor import FACTOR_ID_RE
    if not isinstance(name, str) or not FACTOR_ID_RE.fullmatch(name):
        raise ApiError(400, "FACTOR_ID_INVALID",
                       "因子标识仅允许 ASCII：小写字母/下划线开头，且只含小写字母/数字/下划线，长度 2-64")


def _validate_needs_supported(factors: list) -> None:
    """写侧 needs 供给校验（2026-12-01）：不支持的声明在保存时 400，别等启动才 EX_CONFIG。"""
    from src.strategy_framework.factor import FACTOR_INPUTS, get_factor
    for fc in factors or []:
        name = (fc or {}).get("name", "")
        if not name or name.startswith("dsl:"):
            continue
        entry = get_factor(name)
        if not entry:
            continue   # 未知因子由启动期/其它校验兜底
        inp = entry.get("input")
        win = entry.get("window")
        if inp not in FACTOR_INPUTS or not isinstance(win, int) or win <= 0:
            raise ApiError(400, "NEEDS_UNSUPPORTED", f"因子 {name} 缺少合法 input/window")


# --- 策略管理（DB 驱动） ---


def _int_or(v, default: int, lo: int = None, hi: int = None) -> int:
    """批36b-α：int cast 容错+值域钳（非数字回落缺省而非 500）。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    if lo is not None and n < lo:
        return default
    if hi is not None and n > hi:
        return hi
    return n

def _extract_python_factor_ids(code: str) -> list[str]:
    """从 Python 策略代码提取 ctx.get_factor("字面量") 因子标识（保序去重）。"""
    import ast
    names: list[str] = []
    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return names
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get_factor"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx"
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            fn = node.args[0].value
            if fn and fn not in names:
                names.append(fn)
    return names


def _build_factor_ids(factors, python_code: str | None = None) -> str:
    """保存策略时生成因子标识快照（逗号分隔，语言无关）→ 列表直接读取。

    因子标识是全局唯一 ID，不随显示名多语翻译或改名变化。
    因子组合模式的因子来自 factors；Python 模式的因子来自代码 ctx.get_factor 调用。
    """
    idents: list[str] = []
    for f in factors or []:
        if isinstance(f, dict):
            ident = f.get("name") or f.get("identifier") or ""
        elif isinstance(f, str):
            ident = f
        else:
            continue
        if ident and ident not in idents:
            idents.append(ident)
    for ident in _extract_python_factor_ids(python_code or ""):
        if ident not in idents:
            idents.append(ident)
    return ", ".join(idents)


def _validate_python_strategy(code: str, clean_params: dict, drive_freq: str | None = "bar_minute") -> None:
    """Python 策略代码写侧校验：AST 黑名单 + ctx.series/ctx.calc/ctx.get_factor needs 覆盖。"""
    from src.strategy_framework.strategy import _check_ast_blacklist
    _forbidden = _check_ast_blacklist(code or "")
    if _forbidden:
        raise ApiError(400, "CODE_FORBIDDEN", f"策略代码安全校验失败: {_forbidden}")
    from src.strategy_framework.factor import (
        _enforce_calc_needs, _enforce_series_needs, factor_input_need_key, get_factor,
        validate_supplied_needs)
    _needs = (clean_params or {}).get("needs") or {}
    try:
        _enforce_series_needs(code or "", _needs)
        _enforce_calc_needs(code or "", _needs)
        import ast
        tree = ast.parse(code or "")
        factor_names = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get_factor"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx"):
                if not (node.args and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    raise ValueError("FACTOR_NEEDS_MISMATCH: ctx.get_factor 因子名必须是字符串字面量")
                factor_names.append(node.args[0].value)
        req = {}
        for fn in factor_names:
            ent = get_factor(fn)
            if ent is None:
                raise ValueError(f"FACTOR_NEEDS_MISMATCH: 未知因子 {fn}")
            inp = ent.get("input")
            win = int(ent.get("window") or 0)
            need_key = factor_input_need_key(inp, drive_freq)
            if need_key:
                req[need_key] = max(req.get(need_key, 0), win)
            validate_supplied_needs(req)
        for k, v in req.items():
            if int(_needs.get(k, 0)) < v:
                raise ValueError(f"FACTOR_NEEDS_MISMATCH: ctx.get_factor 需 needs.{k}={v}，实际 {_needs.get(k, 0)}")
    except ValueError as e:
        raise ApiError(400, "STRATEGY_NEEDS_MISMATCH", str(e))


def _readonly_strategy_exists(conn, sid: str):
    """返回 (exists, read_only)；用于预置只读拦截。"""
    row = conn.execute("SELECT read_only FROM strategy_config WHERE id=%s", (sid,)).fetchone()
    if row is None:
        return False, False
    return True, bool(row[0])


def _clean_strategy_params(params) -> dict:
    """规整策略 params：needs（策略级数据依赖）走词表+供给校验，非法 400。"""
    from src.strategy_framework.factor import NeedsError, normalize_strategy_needs
    out = dict(params or {}) if isinstance(params, dict) else {}
    out.pop("mode", None)   # 写法模式唯一真源=strategy_config.type（combo/python）
    if "needs" in out:
        try:
            needs = normalize_strategy_needs(out.get("needs"))
        except (NeedsError, ValueError) as e:
            raise ApiError(400, "NEEDS_INVALID", str(e))
        if needs:
            out["needs"] = needs
        else:
            out.pop("needs", None)
    return out


_STRATEGY_FREQS = ("bar_1min", "bar_5min", "bar_15min", "bar_1h", "bar_4h")


def _valid_freqs(freqs) -> list[str]:
    """批232：策略多周期频率白名单统一（bar_1min/5min/15min/1h/4h，最多 5）。"""
    raw = list(freqs or [])
    if len(raw) > MAX_FREQS:
        raise ApiError(400, "TOO_MANY_FREQS", f"多周期频率最多 {MAX_FREQS} 个")
    out: list[str] = []
    for f in raw:
        if not isinstance(f, str):
            continue
        tok = "bar_1min" if f == "bar_minute" else f
        if tok not in _STRATEGY_FREQS:
            raise ApiError(400, "FREQ_INVALID",
                           f"不支持的频率 {f!r}（可选 {', '.join(_STRATEGY_FREQS)}）")
        if tok not in out:
            out.append(tok)
    if len(out) > MAX_FREQS:
        raise ApiError(400, "TOO_MANY_FREQS", f"多周期频率最多 {MAX_FREQS} 个")
    return out


_MAX_AGE_MAX_MS = 7 * 24 * 3600 * 1000


def _validate_strategy_event_sources(factors, trigger_on, stype: str):
    """批232：策略因子槽 source / trigger_on 写侧校验（配置内部一致，接口能力由启动校验）。"""
    from src.quant_common.event_sources import (
        EVENT_SOURCES, STRATEGY_BAR_SOURCES, TICK_SOURCES, is_tick_source, normalize_source,
    )
    from src.strategy_framework.factor import FACTOR_INPUTS, get_factor, validate_dsl_expr
    if stype == "python":
        return list(factors or []), None
    out: list[dict] = []
    sources: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for fc in factors or []:
        if not isinstance(fc, dict):
            raise ApiError(400, "FACTOR_SOURCE_INVALID", "factors 条目必须为对象")
        name = fc.get("name") or fc.get("identifier") or ""
        if not name:
            raise ApiError(400, "FACTOR_SOURCE_INVALID", "factors 条目缺 name")
        if name.startswith("dsl:"):
            finput = "bar"
            fwin = int(validate_dsl_expr(fc.get("expr") or name[4:]))
        else:
            entry = get_factor(name)
            if not entry:
                raise ApiError(400, "FACTOR_SOURCE_INVALID", f"未知因子 {name}")
            finput = entry.get("input") or "bar"
            fwin = int(entry.get("window") or 0)
            if finput not in FACTOR_INPUTS or fwin <= 0:
                raise ApiError(400, "FACTOR_SOURCE_INVALID", f"因子 {name} 契约非法")
        raw_source = fc.get("source")
        if not raw_source:
            raise ApiError(400, "FACTOR_SOURCE_REQUIRED", f"因子槽 {name} 必须指定 source 事件源")
        try:
            source = normalize_source(str(raw_source))
        except ValueError as e:
            raise ApiError(400, "FACTOR_SOURCE_INVALID", f"因子槽 {name}: {e}") from e
        if source not in EVENT_SOURCES:
            raise ApiError(400, "FACTOR_SOURCE_INVALID", f"因子槽 {name}: 非法 source {source}")
        if finput in TICK_SOURCES:
            if source != finput:
                raise ApiError(400, "FACTOR_SOURCE_INVALID",
                               f"tick 因子 {name} 绑定 {finput}，source={source} 不匹配")
        else:
            if source not in STRATEGY_BAR_SOURCES or is_tick_source(source):
                raise ApiError(400, "FACTOR_SOURCE_INVALID",
                               f"bar 因子 {name} 只能绑定 bar 事件源，收到 {source}")
        key = (name, source)
        if key in seen:
            raise ApiError(400, "FACTOR_SOURCE_INVALID", f"因子槽重复：({name}, {source})")
        seen.add(key)
        sources.add(source)
        new_fc = dict(fc)
        new_fc["name"] = name
        new_fc["source"] = source
        if "max_age_ms" in new_fc and new_fc["max_age_ms"] is not None:
            ma = new_fc["max_age_ms"]
            if isinstance(ma, bool) or not isinstance(ma, int) or ma <= 0 or ma > _MAX_AGE_MAX_MS:
                raise ApiError(400, "FACTOR_SOURCE_INVALID",
                               f"因子槽 {name} max_age_ms 必须为正整数且不超过 {_MAX_AGE_MAX_MS}")
        else:
            new_fc.pop("max_age_ms", None)
        out.append(new_fc)
    tval = trigger_on if isinstance(trigger_on, str) else None
    if tval is not None:
        tval = tval.strip() or None
    if len(sources) > 1 and not tval:
        raise ApiError(400, "STRATEGY_TRIGGER_REQUIRED",
                       "多事件源策略必须指定 trigger_on（选择一个事件源或 any）")
    if tval and tval != "any":
        try:
            tval = normalize_source(tval)
        except ValueError as e:
            raise ApiError(400, "STRATEGY_TRIGGER_INVALID", str(e)) from e
        if tval not in sources:
            raise ApiError(400, "STRATEGY_TRIGGER_INVALID",
                           f"trigger_on={tval} 不在策略事件源集合 {sorted(sources)} 中")
    return out, tval


@router.get("/api/strategy")
def list_strategies(payload: dict = Depends(require_perm("read"))):
    """列策略配置（从 DB 读）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT id, name, type, symbol, adapter, enabled, factors, aggregator, risk, params, drive_freq, signal_freq, exec_freq, exec_timing, exec_vwap_min, freqs, subscribes_tick, backtest_verified, factor_ids, last_backtest_run_id, last_backtest_return_pct, last_backtest_at, description, template_key, read_only, derived_from, trigger_on FROM strategy_config ORDER BY read_only DESC, id")
        rows = cur.fetchall()
    refs_map = strategy_reference_counts()
    out = []
    for r in rows:
        fid_text = r[18] or ""
        out.append({
            "id": r[0], "name": r[1], "type": r[2], "symbol": r[3], "adapter": r[4],
            "enabled": r[5], "factors": r[6], "aggregator": r[7], "risk": r[8], "params": r[9],
            "drive_freq": r[10], "signal_freq": r[11], "exec_freq": r[12], "exec_timing": r[13],
            "exec_vwap_min": r[14], "freqs": r[15], "subscribes_tick": r[16], "backtest_verified": r[17],
            "factor_ids": fid_text,
            "last_backtest_run_id": r[19], "last_backtest_return_pct": r[20],
            "last_backtest_at": r[21],
            "description": r[22] or "",
            "template_key": r[23],
            "read_only": bool(r[24]),
            "derived_from": r[25] or "",
            "trigger_on": r[26],
            "refs": refs_map.get(r[0], {"backtest": 0, "paper": 0, "live": 0, "total": 0}),
        })
    return out


@router.delete("/api/strategy/{sid}")
def delete_strategy_api(sid: str, payload: dict = Depends(require_perm("strategy_control"))):
    """删除策略：预置只读不可删；被回测/实盘测试/实盘交易任一引用时拒绝（有引用不删，FACTOR_IN_USE 同精神）。"""
    with get_conn() as conn:
        _exists, _ro = _readonly_strategy_exists(conn, sid)
    if _exists and _ro:
        raise ApiError(403, "STRATEGY_READONLY", "预置策略不可删除，请复制为新策略后修改")
    refs = strategy_references(sid)
    if refs["total"]:
        raise ApiError(409, "STRATEGY_IN_USE",
                       f"策略被引用（回测 {refs['backtest']} / 实盘测试 {refs['paper']} / 实盘交易 {refs['live']}），"
                       "请先删除相关回测或任务再删除策略")
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM strategy_config WHERE id=%s RETURNING id", (sid,))
        if not cur.fetchone():
            raise ApiError(404, "STRATEGY_NOT_FOUND", "策略不存在")
        conn.commit()
    audit_log(payload.get("username", ""), "strategy_delete", sid)
    return {"ok": True}


@router.post("/api/strategy")
def create_strategy(req: StrategyConfig, payload: dict = Depends(require_perm("strategy_control"))):
    """新建策略配置。"""
    _validate_strategy_id(req.id)
    _validate_strategy_type(req.type)
    with get_conn() as conn:
        _exists, _ro = _readonly_strategy_exists(conn, req.id)
    if _exists:
        if _ro:
            raise ApiError(409, "STRATEGY_READONLY", "预置策略 ID 不可覆盖，请换一个策略 ID 或复制为新策略")
        raise ApiError(409, "STRATEGY_ID_EXISTS", f"策略 {req.id} 已存在")
    _validate_needs_supported(req.factors)
    _factors_clean, _trigger_on = _validate_strategy_event_sources(
        req.factors, req.trigger_on, req.type)
    _params_clean = _clean_strategy_params(req.params)
    try:
        _exec_timing = normalize_exec_timing(req.exec_timing)
        _exec_vwap_min = normalize_exec_vwap_min(req.exec_vwap_min)
    except ValueError as e:
        raise ApiError(400, "EXEC_POLICY_INVALID", str(e)) from e
    if req.type == "python":
        _validate_python_strategy((req.params or {}).get("python_code", ""), _params_clean, req.drive_freq)
    with get_conn() as conn:
        try:
            conn.execute(
                "INSERT INTO strategy_config (id, name, description, type, symbol, adapter, enabled, factors, aggregator, risk, params, drive_freq, "
                "signal_freq, exec_freq, exec_timing, exec_vwap_min, freqs, subscribes_tick, trigger_on, factor_ids, derived_from) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (req.id, req.name, (req.description or "")[:2000], req.type, req.symbol, req.adapter, req.enabled,
                 jsonb(_factors_clean), jsonb(req.aggregator), jsonb(req.risk), jsonb(_params_clean),
                 req.drive_freq if req.drive_freq in ("bar_minute", "bar_daily") else "bar_minute",
                 req.signal_freq if req.signal_freq in ("", "bar_daily") else "",
                 req.exec_freq if req.exec_freq in ("", "bar_minute") else "",
                 _exec_timing, _exec_vwap_min,
                 jsonb(_valid_freqs(req.freqs)),
                 bool(req.subscribes_tick),
                 _trigger_on,
                 _build_factor_ids(
                     _factors_clean,
                     (req.params or {}).get("python_code", "")
                     if req.type == "python" else None,
                 ),
                 (req.derived_from or "")[:200] or None))
            conn.commit()
        except Exception as _e:
            if _e.__class__.__name__ in ("UniqueViolation", "IntegrityError"):
                conn.rollback()
                raise ApiError(409, "STRATEGY_ID_EXISTS", f"策略 {req.id} 已存在")
            raise
    audit_log(payload["username"], "create_strategy", req.id, json.dumps({"name": req.name}))
    return {"id": req.id, "status": "created"}


@router.post("/api/strategy/validate-python")
def validate_python_code(code: dict = Body(...), payload: dict = Depends(require_perm("strategy_control"))):
    """校验 Python 策略代码：语法检查 + AST 安全校验（#15）。"""
    from src.strategy_framework.strategy import _check_ast_blacklist
    code_str = code.get("code", "")
    forbidden = _check_ast_blacklist(code_str)
    if forbidden:
        return {"valid": False, "error": forbidden}
    return {"valid": True}

@router.post("/api/strategy/validate-params")
def validate_params_api(body: dict = Body(...),
                        payload: dict = Depends(require_perm("strategy_control"))):
    """校验策略参数定义 + 参数值（parameter_defs 系统）。"""
    from src.strategy_framework.strategy import build_default_params, validate_parameter_defs, validate_params_against_defs
    defs = body.get("parameter_defs", [])
    params = body.get("params", {})
    err = validate_parameter_defs(defs)
    if err:
        return {"valid": False, "error": err}
    err = validate_params_against_defs(params, defs)
    if err:
        return {"valid": False, "error": err}
    return {"valid": True, "defaults": build_default_params(defs)}


@router.post("/api/strategy/{sid}")
def update_strategy(sid: str, req: StrategyConfig, payload: dict = Depends(require_perm("strategy_control"))):
    """更新策略配置。"""
    _validate_strategy_type(req.type)
    with get_conn() as conn:
        _exists, _ro = _readonly_strategy_exists(conn, sid)
    if _exists and _ro:
        raise ApiError(403, "STRATEGY_READONLY", "预置策略不可覆盖，请修改 ID/名称另存为新策略或复制为新策略")
    _validate_needs_supported(req.factors)
    _factors_clean, _trigger_on = _validate_strategy_event_sources(
        req.factors, req.trigger_on, req.type)
    _params_clean = _clean_strategy_params(req.params)
    try:
        _exec_timing = normalize_exec_timing(req.exec_timing)
        _exec_vwap_min = normalize_exec_vwap_min(req.exec_vwap_min)
    except ValueError as e:
        raise ApiError(400, "EXEC_POLICY_INVALID", str(e)) from e
    if req.type == "python":
        _validate_python_strategy(req.params.get("python_code", ""), _params_clean, req.drive_freq)
    with get_conn() as conn:
        cur = conn.execute("SELECT factors, aggregator FROM strategy_config WHERE id=%s", (sid,))
        old = cur.fetchone()
        conn.execute(
            "UPDATE strategy_config SET name=%s, description=%s, type=%s, symbol=%s, adapter=%s, enabled=%s, "
            "factors=%s, aggregator=%s, risk=%s, params=%s, drive_freq=%s, signal_freq=%s, exec_freq=%s, "
            "exec_timing=%s, exec_vwap_min=%s, freqs=%s, subscribes_tick=%s, trigger_on=%s, factor_ids=%s, updated_at=now() WHERE id=%s",
            (req.name, (req.description or "")[:2000], req.type, req.symbol, req.adapter, req.enabled,
             jsonb(_factors_clean), jsonb(req.aggregator), jsonb(req.risk), jsonb(_params_clean),
             req.drive_freq if req.drive_freq in ("bar_minute", "bar_daily") else "bar_minute",
             req.signal_freq if req.signal_freq in ("", "bar_daily") else "",
             req.exec_freq if req.exec_freq in ("", "bar_minute") else "",
             _exec_timing, _exec_vwap_min,
             jsonb(_valid_freqs(req.freqs)),
             bool(req.subscribes_tick),
             _trigger_on,
             _build_factor_ids(
                 _factors_clean,
                 req.params.get("python_code", "") if req.type == "python" else None,
             ), sid))
        conn.commit()
    audit_log(payload["username"], "update_strategy", sid,
              old_value=json.dumps({"factors": old[0], "aggregator": old[1]}) if old else "",
              new_value=json.dumps({"factors": _factors_clean, "aggregator": req.aggregator}))
    return {"id": sid, "status": "updated"}


@router.post("/api/strategy/{sid}/start")
def start_strategy(sid: str, payload: dict = Depends(require_perm("live_control"))):
    """启动策略。未通过回测验证禁止实盘（EXE-003）。策略必须绑定标的或标的池（F-POOL-003）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT backtest_verified, symbol, params FROM strategy_config WHERE id=%s", (sid,))
        row = cur.fetchone()
        if not row:
            raise ApiError(404, "STRATEGY_NOT_FOUND", "策略不存在")
        if not row[0]:
            raise ApiError(403, "STRATEGY_NOT_VERIFIED", "策略未通过回测验证，禁止实盘。请先运行回测。")
        symbol, params_raw = row[1], row[2]
        params = json.loads(params_raw) if isinstance(params_raw, str) else (params_raw or {})
        # F-POOL-003：策略必须绑定标的或标的池
        if not symbol and not params.get("pool_id"):
            raise ApiError(400, "STRATEGY_NO_SYMBOL", "策略未绑定标的或标的池，禁止启动。请在策略编辑页设置 symbol 或 pool_id。")
        conn.execute("UPDATE strategy_config SET enabled=true WHERE id=%s AND enabled=false AND backtest_verified=true", (sid,))
        conn.commit()
    audit_log(payload["username"], "strategy_start", sid)
    try:
        subprocess.run(["systemctl", "start", f"quant-strategy@{sid}"], timeout=10, capture_output=True)
    except Exception:
        logger.error("start_strategy: systemctl start quant-strategy@%s 失败", sid, exc_info=True)
    return {"id": sid, "status": "running"}


@router.post("/api/strategy/{sid}/stop")
def stop_strategy(sid: str, payload: dict = Depends(require_perm("live_control"))):
    with get_conn() as conn:
        conn.execute("UPDATE strategy_config SET enabled=false WHERE id=%s", (sid,))
        conn.commit()
    audit_log(payload["username"], "strategy_stop", sid)
    try:
        subprocess.run(["systemctl", "stop", f"quant-strategy@{sid}"], timeout=10, capture_output=True)
    except Exception:
        logger.error("stop_strategy: systemctl stop quant-strategy@%s 失败", sid, exc_info=True)
    return {"id": sid, "status": "stopped"}


@router.post("/api/strategy/{sid}/verify")
def verify_strategy(sid: str, body: dict = Body(default={}), payload: dict = Depends(require_perm("strategy_control"))):
    """标记策略已通过回测验证。

    SD2（F-44）：回测门禁需真实证据——须提供属于该策略且状态 done 的 run_id，
    或该策略存在至少一条已完成回测；否则拒绝。
    """
    run_id = body.get("run_id")
    with get_conn() as conn:
        if run_id is not None:
            cur = conn.execute(
                "SELECT status FROM backtest_runs WHERE id=%s AND strategy_config_id=%s", (run_id, sid))
            row = cur.fetchone()
            if not row or row[0] != "done":
                raise ApiError(400, "BACKTEST_EVIDENCE_INVALID", f"回测证据无效: run_id={run_id}（须属于该策略且状态 done）")
        else:
            cur = conn.execute(
                "SELECT COUNT(*) FROM backtest_runs WHERE strategy_config_id=%s AND status='done'", (sid,))
            if cur.fetchone()[0] == 0:
                raise ApiError(403, "NO_DONE_BACKTEST", "该策略无已完成回测，禁止标记验证（需真实回测证据，F-44）")
        conn.execute("UPDATE strategy_config SET backtest_verified=true WHERE id=%s", (sid,))
        conn.commit()
    audit_log(payload["username"], "verify_strategy", sid, detail="回测验证通过")
    return {"id": sid, "backtest_verified": True}


# --- 因子 + 三账对账（#2 + #7） ---

@router.get("/api/execution-rule-defaults")
def execution_rule_defaults_api(symbol: str = Query(""),
                                strategy_id: str = Query(""),
                                payload: dict = Depends(require_perm("read"))):
    """按标的/市场 + 策略配置返回生效执行规则（任务/回测创建表单预填用）。"""
    from src.quant_common.markets import DEFAULT_MARKET, market_of_symbol_or_none
    sym = symbol or ""
    if sym and market_of_symbol_or_none(sym) is None:
        raise ApiError(400, "EXEC_POLICY_INVALID", f"未知 symbol 市场后缀: {sym}")
    cfg = None
    if strategy_id:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT exec_timing, exec_vwap_min FROM strategy_config WHERE id=%s",
                (strategy_id,)).fetchone()
        if row:
            cfg = {"exec_timing": row[0], "exec_vwap_min": row[1]}
    return {"rules": effective_execution_rules(None, strategy_cfg=cfg, symbol=sym),
            "market": market_of_symbol_or_none(sym) if sym else DEFAULT_MARKET}


@router.get("/api/factors")
def list_factors_api(payload: dict = Depends(require_perm("read"))):
    from src.strategy_framework.factor import list_factors
    return {"items": list_factors()}


@router.post("/api/factors")
def create_factor_api(req: dict = Body(...),
                       payload: dict = Depends(require_perm("strategy_control"))):
    """创建自定义因子（因子平台化）。预装模板不可同名覆盖。"""
    from src.strategy_framework.factor import _DN_UNSET, register_custom_factor
    new_name = req.get("identifier", "")
    _validate_factor_id(new_name)
    _ro = factor_read_only(new_name)
    if _ro:
        raise ApiError(403, "FACTOR_READONLY", "预置因子名称已占用，请换一个因子名称")
    if _ro is not None:
        raise ApiError(409, "FACTOR_NAME_EXISTS", f"因子 {new_name} 已存在")
    if "needs" in req:
        raise ApiError(400, "FACTOR_NEEDS_DEPRECATED",
                       "needs 已退役：因子改为 input（bar/tick_orderbook/tick_trade）+ window")
    try:
        result = register_custom_factor(
            name=req.get("identifier") or new_name,
            code=req.get("code", ""),
            description=req.get("description", ""),
            params=req.get("params", {}),
            ftype=req.get("type", "bar_factor"),
            input=req.get("input"),
            window=req.get("window"),
            name_val=req.get("name", _DN_UNSET),
            upsert=False,
        )
        audit_log(payload["username"], "create_factor", new_name)
        return result
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/factors/preview")
def preview_factor_api(body: dict = Body(...),
                       payload: dict = Depends(require_perm("strategy_control"))):
    """因子试算（链条打磨#5）：真实 bar 喂 compute 看输出序列——写完因子不必搭策略+回测才能看结果。

    body: {code, type?('python'|'dsl',缺省 python), symbol?, freq?('1D'|'1min'), bars?(默认 60,DSL 自动拉到窗口 n), params?{}}
    返回 {values: [{ts, value}], stats: {min,max,mean,last,count}, error?}
    """
    import math

    from src.strategy_framework.factor import DSLFactor, _make_factor_class, resolve_factor_contract
    code = body.get("code", "")
    symbol = body.get("symbol", "600000.XSHG")
    freq = body.get("freq", "1D")
    n = max(10, min(int(body.get("bars", 60)), 500))
    params = body.get("params") or {}
    ftype = body.get("type", "bar_factor")
    if ftype not in ("bar_factor", "dsl", "tick_factor"):
        raise ApiError(400, "FACTOR_PREVIEW_TYPE", "type 仅支持 bar_factor/dsl/tick_factor")
    _freq_map = {"1D": "bar_daily", "bar_daily": "bar_daily",
                 "1min": "bar_1min", "bar_1min": "bar_1min",
                 "bar_minute": "bar_1min", "bar_5min": "bar_5min",
                 "bar_15min": "bar_15min", "bar_1h": "bar_1h", "bar_4h": "bar_4h"}
    if freq not in _freq_map:
        raise ApiError(400, "FACTOR_PREVIEW_FREQ", "freq 仅支持 bar source（bar_1min/.../bar_daily；兼容 1D/1min）")
    preview_source = _freq_map[freq]
    preview_drive_freq = preview_source
    max_n = 0
    try:
        if ftype == "dsl":
            _, max_n = resolve_factor_contract("dsl", code, "bar")
            if max_n > 500:
                return {"error": f"窗口 {max_n} 超预览上限 500 根——改小窗口或用回测链验证"}
            n = max(n, max_n)
            factor = DSLFactor("preview", code)
        else:
            final_input, max_n = resolve_factor_contract(
                ftype, code, body.get("input"), body.get("window"))
            if max_n > 500:
                return {"error": f"窗口 {max_n} 超预览上限 500 根——改小窗口或用回测链验证"}
            if final_input != "bar":
                return {"error": f"tick_factor 试算需 tick 事件供给（input={final_input}），当前仅 bar source 试算"}
            n = max(n, max_n + 1)
            factor_cls = _make_factor_class("preview", code, params)
            factor = factor_cls()
    except Exception as e:
        return {"error": f"因子编译失败: {str(e)[:200]}"}
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    end, start = _dt.now(), _dt.now() - _td(days=365 if preview_source == "bar_daily" else 14)
    from src.data_platform.databus import DataBus
    from src.quant_common.contract import BAR_COLUMNS, DataRequest
    req_kind = "bar_daily" if preview_source == "bar_daily" else "bar_minute"
    req_freq = "1D" if preview_source == "bar_daily" else "1min"
    req = DataRequest(kind=req_kind, symbols=(symbol,),
                      temporality="historical", freq=req_freq, range_=(start, end))
    frame, _wm = DataBus().get_bars(req)
    if not frame.rows:
        return {"error": f"无数据: {symbol} {freq}"}
    if n and len(frame.rows) < n:
        return {"error": f"数据不足以拉满窗口 {n}（现 {len(frame.rows)} 根 {freq}）——窗口改小或用回测链"}
    bars = [dict(zip(BAR_COLUMNS, r)) for r in frame.rows[-n:]]
    values, errors = [], 0
    for i, bar in enumerate(bars):
        hist = bars[:i]
        from src.strategy_framework.factor import build_bar_ctx
        ctx = build_bar_ctx(bar, hist, drive_freq=preview_drive_freq, data=None,
                            bound_input=preview_source, bound_window=max_n)
        try:
            v = factor.compute(ctx)
            if v is None or (isinstance(v, float) and math.isnan(v)):
                v = None
            values.append({"ts": str(bar["ts"]), "value": round(float(v), 6) if v is not None else None})
        except Exception:
            errors += 1
            values.append({"ts": str(bar["ts"]), "value": None})
    nums = [v["value"] for v in values if v["value"] is not None]
    stats = {"count": len(nums), "errors": errors,
             "min": round(min(nums), 6) if nums else None,
             "max": round(max(nums), 6) if nums else None,
             "mean": round(sum(nums) / len(nums), 6) if nums else None,
             "last": nums[-1] if nums else None}

    def _fnum(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    price_bars = [{"ts": str(b.get("ts")), "open": _fnum(b.get("open")),
                   "high": _fnum(b.get("high")), "low": _fnum(b.get("low")),
                   "close": _fnum(b.get("close")), "volume": _fnum(b.get("volume"))}
                  for b in bars]
    return {"values": values, "stats": stats, "selected_freq": preview_drive_freq, "bars": price_bars}


@router.post("/api/factors/validate")
def validate_factor_code_api(code: dict = Body(...),
                              payload: dict = Depends(require_perm("strategy_control"))):
    """校验因子代码：Python bar/tick 走 AST+编译；DSL 走表达式白名单静态校验。"""
    from src.strategy_framework.factor import (
        _check_ast_blacklist, _make_factor_class, resolve_factor_contract, validate_dsl_expr)
    code_str = code.get("code", "")
    name = code.get("name") or code.get("identifier") or "test"
    ftype = code.get("type") or "bar_factor"
    if ftype not in ("bar_factor", "dsl", "tick_factor"):
        return {"valid": False, "error": f"FACTOR_SOURCE_INVALID: 未知因子类型 {ftype!r}"}
    if ftype == "dsl":
        try:
            max_n = validate_dsl_expr(code_str)
            return {"valid": True, "window": max_n}
        except Exception as e:
            return {"valid": False, "error": str(e)}
    forbidden = _check_ast_blacklist(code_str)
    if forbidden:
        return {"valid": False, "error": forbidden}
    try:
        _inp, win = resolve_factor_contract(ftype, code_str, code.get("input"), code.get("window"))
        _make_factor_class(name, code_str, {})
        return {"valid": True, "input": _inp, "window": win}
    except ValueError as e:
        return {"valid": False, "error": str(e)}

@router.post("/api/factors/{name}")
def update_factor_api(name: str, req: dict = Body(...),
                       payload: dict = Depends(require_perm("strategy_control"))):
    """更新自定义因子。预置因子不可覆盖（需改名另存为新因子）。"""
    from src.strategy_framework.factor import _DN_UNSET, register_custom_factor
    if factor_read_only(name):
        raise ApiError(403, "FACTOR_READONLY", "预置因子不可覆盖，请修改因子名称后另存为新因子")
    try:
        if "needs" in req:
            raise ApiError(400, "FACTOR_NEEDS_DEPRECATED",
                           "needs 已退役：因子改为 input（bar/tick_orderbook/tick_trade）+ window")
        result = register_custom_factor(
            name=name,
            code=req.get("code", ""),
            description=req.get("description", ""),
            params=req.get("params", {}),
            ftype=req.get("type"),
            input=req.get("input"),
            window=req.get("window"),
            name_val=req.get("name", _DN_UNSET),
        )
        audit_log(payload["username"], "update_factor", name)
        return result
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/factors/{name}/clone")
def clone_factor_api(name: str, body: dict = Body(...),
                     payload: dict = Depends(require_perm("strategy_control"))):
    """复制因子（预装模板只能复制后编辑）。"""
    from src.strategy_framework.factor import FACTOR_LABEL_BASE, register_custom_factor
    new_name = body.get("identifier", "")
    if not new_name or new_name.startswith("dsl:") or new_name == "dsl":
        raise ApiError(400, "MISSING_FIELDS", "新因子名缺失或使用保留名")
    _validate_factor_id(new_name)
    src = factor_clone_source(name)
    exists = factor_exists(new_name)
    if not src:
        raise ApiError(404, "FACTOR_NOT_FOUND", f"因子 {name} 不存在")
    if exists:
        raise ApiError(409, "FACTOR_NAME_EXISTS", f"因子 {new_name} 已存在")
    import json as _json
    try:
        result = register_custom_factor(
            name=new_name, description=src[0], code=src[1],
            params=_json.loads(src[2]) if isinstance(src[2], str) else (src[2] or {}),
            ftype=src[3], input=src[4], window=src[5],
            name_val=(src[7] if isinstance(src[7], dict) else (
                _json.loads(src[7]) if isinstance(src[7], str) and src[7] else None))
                or FACTOR_LABEL_BASE.get(name, {}),   # 预装因子 DB 列为 NULL，clone 带回底座
            derived_from=src[6] or name, owner_user_id=payload["username"], upsert=False)
    except ValueError as e:
        raise HTTPException(400, str(e))
    audit_log(payload["username"], "clone_factor", f"{name}->{new_name}")
    return result


@router.delete("/api/factors/{name}")
def delete_factor_api(name: str,
                       payload: dict = Depends(require_perm("strategy_control"))):
    """删除自定义因子。链条打磨#4：先查引用（strategy_config.factors JSON）——删掉在用因子策略启动即崩。"""
    from src.strategy_framework.factor import delete_custom_factor
    with get_conn() as conn:
        cur = conn.execute("SELECT id, factors FROM strategy_config")
        used_by = []
        for sid_, fjson in cur.fetchall():
            try:
                fl = fjson if isinstance(fjson, list) else (json.loads(fjson) if fjson else [])
                if any(f.get("name") == name for f in fl):
                    used_by.append(sid_)
            except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S112
                continue
    if factor_read_only(name):
        raise ApiError(403, "FACTOR_READONLY", "预装因子不可删除，请复制后编辑")
    if used_by:
        raise ApiError(409, "FACTOR_IN_USE",
                       f"因子 {name} 被策略引用: {', '.join(used_by)}——先在策略中移除再删除")
    ok = delete_custom_factor(name)
    if not ok:
        raise ApiError(404, "FACTOR_NOT_FOUND", f"因子 {name} 不存在或非自定义因子")
    audit_log(payload["username"], "delete_factor", name)
    return {"ok": True}


# D2：strategy_account 表已退役（迁移 0101 DROP）——「策略-账户绑定」三端点随之移除。
# 账户绑定语义收编为 live_task.account_id（建任务选源，见 trading.py create_live_task）。


# ——— 批203 B-P1-2：DB cron 声明 CRUD（tid 与 quant-strategy@{sid} 对齐）———
# SQL 全量下沉 data_platform/config_store（守门 test_no_sql_in_new_routes：本文件 SQL 计数不增）。

def _validate_schedule(sid: str, tid: str, cron_expr: str,
                       tz_name: str, callback: str) -> None:
    """写侧校验：策略存在 / tid 对齐 / cron 合法 / tz 可解析 / callback 固定标识符。"""
    import re
    from croniter import croniter
    from zoneinfo import ZoneInfo

    if not strategy_exists(sid):
        raise ApiError(404, "STRATEGY_NOT_FOUND", "策略不存在")
    # tid = 实盘 systemd 实例名（quant-strategy@{tid}）；默认等于 strategy_id，
    # 显式填时也必须是已存在的策略 id，否则 scan 投递无人消费。
    if tid != sid and not strategy_exists(tid):
        raise ApiError(400, "SCHED_TID_MISMATCH", "tid 必须是已存在的策略 id（与实盘任务对齐）")
    if not cron_expr or not croniter.is_valid(cron_expr):
        raise ApiError(400, "SCHED_BAD_CRON", "cron 表达式非法")
    try:
        ZoneInfo(tz_name or "Asia/Shanghai")
    except Exception as exc:  # noqa: BLE001
        raise ApiError(400, "SCHED_BAD_TZ", f"时区非法: {exc}") from exc
    if (not callback or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", callback)
            or callback.startswith("__")):
        raise ApiError(400, "SCHED_BAD_CALLBACK", "callback 须为策略固定方法名（标识符）")


@router.get("/api/strategy/{sid}/schedule")
def list_schedule(sid: str, payload: dict = Depends(require_perm("read"))):
    """列策略的 cron 声明。"""
    return list_strategy_schedules(sid)


@router.post("/api/strategy/{sid}/schedule")
def create_schedule(sid: str, req: dict = Body(...),
                    payload: dict = Depends(require_perm("strategy_control"))):
    """新增 cron 声明；tid 缺省=strategy_id（与 quant-strategy@{sid} 对齐）。"""
    tid = str(req.get("tid") or sid)
    _validate_schedule(sid, tid, req.get("cron"), req.get("tz", "Asia/Shanghai"),
                       req.get("callback"))
    new_id = create_strategy_schedule(
        sid, tid, req["cron"], req.get("tz") or "Asia/Shanghai",
        req["callback"], bool(req.get("enabled", True)))
    audit_log(payload.get("username", ""), "schedule_create", sid, json.dumps({"tid": tid}))
    return {"id": new_id, "strategy_id": sid, "tid": tid, "status": "created"}


@router.put("/api/strategy/{sid}/schedule/{sch_id}")
def update_schedule(sid: str, sch_id: int, req: dict = Body(...),
                    payload: dict = Depends(require_perm("strategy_control"))):
    """修改 cron 声明（须属于该策略）。"""
    row = get_strategy_schedule(sch_id)
    if not row or row["strategy_id"] != sid:
        raise ApiError(404, "SCHEDULE_NOT_FOUND", "定时声明不存在")
    tid = str(req.get("tid") or row["tid"] or sid)
    _validate_schedule(sid, tid, req.get("cron"), req.get("tz", "Asia/Shanghai"),
                       req.get("callback"))
    update_strategy_schedule(
        sid, sch_id, tid, req["cron"], req.get("tz") or "Asia/Shanghai",
        req["callback"], bool(req.get("enabled", True)))
    audit_log(payload.get("username", ""), "schedule_update", sid, json.dumps({"id": sch_id}))
    return {"id": sch_id, "tid": tid, "status": "updated"}


@router.delete("/api/strategy/{sid}/schedule/{sch_id}")
def delete_schedule(sid: str, sch_id: int,
                    payload: dict = Depends(require_perm("strategy_control"))):
    """删除 cron 声明（须属于该策略）。"""
    if not delete_strategy_schedule(sid, sch_id):
        raise ApiError(404, "SCHEDULE_NOT_FOUND", "定时声明不存在")
    audit_log(payload.get("username", ""), "schedule_delete", sid, json.dumps({"id": sch_id}))
    return {"id": sch_id, "status": "deleted"}
