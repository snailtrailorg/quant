"""策略框架 · DSL 表达式引擎 + 因子（DB 化）。

Web 因子与预装模板都存在 `factor_def`，启动时加载进 `_FACTOR_REGISTRY`。
`@register_factor` 用于注册 DSL 引擎（selectable=False，不作为可选因子）。
缺能力由平台补 ctx.data / ctx.calc，见编程手册。
DSL/Python 两种模式在注册表里无差别调用。
"""

from __future__ import annotations

import ast
import operator as op
from dataclasses import field
from typing import Literal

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
    "double_low":   {"zh": "可转债双低", "en": "Convertible Double-Low", "zh-tw": "可轉債雙低"},
    "ma_dev":       {"zh": "均线偏离",   "en": "MA Deviation",           "zh-tw": "均線偏離"},
    "rsi":          {"zh": "RSI强弱",    "en": "RSI Strength",           "zh-tw": "RSI強弱"},
    "volume_ratio": {"zh": "量比",       "en": "Volume Ratio",           "zh-tw": "量比"},
    "funding_rate": {"zh": "资金费率",   "en": "Funding Rate",           "zh-tw": "資金費率"},
}

_DN_UNSET = object()   # 批212：display_name_json 未传哨兵——与显式 None(清空) 区分

# 其余 DataKind（fundamental_daily / funding_rate / adj_factor 等）能通过词表校验但
# 没有消费者——写侧拒收，避免「声明了却静默不供给」到启动才炸。
SUPPLIED_NEEDS: frozenset[str] = frozenset({
    "bar_minute", "bar_daily", "bar_1min", "bar_5min", "bar_15min",
    "bar_30min", "bar_1h", "bar_4h", "static_list",
    "tick_trade", "tick_orderbook",   # 批203 tick_factor 输入
})


def validate_supplied_needs(needs: dict | None) -> None:
    """写侧校验：needs 的键必须落在 SUPPLIED_NEEDS 内。抛 ValueError（路由 400 化）。"""
    bad = sorted(k for k in (needs or {}) if k not in SUPPLIED_NEEDS)
    if bad:
        raise ValueError(
            f"needs 含暂不供给的数据类型: {bad}（当前只供给 "
            f"{sorted(SUPPLIED_NEEDS)}；其余类型声明了也不会被填充）")


def merge_needs(needs: dict | None, needs_history: int) -> dict[str, int]:
    """装饰器/DB load 双侧统一的糖映射：needs_history: int 糖＝needs={"bar_minute": N}。

    显式 needs 优先——同名键 bar_minute 以 needs 为准（needs_history 兜底 0=不加键）。
    """
    merged: dict[str, int] = {}
    if needs_history:
        merged["bar_minute"] = int(needs_history)
    merged.update(validate_needs(needs))
    return merged


def register_factor(name: str, *, category: str = "custom", needs_history: int = 0,
                    needs: dict[str, int] | None = None,
                    selectable: bool = True, **kwargs):
    """装饰器：将因子类注册到全局注册表。

    needs_history: 需要的历史窗口大小。0=静态因子（只用当前 bar，可用于标的筛选+策略）；
                   >0=动态因子（需要历史窗口，只能用于策略，不能用于标的筛选）。
                   等价糖：needs={"bar_minute": N}（显式 needs 优先）。
    needs: 多维数据依赖声明。键 ∈ DATA_KINDS（contract.py 唯一词表），
           非法键/L2 占位键抛 NeedsError（fail-fast——启动期响亮失败，不静默不供给）。

    Usage:
        注册 DSL 引擎（业务因子写在因子页，存 factor_def）：
        @register_factor("dsl", category="custom", description="...", selectable=False)
        class DSLFactor(Factor):
            ...
    """
    final_needs = merge_needs(needs, needs_history)
    # 糖值回写：web/标的筛前面消费 needs_history（静态/动态档），以合并结果为准
    needs_history = final_needs.get("bar_minute", 0)

    def wrapper(cls):
        _SOURCE_REGISTERED.add(name)
        _FACTOR_REGISTRY[name] = {
            "cls": cls,
            "name": name,
            "category": category,
            "params": kwargs.get("params", {}),
            "description": kwargs.get("description", cls.__doc__ or ""),
            "is_custom": False,
            "needs_history": needs_history,
            "needs": final_needs,
            "selectable": selectable,
        }
        return cls
    return wrapper


