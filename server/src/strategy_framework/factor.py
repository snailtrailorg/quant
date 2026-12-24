"""策略框架 · DSL 表达式引擎 + 因子（DB 化）。

Web 因子与预装模板都存在 `factor_def`，启动时加载进 `_FACTOR_REGISTRY`。
`@register_factor` 用于注册 DSL 引擎（selectable=False，不作为可选因子）。
缺能力由平台补 ctx.data / ctx.calc，见编程手册。
DSL/Python 两种模式在注册表里无差别调用。
"""

from __future__ import annotations

import ast
import operator as op
import re
from dataclasses import field
from typing import Literal

from src.quant_common.event_sources import (
    STRATEGY_BAR_SOURCES, TICK_SOURCES, normalize_source as _normalize_event_source,
)

# ——— AST 安全校验（#15 Python 代码框 + 自定义因子） ———

_FORBIDDEN_BUILTINS = frozenset({
    "exec", "eval", "compile", "open", "__import__",
    "globals", "locals", "vars", "dir",
    "getattr", "setattr", "delattr", "hasattr",
    "__builtins__", "__build_class__",
})


class _AstBlacklistChecker(ast.NodeVisitor):
    def visit_Import(self, node):
        raise ValueError("禁止 import")
    def visit_ImportFrom(self, node):
        raise ValueError("禁止 from ... import")
    # 属性链逃逸（`ctx.__init__.__globals__` / `(1).__class__.__base__.__subclasses__()`）
    # 可绕过 import/Name 黑名单拿到 __import__/os。禁一切下划线属性访问，
    # getattr/eval/exec 族由 _FORBIDDEN_BUILTINS 拦截。
    def visit_Attribute(self, node):
        # 下划线属性是逃逸面（__class__/__globals__ 可穿越到 __import__/os）。
        # 用户代码无合法下划线属性需求，一律拦。
        if node.attr.startswith("_"):
            raise ValueError(f"禁止访问下划线属性: {node.attr}（沙箱逃逸面）")
        self.generic_visit(node)


