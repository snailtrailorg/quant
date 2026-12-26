"""策略框架 · Strategy 基类 + 信号聚合 + Python 代码模式。

所有策略（A股分析/可转债场内基金/加密合约）共用此基类，差异下沉到 ExecutionAdapter。
Python 代码模式（#15）允许用户写自定义 on_bar 逻辑，替代 DSL 因子组合。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum


from .broker import record_broker_usage
from .factor import BarContext, DSLFactor, Factor, SeriesUnavailable, _check_ast_blacklist, build_bar_ctx, get_factor

logger = logging.getLogger("strategy")

MAX_FREQS = 5   # 批203 §4.4 事件风暴防护：单策略声明的多周期 freq 数上限

# Python 策略沙箱唯一 builtins 白名单（on_bar / on_tick 共用；不含 import/open/__builtins__）
_PY_SAFE_BUILTINS: dict = {
    "abs": abs, "max": max, "min": min, "sum": sum,
    "round": round, "float": float, "int": int,
    "len": len, "range": range, "list": list, "dict": dict,
    "str": str, "bool": bool, "True": True, "False": False, "None": None,
    "print": print,  # print 无害（stdout 到 journal）
    # 标准异常类：ctx.get_factor 暖机前抛 SeriesUnavailable(ValueError)，用户代码需可捕获
    "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError, "RuntimeError": RuntimeError,
    "TimeoutError": TimeoutError, "ZeroDivisionError": ZeroDivisionError,
    "ArithmeticError": ArithmeticError, "LookupError": LookupError,
}


# ——— 信号定义 ———

class Action(Enum):
    BUY = 1
    SELL = 2
    HOLD = 0


@dataclass
class Signal:
    action: Action
    score: float = 0.0
    symbol: str = ""
    volume: float = 0.0
    price: float = 0.0
    reason: str = ""
    # ActionSignal 扩展（#3，策略表单可配）
    volume_type: str = "SHARES"  # SHARES（股数）/ PERCENT（资金百分比，需账户资产）/ ALL_IN（全仓）
    price_type: str = "LIMIT"    # MARKET（市价）/ LIMIT（限价）
    order_validity: str = "DAY"  # DAY / GTC
    intent_id: int | None = None      # 批239：延迟意图归属（正式字段）
    slice_index: int | None = None    # 批239：live 切片序号（paper 为 None）
    not_after_ts: float | None = None # 批239：命令最晚执行 epoch（秒）
    origin_source: str = ""           # 批240：显式事件触发源
    origin_event_ts: str = ""         # 批240：事件时刻 ISO
    origin_knowledge_ts: str = ""     # 批240：知识时刻 ISO
    vol_explicit: bool = False        # 批240：代码显式传入 volume（冻结股数）
    exec_meta: dict | None = None     # 批240：结构化执行审计元数据

    @property
    def _vol_explicit(self) -> bool:
        return self.vol_explicit


# ——— 信号聚合 ———

@dataclass
class SignalAggregator:
    weights: dict[str, float] = field(default_factory=dict)
    threshold_buy: float = 0.3
    threshold_sell: float = -0.3
    method: str = "weighted_sum"

    def aggregate(self, factor_values: dict[str, float]) -> Signal:
        """因子值 → 买卖信号（P2-3 统一：加权平均——除 w_sum，分数恒 [-1,1]，阈值可比；
        P2-4：未配置权重的因子 fail-closed，不静默按 1.0）。"""
        score = 0.0
        w_sum = 0.0
        for name, val in factor_values.items():
            if name not in self.weights:
                raise ValueError(f"因子 {name} 未配置权重（与 config.factors 不一致）")
            w = self.weights[name]
            score += val * w
            w_sum += w
        if w_sum > 0:
            score /= w_sum

        if score > self.threshold_buy:
            return Signal(action=Action.BUY, score=score, reason=f"score={score:.3f} > {self.threshold_buy}")
        elif score < self.threshold_sell:
            return Signal(action=Action.SELL, score=score, reason=f"score={score:.3f} < {self.threshold_sell}")
        return Signal(action=Action.HOLD, score=score)


# ——— 策略配置 Schema ———

@dataclass
class StrategyConfig:
    id: str
    name: str
    type: str  # "combo"（因子组合） / "python"（Python 代码）
    symbol: str
    adapter: str  # "xtp"（可转债/场内基金/A股股票，中泰XTP）/ "binance_perp" / "okx_perp"
    enabled: bool = True
    factors: list[dict] = field(default_factory=list)  # [{"name":"preset_ma_dev","weight":0.6,"params":{}}, ...]
    aggregator: dict = field(default_factory=lambda: {"method":"weighted_sum","threshold_buy":0.3,"threshold_sell":-0.3})
    risk: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)
    drive_freq: str = "bar_minute"   # 批200：on_bar 驱动频率（按标的可由 symbol_params 覆盖）
    # 批203 通用多周期：策略声明要哪些 freq（空=单频走 drive_freq）+ tick 订阅
    freqs: list[str] = field(default_factory=list)   # 如 ["bar_1min","bar_5min"]
    subscribes_tick: bool = False                     # 是否订阅 tick 流
    trigger_on: str | None = None                     # 批231：多事件源 combo 显式触发源（事件源 token 或 any）
    # 批202 旧配置兼容（DB 存量行仍读这两列，构造后映射为 freqs）
    signal_freq: str = ""
    exec_freq: str = ""
    # 批235：执行时点声明（''=auto 按市场默认；immediate/next_open/next_vwap）；N=1..60 仅 next_vwap 生效
    exec_timing: str = ""
    exec_vwap_min: int = 5
    # 任务级执行规则（数量方式/价格类型/有效期）；缺省时回退旧 params 字段（兼容旧配置/测试）
    execution_rules: dict | None = None


# ——— Strategy 基类 ———

# --- 参数定义系统（parameter_defs 校验 + 默认值合并） ---

_PARAM_TYPES = {"number", "boolean", "string", "select"}


def validate_parameter_defs(defs):
    """校验 parameter_defs 结构。返回错误描述，None 表示合法。
    批36a-4（用户裁定=必填一步到位）：number 型 defs 的 min/max 必填+交叉校验
    （min<max、default∈[min,max]、step>0）——存量空 defs 零影响（无条目无校验）。"""
    if not isinstance(defs, list):
        return "parameter_defs 必须是数组"
    names = set()
    for d in defs:
        if not isinstance(d, dict):
            return "参数定义必须是对象"
        name = d.get("name")
        if not name or not isinstance(name, str):
            return "参数定义缺 name 字段"
        if name in names:
            return f"参数名重复: {name}"
        names.add(name)
        ptype = d.get("type", "number")
        if ptype not in _PARAM_TYPES:
            return f"参数 {name} 类型不支持: {ptype}（可选: {', '.join(_PARAM_TYPES)}）"
        if "default" not in d:
            return f"参数 {name} 缺 default 字段"
        if ptype == "select" and not d.get("options"):
            return f"select 参数 {name} 缺 options"
        if ptype == "number":   # 批36a-4 立法
            lo, hi = d.get("min"), d.get("max")
            if lo is None or hi is None:
                return f"参数 {name} 缺最小值/最大值（min/max 必填——防无界参数进实盘）"
            if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)) \
                    or isinstance(lo, bool) or isinstance(hi, bool) \
                    or lo != lo or hi != hi:   # A-P1-3 顺手：NaN 不可为界（lo!=lo 即 NaN 判定）
                return f"参数 {name} 的 min/max 必须是有限数字"
            if lo >= hi:
                return f"参数 {name} 最小值须小于最大值（当前 {lo} ≥ {hi}）"
            dv = d.get("default")
            if isinstance(dv, (int, float)) and not isinstance(dv, bool) \
                    and not (lo <= dv <= hi):
                return f"参数 {name} 默认值 {dv} 不在 [{lo}, {hi}] 内"
            st = d.get("step")
            if st is not None and (not isinstance(st, (int, float)) or isinstance(st, bool) or st <= 0):
                return f"参数 {name} 步进须为正数"
    return None


def build_default_params(defs):
    """从 parameter_defs 构建默认参数值 dict。"""
    result = {}
    for d in (defs or []):
        v = d.get("default")
        if v is None:
            continue
        result[d["name"]] = v
    return result


def validate_params_against_defs(params, defs):
    """按 parameter_defs 校验参数值类型/范围。返回错误描述，None 表示合法。"""
    defs_by_name = {d["name"]: d for d in (defs or [])}
    for name, val in params.items():
        if name == "parameter_defs":
            continue
        if name not in defs_by_name:
            continue
        d = defs_by_name[name]
        ptype = d.get("type", "number")
        if ptype == "number":
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                return f"参数 {name} 必须是数字，实际: {type(val).__name__}"
            if "min" in d and val < d["min"]:
                return f"参数 {name}={val} 低于最小值 {d['min']}"
            if "max" in d and val > d["max"]:
                return f"参数 {name}={val} 超过最大值 {d['max']}"
        elif ptype == "boolean":
            if not isinstance(val, bool):
                return f"参数 {name} 必须是布尔，实际: {type(val).__name__}"
        elif ptype == "string":
            if not isinstance(val, str):
                return f"参数 {name} 必须是字符串，实际: {type(val).__name__}"
        elif ptype == "select":
            valid_vals = [o.get("value") for o in d.get("options", [])]
            if val not in valid_vals:
                return f"参数 {name}={val} 不在可选项 {valid_vals}"
    return None


# 批 175d：双写候选统一由 `quant_common.symbology.aliases` 提供（唯一别名表），
# 本模块不再自持映射（原 `_VT_EXCHANGE_ALIASES`/`position_symbol_candidates` 删除）。


class Strategy:
    """统一策略基类。所有策略（A股分析/可转债场内基金/加密合约）继承此基类。"""

    # 批 119 数据面实例态（runner/worker 注入；基类只读不拉——分层：strategy 层不触数据层）。
    # **类属性声明**（非 __init__）——PythonStrategy 等子类有独立 __init__ 不经基类链，
    # 类属性默认值保证任何子类实例未注入时读到的都是安全缺省（None/False=不供给）。
    _daily_history: list[dict] | None = None
    _static = None
    _supply_degraded = False
    _daily_n: int = 0
    _factor_data = None      # 批197：ctx.data 门面（runner/回测注入；层不触数据层）
    calc = None              # 批199：ctx.calc 门面（默认无；build_bar_ctx 从 data 派生）
    _drive_freq = "bar_minute"  # 批200：缺省驱动频率（逐标的由 _resolve_drive_freq 覆盖）
    # 批203 通用多周期：freq 声明（类属性，子类可覆写）
    freqs: list[str] = []
    subscribes_tick: bool = False

    def __init__(self, config: StrategyConfig, adapter):
        self.id = config.id
        self.symbol = config.symbol
        self.config = config
        from .execution_rules import legacy_execution_rules, normalize_execution_rules
        if isinstance(getattr(config, "execution_rules", None), dict) and config.execution_rules:
            self._execution_rules = normalize_execution_rules(config.execution_rules, strict=False)
        else:
            self._execution_rules = legacy_execution_rules(getattr(config, "params", None))
        self._drive_freq = getattr(config, "drive_freq", None) or "bar_minute"  # 批200
        self.freqs = list(getattr(config, "freqs", None) or [])
        # 批203：兼容已上产批202 的旧配置（signal_freq/exec_freq → freqs 映射）
        _legacy_sig = getattr(config, "signal_freq", "") or ""
        _legacy_exec = getattr(config, "exec_freq", "") or ""
        if (_legacy_sig or _legacy_exec) and not self.freqs:
            self.freqs = [f for f in dict.fromkeys([_legacy_exec, _legacy_sig]) if f]
            logger.info("批202 MTF 旧配置映射为 freqs=%s（策略 %s）", self.freqs, self.id)
        if len(self.freqs) > MAX_FREQS:
            raise ValueError(f"freqs 最多 {MAX_FREQS} 个（事件风暴防护）：{self.freqs}")
        self.subscribes_tick = bool(getattr(config, "subscribes_tick", False))
        self.adapter = adapter
        self.order_dispatcher = None    # 批240：回测实例级下单分派器（替代全局 monkey-patch）
        self.portfolio_provider = None  # 批240：正式组合快照 provider（替代 _bt_portfolio_provider）
        self.account_id = None   # D2：account 身份（runner 注入；None=读方 fail-closed 不混仓）
        self._factors: list[Factor] = []
        weights = {}
        for f in config.factors:
            name = f["name"]
            if "weight" not in f:
                raise ValueError(f"因子 {name} 缺 weight（P2-4：必须显式填，不允许静默按 1.0）")
            w = f["weight"]
            if not isinstance(w, (int, float)) or isinstance(w, bool):
                raise ValueError(f"因子 {name} 权重非法: {w!r}")
            weights[name] = float(w)
        self._aggregator = SignalAggregator(
            weights=weights,
            method=config.aggregator.get("method", "weighted_sum"),
            threshold_buy=config.aggregator.get("threshold_buy", 0.3),
            threshold_sell=config.aggregator.get("threshold_sell", -0.3),
        )
        self._init_factors(config.factors)
        self._runtime = None
        if config.type == "combo" and config.factors:
            self._build_event_runtime(config)
        self._log_fn = None   # ptrade 批 1：回测引擎 run 期间注入的显式日志收集器（无则 fallback 模块 logger）

    def log(self, msg: str, level: str = "info") -> None:
        """策略作者日志入口（ptrade 批 1）：回测时走引擎注入的 _log_fn（进 run 日志），
        实盘无 _log_fn 则走模块 logger。"""
        if self._log_fn is not None:
            self._log_fn(msg, level)
            return
        try:
            fn = getattr(logger, str(level).lower(), None)
        except Exception:
            fn = None
        (fn if callable(fn) else logger.info)(msg)

    def _init_factors(self, factor_configs: list[dict]):
        """从配置初始化因子实例。"""
        for fc in factor_configs:
            name = fc["name"]
            if name.startswith("dsl:"):
                # DSL 表达式因子
                expr = fc.get("expr", "")
                factor = DSLFactor(name, expr)
            else:
                entry = get_factor(name)
                if entry is None:
                    raise ValueError(f"未知因子: {name}")
                factor = entry["cls"]()
                factor.name = name
                factor.params = {**entry["params"], **fc.get("params", {})}
            self._factors.append(factor)

    # ——— 批231：组合策略多事件源运行时 ———

    def _build_event_runtime(self, config: "StrategyConfig") -> None:
        from src.quant_common.event_sources import (
            STRATEGY_BAR_SOURCES, TICK_SOURCES, is_tick_source, normalize_source,
        )
        from .event_runtime import SlotSpec, StrategyRuntime
        if not isinstance(getattr(config, "trigger_on", None), (str, type(None))):
            raise ValueError("STRATEGY_TRIGGER_INVALID: trigger_on 必须为字符串或空")
        slots: list[SlotSpec] = []
        sources: set[str] = set()
        for fc in config.factors:
            name = fc.get("name", "")
            if name.startswith("dsl:"):
                from .factor import validate_dsl_expr
                expr = fc.get("expr") or name[4:]
                finput, fwindow = "bar", int(validate_dsl_expr(expr))
            else:
                entry = get_factor(name)
                if entry is None:
                    raise ValueError(f"未知因子: {name}")
                finput = entry.get("input") or "bar"
                fwindow = int(entry.get("window") or 0)
                if fwindow <= 0:
                    raise ValueError(f"FACTOR_WINDOW_INVALID: 因子 {name} window 非法")
            explicit = fc.get("source")
            if explicit:
                try:
                    source = normalize_source(str(explicit))
                except ValueError as e:
                    raise ValueError(f"FACTOR_SOURCE_INVALID: {name}: {e}") from e
            elif finput in TICK_SOURCES:
                source = finput
            else:
                try:
                    source = normalize_source(getattr(config, "drive_freq", None) or "bar_minute")
                except ValueError:
                    source = "bar_1min"
                if is_tick_source(source):
                    source = "bar_1min"
            if finput in TICK_SOURCES and source != finput:
                raise ValueError(f"FACTOR_SOURCE_INVALID: 因子 {name} 绑定 {finput}，source={source} 不匹配")
            if finput not in TICK_SOURCES and is_tick_source(source):
                raise ValueError(f"FACTOR_SOURCE_INVALID: bar 因子 {name} 不可绑定 tick 源 {source}")
            if source not in STRATEGY_BAR_SOURCES and source not in TICK_SOURCES:
                raise ValueError(f"FACTOR_SOURCE_INVALID: 非法事件源 {source}")
            max_age = fc.get("max_age_ms")
            if max_age is not None and (isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0):
                raise ValueError(f"FACTOR_SOURCE_INVALID: 因子 {name} max_age_ms 必须为正整数")
            slots.append(SlotSpec(name=name, source=source, weight=float(fc["weight"]),
                                  params=dict(fc.get("params") or {}), max_age_ms=max_age))
            sources.add(source)
        trigger_on = getattr(config, "trigger_on", None) or None
        if trigger_on == "any":
            pass
        elif trigger_on:
            try:
                trigger_on = normalize_source(trigger_on)
            except ValueError as e:
                raise ValueError(f"STRATEGY_TRIGGER_INVALID: {e}") from e
            if trigger_on not in sources:
                raise ValueError(
                    f"STRATEGY_TRIGGER_INVALID: trigger_on={trigger_on} 不在策略事件源集合 {sorted(sources)}")
        elif len(sources) > 1:
            raise ValueError(
                f"STRATEGY_TRIGGER_REQUIRED: 多事件源策略 {config.id} 必须显式指定 trigger_on（sources={sorted(sources)}）")
        self._runtime = StrategyRuntime(
            slots, get_factor,
            threshold_buy=config.aggregator.get("threshold_buy", 0.3),
            threshold_sell=config.aggregator.get("threshold_sell", -0.3),
            trigger_on=trigger_on,
            market=self._event_identity()[3] or None,
        )

    def _event_identity(self) -> tuple:
        market = getattr(self, "market", None) or ""
        if not market:
            try:
                from src.quant_common.markets import market_of_symbol
                market = market_of_symbol(self.symbol)
            except Exception:
                market = ""
        return (
            str(getattr(self, "tid", None) or getattr(self, "task_id", None) or ""),
            str(self.id), str(self.symbol), str(market),
            str(getattr(self, "account_id", "") or ""),
            str(getattr(self, "md_code", "") or ""),
        )

    def _make_event(self, source: str, event_ts: str, payload: dict):
        from .event_runtime import Event
        return Event(
            symbol=self.symbol, market=self._event_identity()[3],
            account_id=str(getattr(self, "account_id", "") or ""),
            md_code=str(getattr(self, "md_code", "") or ""),
            source=source, event_ts=str(event_ts or ""), recv_ts=time.time(),
            payload=dict(payload or {}),
        )

    def process_event(self, event, *, emit: bool = True):
        """事件入口（combo runtime）：路由->求值->缓存->门控->聚合->edge->统一发单。"""
        rt = getattr(self, "_runtime", None)
        if rt is None:
            return None
        _origin_ts = self._exec_aware_iso(getattr(event, "event_ts", ""))
        self._exec_event_source = getattr(event, "source", "") or getattr(self, "_exec_event_source", "")
        self._exec_event_ts = _origin_ts or getattr(self, "_exec_event_ts", "")
        self._exec_knowledge_ts = _origin_ts or getattr(self, "_exec_knowledge_ts", "")
        # 批240：origin 直接落到 Signal 字段，process_event 已绑定当前事件上下文
        rt.identity = self._event_identity()
        sig = rt.apply(event, emit=emit)
        if emit and sig is not None and getattr(sig, "action", None) != Action.HOLD:
            payload = dict(event.payload or {})
            price = payload.get("close") or payload.get("last_price") or 0.0
            self.emit_signal(sig, price)
        return sig

    def runtime_metrics(self) -> dict:
        """批234：combo 运行时指标快照；批237 合并 exec_intent 指标。"""
        rt = getattr(self, "_runtime", None)
        out = dict(rt.metrics_snapshot()) if rt is not None else {}
        _im = getattr(self, "_exec_intent_metrics", None)
        if callable(_im):
            try:
                out["execution_intents"] = _im()
            except Exception as e:
                logger.warning("执行意图指标读取失败: %s", e)
        return out

    def warmup_events(self, events) -> None:
        """无发单预热：重置缓存并按事件时序回放直到槽位 READY。"""
        rt = getattr(self, "_runtime", None)
        if rt is None:
            return
        rt.identity = self._event_identity()
        rt.warmup(list(events))

    def warmup_from_history(self, history: list[dict] | None = None,
                            daily_rows: list[dict] | None = None, *,
                            account_id=None, md_code: str | None = None,
                            market: str | None = None) -> None:
        """用历史 bar（分钟聚合各频率 + 日线）构建事件并 emit=False 预热 combo 缓存。"""
        rt = getattr(self, "_runtime", None)
        if rt is None:
            return
        if account_id is not None:
            self.account_id = account_id
        if md_code is not None:
            self.md_code = md_code
        if market:
            self.market = market
        sources = rt.required_sources()
        from src.quant_common.event_sources import normalize_source, STRATEGY_BAR_SOURCES
        events = []
        bars = [dict(b) for b in (history or [])]
        for b in bars:
            b.setdefault("symbol", self.symbol)
        if bars and any(s in sources for s in STRATEGY_BAR_SOURCES if s != "bar_daily"):
            if "bar_1min" in sources:
                for b in bars:
                    events.append(self._make_event("bar_1min", str(b.get("ts") or ""), b))
            mf_map = {"bar_5min": "5min", "bar_15min": "15min", "bar_1h": "1H", "bar_4h": "4h"}
            want_mf = {tok: of for tok, of in mf_map.items() if tok in sources}
            if want_mf:
                from src.quant_common.multifreq import MultiFreqAggregator
                try:
                    mk = market or getattr(self, "market", None) or "astock"
                except Exception:
                    mk = "astock"
                agg = MultiFreqAggregator(freqs=tuple(want_mf.values()),
                                          session_anchor=None if mk == "crypto" else 570)
                for b in bars:
                    closed = agg.on_bar(b)
                    for out_freq, fbar in closed.items():
                        tok = "bar_1h" if out_freq == "1H" else f"bar_{out_freq}"
                        if tok in sources:
                            events.append(self._make_event(tok, str(fbar.get("ts") or ""), fbar))
                for fsym, ffreq, fbar in agg.pop_day_end():
                    tok = "bar_1h" if ffreq == "1H" else f"bar_{ffreq}"
                    if tok in sources:
                        events.append(self._make_event(tok, str(fbar.get("ts") or ""), fbar))
        if "bar_daily" in sources and daily_rows:
            from src.data_platform.daily_events import daily_events_from_history
            mk = market or getattr(self, "market", None) or "astock"
            devs = daily_events_from_history(
                list(daily_rows), symbol=self.symbol, market=mk,
                account_id=str(account_id or getattr(self, "account_id", "") or ""),
                md_code=str(md_code or getattr(self, "md_code", "") or ""), freq="1D")
            for d in devs:
                events.append(self._make_event("bar_daily", str(d.get("ts") or ""), d))
        events.sort(key=lambda e: str(e.event_ts))
        if events:
            self.warmup_events(events)

    def required_event_sources(self) -> set[str]:
        """策略所需事件源集合（combo slots/trigger；Python 策略 needs/drive/tick 推导）。"""
        rt = getattr(self, "_runtime", None)
        if rt is not None:
            return set(rt.required_sources())
        from src.quant_common.event_sources import TICK_SOURCES, normalize_source
        out: set[str] = set()
        cfg = getattr(self, "config", None)
        params = getattr(cfg, "params", None) or {}
        needs = params.get("needs") if isinstance(params, dict) else None
        if isinstance(needs, dict):
            for k in needs:
                if k in TICK_SOURCES:
                    out.add(k)
                else:
                    try:
                        out.add(normalize_source(k))
                    except ValueError:
                        pass
        drive = getattr(cfg, "drive_freq", None)
        if drive:
            try:
                out.add(normalize_source(drive))
            except ValueError:
                pass
        for f in (getattr(cfg, "freqs", None) or []):
            try:
                out.add(normalize_source(f))
            except ValueError:
                pass
        if getattr(cfg, "subscribes_tick", False) or getattr(self, "subscribes_tick", False):
            out.add("tick_orderbook")
        return out

    # ——— 批200：驱动频率按标的解析 ———

    def _resolve_drive_freq(self, symbol: str, symbol_params: dict | None = None) -> str:
        """逐标的解析 drive_freq：symbol_params[symbol].drive_freq 优先于策略级配置。"""
        sp = (symbol_params or {}).get(symbol) or {}
        base = getattr(getattr(self, "config", None), "drive_freq", None) or "bar_minute"
        return sp.get("drive_freq") or base

    def on_bar_for_symbol(self, symbol: str, bar: dict,
                          symbol_params: dict | None = None,
                          history: list[dict] | None = None) -> Signal | None:
        """多标的循环入口：按标的解析 drive_freq 后构造 ctx（避免复用策略级单值）。"""
        self._drive_freq = self._resolve_drive_freq(symbol, symbol_params)
        return self.on_bar(bar, history)

    # ——— 核心回调 ———

    def on_bar(self, bar: dict, history: list[dict] | None = None,
               *, freq: str | None = None):
        """批203 统一回调：任意 freq 的已收盘 bar 都走这里。

        freq=None 兼容旧单频调用（用 drive_freq）；显式 freq 时编排层已按该
        周期打包快照（history=该 freq 的已收盘序列），ctx.series 可取任意 freq。
        """
        drive = freq or self._drive_freq
        self._last_bar = dict(bar)
        if getattr(self, "_runtime", None) is not None:
            from src.quant_common.event_sources import normalize_source
            try:
                source = normalize_source(str(drive))
            except ValueError as e:
                raise ValueError(f"FACTOR_SOURCE_INVALID: {e}") from e
            ev = self._make_event(source, str(bar.get("ts") or ""), bar)
            return self.process_event(ev)
        ctx = build_bar_ctx(bar, history or [],
                            daily_history=self._daily_history,
                            daily_n=getattr(self, "_daily_n", 0) or 0,
                            static=self._static, supply_degraded=self._supply_degraded,
                            data=self._factor_data, calc=self.calc,
                            drive_freq=drive)
        fv = self.compute_factors(ctx)
        sig = self._aggregator.aggregate(fv)
        self.emit_signal(sig, ctx.close)   # 统一补齐 + 过滤 HOLD + 发单
        return sig

    def emit_signal(self, sig, price: float) -> None:
        """统一发单入口：补齐标的价格/数量/单别/有效期并过滤 HOLD——bar 与 tick 共用。

        批207 双盲审 A-P1-2：tick 路径直连 place_order 会让 volume_type/price_type/
        order_validity 配置静默失效；两种事件源统一走这里，唯一发单咽喉仍是 place_order。
        """
        if sig is None or getattr(sig, "action", None) == Action.HOLD:
            return
        sig.symbol = getattr(sig, "symbol", "") or self.symbol
        sig.price = sig.price or price
        lb = getattr(self, "_last_bar", None) or {}
        _ts = self._exec_aware_iso(lb.get("ts")) or getattr(self, "_exec_event_ts", "")
        if not getattr(self, "_exec_event_source", ""):
            self._exec_event_source = getattr(self, "_exec_event_freq", None) or self.config.drive_freq
            self._exec_event_ts = _ts
            self._exec_knowledge_ts = _ts
        self._apply_execution_rules(sig, price, respect_explicit=bool(getattr(sig, "_ctx_explicit", False)))
        self.place_order(sig)

    def _exec_aware_iso(self, ts) -> str:
        """批237：naive 事件/bar 时间按品种市场时区解释（不按 UTC），aware 转 UTC ISO。"""
        from .execution_gateway import aware_iso
        tz = getattr(self, "_exec_tzinfo", None)
        if tz is None:
            from ..data_platform.specs import MarketSpec
            from ..quant_common.markets import market_of_symbol
            _mkt = getattr(self, "market", "") or market_of_symbol(self.symbol)
            tz = MarketSpec.of(_mkt).tzinfo()
            self._exec_tzinfo = tz
        return aware_iso(ts, tz)

    def _bind_py_origin(self, ts, source: str) -> None:
        """Python 代码模式直调 place_order 前绑定事件来源/时刻（幂等键稳定，重放不漂移）。"""
        from .execution_kernel import bar_close_ts, to_aware_dt
        from ..quant_common.event_sources import normalize_source
        _tz = getattr(self, "_exec_tzinfo", None)
        if _tz is None:
            from ..data_platform.specs import MarketSpec
            from ..quant_common.markets import market_of_symbol
            _tz = MarketSpec.of(getattr(self, "market", "")
                                or market_of_symbol(self.symbol or "")).tzinfo()
            self._exec_tzinfo = _tz
        _kdt = bar_close_ts(ts, source, _tz)
        _ets = self._exec_aware_iso(ts) or getattr(self, "_exec_event_ts", "")
        _kts = self._exec_aware_iso(_kdt or ts) or _ets
        # 事件分发器已为同一事件绑定更准确的知识时刻（如日线收盘 anchor）时不覆写
        def _norm(src) -> str:
            try:
                return normalize_source(str(src or ""))
            except ValueError:
                return str(src or "")
        _bound_ets = to_aware_dt(getattr(self, "_exec_event_ts", ""), _tz)
        _cur_ets = to_aware_dt(_ets, _tz)
        if (_norm(getattr(self, "_exec_event_source", "")) == _norm(source)
                and _bound_ets is not None and _cur_ets is not None
                and _bound_ets == _cur_ets and getattr(self, "_exec_knowledge_ts", "")):
            return
        self._exec_event_source = source
        self._exec_event_ts = _ets
        self._exec_knowledge_ts = _kts

    def _apply_execution_rules(self, sig, price: float, *, respect_explicit: bool = True):
        """用任务级执行规则补齐信号（数量/价格类型/有效期）。

        respect_explicit=True（Python 代码路径）：代码显式传入的 volume/price_type 优先，
        未传用任务规则；order_validity 一律用任务规则（ctx API 无此参数）。
        """
        rules = self._execution_rules
        sig.price = getattr(sig, "price", 0) or price
        vol = getattr(sig, "volume", None)
        if not respect_explicit or vol is None:
            sig.volume = self._resolve_volume(sig, price)
        if not respect_explicit or not getattr(sig, "price_type", None):
            sig.price_type = rules["price_type"]
        if not respect_explicit or not getattr(sig, "order_validity", None):
            sig.order_validity = rules["order_validity"]

    def dispatch_bar(self, bar: dict, freq: str,
                     history: list[dict] | None = None):
        """编排层入口：按 freq 分发 bar（多周期事件串行进同一主循环）。"""
        return self.on_bar(bar, history, freq=freq)

    def dispatch_schedule(self, callback: str, event: dict):
        """DB cron 定时事件入口：调用策略固定回调名（不持有可执行对象）。"""
        fn = getattr(self, callback, None)
        if callable(fn):
            return fn(event)
        logger.warning("定时回调 %s 不存在（策略 %s）", callback, self.id)
        return None

    def on_tick(self, tick: dict) -> None:
        """收到 Tick → 实时处理。"""
        pass

    def _is_crypto(self) -> bool:
        """按市场声明判断是否加密市场（批239 修：原 adapter!='xtp' 把 provider='paper'/'emt_emq' 的 A 股误判为 crypto）。"""
        from src.quant_common.markets import market_of_symbol
        m = getattr(self, "market", None)
        if m not in ("astock", "crypto"):
            m = market_of_symbol(self.symbol or "")
        return m == "crypto"

    def _resolve_volume(self, sig: Signal, price: float) -> float:
        """执行规则三档（#12，R-F1 修订：方向感知资金口径）。

        BUY  = 可用资金口径（总资产−持仓市值；满仓→0 → SC3 拦截，不下废单）
        SELL = 持仓口径（本 symbol 持仓量；PERCENT=持仓×pct / ALL_IN=全部持仓）
               ——SELL ALL_IN 的"全仓"语义=清仓该标的，不是现金÷price（R-F1：原实现
               会让卖单量>持仓→XTP 拒单→止损保护失效）
        持仓来源 position_snapshot（ST2 真相源，direction != 'direction_short'）。查询失败 →
        告警+降级 SHARES 100（不拒单，风险随信号下发）。
        """
        from .execution_rules import resolve_volume_from_rules
        from ..data_platform.specs import lot_size_of
        is_crypto = self._is_crypto()
        lot = lot_size_of(self.symbol, "crypto" if is_crypto else "astock")
        rules = self._execution_rules
        vt = rules["volume_type"]
        is_sell = getattr(getattr(sig, "action", None), "name", "") == "SELL"
        if vt == "SHARES":
            return float(rules.get("volume", 100))
        provider = self.portfolio_provider
        if provider is not None:
            try:
                cash, held = provider()
                return resolve_volume_from_rules(
                    rules, "SELL" if is_sell else "BUY", price, cash, held, is_crypto, lot_size=lot)
            except Exception as e:
                logger.warning("回测执行规则数量换算失败，降级 SHARES 100: %s", e)
                return 100.0
        try:
            if is_sell:
                held = self._held_volume()
                if held <= 0:
                    return 0   # 无持仓可卖——SC3 拦截（非静默）
                return resolve_volume_from_rules(rules, "SELL", price, 0, held, is_crypto, lot_size=lot)
            # BUY：可用资金口径——优先快照 available_cash；无该列数据退化旧口径
            avail_cash = self._available_cash()
            if avail_cash is not None and avail_cash >= 0:
                cash = avail_cash
            else:
                total = self._latest_total_value()
                held_value = self._held_value()
                cash = max(0.0, total - held_value)
            return resolve_volume_from_rules(rules, "BUY", price, cash, 0, is_crypto, lot_size=lot)
        except Exception as e:
            logger.warning("PERCENT/ALL_IN 资产/持仓查询失败，降级 SHARES 100: %s", e)
        return float(rules.get("volume", 100))

    def _held_volume(self) -> int:
        """本 symbol **可卖**持仓量（ST2 position_snapshot 真相源；SELL 口径）。

        P0-4 修复（2026-08-20 双盲审计 S2）：原 SUM(volume) 含冻结仓——T+1 当日买入量
        计入 SELL 口径 → ALL_IN 超卖 → 交易所拒单 → 止损失效（R-F1 要防的正是这个）。
        可卖 = volume - frozen（快照列语义）；frozen 缺行时退化 volume-yd_volume 不可靠，
        直接 volume - COALESCE(frozen,0)。
        """
        from ..data_platform.db import get_conn
        from ..data_platform.schema import to_vt_symbol
        from ..quant_common.symbology import aliases
        vt = self.symbol if "." in self.symbol else to_vt_symbol(self.symbol)
        syms = list(aliases(vt))                # 批 175d：唯一别名表（双向，过渡期安全）
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT COALESCE(SUM(volume - COALESCE(frozen,0)),0) FROM position_snapshot "
                "WHERE symbol = ANY(%s) AND account_code=%s AND direction != 'direction_short'",
                (syms, self.account_id))
            return int(cur.fetchone()[0] or 0)

    def _held_value(self) -> float:
        """持仓总市值近似（position_snapshot.pnl 与 cost_price 无市值列——用最新快照总资产差。
        R 注：近似口径，精确需行情乘持仓——成本价×量做下界近似。"""
        from ..data_platform.db import get_conn
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT COALESCE(SUM(cost_price * volume),0) FROM position_snapshot "
                "WHERE account_code=%s AND direction != 'direction_short'", (self.account_id,))
            return float(cur.fetchone()[0] or 0)

    def _param(self, key, default=None):
        p = self.config.params
        return (p.get(key, default) if isinstance(p, dict) else default) or default

    def _latest_total_value(self) -> float:
        from ..data_platform.db import get_conn
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT total_value FROM account_snapshot WHERE account_code=%s ORDER BY ts DESC LIMIT 1",
                (self.account_id,))
            row = cur.fetchone()
        if not row or not row[0]:
            raise RuntimeError("account_snapshot 无数据")
        return float(row[0])

    def _available_cash(self) -> float | None:
        """快照可用资金（DB 优化批 2026-08-21，审计 F4.1）：无该列数据/无快照返回 None
        （调用方退化旧口径 total-held 近似）。"""
        from ..data_platform.db import get_conn
        try:
            with get_conn() as conn:
                cur = conn.execute(
                    "SELECT available_cash FROM account_snapshot "
                    "WHERE account_code=%s AND available_cash IS NOT NULL ORDER BY ts DESC LIMIT 1",
                    (self.account_id,))
                row = cur.fetchone()
            return float(row[0]) if row else None
        except Exception:
            return None

    # ——— 因子计算 ———

    def compute_factors(self, ctx: BarContext) -> dict[str, float]:
        """计算所有因子值。

        批 119 消费立法：supply_degraded 时因子**照算**，异常走**单独通道**
        （记 None + 跳过聚合）——不走下面的吞→0.0 通道（降级反而生成 0.0 值过阈值
        下单的雷，盲审 A-P0-A）；非 degraded 路径保留吞 0.0（既有语义）。
        """
        result = {}
        for f in self._factors:
            try:
                if getattr(ctx, "calc", None) is not None:
                    ctx.calc._consumer = f.name       # 批199：审计归属到因子
                v = f.compute(ctx)
                if ctx.supply_degraded and v is None:
                    continue          # 降级通道：None=跳过聚合（不进 0.0）
                result[f.name] = v
            except Exception as e:
                from src.data_platform.factor_calc import CalcUnavailable
                if isinstance(e, (CalcUnavailable, SeriesUnavailable)):
                    # 批209：数据/能力不可用都跳过聚合——0.0 当有效信号会误下单
                    logger.warning("因子 %s 数据/能力不可用（跳过聚合，不填 0）: %s", f.name, e)
                    continue
                if ctx.supply_degraded:
                    logger.warning("因子 %s 降级计算失败（跳过聚合，不填 0）: %s", f.name, e)
                    continue          # 降级通道：异常也跳过
                logger.warning("因子 %s 计算失败: %s", f.name, e)
                result[f.name] = 0.0
        return result

    # ——— 下单 ———

    def bind_event_origin(self, source: str, event_ts: str, knowledge_ts: str) -> None:
        """批240：绑定当前事件 origin 上下文（供 place_order 固化到 Signal）。"""
        if source:
            self._exec_event_source = source
        if event_ts:
            self._exec_event_ts = event_ts
        if knowledge_ts:
            self._exec_knowledge_ts = knowledge_ts

    def place_order(self, sig: Signal) -> int | None:
        """统一发单入口：显式 origin → order_dispatcher → execution_gateway → execute_order_now。"""
        if not getattr(sig, "origin_source", ""):
            sig.origin_source = getattr(self, "_exec_event_source", "") or ""
            sig.origin_event_ts = getattr(sig, "origin_event_ts", "") or getattr(self, "_exec_event_ts", "")
            sig.origin_knowledge_ts = getattr(sig, "origin_knowledge_ts", "") or getattr(self, "_exec_knowledge_ts", "")
        dispatcher = getattr(self, "order_dispatcher", None)
        if dispatcher is not None:
            return dispatcher(self, sig)
        gateway = getattr(self, "execution_gateway", None)
        if gateway is not None:
            return gateway.submit(self, sig, price=float(sig.price or 0),
                                  trigger_on=getattr(self.config, "trigger_on", None))
        return self.execute_order_now(sig)

    def execute_order_now(self, sig: Signal) -> int | None:
        """风控 → WAL → 发单 → 状态流转（submitting 先落库再发单，fail-closed）。"""
        from ..risk_control.risk import RiskControl  # 延迟导入
        # SC3（F-28）源头拦截：无效数量/价格的信号直接丢弃（0 值废单洪水根除）
        volume = sig.volume if sig.volume else 0
        price = sig.price if sig.price else 0
        if volume <= 0 or price <= 0:
            logger.warning("信号无效丢弃 volume=%s price=%s (%s %s): %s",
                           volume, price, self.symbol, sig.action.name, sig.reason)
            return
        # P0-4 兜底（2026-08-20 双盲审计 S1/S2）：SELL 统一截断到可卖仓——覆盖全部策略路径
        # （覆写 on_bar 的预置策略/Python 模式原本绕过 _resolve_volume 的持仓口径）。
        # T+1 当日买入冻结仓计入 → 超卖 → 交易所拒单 → 止损失效。
        if sig.action.name == "SELL":
            try:
                provider = self.portfolio_provider
                if provider is not None:
                    s = provider()[1]
                    sellable = s if self._is_crypto() else int(s)
                else:
                    sellable = self._held_volume()
                if sellable < volume:   # 复审边界a：sellable==0 也截断（当日买入当日止损场景零可卖不发废单）
                    logger.warning("SELL 截断到可卖仓 %d（请求 %d，T+1 冻结/持仓不足）",
                                   sellable, volume)
                    volume = sellable
                    sig.volume = sellable
            except Exception as e:
                logger.warning("可卖仓查询失败，SELL 按原量提交（快照故障由风控 fail-closed 兜）: %s", e)
        order = {
            "symbol": self.symbol,
            "action": sig.action.name,
            "volume": volume,
            "price": price,
            "reason": sig.reason,
            "strategy_id": self.config.id,  # SC3：供 max_trades_per_day 计数
            "validity": getattr(sig, "order_validity", "DAY"),   # P2：GTC 曾读了不传（R-S3b 半接线）
            # 批15：market_op 判定的操作者（runner 注入的实例属性=live_task.owner_username）。
            # 服务端钉死——Signal/策略参数无此通道（order 为显式键列表，sig.operator 进不来）
            "operator": getattr(self, "operator", ""),
            # D2：account 身份（读方/写方 per-account 过滤的真源；runner 注入）
            "account_id": getattr(self, "account_id", None),
            "intent_id": getattr(sig, "intent_id", None),
            "slice_index": getattr(sig, "slice_index", None),
            "not_after_ts": getattr(sig, "not_after_ts", None),
            "exec_meta": getattr(sig, "exec_meta", None),
        }
        # 批188 形态X：live 走 td_exec 命令通道（策略只写 signal_log + 投命令 + 等回执）；
        # paper/回测保留本地路径（paper 无 td_exec）。
        if not getattr(self, "paper_mode", False):
            return self._place_order_via_cmd(sig, order)
        # 批 86-B：paper 模式随实例属性注入（同 operator/account_id 模式）——
        # 走完整风控链但跳过「实盘开关」一级（见 RiskControl.check_order 的 paper 形参说明）。
        decision = RiskControl.get().check_order(
            order, self.account_id, paper=bool(getattr(self, "paper_mode", False)))
        if not decision.approved:
            return
        final = decision.adjusted if decision.adjusted is not None else order  # B8 风控覆写：用 adjusted（如截断 volume），无则原值
        # WAL（F-4）：先写 signal_log + order_log(submitting)
        sig_id, order_row_id = self._log_signal_order(sig, final, status="submitting")
        if order_row_id is None:
            logger.error("WAL 记账失败，放弃本次下单（fail-closed）: %s %s", self.symbol, sig.action.name)
            return
        # P2b：合规校验（WAL 后、send 前；拒绝标同一 order_log 行，不另起行）
        try:
            from types import SimpleNamespace as _NS

            from ..data_platform.rules import RuleViolation, rules_for
            _rs = rules_for(getattr(self, "account_id", None), self.symbol,
                            provider=getattr(self.config, "adapter", None))
            _rs.validate(_NS(symbol=self.symbol, action=final.get("action", ""),
                             volume=final.get("volume", volume), price=final.get("price", price),
                             order_type="market" if sig.price_type == "MARKET" else "limit",
                             reason=sig.reason or ""),
                         {"symbol": self.symbol, "last_price": price}, "open")
        except RuleViolation as e:
            logger.warning("规则拒绝下单 %s: %s %s", e.code, self.symbol, e)
            self._update_order_status(order_row_id, "rejected", error=f"{e.code}: {e}"[:500])
            return
        except Exception as e:   # noqa: BLE001 —— 规则层不可用=开仓 fail-closed
            logger.error("规则校验不可用，拒单（fail-closed）: %s", e)
            self._update_order_status(order_row_id, "rejected", error=f"RULE_UNAVAILABLE: {e}"[:500])
            return
        import time as _t

        from .adapters import Order
        if final.get("validity") == "GTC":
            logger.warning("XTP 限价单无 GTC 语义，按当日有效（DAY）发出——配置降级声明（P2）")
        _t0 = _t.time()
        try:
            client_id = self.adapter.send_order(Order(
                symbol=final.get("symbol", self.symbol),
                action=final.get("action", sig.action.name),
                volume=final.get("volume", volume),
                price=final.get("price", price),
                order_type="market" if sig.price_type == "MARKET" else "limit",
                exec_meta=getattr(sig, "exec_meta", None),
                reason=str(getattr(sig, "reason", "") or ""),
                intent_id=getattr(sig, "intent_id", None),
            ))
        except Exception as e:
            record_broker_usage(self.config.adapter, sig.action.name, self.symbol,
                                success=False, latency_ms=int((_t.time() - _t0) * 1000))
            self._update_order_status(order_row_id, "send_failed", error=str(e)[:500])
            raise
        # F-27：adapter 返回空委托号=委托未真实发出（gateway 对不支持的类型/断线返回 ""/伪造"0"）
        if not client_id:
            record_broker_usage(self.config.adapter, sig.action.name, self.symbol,
                                success=False, latency_ms=int((_t.time() - _t0) * 1000))
            self._update_order_status(order_row_id, "send_failed", error="adapter 返回空委托号（委托未发出）")
            logger.error("send_order 无有效委托号，标记 send_failed: %s %s", self.symbol, sig.action.name)
            return
        record_broker_usage(self.config.adapter, sig.action.name, self.symbol,
                            success=True, latency_ms=int((_t.time() - _t0) * 1000))
        # F-50：写回 vt_orderid（vnpy 委托号）——重启后 _vt2cid 丢失，write_trade_log 靠它反查 order_id
        vt_orderid = self.adapter.get_vt_orderid(client_id)
        self._update_order_status(order_row_id, "submitted", client_order_id=client_id,
                                  vt_orderid=vt_orderid)
        return order_row_id

    def _place_order_via_cmd(self, sig, order):
        """批188 形态X：live 下单经 td_exec 命令通道（策略只写 signal_log + 投命令 + 等回执）。

        批239：仅回执 accepted is True 才返回 signal_id；拒单/超时/入队失败返回 None。
        """
        import json as _json
        import time as _t
        import uuid as _uuid

        aid = getattr(self, "account_id", None)
        if aid is None:
            logger.error("account_id 缺失，无法路由下单命令: %s %s", self.symbol, sig.action.name)
            return None
        sig_id = self._log_signal_only(sig, order)
        if sig_id is None:
            logger.error("signal_log 写入失败，放弃下单（fail-closed）: %s %s",
                         self.symbol, sig.action.name)
            return None
        iid = order.get("intent_id")
        sidx = order.get("slice_index")
        is_slice = iid is not None and sidx is not None
        if is_slice:
            from ..data_platform.exec_intent import slice_req_id
            req_id = slice_req_id(int(iid), int(sidx))
        else:
            req_id = _uuid.uuid4().hex[:12]
        _reason = str(order.get("reason", "") or "")[:500]
        cmd = {
            "id": req_id, "verb": "place-order",
            "order": {"symbol": order["symbol"], "action": order["action"],
                      "volume": order["volume"], "price": order["price"],
                      "order_type": "market" if getattr(sig, "price_type", "LIMIT") == "MARKET" else "limit",
                      "strategy_id": order.get("strategy_id"),
                      "intent_id": iid, "slice_index": sidx,
                      "not_after": order.get("not_after_ts"),
                      "reason": _reason,
                      "exec_meta": order.get("exec_meta") or getattr(sig, "exec_meta", None)},
            "signal_id": sig_id,
            "bar_fingerprint": self._bar_fingerprint(),
            "operator": getattr(self, "operator", ""),
            "operator_uid": getattr(self, "operator_uid", None),
            "ts": _t.time(),
        }
        try:
            from ..quant_common.redis_client import business_redis
            r = business_redis(socket_timeout=3)
            r.lpush(f"td:cmd:{aid}", _json.dumps(cmd))
            r.expire(f"td:cmd:{aid}", 10 * 60)
        except Exception as e:
            logger.error("下单命令入队失败: %s %s: %s", self.symbol, sig.action.name, e)
            return None
        deadline = _t.time() + 2.0
        while _t.time() < deadline:
            try:
                raw = r.get(f"risk:cmd:result:{req_id}")
            except Exception:
                raw = None
            if raw:
                try:
                    doc = _json.loads(raw)
                except (ValueError, TypeError):
                    doc = {}
                try:
                    r.delete(f"risk:cmd:result:{req_id}")
                except Exception:  # noqa: S110
                    pass
                if isinstance(doc, dict) and doc.get("accepted") is True:
                    return sig_id
                logger.warning("td_exec 拒绝/未确认下单 %s %s: %s", self.symbol, sig.action.name, doc)
                return None
            _t.sleep(0.05)
        logger.warning("下单回执超时（返回 None；在途由切片 PG 状态与 order_log 恢复对账）: %s %s req=%s",
                       self.symbol, sig.action.name, req_id)
        return None

    def _bar_fingerprint(self):
        from math import isfinite
        lb = getattr(self, "_last_bar", None) or {}
        vals = {k: lb.get(k) for k in ("ts", "open", "high", "low", "close", "volume")}
        ok = lb and all(v is None or not isinstance(v, float) or isfinite(v) for v in vals.values())
        return vals if ok else None

    def _log_signal_only(self, sig, order) -> int | None:
        """批188 形态X：只写 signal_log（order_log 由 td_exec 建），返回 signal_id。"""
        try:
            from ..data_platform.db import get_conn
            lb = getattr(self, "_last_bar", None) or {}
            _src = self.config.adapter or None
            _fat = getattr(self, "_pub_ts", None)
            _ver = (f"hub:{self.account_id}:{getattr(self, '_hub_gen', '')}"
                    if getattr(self, "_hub_gen", None) else None)
            with get_conn() as conn:
                cur = conn.execute(
                    "INSERT INTO signal_log (strategy_id,symbol,action,score,price,source,"
                    "fetched_at,dataset_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (self.config.id, self.symbol, sig.action.name, sig.score, sig.price,
                     _src, _fat, _ver))
                sig_id = cur.fetchone()[0]
                conn.commit()
                return sig_id
        except Exception as e:
            logger.warning("signal_log 写入失败: %s", e)
            return None

    def _log_signal_order(self, sig: Signal, final_order: dict, status: str = "submitted") -> tuple:
        """写 signal_log + order_log（三账对账数据来源，P1-3；SC1 起带 status 流转）。

        返回 (signal_id, order_id)；失败返回 (None, None)。回测 monkey-patch 跳过。
        """
        try:
            from ..data_platform.db import get_conn
            from ..data_platform.jsonb import jsonb
            with get_conn() as conn:
                # 批 66c：bar 指纹（D26 §3.4④ 回补归因）——驱动本单的最近 bar ts+OHLCV（JSONB 单列；
                # gen 不入指纹：worker 心跳 gen 维度+ts 时间窗交叉可溯）
                # 批 62a：血缘三列（A03 §15.4）——source=cfg.adapter（与接口行 provider 恒等）/
                #   fetched_at=流到端时刻 pub_ts（hub_worker handle_msg 注入）/dataset_version=hub 流世代
                from math import isfinite
                lb = getattr(self, "_last_bar", None) or {}
                _src = self.config.adapter or None
                _fat = getattr(self, "_pub_ts", None)
                _ver = (f"hub:{self.account_id}:{getattr(self, '_hub_gen', '')}"
                        if getattr(self, "_hub_gen", None) else None)
                # 盲审 B-P2-6：NaN/inf 脏值 sanitize（json.dumps 默认 allow_nan 产出 NaN 字面量→
                # PG jsonb 拒收→INSERT 异常→WAL fail-closed 弃单——归因列不得有杀单能力）
                vals = {k: lb.get(k) for k in ("ts", "open", "high", "low", "close", "volume")}
                ok_fp = lb and all(
                    v is None or not isinstance(v, float) or isfinite(v) for v in vals.values())
                fp = jsonb(vals) if ok_fp else None
                cur = conn.execute(
                    "INSERT INTO signal_log (strategy_id,symbol,action,score,price,source,fetched_at,dataset_version) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (self.config.id, self.symbol, sig.action.name, sig.score, sig.price,
                     _src, _fat, _ver))
                sig_id = cur.fetchone()[0]
                cur = conn.execute(
                    "INSERT INTO order_log (strategy_id,symbol,action,volume,price,signal_id,status,account_code,bar_fingerprint,intent_id,slice_index,exec_meta) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (self.config.id, self.symbol, final_order.get("action", sig.action.name),
                     final_order.get("volume", 100), final_order.get("price", 0), sig_id, status,
                     self.account_id, fp, getattr(sig, "intent_id", None),
                     getattr(sig, "slice_index", None),
                     jsonb(sig.exec_meta) if getattr(sig, "exec_meta", None) else None))
                order_id = cur.fetchone()[0]
                conn.commit()
                return sig_id, order_id
        except Exception as e:
            logger.warning("记录 signal/order 日志失败: %s", e)
            return None, None

    @staticmethod
    def _update_order_status(order_row_id: int, status: str,
                             client_order_id: str | None = None, error: str | None = None,
                             vt_orderid: str | None = None) -> None:
        """SC1：order_log 状态流转（submitting→submitted/send_failed；成交/撤单由 trade/事件推进）。

        F-50（2026-09-03）：加 vt_orderid（vnpy 委托号）——重启后 _vt2cid 进程内存丢失，
        write_trade_log 靠 vt_orderid 反查 order_id。client_order_id/vt_orderid 用 COALESCE
        （未传不覆盖既有值，防未来「成交/撤单」流转漏传时清空关联键），error 直接 SET（需支持清空）。
        """
        try:
            from ..data_platform.db import get_conn
            with get_conn() as conn:
                conn.execute(
                    "UPDATE order_log SET status=%s, "
                    "client_order_id=COALESCE(%s, client_order_id), "
                    "error=%s, "
                    "vt_orderid=COALESCE(%s, vt_orderid) WHERE id=%s",
                    (status, client_order_id, error, vt_orderid, order_row_id))
                conn.commit()
        except Exception as e:
            logger.warning("更新 order_log 状态失败 (id=%s -> %s): %s", order_row_id, status, e)

    # ——— 工厂 ———

    @classmethod
    def from_config(cls, config: StrategyConfig, adapter) -> "Strategy":
        """按策略类型（combo=因子组合 / python=Python 代码）分发。

        type == "python" 返回 PythonStrategy；combo 走基类 Strategy；
        其他自定义 type 仍支持源码注册表（编程接口，不用于 Web 策略配置）。
        """
        if config.type == "python":
            return PythonStrategy(config, adapter)
        if config.type == "combo":
            return cls(config, adapter)
        _ensure_builtin_strategies()
        strategy_cls = _STRATEGY_REGISTRY.get(config.type, cls)
        return strategy_cls(config, adapter)


# 策略类型注册表 + 装饰器（P1-1）
_STRATEGY_REGISTRY: dict[str, type] = {}
_BUILTIN_STRATEGIES_LOADED = False


def _ensure_builtin_strategies() -> None:
    """首次 from_config 时加载内置策略包（import 即注册）。

    2026-12-01 修：src/strategies 此前无任何运行期 import，注册表恒空、所有 type 都落
    回基类（注册装饰器等于死代码）。改由 factory 单点懒加载——任何入口（runner/回测/
    Web）都不必各自记得接线。同层依赖（strategy_framework→strategies 均层 2），不违反分层。
    加载失败只告警一次并回落基类：不让一个坏模块阻断所有策略创建。
    """
    global _BUILTIN_STRATEGIES_LOADED
    if _BUILTIN_STRATEGIES_LOADED:
        return
    _BUILTIN_STRATEGIES_LOADED = True
    try:
        import src.strategies  # noqa: F401  —— 触发 @register_strategy
    except Exception as e:  # noqa: BLE001 —— 失败不阻断，回落基类
        logger.warning("内置策略注册失败（回落基类 Strategy）: %s", e)


def register_strategy(type_name: str):
    """策略子类注册装饰器。from_config 按 type 查此表分发。"""
    def decorator(cls):
        _STRATEGY_REGISTRY[type_name] = cls
        return cls
    return decorator


# ——— Python 代码模式（#15） ———

class StrategyContext:
    """Python 代码模式中用户代码唯一可用的上下文。

    用户 on_bar 函数接收此对象，通过它访问数据、下单、管理状态。
    """

    def __init__(self, strategy_id: str, symbol: str):
        self.id = strategy_id
        self.symbol = symbol
        self._bar: dict = {}
        self._history: list[dict] = []
        self._params: dict = {}
        self._state: dict = {}
        self._signal: Signal | None = None
        # 批 119：数据面四态（宿主 Strategy 注入经 _update 透传——PythonStrategy 持策略态）
        self._daily_history: list[dict] | None = None
        self._static = None
        self._supply_degraded = False
        self._daily_n: int = 0
        self._drive_freq = "bar_minute"   # 批200：宿主注入
        self.data = None        # 批197：宿主注入同一 FactorDataStore
        self.calc = None        # 批199：宿主注入同一 FactorCalcFacade
        self._tick: dict = {}

    def _update(self, bar: dict, history: list[dict] | None, params: dict):
        self._bar = bar
        self._history = history or []
        self._params = params
        self._signal = None
        # 批199：与 data 同源的 calc 门面（宿主已注入 data）
        self.calc = self.data.calc if self.data is not None else None
        # 构建 BarContext 供 get_factor 调用（批 119：同经单源 builder）
        self._bar_ctx = build_bar_ctx(
            bar, history or [],
            daily_history=self._daily_history,
            daily_n=getattr(self, "_daily_n", 0) or 0,
            static=self._static,
            supply_degraded=self._supply_degraded, data=self.data,
            drive_freq=getattr(self, "_drive_freq", None) or "bar_minute")

    def _update_tick(self, tick: dict, params: dict | None = None):
        """tick 事件上下文：保留上次 bar 的 history，当前 bar 视图映射 tick 字段。"""
        t = dict(tick or {})
        self._tick = t
        bar = dict(t)
        lp = t.get("last_price")
        if lp is not None:
            bar.setdefault("close", lp)
            bar.setdefault("open", lp)
            bar.setdefault("high", lp)
            bar.setdefault("low", lp)
            bar.setdefault("volume", 0)
        bar.setdefault("close", 0)
        self._bar = bar
        if params is not None:
            self._params = params
        self._signal = None
        self.calc = self.data.calc if self.data is not None else None
        self._bar_ctx = build_bar_ctx(
            bar, self._history,
            daily_history=self._daily_history,
            daily_n=getattr(self, "_daily_n", 0) or 0,
            static=self._static,
            supply_degraded=self._supply_degraded, data=self.data,
            drive_freq=getattr(self, "_drive_freq", None) or "bar_minute")

    # ——— 只读数据 ———

    @property
    def tick(self) -> dict:
        """当前 tick 快照 dict（ts/last_price/bid_vol/ask_vol 等）。"""
        return self._tick

    def get_tick(self, field: str = "last_price", default: float = 0.0):
        """取当前 tick 字段值（on_tick 回调内有效）。"""
        return self._tick.get(field, default)

    def get_bar(self, field: str = "close", default: float = 0.0) -> float:
        """取当前 bar 的字段值。字段: close/open/high/low/volume/ts"""
        return self._bar.get(field, default)

    @property
    def drive_freq(self) -> str:
        """当前回调触发频率（bar_minute / bar_daily / bar_5min 等）。"""
        return getattr(self, "_drive_freq", None) or "bar_minute"

    def get_history(self, n: int = 20) -> list[float]:
        """取当前回调频率最近 n 根 bar 的 close 价格列表（不含当前 bar）。"""
        closes = [h.get("close", 0) for h in self._history[-n:]] if self._history else []
        return closes

    def get_full_history(self, n: int = 20) -> list[dict]:
        """取当前回调频率最近 n 根 bar 完整 dict 列表（不含当前 bar）。"""
        return list(self._history[-n:]) if self._history else []

    def series(self, freq: str, n: int, *, field: str | None = None, scope: str = "self") -> list[dict]:
        """统一历史序列接口：可取任意已供给频率的历史窗（需在策略 needs 中声明）。

        freq 为驱动频率（如 bar_minute/bar_daily）时返回对应已收盘历史；
        其它频率/静态/事件数据由运行时按策略级 needs 预取到 ctx.data。
        """
        _bc = getattr(self, "_bar_ctx", None)
        if _bc is None:
            return []
        return _bc.series(freq, n, field=field, scope=scope)

    def get_param(self, key: str, default=None):
        """取策略参数（由 Web 编辑页配置）。"""
        return self._params.get(key, default)

    # ——— 下单 ———

    def buy(self, volume: float | None = None, price_type: str | None = None) -> Signal:
        """买入信号。volume/price_type 省略=用任务级执行规则，显式传入=代码覆盖。"""
        self._signal = Signal(
            action=Action.BUY, symbol=self.symbol, volume=volume,
            price=self._bar.get("close", 0), price_type=price_type,
            order_validity=None, reason="Python 策略买入",
        )
        self._signal._ctx_explicit = True
        self._signal.vol_explicit = volume is not None
        return self._signal

    def sell(self, volume: float | None = None, price_type: str | None = None) -> Signal:
        """卖出信号。volume/price_type 省略=用任务级执行规则，显式传入=代码覆盖。"""
        self._signal = Signal(
            action=Action.SELL, symbol=self.symbol, volume=volume,
            price=self._bar.get("close", 0), price_type=price_type,
            order_validity=None, reason="Python 策略卖出",
        )
        self._signal._ctx_explicit = True
        self._signal.vol_explicit = volume is not None
        return self._signal

    def hold(self, reason: str = "") -> Signal:
        """持仓不动。"""
        self._signal = Signal(action=Action.HOLD, symbol=self.symbol, reason=reason or "Python 策略持有")
        return self._signal

    # ——— 状态管理 ———

    def set_state(self, key: str, value):
        """保存运行时状态（跨 tick 持久，仅内存）。"""
        self._state[key] = value

    def get_state(self, key: str, default=None):
        """读取运行时状态。"""
        return self._state.get(key, default)

    # ——— 因子调用（双通道：Python 策略也可调注册因子） ———

    def get_factor(self, name: str, **kwargs) -> float:
        """调用注册因子，返回因子值（批231：按因子 input/window 绑定单源上下文）。

        用于 Python 模式策略中调用预置或自定义因子：
            ma_dev = ctx.get_factor("preset_ma_dev", n=20)
        """
        entry = get_factor(name)
        if entry is None:
            raise ValueError(f"未知因子: {name}")
        factor = entry["cls"]()
        factor.params = {**entry.get("params", {}), **kwargs}
        from src.quant_common.event_sources import TICK_SOURCES, normalize_source
        finput = entry.get("input") or "bar"
        fwindow = int(entry.get("window") or 0) or None
        if finput in TICK_SOURCES:
            from .factor import BarContext
            bar = self._bar
            px = float(bar.get("close") or bar.get("last_price") or 0.0)
            fctx = BarContext(close=px, high=px, low=px, open=px,
                              volume=float(bar.get("volume") or 0.0),
                              data=self.data, bound_input=finput, bound_window=fwindow)
        else:
            try:
                src = normalize_source(str(self._drive_freq or "bar_minute"))
            except ValueError:
                src = "bar_1min"
            if src in TICK_SOURCES:
                src = "bar_1min"
            fctx = build_bar_ctx(
                self._bar, self._history,
                daily_history=self._daily_history,
                daily_n=getattr(self, "_daily_n", 0) or 0,
                static=self._static,
                supply_degraded=self._supply_degraded, data=self.data,
                drive_freq=src,
                bound_input=src, bound_window=fwindow)
        return factor.compute(fctx)


class PythonStrategy(Strategy):
    """Python 代码模式策略（#15）。

    用户通过 Web 编辑器写 Python 代码，定义 on_bar(ctx) 函数。
    代码在受限 namespace 中 exec，只可访问 ctx 对象。
    """

    def __init__(self, config: StrategyConfig, adapter):
        super().__init__(config, adapter)
        self._user_code = config.params.get("python_code", "")
        self._ctx = StrategyContext(config.id, config.symbol)
        self._compiled = None
        if self._user_code:
            # P0-1（双盲审计 F1.2 纵深）：保存路径已校验，运行侧再拦一次——覆盖存量旧代码
            _forbidden = _check_ast_blacklist(self._user_code)
            if _forbidden:
                raise ValueError(f"策略代码安全校验失败: {_forbidden}")
            try:
                self._compiled = compile(self._user_code, "<strategy>", "exec")
            except SyntaxError as e:
                raise ValueError(f"Python 策略代码语法错误: {e}")

    def on_bar(self, bar: dict, history: list[dict] | None = None,
               *, freq: str | None = None) -> Signal | None:
        # 批203：多 freq 回调透传 drive_freq（python 模式也支持 freqs）
        if freq:
            self._drive_freq = freq
        self._last_bar = dict(bar)   # 批 66c：基类同款驱动 bar 记忆（盲审 A-P2-2：覆写不调 super=python 模式指纹恒 NULL）
        """Python 模式 on_bar：exec 用户代码，调用户 on_bar(ctx)。

        安全：exec 在受限 namespace 中运行，只暴露 ctx 对象和安全的 builtins 子集。
        """
        # 批 119（独立补审 P1-1）：宿主数据面四态**必须先于 _update** 写入——_update 内
        # build_bar_ctx 会读它们；后写=首根 bar 拿旧缺省（探针实测：首根 0 根/False，第二根才对）
        self._ctx._daily_history = self._daily_history
        self._ctx._static = self._static
        self._ctx._supply_degraded = self._supply_degraded
        self._ctx._daily_n = self._daily_n
        self._ctx._drive_freq = getattr(self, "_drive_freq", "bar_minute")
        self._ctx.data = self._factor_data
        self._ctx._update(bar, history or [], self.config.params)
        # 受限 namespace：只暴露 ctx + on_bar + 安全 builtins 子集
        namespace = {"ctx": self._ctx, "on_bar": None, "__builtins__": dict(_PY_SAFE_BUILTINS)}
        if self._compiled:
            exec(self._compiled, namespace)
        user_on_bar = namespace.get("on_bar")
        if user_on_bar:
            sig = user_on_bar(self._ctx)
            # 如果用户函数返回 None，取 ctx._signal
            if sig is None:
                sig = self._ctx._signal
            if sig and sig.action != Action.HOLD:
                self._bind_py_origin(bar.get("ts"),
                                     getattr(self, "_exec_event_freq", None) or self.config.drive_freq)
                self._apply_execution_rules(sig, sig.price or bar.get("close", 0), respect_explicit=True)
                self.place_order(sig)
            return sig
        return None

    def on_tick(self, tick: dict) -> Signal | None:
        """Python 模式 on_tick：exec 用户代码，调用用户 on_tick(ctx)（订阅 Tick 后生效）。"""
        self._ctx._daily_history = self._daily_history
        self._ctx._static = self._static
        self._ctx._supply_degraded = self._supply_degraded
        self._ctx._daily_n = self._daily_n
        self._ctx._drive_freq = getattr(self, "_drive_freq", "bar_minute")
        self._ctx.data = self._factor_data
        self._ctx._update_tick(tick, self.config.params)
        namespace = {"ctx": self._ctx, "on_bar": None, "on_tick": None, "__builtins__": dict(_PY_SAFE_BUILTINS)}
        if self._compiled:
            exec(self._compiled, namespace)
        user_on_tick = namespace.get("on_tick")
        if not callable(user_on_tick):
            return None
        sig = user_on_tick(self._ctx)
        if sig is None:
            sig = self._ctx._signal
        if sig and sig.action != Action.HOLD:
            self._bind_py_origin(tick.get("ts"), "tick")
        return sig