REQUIRED_TEMPLATES: frozenset[str] = frozenset({
    "double_low", "ma_dev", "rsi", "volume_ratio", "funding_rate",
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
                "SELECT name, template_key FROM factor_def WHERE template_key IS NOT NULL"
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
    "name", "category", "params", "code", "description", "is_custom",
    "needs_history", "needs", "type", "read_only", "template_key",
    "derived_from", "display_name_json", "selectable",
})


def list_factors(category: str | None = None, static_only: bool = False) -> list[dict]:
    """列出已注册的因子（只返数据字段——cls 是 Python 类对象，不得下发）。

    category: 按 category 过滤
    static_only: True 只返回静态因子（needs_history=0），用于标的筛选引擎
    """
    items = [e for e in _FACTOR_REGISTRY.values() if e.get("selectable", True)]
    if category:
        items = [i for i in items if i["category"] == category]
    if static_only:
        items = [i for i in items if i.get("needs_history", 0) == 0]
    return [{k: v for k, v in i.items() if k in _LIST_DATA_KEYS} for i in items]


def get_factor(name: str) -> dict | None:
    return _FACTOR_REGISTRY.get(name)


def aggregate_needs(strategy) -> dict[str, int]:
    """策略装载时聚合全部因子的 needs：逐 kind 取 max。

    入参=Strategy 实例（含 config.factors / _factors）。三条取 needs 通道按序回退：
      ① 因子注册表 entry["needs"]（装饰器注册/load 闭环写入——含 DSL）；
      ② DSLFactor 实例自身（内联 dsl: 因子不进注册表，validate_dsl_expr 现算）；
      ③ needs_history 糖升格（旧 entry 无 needs 键的兜底）。
    策略 Python 代码模式（PythonStrategy 不走因子注册表）⇒ 空声明（暖机落基线窗，
    其窗口需求由用户代码 get_history(n) 自理）。
    """
    agg: dict[str, int] = {}
    for fc in getattr(getattr(strategy, "config", None), "factors", None) or []:
        name = fc.get("name", "")
        if name.startswith("dsl:"):
            try:
                n = validate_dsl_expr(fc.get("expr", ""))
            except Exception:
                n = 0
            if n > 0:
                k = "bar_minute"
                agg[k] = max(agg.get(k, 0), n)
            continue
        entry = _FACTOR_REGISTRY.get(name)
        if entry is None:
            continue
        needs = entry.get("needs")
        if not needs:
            needs = merge_needs(None, entry.get("needs_history", 0))
        for k, v in needs.items():
            agg[k] = max(agg.get(k, 0), int(v))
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

    needs JSONB 列读侧——NULL≡旧 int 糖自动升格
    {"bar_minute": int(needs_history)}；非 NULL 走 merge_needs 规整（非法键
    warning 跳过该因子不炸进程——与坏代码因子同档处理，写侧已拦）。
    """
    loaded = []
    try:
        from ..data_platform.db import get_conn
        with get_conn() as conn:
            # 批212 P1：列存在性探测——未迁移库/降级 schema 下 SELECT 12 列会整表加载失败
            # （外层 except 吞掉→所有因子静默消失）。缺列时走 11 列兼容分支并显式告警。
            has_dn = bool(conn.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name='factor_def' AND column_name='display_name_json'"
            ).fetchone())
            if has_dn:
                rows = conn.execute(
                    "SELECT name, category, description, code, params, needs_history, type, needs, "
                    "template_key, read_only, derived_from, display_name_json FROM factor_def"
                ).fetchall()
            else:
                _logger.warning("factor_def 缺 display_name_json 列（未迁移 0204）——"
                                "显示名回退 name，请尽快跑迁移")
                rows = [tuple(r) + (None,) for r in conn.execute(
                    "SELECT name, category, description, code, params, needs_history, type, needs, "
                    "template_key, read_only, derived_from FROM factor_def"
                ).fetchall()]
        import functools
        import json as _json
        for name, category, description, code, params, needs_history, ftype, needs_raw, \
                template_key, read_only, derived_from, display_name_json in rows:
            import json
            # 批213：读取层归一——未迁移/回滚环境残留 python 一律当 bar_factor
            if ftype == "python":
                ftype = "bar_factor"
            try:
                params_dict = json.loads(params) if isinstance(params, str) else (params or {})
                # 糖映射 load 侧：NULL needs 列 ≡ {"bar_minute": int 列值}
                if needs_raw is None:
                    final_needs = merge_needs(None, int(needs_history or 0))
                elif isinstance(needs_raw, str):
                    final_needs = merge_needs(_json.loads(needs_raw), int(needs_history or 0))
                elif isinstance(needs_raw, dict):
                    final_needs = merge_needs(needs_raw, int(needs_history or 0))
                else:
                    raise NeedsError(f"needs 列类型非法: {type(needs_raw).__name__}")
                needs_history = final_needs.get("bar_minute", 0)
                if ftype == "bar_factor":
                    _enforce_calc_needs(code, final_needs)   # 坏行启动期跳过
                    _enforce_series_needs(code, final_needs) # 批200：坏行启动期跳过
                # 批212：预装因子显示名取代码底座（只读无 DB 写入路径，单真源）
                if isinstance(display_name_json, str):
                    try:
                        display_name_json = _json.loads(display_name_json)
                    except (ValueError, TypeError):
                        display_name_json = {}
                if not display_name_json and name in FACTOR_LABEL_BASE:
                    display_name_json = dict(FACTOR_LABEL_BASE[name])
                if ftype == "dsl":
                    # DSL 因子：静态校验（坏表达式启动期跳过并 warning，不炸进程）
                    # + partial 注册（entry["cls"]() 保持零参调用语义）
                    n = validate_dsl_expr(code)
                    _FACTOR_REGISTRY[name] = {
                        "cls": functools.partial(DSLFactor, name, code),
                        "name": name,
                        "category": category or "custom",
                        "params": {"expr": code},
                        "code": code,   # 行内试算读取原始 code
                        "description": description or "",
                        "is_custom": True,
                        "needs_history": n,
                        # DSL 窗口=表达式静态校验（bar_minute 真源），
                        # 但 DB needs 列的其余键（bar_daily 等）不得丢——以 final_needs
                        # 为底、n 覆盖 bar_minute（表达式是分钟窗唯一真源）。
                        "needs": {**final_needs, "bar_minute": n},
                        "type": "dsl",
                        "read_only": bool(read_only), "template_key": template_key,
                        "derived_from": derived_from,
                        "display_name_json": display_name_json or {}, "selectable": True,
                    }
                else:
                    factor_cls = _make_factor_class(name, code, params_dict)
                    _FACTOR_REGISTRY[name] = {
                        "cls": factor_cls,
                        "name": name,
                        "category": category or "custom",
                        "params": params_dict,
                        "code": code,   # 行内试算读取原始 code
                        "description": description or "",
                        "is_custom": True,
                        "needs_history": int(needs_history or 0),
                        "needs": final_needs,   # 多维声明（NULL 列=糖升格结果）
                        "type": ftype,          # 批203：type 与 DB 同源（bar_factor/tick_factor）
                        "read_only": bool(read_only), "template_key": template_key,
                        "derived_from": derived_from,
                        "display_name_json": display_name_json or {}, "selectable": True,
                    }
                loaded.append(name)
            except Exception as e:
                _logger.warning("加载自定义因子 %s 失败: %s", name, e)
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


def register_custom_factor(name: str, category: str, code: str,
                            description: str = "", params: dict | None = None,
                            needs_history: int = 0, ftype: str = "bar_factor",
                            needs: dict | None = None, *,
                            template_key: str | None = None,
                            derived_from: str | None = None,
                            owner_user_id: str | None = None,
                            display_name_json: dict | None | object = _DN_UNSET,
                            upsert: bool = True) -> dict:
    """创建或更新自定义因子：编译代码 → 写 DB → 进注册表。

    ftype="dsl"：code=受限表达式——静态校验（validate_dsl_expr）+needs_history=最大窗口 n；
    不走 python 编译。
    needs：多维数据依赖声明，键 ∈ DATA_KINDS——非法键/L2 占位键抛
    NeedsError（ValueError 子类，路由 400 链零改动收编）。与 needs_history 糖
    合并（显式 needs 优先）后写 needs JSONB 列——重启 load 不丢。
    Returns: {"id": int, "name": str, ...}
    """
    if name.startswith("dsl:") or name == "dsl":
        raise ValueError("因子名禁用 dsl: 前缀与 dsl 本名（内联 DSL 路径保留字/内置注册键）")
    if display_name_json is not _DN_UNSET and display_name_json is not None \
            and not isinstance(display_name_json, dict):
        raise ValueError("display_name_json 须为对象（per-locale 显示名）")
    if ftype == "python":   # 批213：显式遗留别名也归一（clone 存量 python 行）
        ftype = "bar_factor"
    if ftype not in ("bar_factor", "dsl", "tick_factor", None):
        raise ValueError(f"未知因子类型: {ftype}（bar_factor|dsl|tick_factor）")
    if ftype is None:
        # 调用方不带 type 时读存量行，避免 DSL 因子被误当 python 编译
        try:
            from ..data_platform.db import get_conn as _gc
            with _gc() as _conn:
                _r = _conn.execute("SELECT type FROM factor_def WHERE name=%s", (name,)).fetchone()
            ftype = (_r[0] if _r else None) or "bar_factor"
            if ftype == "python":   # 批213：存量 python 行归一
                ftype = "bar_factor"
        except Exception:
            ftype = "bar_factor"

    # 1. 校验（python=编译安全 / dsl=表达式静态校验）
    if ftype == "dsl":
        needs_history = validate_dsl_expr(code)
        params = {"expr": code}
        factor_cls = None
    else:
        factor_cls = _make_factor_class(name, code, params or {})

    # 糖合并（DSL 的窗口 n 也并进来；显式 needs 优先）+ 词表校验
    final_needs = merge_needs(needs, int(needs_history or 0))
    validate_supplied_needs(final_needs)
    if ftype == "bar_factor":
        _enforce_calc_needs(code, final_needs)      # 写侧绑定 calc 窗口与 needs
        _enforce_series_needs(code, final_needs)    # 批200：写侧绑定 series 窗口与 needs
    needs_history = final_needs.get("bar_minute", 0)

    # 2. 写 DB
    import json

    from ..data_platform.db import get_conn
    params_json = json.dumps(params or {})
    needs_json = json.dumps(final_needs) if final_needs else None   # 空声明存 NULL
    with get_conn() as conn:
        # 批212 P1：写侧同样探测列——未迁移库张列写会 UndefinedColumn 500
        has_dn = bool(conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name='factor_def' AND column_name='display_name_json'"
        ).fetchone())
        # 批214 expand：新列可能未迁移——缺列时回退旧列 SQL（保住 0204 环境兼容）
        has_id = bool(conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name='factor_def' AND column_name='identifier'"
        ).fetchone())
        cur = conn.execute(
            "SELECT id, read_only FROM factor_def WHERE name=%s", (name,)
        )
        existing = cur.fetchone()
        if existing and existing[1]:
            raise ValueError("FACTOR_READONLY：预装因子不可修改，请复制后编辑")
        if existing and not upsert:
            raise ValueError("FACTOR_NAME_EXISTS：因子名已存在")
        if existing:
            if display_name_json is _DN_UNSET:
                conn.execute(
                    ("UPDATE factor_def SET category=%s, description=%s, code=%s, params=%s, "
                     "needs_history=%s, type=%s, needs=%s, updated_at=now() WHERE name=%s"
                     if not has_id else
                     "UPDATE factor_def SET category=%s, domain=%s, description=%s, code=%s, params=%s, "
                     "needs_history=%s, type=%s, needs=%s, identifier=%s, updated_at=now() WHERE name=%s"),
                    ((category, description, code, params_json, needs_history, ftype,
                      needs_json, name) if not has_id else
                     (category, category, description, code, params_json, needs_history, ftype,
                      needs_json, name, name)),
                )
            elif not has_dn:
                _logger.warning("factor_def 缺 display_name_json 列——显示名写跳过，请跑迁移 0204")
                conn.execute(
                    "UPDATE factor_def SET category=%s, description=%s, code=%s, params=%s, "
                    "needs_history=%s, type=%s, needs=%s, updated_at=now() WHERE name=%s",
                    (category, description, code, params_json, needs_history, ftype,
                     needs_json, name),
                )
            else:
                # 双写：旧列权威 + 新列影子写（同值同源）；name_json 未传时不动（保留存量）
                if display_name_json is _DN_UNSET:
                    conn.execute(
                        "UPDATE factor_def SET category=%s, description=%s, code=%s, params=%s, "
                        "needs_history=%s, type=%s, needs=%s, updated_at=now() WHERE name=%s"
                        if not has_id else
                        "UPDATE factor_def SET category=%s, domain=%s, description=%s, code=%s, "
                        "params=%s, needs_history=%s, type=%s, needs=%s, identifier=%s, "
                        "updated_at=now() WHERE name=%s",
                        (category, description, code, params_json, needs_history, ftype,
                         needs_json, name) if not has_id else
                        (category, category, description, code, params_json, needs_history,
                         ftype, needs_json, name, name),
                    )
                else:
                    conn.execute(
                        "UPDATE factor_def SET category=%s, description=%s, code=%s, params=%s, "
                        "needs_history=%s, type=%s, needs=%s, display_name_json=%s::jsonb, "
                        "updated_at=now() WHERE name=%s"
                        if not has_id else
                        "UPDATE factor_def SET category=%s, domain=%s, description=%s, code=%s, "
                        "params=%s, needs_history=%s, type=%s, needs=%s, identifier=%s, "
                        "display_name_json=%s::jsonb, name_json=%s::jsonb, "
                        "updated_at=now() WHERE name=%s",
                        (category, description, code, params_json, needs_history, ftype, needs_json,
                         json.dumps(display_name_json) if display_name_json else None, name)
                        if not has_id else
                        (category, category, description, code, params_json, needs_history,
                         ftype, needs_json, name,
                         json.dumps(display_name_json) if display_name_json else None,
                         json.dumps(display_name_json) if display_name_json else None, name),
                    )
            fid = existing[0]
        elif not has_dn:
            _logger.warning("factor_def 缺 display_name_json 列——显示名写跳过，请跑迁移 0204")
            cur = conn.execute(
                "INSERT INTO factor_def (name, category, description, code, params, "
                "needs_history, type, needs, template_key, derived_from, owner_user_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (name, category, description, code, params_json, needs_history, ftype,
                 needs_json, template_key, derived_from, owner_user_id),
            )
            fid = cur.fetchone()[0]
        else:
            cur = conn.execute(
                ("INSERT INTO factor_def (name, category, description, code, params, "
                 "needs_history, type, needs, template_key, derived_from, owner_user_id, "
                 "display_name_json) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING id"
                 if not has_id else
                 "INSERT INTO factor_def (name, identifier, category, domain, description, code, "
                 "params, needs_history, type, needs, template_key, derived_from, owner_user_id, "
                 "display_name_json, name_json) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb) RETURNING id"),
                ((name, category, description, code, params_json, needs_history, ftype,
                  needs_json, template_key, derived_from, owner_user_id,
                  json.dumps(display_name_json) if isinstance(display_name_json, dict)
                  and display_name_json else None) if not has_id else
                 (name, name, category, category, description, code, params_json, needs_history,
                  ftype, needs_json, template_key, derived_from, owner_user_id,
                  json.dumps(display_name_json) if isinstance(display_name_json, dict)
                  and display_name_json else None,
                  json.dumps(display_name_json) if isinstance(display_name_json, dict)
                  and display_name_json else None)),
            )
            fid = cur.fetchone()[0]
        conn.commit()

    # display_name_json 未传 → 读存量（缺键=保留，与 ftype=None 同范式）
    if display_name_json is _DN_UNSET:
        try:
            from ..data_platform.db import get_conn as _gc2
            with _gc2() as _c2:
                _r2 = _c2.execute(
                    "SELECT display_name_json FROM factor_def WHERE name=%s", (name,)).fetchone()
            display_name_json = (_r2[0] if _r2 else None) or {}
        except Exception:
            display_name_json = {}

    # 3. 更新注册表（dsl=partial 零参调用，与 load_factors_from_db 同形——POST 后
    # 同进程立即可用，不等重启）
    if ftype == "dsl":
        import functools
        _FACTOR_REGISTRY[name] = {
            "cls": functools.partial(DSLFactor, name, code),
            "name": name, "category": category, "params": {"expr": code},
            "code": code,   # 行内试算读取原始 code
            "description": description, "is_custom": True,
            "needs_history": needs_history, "type": "dsl",
            "needs": final_needs,
            "read_only": False, "template_key": None, "derived_from": derived_from,
            "display_name_json": display_name_json or {}, "selectable": True,
        }
    else:
        _FACTOR_REGISTRY[name] = {
            "cls": factor_cls,
            "name": name, "category": category, "params": params or {},
            "code": code,   # 行内试算读取原始 code
            "description": description, "is_custom": True,
            "needs_history": needs_history, "type": ftype,   # 批209 修：与 DB/重载同源
            "needs": final_needs,
            "read_only": False, "template_key": None, "derived_from": derived_from,
            "display_name_json": display_name_json or {}, "selectable": True,
        }
    return {"id": fid, "name": name, "category": category, "is_custom": True,
            "needs_history": needs_history, "needs": final_needs,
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
        conn.execute("DELETE FROM factor_def WHERE name=%s", (name,))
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
                 drive_freq: DriveFreqToken | None = None, drive_rows: list[dict] | None = None):
        self.close = close
        self.high = high
        self.low = low
        self.open = open
        self.volume = volume
        self.symbol = symbol
        self.bar_ts = bar_ts   # P2：时点约束（double_low 防前视）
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
        """批203 tick_factor：取最近 n 条事件（name=tick_trade/tick_orderbook）。"""
        if self.data is None or not hasattr(self.data, "tick_series"):
            raise SeriesUnavailable("tick_factor 无事件供给（data store 未注入）")
        return self.data.tick_series(name, n)

    def tick_stat(self, name: str, window: int, func: str = "obi") -> float:
        """批203：平台白名单 tick 统计（当前只 obi=订单簿失衡，∈[-1,1]）。"""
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
                  data=None, calc=None, drive_freq=None) -> BarContext:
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
    if calc is None and data is not None:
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
        drive_freq=drive_token, drive_rows=history)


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
    （DSL 因子 needs_history 由此定，补 0 会误标静态因子）。
    """
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"DSL 表达式语法错误: {e}") from e
    return _preprocess_dsl_tree(tree)