def _check_ast_blacklist(code: str) -> str | None:
    """检查 Python 代码的 AST 安全。返回违规描述，None 表示安全。

    拦截 Attribute（下划线属性）堵属性链逃逸；执行侧 signal 超时
    （run_user_code_sandboxed）防 while True 挂死。
    """
    try:
        tree = ast.parse(code, "<factor>", "exec")
        _AstBlacklistChecker().visit(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if node.id in _FORBIDDEN_BUILTINS:
                    return f"禁止使用: {node.id}"
        return None
    except SyntaxError as e:
        return f"语法错误: {e}"
    except ValueError as e:
        return str(e)


def run_user_code_sandboxed(code: str, namespace: dict, timeout_s: int = 5) -> None:
    """带超时执行用户代码，防死循环挂死。

    signal.alarm 仅主线程可用；web 因子端点跑线程池，装 alarm 会抛 ValueError。
    主线程用 alarm，工作线程跳过——定义期 exec 只跑 def 语句（毫秒级），
    死循环风险在 compute 调用期，由调用方试算循环量界兜底。
    """
    import signal as _signal
    import threading as _threading
    in_main = _threading.current_thread() is _threading.main_thread()
    if in_main:
        def _timeout(signum, frame):
            raise TimeoutError(f"用户代码执行超过 {timeout_s}s")
        _old = _signal.signal(_signal.SIGALRM, _timeout)
        _signal.alarm(timeout_s)
    try:
        exec(compile(code, "<user-code>", "exec"), namespace)
    finally:
        if in_main:
            _signal.alarm(0)
            _signal.signal(_signal.SIGALRM, _old)


# ——— 因子注册表 ———

_FACTOR_REGISTRY: dict[str, dict] = {}
# 源码注册名快照（仅 @register_factor，不含 DB 加载）——启动守门判双真源用
_SOURCE_REGISTERED: set[str] = set()

# needs 词表与 L2 占位集（词表真源＝quant_common.contract.DATA_KINDS，
# 禁 bar_1d（表名）/static（自造词）等漂移写法）。L2 键语法合法但引擎侧无供给
# 管道——运行时占位拒启（EX_CONFIG），不留「声明了却静默不供给」的口子。
L2_PLACEHOLDER_KINDS = frozenset({"depth"})   # 批203：stream_tick 升格为 tick_factor 供给


class NeedsError(ValueError):
    """needs 声明非法（未知 kind / L2 占位 / 值非正整数）。

    语义对齐 EX_CONFIG(78)：永久配置错——web 侧 400 拒写，runner 侧拒启。
    继承 ValueError：现有路由的 `except ValueError → HTTP 400` 链零改动收编。
    """


def validate_needs(needs: dict | None) -> dict[str, int]:
    """校验并规整 needs 声明。返回规整后的 dict（原 dict 不动）。

    - 键必须 ∈ DATA_KINDS（contract.py 唯一词表）——拼错键（bar_1d/static）抛 NeedsError；
    - L2 键（depth/stream_tick）语法合法但引擎侧无供给管道——同样抛 NeedsError（占位拒启）；
    - 值必须为正整数（窗口根数/条数，0 无意义）。
    """
    from src.quant_common.contract import DATA_KINDS
    if not needs:
        return {}
    if not isinstance(needs, dict):
        raise NeedsError(f"needs 必须是 dict[str,int]，got {type(needs).__name__}")
    out: dict[str, int] = {}
    for k, v in needs.items():
        if k not in DATA_KINDS:
            raise NeedsError(f"needs 未知数据类型: {k!r}（词表=DATA_KINDS，如 bar_minute/bar_daily——注意不是表名 bar_1d）")
        if k in L2_PLACEHOLDER_KINDS:
            raise NeedsError(f"needs 含 L2 占位键: {k!r}（depth/stream_tick 引擎侧暂无供给管道，启动期拒绝）")
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise NeedsError(f"needs[{k!r}] 必须为正整数（got {v!r}）")
        out[k] = v
    return out


# 当前引擎侧真正有供给管道的数据类型（runner main._warmup_* / static 注入）。
# 批212：预装因子可读显示名（代码单源，read_only 无 DB 写入路径；加语言只加一行）
FACTOR_LABEL_BASE = {
    "preset_daily_ma_dev": {"zh": "日线均线偏离", "en": "Daily MA Deviation", "zh-tw": "日線均線偏離"},
    "preset_ma_dev":       {"zh": "均线偏离",   "en": "MA Deviation",           "zh-tw": "均線偏離"},
    "preset_rsi":          {"zh": "RSI强弱",    "en": "RSI Strength",           "zh-tw": "RSI強弱"},
    "preset_volume_ratio": {"zh": "量比",       "en": "Volume Ratio",           "zh-tw": "量比"},
    "funding_rate": {"zh": "资金费率",   "en": "Funding Rate",           "zh-tw": "資金費率"},
}

_DN_UNSET = object()   # 批212：name_val 未传哨兵——与显式 None(清空) 区分

# 其余 DataKind（fundamental_daily / funding_rate / adj_factor 等）能通过词表校验但
# 没有消费者——写侧拒收，避免「声明了却静默不供给」到启动才炸。
SUPPLIED_NEEDS: frozenset[str] = frozenset({
    "bar_minute", "bar_daily", "bar_1min", "bar_5min", "bar_15min",
    "bar_1h", "bar_4h", "static_list",
    "tick_trade", "tick_orderbook",   # 批203 tick_factor 输入；bar_30min 非策略源
})


def validate_supplied_needs(needs: dict | None) -> None:
    """写侧校验：needs 的键必须落在 SUPPLIED_NEEDS 内。抛 ValueError（路由 400 化）。"""
    bad = sorted(k for k in (needs or {}) if k not in SUPPLIED_NEEDS)
    if bad:
        raise ValueError(
            f"needs 含暂不供给的数据类型: {bad}（当前只供给 "
            f"{sorted(SUPPLIED_NEEDS)}；其余类型声明了也不会被填充）")


def merge_needs(needs: dict | None) -> dict[str, int]:
    """规整 needs 声明（词表校验）——唯一真源=needs 字典。"""
    return validate_needs(needs)


def normalize_strategy_needs(raw) -> dict[str, int]:
    """策略级 needs 声明（仅代码直接使用数据时声明）——词表+供给校验，写侧 400 化。"""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise NeedsError("needs 必须是 {数据类型: 窗口正整数} 对象")
    needs = validate_needs(raw)
    validate_supplied_needs(needs)
    return needs


FACTOR_INPUTS: frozenset[str] = frozenset({"bar", "tick_orderbook", "tick_trade"})


def _literal_pos_int(node) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value if node.value > 0 else None
    return None


def _validate_factor_code_source(ftype: str, code: str, input: str) -> int:
    """AST 校验因子代码只引用绑定源，返回最大引用窗口（无引用返回 0）。"""
    if not code:
        return 0
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise ValueError(f"因子代码语法错误: {e}")
    max_n = 0
    n_calc = n_series = n_tick_series = n_tick_stat = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id == "ctx" and node.attr == "data":
            raise ValueError("FACTOR_SOURCE_VIOLATION: 因子禁止读取 ctx.data")
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        attr = node.func.attr
        obj = node.func.value
        if isinstance(obj, ast.Attribute) and isinstance(obj.value, ast.Name) \
                and obj.value.id == "ctx" and obj.attr == "calc":
            if ftype != "bar_factor":
                raise ValueError("FACTOR_SOURCE_VIOLATION: tick/dsl 因子禁止调用 ctx.calc")
            for kw in node.keywords:
                if kw.arg == "scope" and isinstance(kw.value, ast.Constant) and kw.value.value == "underlying":
                    raise ValueError("FACTOR_SOURCE_VIOLATION: 因子 ctx.calc 禁止 scope=underlying")
            if attr in _CALC_FUNCS:
                n_calc += 1
                idx = 2 if attr == "rolling_corr" else 1
                target = node.args[idx] if len(node.args) > idx else None
                for kw in node.keywords:
                    if kw.arg in ("window", "lag"):
                        target = kw.value
                v = _literal_pos_int(target)
                if v is None:
                    raise ValueError("FACTOR_WINDOW_INVALID: ctx.calc window/lag 必须为正整数字面量")
                max_n = max(max_n, v + 1 if attr == "pct_change" else v)
            continue
        if not (isinstance(obj, ast.Name) and obj.id == "ctx"):
            continue
        if attr == "series":
            n_series += 1
            if ftype != "bar_factor":
                raise ValueError("FACTOR_SOURCE_VIOLATION: 非 bar 因子禁止 ctx.series")
            if len(node.args) > 2:
                raise ValueError("FACTOR_SOURCE_VIOLATION: ctx.series 仅允许 (freq, n) 位置参数，field/scope 用关键字")
            freq_node = node.args[0] if node.args else None
            n_node = node.args[1] if len(node.args) >= 2 else None
            for kw in node.keywords:
                if kw.arg == "freq":
                    freq_node = kw.value
                elif kw.arg == "n":
                    n_node = kw.value
                elif kw.arg == "scope" and not (
                        isinstance(kw.value, ast.Constant) and kw.value.value == "self"):
                    raise ValueError("FACTOR_SOURCE_VIOLATION: 因子 ctx.series 只允许 scope=self")
            is_drive = (isinstance(freq_node, ast.Attribute)
                        and isinstance(freq_node.value, ast.Name)
                        and freq_node.value.id == "ctx" and freq_node.attr == "drive_freq")
            if not is_drive:
                raise ValueError("FACTOR_SOURCE_VIOLATION: bar 因子 ctx.series 只允许 ctx.drive_freq")
            n = _literal_pos_int(n_node)
            if n is None:
                raise ValueError("FACTOR_WINDOW_INVALID: ctx.series n 必须为正整数字面量")
            max_n = max(max_n, n)
        elif attr in ("tick_series", "tick_stat"):
            if attr == "tick_series":
                n_tick_series += 1
            else:
                n_tick_stat += 1
            if ftype != "tick_factor":
                raise ValueError("FACTOR_SOURCE_VIOLATION: 非 tick 因子禁止读取 tick 事件")
            name_node = node.args[0] if node.args else None
            n_node = node.args[1] if len(node.args) >= 2 else None
            for kw in node.keywords:
                if kw.arg == "name":
                    name_node = kw.value
                elif kw.arg in ("n", "window"):
                    n_node = kw.value
            if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
                raise ValueError("FACTOR_SOURCE_VIOLATION: tick 源名必须是字面量")
            if name_node.value != input:
                raise ValueError(f"FACTOR_SOURCE_VIOLATION: 因子绑定 {input}，禁止读取 {name_node.value}")
            n = _literal_pos_int(n_node)
            if n is None:
                raise ValueError("FACTOR_WINDOW_INVALID: tick 窗口必须为正整数字面量")
            max_n = max(max_n, n)
    unparsed = ast.unparse(tree)
    if unparsed.count("ctx.calc") != n_calc:
        raise ValueError("FACTOR_SOURCE_VIOLATION: ctx.calc 仅允许直接调用（禁别名/间接引用）")
    if unparsed.count("ctx.series") != n_series:
        raise ValueError("FACTOR_SOURCE_VIOLATION: ctx.series 仅允许直接调用（禁别名/间接引用）")
    if unparsed.count("ctx.tick_series") != n_tick_series or unparsed.count("ctx.tick_stat") != n_tick_stat:
        raise ValueError("FACTOR_SOURCE_VIOLATION: tick 调用仅允许直接调用（禁别名/间接引用）")
    return max_n


def resolve_factor_contract(ftype: str, code: str, input: str | None = None,
                            window: int | None = None) -> tuple[str, int]:
    """解析/校验 FactorDef 严格单源契约，返回规范化 (input, window)。"""
    if ftype == "python":
        ftype = "bar_factor"
    if ftype not in ("bar_factor", "dsl", "tick_factor"):
        raise ValueError(f"FACTOR_SOURCE_INVALID: 未知因子类型 {ftype!r}")
    if ftype == "dsl":
        if input not in (None, "", "bar"):
            raise ValueError("FACTOR_SOURCE_INVALID: dsl 因子 input 必须为 bar")
        return "bar", int(validate_dsl_expr(code))
    if not input:
        if ftype == "bar_factor":
            input = "bar"
        else:
            found = re.findall(r"tick_(?:series|stat)\s*\(\s*['\"](tick_orderbook|tick_trade)['\"]", code or "")
            if found and len(set(found)) == 1:
                input = found[0]
            else:
                raise ValueError("FACTOR_SOURCE_REQUIRED: tick_factor 必须指定 input=tick_orderbook|tick_trade")
    if input not in FACTOR_INPUTS:
        raise ValueError(f"FACTOR_SOURCE_INVALID: input 非法 {input!r}（可选 {sorted(FACTOR_INPUTS)}）")
    if ftype == "bar_factor" and input != "bar":
        raise ValueError("FACTOR_SOURCE_INVALID: bar_factor 的 input 必须为 bar")
    if ftype == "tick_factor" and input not in TICK_SOURCES:
        raise ValueError("FACTOR_SOURCE_INVALID: tick_factor 的 input 必须为 tick_orderbook 或 tick_trade")
    ref_n = _validate_factor_code_source(ftype, code or "", input)
    if window is None:
        if ref_n <= 0:
            raise ValueError("FACTOR_WINDOW_INVALID: window 必填且为正整数")
        window = ref_n
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError(f"FACTOR_WINDOW_INVALID: window 必须为正整数（got {window!r}）")
    if window > 5000:
        raise ValueError(f"FACTOR_WINDOW_INVALID: window 超过上限 5000（got {window}）")
    if ref_n > window:
        raise ValueError(f"FACTOR_WINDOW_INVALID: window={window} 小于代码引用窗口 {ref_n}")
    return input, int(window)


def register_factor(name: str, *,
                    input: str | None = None,
                    window: int | None = None,
                    selectable: bool = True, **kwargs):
    """装饰器：将因子类注册到全局注册表。

    needs: 多维数据依赖声明。键 ∈ DATA_KINDS（contract.py 唯一词表），
           非法键/L2 占位键抛 NeedsError（fail-fast——启动期响亮失败，不静默不供给）。

    Usage:
        注册 DSL 引擎（业务因子写在因子页，存 factor_def）：
        @register_factor("dsl", description="...", selectable=False)
        class DSLFactor(Factor):
            ...
    """
    def wrapper(cls):
        _SOURCE_REGISTERED.add(name)
        _FACTOR_REGISTRY[name] = {
            "cls": cls,
            "identifier": name,
            "params": kwargs.get("params", {}),
            "description": kwargs.get("description", cls.__doc__ or ""),
            "is_custom": False,
            "input": input or "bar",
            "window": int(window or 0),
            "selectable": selectable,
        }
        return cls
    return wrapper


REQUIRED_TEMPLATES: frozenset[str] = frozenset({
    "preset_ma_dev", "preset_rsi", "preset_volume_ratio", "preset_daily_ma_dev",
})


def verify_factor_templates(*, strict: bool = True) -> list[str]:
    """启动守门：必需预装模板存在，且模板名与源码注册名不并存。

    strict=True（runner/web 启动）失败抛 RuntimeError（上层转 EX_CONFIG）；
    strict=False（scheduler/trading 热路径）只返回问题列表，由调用方告警。
    """
    issues: list[str] = []
    try:
        from ..data_platform.db import get_conn
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT identifier, template_key FROM factor_def WHERE template_key IS NOT NULL"
            ).fetchall()
    except Exception as e:  # noqa: BLE001 —— DB 抖动≠模板缺失，fail-open+告警（原加载语义）
        _logger.warning("因子模板守门跳过（DB 暂不可达）: %s", e)
        return []
    present = {r[0] for r in rows}
    missing = sorted(REQUIRED_TEMPLATES - present)
    if missing:
        issues.append(f"缺少必需预装模板: {missing}")
    source_names = {n for n in _SOURCE_REGISTERED if n != "dsl"}
    conflicts = sorted(present & source_names)
    if conflicts:
        issues.append(f"模板与源码注册并存: {conflicts}")
    if strict and issues:
        raise RuntimeError("因子模板守门失败：" + "；".join(issues))
    return issues


_LIST_DATA_KEYS = frozenset({
    "identifier", "params", "code", "description", "is_custom",
    "input", "window", "type", "read_only", "template_key",
    "derived_from", "name", "selectable",
})


def list_factors() -> list[dict]:
    """列出已注册的因子（只返数据字段——cls 是 Python 类对象，不得下发）。

    排序：预置因子（read_only）置顶，同组按 identifier 升序。
    """
    items = [e for e in _FACTOR_REGISTRY.values() if e.get("selectable", True)]
    items.sort(key=lambda e: (not bool(e.get("read_only")), e.get("identifier", "")))
    return [{k: v for k, v in i.items() if k in _LIST_DATA_KEYS} for i in items]


def get_factor(name: str) -> dict | None:
    return _FACTOR_REGISTRY.get(name)


def _python_factor_names(strategy) -> list[str]:
    """从 Python 策略代码提取 ctx.get_factor 字面量因子标识（保序去重）。"""
    params = getattr(getattr(strategy, "config", None), "params", None)
    code = (params or {}).get("python_code", "") if isinstance(params, dict) else ""
    if not code:
        return []
    out: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return out
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get_factor"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx"
                and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            fn = node.args[0].value
            if fn and fn not in out:
                out.append(fn)
    return out


def factor_input_need_key(input_kind: str | None, drive_freq: str | None) -> str | None:
    """因子 input 折算 needs 键的单源（写侧校验与运行期聚合共用）。

    tick 源原样；bar 因子按驱动频率归 bar_daily/bar_minute（bar_daily 驱动不再要分钟窗）；
    未知 input 返回 None。
    """
    if input_kind in TICK_SOURCES:
        return input_kind
    if input_kind == "bar":
        try:
            drive_src = _normalize_event_source(drive_freq or "bar_minute")
        except ValueError:
            drive_src = "bar_1min"
        return "bar_daily" if drive_src == "bar_daily" else "bar_minute"
    return None


def aggregate_needs(strategy) -> dict[str, int]:
    """策略装载/暖机需求聚合：策略级 params.needs + 被引用因子派生的 input/window 需求。

    - Python 策略保留策略级 params.needs（DATA_KINDS 字典）；
    - 组合槽位与 Python ctx.get_factor 引用的因子按 FactorDef input/window 折算 DataKind 需要：
      tick_* -> {input: window}；bar 因子 -> 按驱动频率记 bar_daily 或 bar_minute；
    - combo 槽位事件供给由运行时 source/window 驱动，本函数仍可返回暖机供 Python 使用。
    """
    agg: dict[str, int] = {}
    _params = getattr(getattr(strategy, "config", None), "params", None)
    if isinstance(_params, dict) and isinstance(_params.get("needs"), dict) and _params["needs"]:
        try:
            for _k, _v in validate_needs(_params["needs"]).items():
                if _k not in SUPPLIED_NEEDS:
                    continue
                agg[_k] = max(agg.get(_k, 0), int(_v))
        except NeedsError as _e:
            _logger.warning("策略级 needs 非法（忽略）: %s", _e)
    cfg = getattr(strategy, "config", None)
    drive_freq = getattr(cfg, "drive_freq", "") or "bar_minute"
    is_combo = getattr(cfg, "type", None) == "combo"
    factor_items: list[tuple[str, str | None]] = []
    for fc in getattr(cfg, "factors", None) or []:
        if isinstance(fc, dict) and fc.get("name"):
            factor_items.append((fc["name"], fc.get("source") if is_combo else None))
    for fn in _python_factor_names(strategy):
        if all(fn != n for n, _ in factor_items):
            factor_items.append((fn, None))
    for name, slot_source in factor_items:
        if name.startswith("dsl:"):
            continue
        entry = _FACTOR_REGISTRY.get(name)
        if not entry:
            continue
        inp = entry.get("input")
        win = int(entry.get("window") or 0)
        if slot_source:
            try:
                src = _normalize_event_source(slot_source)
            except ValueError:
                src = None
            if src in TICK_SOURCES:
                agg[src] = max(agg.get(src, 0), win)
            elif src == "bar_daily":
                agg["bar_daily"] = max(agg.get("bar_daily", 0), win)
            elif src:
                agg["bar_minute"] = max(agg.get("bar_minute", 0), win)
            continue
        need_key = factor_input_need_key(inp, drive_freq)
        if need_key:
            agg[need_key] = max(agg.get(need_key, 0), win)
    return agg


# ——— 自定义因子：DB 加载 + 编译 ———

# 安全 builtins 子集（用户自定义因子 compute 函数可用）
_FACTOR_SAFE_BUILTINS = {
    "abs": abs, "max": max, "min": min, "sum": sum,
    "round": round, "float": float, "int": int,
    "len": len, "range": range, "list": list, "dict": dict,
    "str": str, "bool": bool, "True": True, "False": False, "None": None,
    "print": print,
}

import logging  # noqa: E402  # 延迟/位置语义 import（load_dotenv 后等）

_logger = logging.getLogger("factor")


def _make_factor_class(name: str, code: str, default_params: dict) -> type:
    """编译用户 Python 代码为 Factor 子类。

    用户代码定义 compute(ctx, **params) 函数：
        def compute(ctx, n=20):
            closes = [h.get("close", 0) for h in ctx._drive_rows[-n:]] + [ctx.close]
            return ctx.close / sum(closes) * n - 1
    """
    # 安全校验
    err = _check_ast_blacklist(code)
    if err:
        raise ValueError(f"因子代码安全校验失败: {err}")

    # 编译 + exec 在受限 namespace
    ns = {"__builtins__": _FACTOR_SAFE_BUILTINS}
    try:
        run_user_code_sandboxed(code, ns, timeout_s=5)   # 超时防死循环挂死
    except TimeoutError as e:
        raise ValueError(f"因子代码执行超时: {e}")
    except Exception as e:
        raise ValueError(f"因子代码编译失败: {e}")

    if "compute" not in ns or not callable(ns["compute"]):
        raise ValueError("因子代码必须定义 compute(ctx, ...) 函数")

    # 动态创建 Factor 子类
    # 实例 params（注册默认值 + 策略覆盖）按用户函数签名过滤后以关键字传入，
    # 使 Web/策略侧改参数生效。函数不接受的键静默忽略，避免策略少改一行就
    # TypeError 导致整个因子变 0.0。
    user_compute = ns["compute"]
    import inspect
    try:
        sig = inspect.signature(user_compute)
    except (TypeError, ValueError):   # 沙箱内建/异常签名不可 introspect：按零参调用
        sig = None
    accepted: set[str] = set()
    accepts_kwargs = False
    if sig is not None:
        for pname, p in sig.parameters.items():
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                accepted.add(pname)
            elif p.kind is inspect.Parameter.VAR_KEYWORD:
                accepts_kwargs = True
    accepted.discard("ctx")

    def compute(self, ctx: BarContext) -> float:
        params = self.params if isinstance(self.params, dict) else {}
        kwargs = {k: v for k, v in params.items() if accepts_kwargs or k in accepted}
        return user_compute(ctx, **kwargs)

    factor_cls = type(
        f"CustomFactor_{name}",
        (Factor,),
        {
            "name": name,
            "params": dict(default_params),
            "compute": compute,
        },
    )
    return factor_cls