@register_factor("dsl", category="custom", description="受限 DSL 表达式因子（引擎，不作为可选因子）",
                 needs_history=0, selectable=False)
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
class DoubleLowFactor(Factor):
    def compute(self, ctx: BarContext) -> float:
        # 双低真实现（非 -close 占位）。
        # 双低 = 转债价格 + (转债价格/转股价值 − 1)×100；转股价值 = 100 × 正股昨收 / 转股价。
        # 数据：convertible_terms.terms JSON {conv_price, stk_code} + bar_1d 正股最近 close。
        # 查不到条款/正股价 → 返回价格本身（溢价项记 0——低价格债券仍排前，弱化但可用，告警一次）。
        import json as _json

        from ..data_platform.db import get_conn
        from ..data_platform.schema import to_vt_symbol
        sym = getattr(ctx, "symbol", None) or ""
        if not sym:
            return ctx.close
        # 正股价必须 <= 当前 bar 时点，否则回测用到未来数据。ctx.bar_ts 由 Strategy 传入。
        bar_ts = getattr(ctx, "bar_ts", None)
        try:
            with get_conn() as conn:
                cur = conn.execute("SELECT terms FROM convertible_terms WHERE ts_code=%s", (sym,))
                row = cur.fetchone()
                if not row or not row[0]:
                    return ctx.close
                terms = _json.loads(row[0]) if isinstance(row[0], str) else (row[0] or {})
                conv_price = float(terms.get("conv_price") or 0)
                stk = terms.get("stk_code") or ""
                if not conv_price or not stk:
                    return ctx.close
                stk_vt = to_vt_symbol(stk)
                cur = conn.execute(
                    "SELECT close FROM bar_1d WHERE symbol=%s AND (%s IS NULL OR ts <= %s) "
                    "ORDER BY ts DESC LIMIT 1", (stk_vt, bar_ts, bar_ts))
                r2 = cur.fetchone()
                if not r2 or not r2[0]:
                    return ctx.close
                parity = 100.0 * float(r2[0]) / conv_price   # 转股价值
                premium = (ctx.close / parity - 1) * 100 if parity > 0 else 0.0
                return ctx.close + premium
        except Exception:
            return ctx.close