def load_factors_from_db() -> list[str]:
    """从 factor_def 表加载自定义因子到注册表。返回加载的因子名列表。

    needs JSONB 列读侧——走 merge_needs 规整（非法键 warning 跳过该因子
    不炸进程——与坏代码因子同档处理，写侧已拦）。
    """
    loaded = []
    try:
        from ..data_platform.db import get_conn
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT identifier, description, code, params, type, "
                "input, \"window\", template_key, read_only, derived_from, name FROM factor_def"
            ).fetchall()
        import functools
        import json as _json
        for identifier, description, code, params, ftype, input_raw, window_raw, \
                template_key, read_only, derived_from, name in rows:
            import json
            if ftype == "python":
                ftype = "bar_factor"
            try:
                params_dict = json.loads(params) if isinstance(params, str) else (params or {})
                if isinstance(input_raw, str) and input_raw not in FACTOR_INPUTS:
                    raise ValueError(f"FACTOR_SOURCE_INVALID: input={input_raw!r}")
                win_val = int(window_raw) if window_raw is not None else None
                final_input, final_window = resolve_factor_contract(
                    ftype, code or "", input_raw, win_val)
                _ast_err = _check_ast_blacklist(code or "")
                if _ast_err:
                    raise ValueError(f"因子代码安全校验失败: {_ast_err}")
                if isinstance(name, str):
                    try:
                        name = _json.loads(name)
                    except (ValueError, TypeError):
                        name = {}
                if not name and identifier in FACTOR_LABEL_BASE:
                    name = dict(FACTOR_LABEL_BASE[identifier])
                if ftype == "dsl":
                    _FACTOR_REGISTRY[identifier] = {
                        "cls": functools.partial(DSLFactor, identifier, code),
                        "identifier": identifier,
                        "params": {"expr": code},
                        "code": code,
                        "description": description or "",
                        "is_custom": True,
                        "input": final_input, "window": final_window,
                        "type": "dsl",
                        "read_only": bool(read_only), "template_key": template_key,
                        "derived_from": derived_from,
                        "name": name or {}, "selectable": True,
                    }
                else:
                    factor_cls = _make_factor_class(identifier, code, params_dict)
                    _FACTOR_REGISTRY[identifier] = {
                        "cls": factor_cls,
                        "identifier": identifier,
                        "params": params_dict,
                        "code": code,
                        "description": description or "",
                        "is_custom": True,
                        "input": final_input, "window": final_window,
                        "type": ftype,
                        "read_only": bool(read_only), "template_key": template_key,
                        "derived_from": derived_from,
                        "name": name or {}, "selectable": True,
                    }
                loaded.append(identifier)
            except Exception as e:
                _logger.warning("加载自定义因子 %s 失败: %s", identifier, e)
    except Exception as e:
        _logger.warning("从 DB 加载因子失败（表可能未创建）: %s", e)
    return loaded


# ——— 批200：统一序列接口 ———
SERIES_FREQS = frozenset({
    "bar_minute", "bar_daily", "bar_1d", "bar_1min", "bar_5min", "bar_15min",
    "bar_30min", "bar_1h", "bar_4h",
})   # 批203：由频率族派生（bar_daily/bar_1d 同义）
SERIES_FIELDS = frozenset({"close", "high", "low", "open", "volume"})
SERIES_SCOPES = frozenset({"self", "underlying"})
SERIES_MAX_N = 5000


class SeriesUnavailable(ValueError):
    """序列完全没有供给 / bar_ts 缺失 / 参数非法——不可用，不填 0。"""


class DriveFreqToken:
    """驱动频率专用 token（与字符串字面量可区分，据此选驱动槽）。
    由 build_bar_ctx(drive_freq=...) 注入；.value 是真实频率 token。"""
    __slots__ = ("value",)

    def __init__(self, value: str):
        if value not in SERIES_FREQS:
            raise SeriesUnavailable(f"drive_freq 非法: {value!r}（可选 {sorted(SERIES_FREQS)}）")
        self.value = value

    def __eq__(self, other):
        return isinstance(other, (DriveFreqToken, str)) and (
            self.value == (other.value if isinstance(other, DriveFreqToken) else other))

    def __hash__(self):
        return hash(("drive_freq", self.value))

    def __repr__(self):
        return f"DriveFreqToken({self.value!r})"


_CALC_FUNCS = frozenset({"zscore", "rolling_corr", "rank_pct", "pct_change"})


def _calc_needs(code: str) -> tuple[int, bool]:
    """扫描 ctx.calc 调用 ⇒ (最大窗口, 是否需 static_list)；非字面量窗口拒写。

    与运行时预算单源：写侧把窗口绑进 needs，保证缺数只发生在 degraded 路径。
    """
    if not code:
        return 0, False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return 0, False          # 编译期会拦，此处不重复报错
    # 别名/间接引用一律拒写：unparse 里 ctx.calc 出现次数必须恰好等于合法调用数
    unparsed = ast.unparse(tree)
    valid_calls = sum(
        1 for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr in _CALC_FUNCS
        and isinstance(n.func.value, ast.Attribute)
        and n.func.value.attr == "calc"
        and isinstance(n.func.value.value, ast.Name)
        and n.func.value.value.id == "ctx")
    if unparsed.count("ctx.calc") != valid_calls:
        raise ValueError("CALC_NEEDS_MISMATCH: ctx.calc 仅允许直接调用白名单函数（禁别名/间接引用）")
    max_window, need_static = 0, False
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in _CALC_FUNCS):
            continue
        base = node.func.value
        if not (isinstance(base, ast.Attribute) and base.attr == "calc"
                and isinstance(base.value, ast.Name) and base.value.id == "ctx"):
            continue
        idx = 2 if node.func.attr == "rolling_corr" else 1   # 第二个字段之后的窗口位
        target = node.args[idx] if len(node.args) > idx else None
        for kw in node.keywords:
            if kw.arg in ("window", "lag"):
                target = kw.value
        if target is None or not isinstance(target, ast.Constant) \
                or isinstance(target.value, bool) or not isinstance(target.value, int):
            raise ValueError("CALC_NEEDS_MISMATCH: ctx.calc 窗口/lag 必须是整数字面量（禁动态表达式）")
        n = target.value + 1 if node.func.attr == "pct_change" else target.value
        max_window = max(max_window, n)
        if any(kw.arg == "scope" and isinstance(kw.value, ast.Constant)
               and kw.value.value == "underlying" for kw in node.keywords):
            need_static = True
    return max_window, need_static


def _enforce_calc_needs(code: str, needs: dict) -> None:
    """ctx.calc 的窗口与 scope 必须已被 needs 声明覆盖。"""
    max_window, need_static = _calc_needs(code)
    if max_window and int(needs.get("bar_daily", 0)) < max_window:
        raise ValueError(
            f"CALC_NEEDS_MISMATCH: ctx.calc 窗口 {max_window} > needs.bar_daily "
            f"{needs.get('bar_daily', 0)}")
    if need_static and not needs.get("static_list"):
        raise ValueError("CALC_NEEDS_MISMATCH: ctx.calc scope=underlying 需声明 needs.static_list")


def _series_needs(code: str) -> dict[str, int]:
    """扫描 ctx.series(...) 调用 ⇒ 需并入的 needs 字典。

    - freq=ctx.drive_freq（DriveFreqToken）→ 驱动槽，不绑额外 needs，只校验窗口上限；
    - freq=字面量 bar_minute/bar_daily → 跨频槽，绑对应 needs；
    - scope=underlying → 需 static_list 且 bar_daily >= n+1；
    - freq/n 支持位置或关键字字面量；field/scope 仅关键字；别名/间接引用拒写。
    """
    if not code:
        return {}
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    unparsed = ast.unparse(tree)

    calls = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "series"):
            continue
        if not (isinstance(node.func.value, ast.Name) and node.func.value.id == "ctx"):
            continue
        calls.append(node)
    if unparsed.count("ctx.series") != len(calls):
        raise ValueError("SERIES_NEEDS_MISMATCH: ctx.series 仅允许直接调用（禁别名/间接引用）")

    needs: dict[str, int] = {}
    for node in calls:
        # freq: 位置 idx0 或关键字
        freq_node = node.args[0] if len(node.args) >= 1 else None
        n_node = node.args[1] if len(node.args) >= 2 else None
        scope = "self"
        for kw in node.keywords:
            if kw.arg == "freq":
                freq_node = kw.value
            elif kw.arg == "n":
                n_node = kw.value
            elif kw.arg == "scope":
                if not (isinstance(kw.value, ast.Constant) and kw.value.value in SERIES_SCOPES):
                    raise ValueError("SERIES_NEEDS_MISMATCH: scope 必须是字面量 self/underlying")
                scope = kw.value.value
            elif kw.arg in ("field",):
                if not isinstance(kw.value, ast.Constant):
                    raise ValueError("SERIES_NEEDS_MISMATCH: field 必须是字面量")
            else:
                raise ValueError(f"SERIES_NEEDS_MISMATCH: 未知关键字 {kw.arg!r}")
        # 位置形式超过 2 个参数 → field/scope 必须关键字，拒写
        if len(node.args) > 2:
            raise ValueError("SERIES_NEEDS_MISMATCH: field/scope 仅允许关键字传参")
        if n_node is None or not isinstance(n_node, ast.Constant) \
                or isinstance(n_node.value, bool) or not isinstance(n_node.value, int):
            raise ValueError("SERIES_NEEDS_MISMATCH: series n 必须是整数字面量")
        n = n_node.value
        if not 2 <= n <= SERIES_MAX_N:
            raise ValueError(f"SERIES_NEEDS_MISMATCH: series n 越界 {n}")

        is_drive = (isinstance(freq_node, ast.Attribute)
                    and isinstance(freq_node.value, ast.Name)
                    and freq_node.value.id == "ctx"
                    and freq_node.attr == "drive_freq")
        if is_drive:
            continue                      # 驱动槽不绑额外 needs
        if not (isinstance(freq_node, ast.Constant) and freq_node.value in SERIES_FREQS):
            raise ValueError("SERIES_NEEDS_MISMATCH: series freq 必须是 ctx.drive_freq 或字面量 bar_minute/bar_daily")
        freq = freq_node.value
        bind_n = n + 1 if scope == "underlying" else n
        needs[freq] = max(needs.get(freq, 0), bind_n)
        if scope == "underlying":
            needs["static_list"] = max(needs.get("static_list", 0), 1)
    return needs


def _enforce_series_needs(code: str, needs: dict) -> None:
    """ctx.series 的窗口/scope 必须已被 needs 声明覆盖。"""
    required = _series_needs(code)
    for kind, n in required.items():
        if int(needs.get(kind, 0)) < n:
            raise ValueError(
                f"SERIES_NEEDS_MISMATCH: ctx.series 需 needs.{kind}={n}，实际 {needs.get(kind, 0)}")


FACTOR_ID_RE = re.compile(r"^[a-z_][a-z0-9_]{1,63}$")


def register_custom_factor(name: str, code: str,
                            description: str = "", params: dict | None = None,
                            ftype: str = "bar_factor",
                            *, input: str | None = None, window: int | None = None,
                            template_key: str | None = None,
                            derived_from: str | None = None,
                            owner_user_id: str | None = None,
                            name_val: dict | None | object = _DN_UNSET,
                            upsert: bool = True) -> dict:
    """创建或更新自定义因子：严格单源契约 input/window → 写 DB → 进注册表。

    ftype="dsl"：code=受限表达式——静态校验（validate_dsl_expr），input=bar，window 推导；
    ftype=tick_factor：input ∈ {tick_orderbook,tick_trade}；bar_factor：input=bar。
    window 必填或由代码字面量推导；跨源读取/窗口不符抛 ValueError（FACTOR_* 错误码）。
    Returns: {"id", "name", "is_custom", "input", "window", "read_only", "derived_from"}。
    """
    if name.startswith("dsl:") or name == "dsl":
        raise ValueError("因子名禁用 dsl: 前缀与 dsl 本名（内联 DSL 路径保留字/内置注册键）")
    if not isinstance(name, str) or not FACTOR_ID_RE.fullmatch(name):
        raise ValueError("FACTOR_ID_INVALID：因子标识仅允许小写 ASCII 字母/下划线开头，且只含小写字母/数字/下划线，长度 2-64")
    if name_val is not _DN_UNSET and name_val is not None \
            and not isinstance(name_val, dict):
        raise ValueError("name_val 须为对象（per-locale 显示名）")
    # 只读模板优先拦截（先于契约/编译，保持 FACTOR_READONLY 语义）
    try:
        from ..data_platform.db import get_conn as _gc0
        with _gc0() as _c0:
            _ro_row = _c0.execute(
                "SELECT id, read_only FROM factor_def WHERE identifier=%s", (name,)).fetchone()
        if _ro_row and _ro_row[1]:
            raise ValueError("FACTOR_READONLY：预置因子不可覆盖，请修改因子名称后另存为新因子")
    except ValueError:
        raise
    except Exception:
        pass
    if ftype == "python":
        ftype = "bar_factor"
    if ftype not in ("bar_factor", "dsl", "tick_factor", None):
        raise ValueError(f"未知因子类型: {ftype}（bar_factor|dsl|tick_factor）")
    if ftype is None or input is None or window is None:
        try:
            from ..data_platform.db import get_conn as _gc
            with _gc() as _conn:
                _r = _conn.execute(
                    "SELECT type, input, \"window\" FROM factor_def WHERE identifier=%s",
                    (name,)).fetchone()
            if _r:
                ftype = ftype or _r[0]
                input = input if input is not None else _r[1]
                window = window if window is not None else _r[2]
            ftype = ftype or "bar_factor"
            if ftype == "python":
                ftype = "bar_factor"
        except Exception:
            ftype = ftype or "bar_factor"

    # 1. 校验（严格单源契约：input/window + 代码静态来源校验）
    if ftype == "dsl":
        params = {"expr": code}
        factor_cls = None
    else:
        factor_cls = _make_factor_class(name, code, params or {})
    final_input, final_window = resolve_factor_contract(ftype, code, input, window)

    # 2. 写 DB
    import json

    from ..data_platform.db import get_conn
    params_json = json.dumps(params or {})
    dn_json = json.dumps(name_val) if isinstance(name_val, dict) \
        and name_val else None
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, read_only FROM factor_def WHERE identifier=%s", (name,))
        existing = cur.fetchone()
        if existing and existing[1]:
            raise ValueError("FACTOR_READONLY：预置因子不可覆盖，请修改因子名称后另存为新因子")
        if existing and not upsert:
            raise ValueError("FACTOR_NAME_EXISTS：因子名已存在")
        if existing:
            sets = ["identifier=%s", "description=%s", "code=%s",
                    "params=%s", "type=%s", "input=%s", "\"window\"=%s", "updated_at=now()"]
            vals = [name, description, code, params_json, ftype, final_input, final_window]
            if name_val is not _DN_UNSET:
                sets += ["name=%s::jsonb"]
                vals += [dn_json]
            vals += [name]
            conn.execute(f"UPDATE factor_def SET {', '.join(sets)} WHERE identifier=%s", vals)
            fid = existing[0]
        else:
            cols_sql = ["identifier", "description", "code", "params",
                        "type", "input", "\"window\"", "template_key", "derived_from",
                        "owner_user_id", "name"]
            vals = [name, description, code, params_json, ftype,
                    final_input, final_window, template_key, derived_from, owner_user_id, dn_json]
            ph = ",".join(["%s::jsonb" if c == "name" else "%s" for c in cols_sql])
            cur = conn.execute(
                f"INSERT INTO factor_def ({', '.join(cols_sql)}) VALUES ({ph}) RETURNING id", vals)
            fid = cur.fetchone()[0]
        conn.commit()

    # name_val 未传 → 读存量（缺键=保留，与 ftype=None 同范式）
    if name_val is _DN_UNSET:
        try:
            from ..data_platform.db import get_conn as _gc2
            with _gc2() as _c2:
                _r2 = _c2.execute(
                    "SELECT name FROM factor_def WHERE identifier=%s", (name,)).fetchone()
            name_val = (_r2[0] if _r2 else None) or {}
        except Exception:
            name_val = {}

    # 3. 更新注册表（dsl=partial 零参调用，与 load_factors_from_db 同形——POST 后
    # 同进程立即可用，不等重启）
    if ftype == "dsl":
        import functools
        _FACTOR_REGISTRY[name] = {
            "cls": functools.partial(DSLFactor, name, code),
            "identifier": name, "params": {"expr": code},
            "code": code,   # 行内试算读取原始 code
            "description": description, "is_custom": True,
            "type": "dsl",
            "input": final_input, "window": final_window,
            "read_only": False, "template_key": None, "derived_from": derived_from,
            "name": name_val or {}, "selectable": True,
        }
    else:
        _FACTOR_REGISTRY[name] = {
            "cls": factor_cls,
            "identifier": name, "params": params or {},
            "code": code,   # 行内试算读取原始 code
            "description": description, "is_custom": True,
            "type": ftype,
            "input": final_input, "window": final_window,
            "read_only": False, "template_key": None, "derived_from": derived_from,
            "name": name_val or {}, "selectable": True,
        }
    return {"id": fid, "name": name, "is_custom": True,
            "input": final_input, "window": final_window,
            "read_only": False, "derived_from": derived_from}