# 占位因子的参考实现（真源在 factor_def）；本类不注册，供 parity 对照。
class FundingRateFactor(Factor):
    def compute(self, ctx: BarContext) -> float:
        return 0.0

# --- 因子跨品类兼容性校验 ---

# 市场品类 -> 可用因子 category 映射
CATEGORY_COMPAT = {
    "astock":     ["trend", "fundamental", "meanrev", "custom"],
    "convertible": ["trend", "convertible", "meanrev", "custom"],
    "etf":        ["trend", "meanrev", "custom"],
    "crypto":     ["trend", "crypto", "meanrev", "custom"],
    "unknown":    ["trend", "meanrev", "custom"],
}
# custom = 通用自定义因子（Web 新建默认品类）——全市场可用；不在此表=保存策略 400。

# 因子 -> 品类专用（只限该品类可用）
FACTOR_EXCLUSIVE = {
    "double_low": "convertible",
    "funding_rate": "crypto",
}


# 品类 → 因子兼容类（真源：security_master.category）
CATEGORY_TO_FACTOR_CLASS = {
    "stock": "astock",
    "listed_fund": "etf", "fund": "etf", "reits": "etf",   # 正名键：etf 是内部因子类标识
    "convertible": "convertible",
    "perp": "crypto",
}


def _factor_class_of(vt_symbol: str) -> str:
    """标的品类 → 因子兼容类（读 security_master.category 真源，非前缀判断）。

    无档/读库失败 → 前缀后缀兜底（沿用原 detect_category 逻辑，防未入库标的——尤其加密
    未同步——因子校验误锁死）；再兜 "unknown"。
    """
    try:
        from src.data_platform.security_master import SMClient
        attr = SMClient().get(vt_symbol)
        if attr:
            return CATEGORY_TO_FACTOR_CLASS.get(attr.category, "unknown")
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    sym = vt_symbol.upper()
    if any(x in sym for x in (".XBIN", ".XOKX", ".BINANCE", ".OKX", "PERP")):
        return "crypto"
    code = sym.split(".")[0]
    if code.startswith(("11", "12")):
        return "convertible"
    if code.startswith(("15", "16", "51", "52")):
        return "etf"
    if any(x in sym for x in (".XSHG", ".XSHE", ".BJSE", ".SHSE", ".SZSE", ".BSE")):
        return "astock"
    return "unknown"