def delete_custom_factor(name: str) -> bool:
    """删除自定义因子：从 DB 和注册表移除。"""
    # 只删除自定义因子，不碰预置因子
    entry = _FACTOR_REGISTRY.get(name)
    if not entry or not entry.get("is_custom"):
        return False
    if entry.get("read_only"):
        raise ValueError("FACTOR_READONLY：预装因子不可删除，请复制后编辑")
    from ..data_platform.db import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM factor_def WHERE identifier=%s", (name,))
        conn.commit()
    _FACTOR_REGISTRY.pop(name, None)
    return True


# ——— Factor 基类 ———

class BarContext:
    """因子计算上下文（从 K 线数据构建）。

    symbol：当前标的（double_low 等跨表因子需要）。默认空串。

    数据面三属性：
    - daily_history：**跨日日线窗**（list[dict]，日界沿裁剪——只含 bar_ts 严格昨日往前）。
      ⚠ 禁跨频次：history=驱动频次窗（实盘 30 天滚动 1min/回测=驱动窗），跨日一律
      daily_history——因子作者拿错窗=拿错数据形态。
    - static：标的静态属性（SecurityAttr frozen，真源=SMClient.get 单点；只收无时序行
      ——fundamental_daily 类时变数据不进此容器）。
    - supply_degraded：≡warmup_result.action=="degraded" 快照（随 rewarm 更新）。
      消费立法：True 时因子**照算**+策略层可选 gating，**禁 raise**（compute_factors
      异常会被吞成 0.0 进聚合——"降级=下单"雷；单独通道记 None 跳过聚合）。
    """
    def __init__(self, close: float, high: float, low: float,
                 open: float, volume: float, history: list[dict] | None = None,
                 symbol: str = "", bar_ts=None, *,
                 daily_history: list[dict] | None = None,
                 static=None, supply_degraded: bool = False, data=None, calc=None,
                 drive_freq: DriveFreqToken | None = None, drive_rows: list[dict] | None = None,
                 bound_input: str | None = None, bound_window: int | None = None):
        self.close = close
        self.high = high
        self.low = low
        self.open = open
        self.volume = volume
        self.symbol = symbol
        self.bar_ts = bar_ts   # P2：时点约束（double_low 防前视）
        self.bound_input = bound_input   # 因子执行期绑定源（None=策略级上下文）
        self.bound_window = bound_window
        # 批200：双槽——驱动槽=on_bar 的 history（drive_rows），跨频槽=data store 的预取日线。
        # history/daily_history 旧属性退役，统一经 ctx.series 读取。
        self._drive_rows = list(drive_rows if drive_rows is not None else (history or []))
        self._cross_daily = daily_history  # 调用方显式传入的日线（未注入 store 时用）
        self.drive_freq = drive_freq or DriveFreqToken("bar_minute")
        self.static = static
        self.supply_degraded = supply_degraded
        self.data = data        # 受限数据能力门面（None=无供给）
        self.calc = calc        # 受控计算能力门面（与 data 同源）

    def sma(self, n: int) -> float:
        """简单移动平均。P4-1 缓存：同 bar 多次调 sma(n) 只算一次。"""
        cache_key = f"sma_{n}"
        if not hasattr(self, "_sma_cache"):
            self._sma_cache = {}
        if cache_key in self._sma_cache:
            return self._sma_cache[cache_key]
        closes = [h.get("close", 0) for h in self._drive_rows[-(n-1):]] if self._drive_rows else []
        closes.append(self.close)
        if len(closes) < n:
            result = sum(closes) / len(closes) if closes else self.close
        else:
            result = sum(closes[-n:]) / n
        self._sma_cache[cache_key] = result
        return result

    def tick_series(self, name: str, n: int = 100) -> list[dict]:
        """tick_factor：取最近 n 条事件；绑定因子只能读其绑定 tick 源。"""
        if self.bound_input is not None:
            if self.bound_input != name:
                raise SeriesUnavailable(
                    f"FACTOR_SOURCE_VIOLATION: 因子绑定 {self.bound_input}，禁止读取 {name}")
            if self.bound_window is not None and n > self.bound_window:
                raise SeriesUnavailable(
                    f"FACTOR_WINDOW_INVALID: tick 窗口 {n} > {self.bound_window}")
        if self.data is None or not hasattr(self.data, "tick_series"):
            raise SeriesUnavailable("tick_factor 无事件供给（data store 未注入）")
        return self.data.tick_series(name, n)

    def tick_stat(self, name: str, window: int, func: str = "obi") -> float:
        """批203：平台白名单 tick 统计（当前只 obi=订单簿失衡，∈[-1,1]）。"""
        if self.bound_input is not None and self.bound_input != name:
            raise SeriesUnavailable(
                f"FACTOR_SOURCE_VIOLATION: 因子绑定 {self.bound_input}，禁止读取 {name}")
        if func != "obi":
            raise SeriesUnavailable(f"tick_stat 函数非法: {func!r}（可选 obi）")
        events = self.tick_series(name, window)
        if not events:
            raise SeriesUnavailable("tick_stat 无事件供给")
        # OBI = (Σbid_vol − Σask_vol) / (Σbid_vol + Σask_vol)
        bid = sum(float(e.get("bid_vol") or 0) for e in events)
        ask = sum(float(e.get("ask_vol") or 0) for e in events)
        denom = bid + ask
        return (bid - ask) / denom if denom else 0.0

    def series(self, freq, n: int, *, field: str | None = None,
               scope: str = "self") -> list[dict]:
        """批200 统一序列接口：返回纯历史窗 list[dict]（不含当前 bar）。

        freq 为 DriveFreqToken → 驱动槽（on_bar 的 history）；
        freq 为字符串字面量 → 跨频槽（data store 预取数据）。
        不足窗返回可用行；完全无供给 / bar_ts 缺失 / 参数非法 → SeriesUnavailable。
        """
        return _history_series(
            self, freq, n, field=field, scope=scope,
            store=self.data, cross_daily=self._cross_daily,
        )


def _daily_ts_key(row: dict):
    """日线行 ts 归一（三态：date/datetime/ISO 串 → 'YYYY-MM-DD' 串；hub_worker._epoch_key 先例）。
    无 ts 行返回 None（trim 会剔除——日线行缺 ts=数据面脏行，不静默保留）。"""
    ts = row.get("ts") if isinstance(row, dict) else None
    if ts is None:
        return None
    if isinstance(ts, str):
        return ts[:10]
    try:
        return ts.strftime("%Y-%m-%d")
    except AttributeError:
        return str(ts)[:10]


def trim_daily(rows: list[dict] | None, bar_ts, n: int) -> list[dict]:
    """跨日窗裁剪单源（回测/实盘/预览三侧共用）。

    规则：**日界沿**——只保留 ts.date() **严格早于** bar_ts.date() 的行
    （当日日线行剔除：盘中 bar_ts=10:30 时当日 00:00 行若放行=当日全天 OHLC 前视；
    D16 日界沿先例）；ts 三态归一（date/datetime/ISO 串）；返回末 n 根完整日（升序）。
    """
    if not rows or bar_ts is None or n <= 0:
        return []
    try:
        bar_day = bar_ts[:10] if isinstance(bar_ts, str) else bar_ts.strftime("%Y-%m-%d")
    except AttributeError:
        bar_day = str(bar_ts)[:10]
    kept = [r for r in rows if (k := _daily_ts_key(r)) is not None and k < bar_day]
    kept.sort(key=_daily_ts_key)
    return kept[-n:]


def _history_series(ctx, freq, n: int, *, field: str | None,
                    scope: str, store, cross_daily: list[dict] | None) -> list[dict]:
    """series 的裁剪内核：按 token 选槽，返回 list[dict]（纯历史，不含当前 bar）。"""
    from src.data_platform.factor_calc import _date_of
    if isinstance(freq, bool) or not isinstance(n, int) or isinstance(n, bool) or not 2 <= n <= SERIES_MAX_N:
        raise SeriesUnavailable(f"series n 非法: {n!r}（整数 2..{SERIES_MAX_N}）")
    if field is not None and field not in SERIES_FIELDS:
        raise SeriesUnavailable(f"series field 非法: {field!r}")
    if scope not in SERIES_SCOPES:
        raise SeriesUnavailable(f"series scope 非法: {scope!r}")

    is_drive = isinstance(freq, DriveFreqToken)
    fv = freq.value if is_drive else freq
    if not is_drive and fv not in SERIES_FREQS:
        raise SeriesUnavailable(f"series freq 非法: {fv!r}（可选 {sorted(SERIES_FREQS)}）")
    bound = getattr(ctx, "bound_input", None)
    if bound is not None:
        if scope != "self":
            raise SeriesUnavailable("FACTOR_SOURCE_VIOLATION: 绑定因子 ctx.series 只允许 scope=self")
        if fv != bound:
            raise SeriesUnavailable(
                f"FACTOR_SOURCE_VIOLATION: 因子绑定 {bound}，禁止读取 {fv}")
        bw = getattr(ctx, "bound_window", None)
        if bw is not None and n > bw:
            raise SeriesUnavailable(f"FACTOR_WINDOW_INVALID: series n={n} > {bw}")

    if is_drive:
        # 驱动槽：on_bar 的 history（已暖机裁剪，不含当前 bar）；分钟/日线均按频次原样取
        rows = list(ctx._drive_rows)
    else:
        # 批203：按 freq 索引的序列视图（优先 _by_freq），兼容旧 _own/_own_minute
        _DAILY_FREQS = ("bar_daily", "bar_1d")
        if store is not None:
            if scope == "underlying":
                rows = list(store._underlying)
            elif fv in getattr(store, "_by_freq", {}):
                rows = list(store._by_freq[fv])
            elif fv in _DAILY_FREQS:
                rows = list(store._own)
            elif fv in ("bar_minute", "bar_1min"):
                rows = list(store._own_minute)
            else:
                rows = list(getattr(store, "_by_freq", {}).get(fv, []))
        else:
            rows = list(cross_daily or [])
        # 日线族严格日界沿：当日行不可见（日线未收盘前视防护）
        if fv in _DAILY_FREQS:
            bar_ts = getattr(store, "bar_ts", None) if store is not None else None
            bar_ts = bar_ts or ctx.bar_ts
            if bar_ts is None:
                raise SeriesUnavailable("series 日线缺 bar_ts（无法做日界沿裁剪）")
            try:
                bar_day = bar_ts[:10] if isinstance(bar_ts, str) else bar_ts.strftime("%Y-%m-%d")
            except AttributeError:
                bar_day = str(bar_ts)[:10]
            rows = [r for r in rows if (k := _daily_ts_key(r)) is not None and k < bar_day]

    if not rows:
        raise SeriesUnavailable(f"series 无供给（freq={fv} slot={'drive' if is_drive else 'cross'} scope={scope}）")

    # 审计（批200 §4.6）：与 ctx.calc 共用 consumer tag，记录 freq/slot/window
    import logging as _logging
    _logging.getLogger("factor_calc").info(
        "factor series freq=%s slot=%s scope=%s window=%s field=%s tag=%s",
        fv, "drive" if is_drive else "cross", scope, n, field or "*",
        f"factor:{getattr(getattr(ctx, 'calc', None), '_consumer', 'unknown')}")
    picked = rows[-n:]                       # 不足窗返回可用行，不抛错
    if field is None:
        return [dict(r) for r in picked]     # 每次新 dict，杜绝缓存污染
    key = "open" if field == "open" else field
    return [{field: float(r.get(key) or 0)} for r in picked]


def build_bar_ctx(bar, history: list[dict] | None, *,
                  daily_history: list[dict] | None = None,
                  daily_n: int = 0,
                  static=None, supply_degraded: bool = False,
                  data=None, calc=None, drive_freq=None,
                  bound_input: str | None = None, bound_window: int | None = None) -> BarContext:
    """ctx 构造单源（窗规则/属性填充唯一真源）。

    daily_history：**整段供给**（回测=预载全段；实盘=滚动窗）——本函数按当前 bar_ts
    经 trim_daily **日界沿切片**（回测逐 bar 滚动由此实现：同一段全量数据，每 bar 裁
    出「严格昨日往前 N 根」；实盘侧由 hub_worker 日界钩子增量补整段，此处同口径裁）。
    daily_n=0 表示不裁（透传——非声明路径兼容）。
    """
    d = bar if isinstance(bar, dict) else {
        "close": getattr(bar, "close", None), "high": getattr(bar, "high", None),
        "low": getattr(bar, "low", None), "open": getattr(bar, "open", None),
        "volume": getattr(bar, "volume", 0), "ts": getattr(bar, "ts", None),
    }
    dh = daily_history
    if dh and daily_n > 0:
        dh = trim_daily(dh, d.get("ts"), daily_n)
    if data is None:
        from src.data_platform.factor_data import FactorDataStore
        data = FactorDataStore(bar_ts=d.get("ts"), own_daily=dh)   # 批200：跨频槽承接 daily_history
    if hasattr(data, "bar_ts"):
        data.bar_ts = d.get("ts")     # 门面缺省 as_of = 当前 bar 时点
    # 批203：驱动 bar 的 history 写入当前 freq 视图（任意 freq；每回调重绑）
    drive_token = drive_freq if isinstance(drive_freq, DriveFreqToken) \
        else DriveFreqToken(drive_freq or "bar_minute")
    if history:                       # 空 history 不覆盖 store 已有视图
        data.set_freq_rows(drive_token.value, history)
        if drive_token.value in ("bar_minute", "bar_1min"):
            data._own_minute = list(history)
    if calc is None:
        if bound_input is not None:
            from src.data_platform.factor_calc import FactorCalcFacade
            calc = FactorCalcFacade(None, bound_rows=history or [], bound_current=d,
                                    bound_window=bound_window)
        elif data is not None:
            calc = getattr(data, "calc", None)
    if calc is not None and hasattr(calc, "_set_current_bar"):
        calc._set_current_bar(d)      # 当前 bar 合成行（严格日界沿之外的当前值）
    return BarContext(
        close=float(d.get("close") or 0.0), high=float(d.get("high") or 0.0),
        low=float(d.get("low") or 0.0), open=float(d.get("open") or 0.0),
        volume=float(d.get("volume") or 0.0), history=history,
        symbol=str(d.get("symbol") or ""), bar_ts=d.get("ts"),
        daily_history=dh, static=static, supply_degraded=supply_degraded,
        data=data, calc=calc,
        drive_freq=drive_token, drive_rows=history,
        bound_input=bound_input, bound_window=bound_window)


class Factor:
    """因子组件基类。"""
    name: str = ""
    params: dict = field(default_factory=dict)

    def compute(self, ctx: BarContext) -> float:
        raise NotImplementedError


# ——— DSL 表达式因子（安全 eval） ———

# 白名单操作符
_DT_OPS = {
    ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul,
    ast.Div: op.truediv, ast.Pow: op.pow,
    ast.USub: op.neg, ast.UAdd: op.pos,
    ast.Mod: op.mod, ast.FloorDiv: op.floordiv,
}

# 白名单函数
_DT_FUNCS = {
    "abs": abs, "max": max, "min": min, "sum": sum,
    "round": round, "float": float, "int": int,
}


# DSL 历史窗口函数——表达式可引用序列（如 ma20 = mean(close,20)）。
# 语义：xxx 为当前值（float），xxx_n（下标访问不存在）——用函数形式 mean(close,20) 取
# 最近 20 根（含当前）close 的均值；序列源 = ctx.history + 当前 bar。
def _series(ctx: BarContext, name: str) -> list[float]:
    """从 ctx 提取命名序列（含当前 bar）。name: close/high/low/open/volume。"""
    key = "open" if name == "open" else name
    hist = [h.get(key, 0) for h in (getattr(ctx, "_drive_rows", None) or [])]
    cur = getattr(ctx, key, 0) or 0
    return hist + [cur]


def _w_mean(seq: list, n: int) -> float:
    w = seq[-n:] if n and n > 0 else seq
    return sum(w) / len(w) if w else 0.0


def _w_std(seq: list, n: int) -> float:
    w = seq[-n:] if n and n > 0 else seq
    if len(w) < 2:
        return 0.0
    m = sum(w) / len(w)
    return (sum((x - m) ** 2 for x in w) / len(w)) ** 0.5


def _w_max(seq: list, n: int) -> float:
    return max(seq[-n:]) if n and n > 0 else (max(seq) if seq else 0.0)


def _w_min(seq: list, n: int) -> float:
    return min(seq[-n:]) if n and n > 0 else (min(seq) if seq else 0.0)


def _w_ema(seq: list, n: int) -> float:
    w = seq[-(n * 2):] if n and n > 0 else seq
    if not w:
        return 0.0
    k = 2 / (n + 1)
    e = w[0]
    for x in w[1:]:
        e = x * k + e * (1 - k)
    return e