def filter_factors_by_category(factors: list[dict], category: str) -> tuple[list[dict], list[dict]]:
    """按品类过滤因子。

    Returns: (compatible, incompatible)
    """
    allowed_cats = CATEGORY_COMPAT.get(category, ["trend", "meanrev"])
    compatible = []
    incompatible = []
    for f in factors:
        name = f.get("name", "").replace("dsl:", "")
        # 专用因子检查
        if name in FACTOR_EXCLUSIVE:
            if FACTOR_EXCLUSIVE[name] == category:
                compatible.append(f)
            else:
                incompatible.append(f)
            continue
        # 按 category 检查
        entry = get_factor(name)
        if entry:
            if entry["category"] in allowed_cats:
                compatible.append(f)
            else:
                incompatible.append(f)
        else:
            # DSL 或未知因子，默认兼容
            compatible.append(f)
    return compatible, incompatible


def validate_strategy_factors(vt_symbol: str, factor_configs: list[dict]) -> dict:
    """校验策略配置的因子是否与标的品类兼容。

    Returns: {"valid": bool, "category": str, "compatible": [...], "incompatible": [...]}
    """
    category = _factor_class_of(vt_symbol)
    compatible, incompatible = filter_factors_by_category(factor_configs, category)
    return {
        "valid": len(incompatible) == 0,
        "category": category,
        "compatible": compatible,
        "incompatible": incompatible,
        "message": f"标的品类={category}，不兼容因子: {[f['name'] for f in incompatible]}" if incompatible else "全部兼容",
    }