def _w_rsi(seq: list, n: int) -> float:
    w = seq[-(n + 1):] if n and n > 0 else seq
    if len(w) < 2:
        return 50.0
    gains = losses = 0.0
    for i in range(1, len(w)):
        d = w[i] - w[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    if gains + losses == 0:
        return 50.0
    return 100 * gains / (gains + losses)


def _w_slope(seq: list, n: int) -> float:
    w = seq[-n:] if n and n > 0 else seq
    if len(w) < 2:
        return 0.0
    k = len(w)
    xs = list(range(k))
    mx = sum(xs) / k
    my = sum(w) / k
    num = sum((xs[i] - mx) * (w[i] - my) for i in range(k))
    den = sum((x - mx) ** 2 for x in xs)
    return num / den if den else 0.0


def _w_avevol(seq: list, n: int) -> float:
    """平均换手率近似（volume 序列的均值比当前）。"""
    return _w_mean(seq, n)


_DSL_WINDOW_FUNCS = {"mean": _w_mean, "std": _w_std, "max": _w_max, "min": _w_min,
                     "ema": _w_ema, "rsi": _w_rsi, "slope": _w_slope, "avevol": _w_avevol}


def _safe_eval(expr: str, ctx: dict[str, float]) -> float:
    """安全 eval：AST 白名单，只允许算术+索引+白名单函数。"""
    if len(expr) > 500:  # 表达式长度限制
        raise ValueError("表达式过长")
    tree = ast.parse(expr, mode="eval")

    def _eval(node):
        if isinstance(node, ast.Constant):
            return node.value
        elif isinstance(node, ast.Name):
            if node.id in ctx:
                return ctx[node.id]
            if node.id in _DT_FUNCS:
                return _DT_FUNCS[node.id]
            raise NameError(f"未知变量/函数: {node.id}")
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _DT_OPS:
                raise TypeError(f"不支持的运算符: {type(node.op).__name__}")
            return _DT_OPS[type(node.op)](_eval(node.left), _eval(node.right))
        elif isinstance(node, ast.UnaryOp):
            if type(node.op) not in _DT_OPS:
                raise TypeError(f"不支持的一元运算符: {type(node.op).__name__}")
            return _DT_OPS[type(node.op)](_eval(node.operand))
        elif isinstance(node, ast.Call):
            func = _eval(node.func)
            args = [_eval(a) for a in node.args]
            if node.keywords:
                # kwargs 白名单内转关键字参（mean(close,n=3)），不静默丢弃
                kwnames = [kw.arg for kw in node.keywords]
                if any(k is None for k in kwnames) or len(set(kwnames)) != len(kwnames):
                    raise TypeError("DSL 不支持 **kwargs")
                kw_args = [_eval(kw.value) for kw in node.keywords]
                return func(*args, **dict(zip(kwnames, kw_args)))
            return func(*args)
        raise TypeError(f"不支持的表达式节点: {type(node).__name__}")

    return float(_eval(tree.body))


# DSL 字段白名单（与数据字典键、ctx 标量同名）
_DSL_FIELDS = {"close", "high", "low", "open", "volume"}


def _preprocess_dsl_tree(tree) -> int:
    """DSL AST 共享预处理+结构校验（单源——validate 与 DSLFactor 构造同走此路，
    漂移在结构上不可能；改写就地生效：窗口首参裸名→字符串字面量）。
    返回最大窗口 n。抛 ValueError。"""
    max_n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            raise ValueError("DSL 表达式不支持赋值")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ValueError("DSL 不支持属性/方法调用（仅白名单函数）")
            if node.func.id not in _DSL_WINDOW_FUNCS:
                raise ValueError(f"DSL 未知函数: {node.func.id}（白名单: {sorted(_DSL_WINDOW_FUNCS)}）")
            if not node.args:
                raise ValueError(f"{node.func.id}() 缺字段参数，如 {node.func.id}(close, 20)")
            a0 = node.args[0]
            if isinstance(a0, ast.Call):
                raise ValueError(f"DSL 窗口函数不支持嵌套: {node.func.id}({ast.unparse(a0)})——写成自定义因子")
            if isinstance(a0, ast.Name):
                if a0.id not in _DSL_FIELDS:
                    raise ValueError(f"{node.func.id}() 未知字段: {a0.id}（{sorted(_DSL_FIELDS)}）")
                node.args[0] = ast.Constant(value=a0.id)
            elif isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                if a0.value not in _DSL_FIELDS:
                    raise ValueError(f"{node.func.id}() 未知字段: {a0.value}（{sorted(_DSL_FIELDS)}）")
            else:
                raise ValueError(f"{node.func.id}() 首参须为字段名（表达式/数字不可）")
            # 窗口长度须常量（如 mean(close,10+10) 会静默算短窗，必须拒绝）
            for a in node.args[1:]:
                if isinstance(a, ast.Constant) and isinstance(a.value, (int, float)):
                    max_n = max(max_n, int(a.value))
                else:
                    raise ValueError(f"{node.func.id}() 窗口长度须为整数常量")
            for kw in node.keywords:
                if kw.arg == "n":
                    if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, (int, float)):
                        max_n = max(max_n, int(kw.value.value))
                    else:
                        raise ValueError(f"{node.func.id}() 窗口长度 n= 须为整数常量")
        elif isinstance(node, ast.Name) and node.id not in _DSL_FIELDS                 and node.id not in _DSL_WINDOW_FUNCS:
            raise ValueError(f"DSL 未知变量: {node.id}（字段: {sorted(_DSL_FIELDS)}）")
    return max(max_n, 1)


def validate_dsl_expr(expr: str) -> int:
    """DSL 表达式静态校验。

    坏表达式须在 register/load 期 ValueError（route 400 化），不得静默入库实盘才爆。
    与 DSLFactor 构造共享 _preprocess_dsl_tree 单源。返回最大窗口 n
    （DSL 因子的 bar_minute 窗口由此定）。
    """
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"DSL 表达式语法错误: {e}") from e
    return _preprocess_dsl_tree(tree)


@register_factor("dsl", description="受限 DSL 表达式因子（引擎，不作为可选因子）",
                 selectable=False)
class DSLFactor(Factor):
    """DSL 表达式因子：Web 端写受限表达式，如 'mean(close,20) / close - 1'。"""

    def __init__(self, name: str, expr: str):
        super().__init__()
        self.name = name
        self.expr = expr
        self.params = {"expr": expr}
        # 构造期共享预处理：坏表达式在构造即 ValueError
        # （register/load/内联三路全部构造期拦截）；compute 不重复 parse。
        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError as e:
            raise ValueError(f"DSL 表达式语法错误: {e}") from e
        _preprocess_dsl_tree(tree)
        self._expr_pp = ast.unparse(tree)

    def compute(self, ctx: BarContext) -> float:
        # 预处理已在构造期完成（窗口首参裸名→字符串字面量）
        expr = self._expr_pp
        env: dict = {
            "close": ctx.close, "high": ctx.high, "low": ctx.low,
            "open": ctx.open, "volume": ctx.volume,
        }
        for fname, fn in _DSL_WINDOW_FUNCS.items():
            def _mk(fname_=fname, f=fn):
                def _call(name_or_val, n=None):
                    # 静默错值比崩溃更危险——非序列名/未知名一律抛
                    if not isinstance(name_or_val, str):
                        raise TypeError(
                            f"{fname_}() 第一参必须是字段名（close/high/low/open/volume），"
                            f"收到表达式值 {name_or_val!r}——如需对表达式取窗口，先写成自定义因子")
                    if name_or_val not in ("close", "high", "low", "open", "volume"):
                        raise NameError(f"{fname_}() 未知字段: {name_or_val}")
                    seq = _series(ctx, name_or_val)
                    return f(seq, n) if n else f(seq, 0)
                return _call
            env[fname] = _mk()
        return _safe_eval(expr, env)


# ——— 预置因子 ———

# 预装只读模板的参考实现（真源在 factor_def）；本类不注册，供 parity 对照。
class MADevFactor(Factor):
    def compute(self, ctx: BarContext) -> float:
        return ctx.close / ctx.sma(self.params.get("n", 20)) - 1


# 参考实现（同上）；本类不注册，供 parity 对照。
class RSIFactor(Factor):
    def compute(self, ctx: BarContext) -> float:
        n = self.params.get("n", 14)
        closes = [h.get("close", 0) for h in ctx._drive_rows[-n:]] + [ctx.close]
        if len(closes) < 2:
            return 50.0
        gains, losses = [], []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0))
            losses.append(max(-diff, 0))
        avg_gain = sum(gains) / len(gains)
        avg_loss = sum(losses) / len(losses) if sum(losses) > 0 else 0.0001
        return round(100 - 100 / (1 + avg_gain / avg_loss), 2)


# 参考实现（同上）；本类不注册，供 parity 对照。
class VolumeRatioFactor(Factor):
    def compute(self, ctx: BarContext) -> float:
        return ctx.volume / max(ctx.sma(self.params.get("n", 5)), 1)


# double_low 预装只读模板的参考实现（真源在 factor_def）。
# 本类不注册，供 parity 对照（测试直接 import）。
# 占位因子的参考实现（真源在 factor_def）；本类不注册，供 parity 对照。
class FundingRateFactor(Factor):
    def compute(self, ctx: BarContext) -> float:
        return 0.0
