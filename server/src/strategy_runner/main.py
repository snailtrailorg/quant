"""策略实盘化入口（#4 修正版 B；批 6b 起 hub 模式唯一）。

每任务独立子进程（hub 模式，ST7 arch-14设计 v2）：
  live_task -> ThinTdGateway(TD-only) + XTPAdapter + hub_worker（消费 hub:bars:* 流）。
  direct 模式（进程内 MainEngine+XtpGateway 自采行情）2026-09-01 批 6b 退役——
  md_mode=direct 显式 EX_CONFIG 拒绝（历史 git 史可考）。

启动: python -m src.strategy_runner.main --task-id <live_task.id>
systemd: systemctl start quant-live-task@<task_id>
"""
import argparse
import logging
import sys
import time

logger = logging.getLogger("strategy_runner")

try:
    from vnpy.event import EventEngine
except ImportError:
    EventEngine = None


def make_event_engine():
    """批188：EventEngine 工厂（供 td_exec 复用——避免 providers/ 外新增 vnpy import，
    D32 S1「只减不增」；本模块顶部已在基线内，复用不新增 vnpy 依赖行）。"""
    if EventEngine is None:
        raise RuntimeError("vnpy.event 不可用（EventEngine 未安装）")
    return EventEngine()


# 2026-08-19 模块归位：build_xtp_setting 搬 strategy_framework/broker（hub/runner 双消费方）；
# 此别名保 tests/scripts 旧 import 兼容
# 批65a：builder 下沉 td_registry 后 main 零直接使用——属性别名保 tests/scripts 旧 import
# 兼容（from-import 的 F401 告警用属性访问规避：pyflakes 不报属性绑定未用；runner_client_id
# 全仓零处从 main import——不留死兼容面，代码审 P2-3）
import src.strategy_framework.broker as _broker_mod

_build_xtp_setting = _broker_mod.build_xtp_setting

# 批 4a（2026-08-27）：交易域九单元单源化于 trading（write_trade_log/快照/熔断沿/recalc/
# stop_due/对账/frozen/buy_ok/_flush_positions）——direct 与 hub worker 共享，语义与提取前
# 零漂移（知情差异五条见 docs/obsolete/任务归档/批4-worker迁移与trading解耦.md v2.1）
from src.strategy_runner import trading

# --- SA4 退出码分类（sysexits 惯例；单元 Restart=on-failure + RestartPreventExitStatus=78）---
EX_OK = 0          # 正常停止（任务 stopped/策略 disabled）--on-failure 不拉起（F-36 churn 根修）
EX_TEMPFAIL = 75   # 瞬态（依赖探活退避耗尽）--systemd 重启 + reconciler 接管
EX_CONFIG = 78     # 永久配置错误（任务/策略不存在、凭证缺失、symbol 解析失败）--不重启，Failed 告警人工


def _pg_alive() -> bool:
    """PG 探活（SA4 依赖探活的硬依赖项；Valkey 运行期已全路径容忍，不阻塞启动）。"""
    try:
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def _wait_for_deps(max_wait: float = 600.0) -> bool:
    """SA4 启动依赖探活 + 进程内指数退避（5->10->20->40->60s 封顶）。

    服务器重启序（PG 慢于 runner）旧逻辑首查即崩 -> 5 次/5min 打穿 StartLimit ->
    Failed 死透等人工。改：进程内等依赖恢复（期间喂 systemd watchdog 防 90s 误杀），
    耗尽（默认 10min）返回 False 由上层 EX_TEMPFAIL 退出--systemd RestartSec 后重试，
    Failed 后 reconciler 兜底。返回 True = 依赖就绪。
    """
    delays = [5, 10, 20, 40]
    waited = 0.0
    while True:
        if _pg_alive():
            if waited:
                logger.info("依赖探活：PG 恢复（等待 %.0fs）", waited)
            return True
        _sd_notify("WATCHDOG=1")   # 探活期间照常喂狗，防 WatchdogSec 误杀
        d = delays.pop(0) if delays else 60
        waited += d
        if waited >= max_wait:
            logger.error("依赖探活退避耗尽（PG %.0fs 不可达）", waited)
            return False
        logger.warning("PG 未就绪，%.0fs 后重试（已等 %.0fs）", d, waited)
        time.sleep(d)


def _warmup_daily(symbol: str, n: int) -> list[dict]:
    """批 119：日线窗暖机补拉（DataBus 层；读窗=声明 N 日×2 余量，经 trim_daily 裁到位）。

    沿 _warmup_history 先例（模块级可导入——DataBus mock 单测拉不起 main 流程也能测）；
    失败 fail-open 返 []（判定层按 daily_actual=0 走三分支，不在此炸）。
    """
    from datetime import datetime as _dt
    from datetime import timedelta

    from src.data_platform.databus import DataBus
    from src.quant_common.contract import DataRequest
    from src.strategy_framework.factor import trim_daily
    from src.strategy_runner.hub_worker import _crypto_provider
    try:
        source = _crypto_provider(symbol)
        req = DataRequest(kind="bar_daily", symbols=(symbol,), temporality="historical",
                          freq="1D", range_=(_dt.now() - timedelta(days=n * 2 + 15), _dt.now()),
                          source=source)
        frame, _wm = DataBus().get_bars(req)
        rows = [{"ts": r[2], "open": float(r[3]), "high": float(r[4]), "low": float(r[5]),
                 "close": float(r[6]), "volume": float(r[7]), "amount": float(r[8] or 0)}
                for r in frame.rows]
        return trim_daily(rows, _dt.now(), n)
    except Exception as e:
        logger.warning("%s 日线暖机补拉失败（fail-open 空窗，判定层降级）: %s", symbol, e)
        return []


def judge_supply(symbol: str, needs: dict[str, int], history_len: int,
                 list_date_fn=None, trading_days_between=None,
                 daily_actual: int = -1, data_actual: dict[str, int] | None = None) -> dict:
    """批 118 判定语义（钉死于任务文件产出 4——**纯函数**，main/hub_worker 双消费）。

    批 119 扩界（118 域授权扩界，任务文件声明）：daily_actual ≥0 时对 needs 的
    bar_daily:N 做同构三分支（系数=1 根/日 vs 分钟 240——A-P1-2）；-1=未供给
    （调用侧没拉日线=不判，兼容旧调用面）。

    入参：
      symbol          标的（branch② 读 list_date 用）
      needs           策略聚合声明（aggregate_needs 产物；bar_minute 窗=声明窗）
      history_len     暖机后实得根数（PG + 流回放合并后）
      list_date_fn    依赖注入（默认 security_master.sm_inception——测试 mock 点；
                      返回 ISO 'YYYY-MM-DD' 或 None）
      trading_days_between 依赖注入（默认=日历自然日近似；A 股真交易日历见
                      md_session.get_trade_calendar，此处自然日近似**低估**可得根数：
                      （自然日≤交易日数 ⇒ 估算偏小 ⇒ 偏向 degraded 而非放行）。

    返回 dict（调用方照 decision 行动——本函数不 exit 不告警）：
      {"action": "ok"|"degraded"|"reject",
       "reason": str, "kind": str|None, "declared": int, "actual": int}

    三分支 + 两补充（任务文件产出 4）：
      ① kind ∉ DATA_KINDS 或 ∈ L2 占位集 ⇒ reject——EX_CONFIG 拒启（消静默不供给；
         词表校验在写侧已拦，此处兜底防 DB 手改/旧数据）；
      ② kind 合法但供给不足（history_len < 声明窗）⇒ list_date 判界：
         上市 ≥ 声明窗（标的够老而数据缺）⇒ degraded+告警（瞬态，同步层追）；
         上市 < 声明窗（标的太新，真不可满足）⇒ reject；
         list_date 无档（SM 未回填）⇒ 归 degraded（≠标的太新——判定层不依赖
         数据模块生命周期，2026-10-10 立法）；
      ③ rewarm 后窗口缩至 < 声明窗 ⇒ 同②（degraded——流回放窗有限是常态，不升级拒启；
         hub_worker._rewarm 消费侧：judge_supply(symbol, needs, len(fresh)) 取 reason 告警）；
      补充：读库失败 ⇒ 调用侧 fail-open+告警（现状 #7，D27 边界，不在本函数）。
    """
    from src.quant_common.contract import DATA_KINDS
    from src.strategy_framework.factor import L2_PLACEHOLDER_KINDS
    from src.strategy_runner import WARMUP_CAP
    if list_date_fn is None:
        from src.data_platform.security_master import sm_inception as list_date_fn
    _BARS_PER_DAY = 240   # 上市时长→分钟根数估算系数（A 股 4h/日）。⚠ crypto=1440 根/日，本系数
                      # 低估 ~9 倍 ⇒ 分支②「标的太新」对 crypto 误拒——crypto gate 未开暂不触发，
                      # 修法（按 market 分系数）挂待办 §二，随 116 时间轴重裁一并
    if trading_days_between is None:
        def trading_days_between(d0, d1):   # 自然日近似（保守：高估可得根数）
            return (d1 - d0).days * _BARS_PER_DAY // 365

    minute_n = int(needs.get("bar_minute", 0))
    # 分支①：词表/占位/L2 兜底校验（写侧已拦；DB 手改/旧脏行防线）——先于一切
    # （纯 L2 声明 bar_minute=0 也要拒——不因无分钟窗短路放过非法键）
    bad = [k for k in needs if k not in DATA_KINDS or k in L2_PLACEHOLDER_KINDS]
    if bad:
        return {"action": "reject",
                "reason": f"needs 含非法/L2 占位键: {bad}（词表=DATA_KINDS；depth/stream_tick 引擎侧无供给管道）",
                "kind": bad[0], "declared": minute_n, "actual": history_len}
    # 批 119 D1（自审补）：fundamental_daily 本批**砍映射不供给**（时变数据进恒容器=语义错位）——
    # 声明了必须响亮拒绝，否则=「声明了却静默不供给」（118 立法的复发面）
    if "fundamental_daily" in needs:
        return {"action": "reject",
                "reason": "needs 含 fundamental_daily——批 119 暂不供给该类（时变逐日数据，进 static 会恒定化；"
                          "改声明 bar_daily 或待专项批接入）",
                "kind": "fundamental_daily", "declared": int(needs.get("fundamental_daily", 0)),
                "actual": history_len}
    # 批197：因子数据能力供给判定（static_list / 正股日线）与既有三分支同构
    if data_actual is not None:
        if needs.get("static_list") and int(data_actual.get("static_list", 0)) <= 0:
            return {"action": "degraded", "kind": "static_list",
                    "reason": "因子静态/条款供给为空（瞬态，同步层追）",
                    "declared": int(needs.get("static_list", 0)), "actual": 0}
        _dn = int(needs.get("bar_daily", 0))
        if "static_list" in needs and _dn > 0:
            _under = int(data_actual.get("underlying_bar_daily", 0))
            if _under < _dn:
                return {"action": "degraded", "kind": "underlying_bar_daily",
                        "reason": f"因子正股日线实得 {_under} < 声明 {_dn}",
                        "declared": _dn, "actual": _under}
    if minute_n <= 0 and daily_actual < 0:
        return {"action": "ok", "reason": "无 bar_minute 声明", "kind": None,
                "declared": 0, "actual": history_len}
    # 批 119 扩界：bar_daily 三分支（系数 1 根/日；结构复刻 minute 链——kind/declared/actual 口径同）
    daily_n = int(needs.get("bar_daily", 0))
    if daily_n > 0 and daily_actual >= 0:
        if daily_actual >= daily_n:
            pass   # daily 充足——继续 minute 判定（两 kind 独立判，minute 不足仍会降级）
        else:
            try:
                ld2 = list_date_fn(symbol)
            except Exception:
                ld2 = None
            if ld2 is None:
                return {"action": "degraded",
                        "reason": f"{symbol} bar_daily 实得 {daily_actual} < 声明 {daily_n}（list_date 无档归瞬态）",
                        "kind": "bar_daily", "declared": daily_n, "actual": daily_actual}
            from datetime import date as _d2
            from datetime import datetime as _dt2
            try:
                d0d = _d2.fromisoformat(str(ld2)[:10])
            except ValueError:
                return {"action": "degraded",
                        "reason": f"{symbol} bar_daily 不足且 list_date 脏值 {ld2!r}",
                        "kind": "bar_daily", "declared": daily_n, "actual": daily_actual}
            listed_d = trading_days_between(d0d, _dt2.now().date())   # 系数换算：daily=1 根/日
            if listed_d < daily_n:
                return {"action": "reject",
                        "reason": f"{symbol} 上市 {listed_d} 日 < bar_daily 声明 {daily_n} 日（真不可满足）",
                        "kind": "bar_daily", "declared": daily_n, "actual": daily_actual}
            return {"action": "degraded",
                    "reason": f"{symbol} 标的够老但日线缺（实得 {daily_actual} < {daily_n}）——瞬态，同步层追",
                    "kind": "bar_daily", "declared": daily_n, "actual": daily_actual}
    if minute_n <= 0:
        return {"action": "ok", "reason": "无 bar_minute 声明", "kind": None,
                "declared": 0, "actual": history_len}
    if minute_n > WARMUP_CAP:
        return {"action": "reject",
                "reason": f"bar_minute 声明 {minute_n} 超 cap {WARMUP_CAP}——请改小窗口或联系管理员上调",
                "kind": "bar_minute", "declared": minute_n, "actual": history_len}
    if history_len >= minute_n:
        return {"action": "ok", "reason": "", "kind": "bar_minute",
                "declared": minute_n, "actual": history_len}
    # 分支②：供给不足 ⇒ list_date 判界
    try:
        ld = list_date_fn(symbol)
    except Exception:   # SM 读失败=无档语义（fail-soft 归 degraded——判定层不依赖数据模块生命周期）
        ld = None
    if ld is None:
        return {"action": "degraded",
                "reason": f"{symbol} list_date 无档（SM 未回填≠标的太新）——实得 {history_len} < 声明 {minute_n}，"
                          "按瞬态供给不足降级（同步层追），不拒启",
                "kind": "bar_minute", "declared": minute_n, "actual": history_len}
    from datetime import date
    from datetime import datetime as _dt
    try:
        d0 = date.fromisoformat(str(ld)[:10])
    except ValueError:
        return {"action": "degraded",
                "reason": f"{symbol} list_date 脏值 {ld!r}——同无档归 degraded（不猜）",
                "kind": "bar_minute", "declared": minute_n, "actual": history_len}
    listed_days = trading_days_between(d0, _dt.now().date())
    if listed_days * _BARS_PER_DAY < minute_n:
        return {"action": "reject",
                "reason": f"{symbol} 上市 {_dt.now().date() - d0}（{ld}）短于声明窗 {minute_n} 根分钟"
                          f"（估可得 ~{listed_days * _BARS_PER_DAY} 根）——真不可满足，拒启",
                "kind": "bar_minute", "declared": minute_n, "actual": history_len}
    return {"action": "degraded",
            "reason": f"{symbol} 上市 {ld} 够老但实得 {history_len} < 声明 {minute_n}"
                      "（上市 ≥ 声明窗缺数据=瞬态，同步层追）",
            "kind": "bar_minute", "declared": minute_n, "actual": history_len}


def _warmup_history(symbol: str, n: int | None = None) -> list:
    """PG 暖机：读历史 bar 填充 history（因子初始化 / 断线补缺口，#4）。返回 list。

    批 118：n=None ⇒ 由调用侧按 needs 聚合传入（本函数不再持默认值——基线窗真源=
    WARMUP_BASELINE，消费点唯一化）；读库窗 cap=WARMUP_CAP（rewarm 兜底重入时
    超限裁到 cap——启动路径的超 cap 由 _judge_needs 拒启前置，能走到这里的多为
    rewarm 侧回填，裁剪+日志即可，不静默截首启声明）。
    """
    from src.strategy_runner import WARMUP_BASELINE, WARMUP_CAP
    if n is None:
        n = WARMUP_BASELINE
    history = []
    try:
        from datetime import datetime as _dt
        from datetime import timedelta

        from src.data_platform.databus import DataBus
        from src.quant_common.contract import DataRequest
        from src.strategy_runner.hub_worker import _crypto_provider
        source = _crypto_provider(symbol)   # D3：加密 per-account 暖机按 source 过滤（A股 None 不过滤）
        req = DataRequest(kind="bar_minute", symbols=(symbol,), temporality="historical",
                          freq="1min", range_=(_dt.now() - timedelta(days=30), _dt.now()),
                          source=source)
        frame, _wm = DataBus().get_bars(req)
        if len(frame.rows) > WARMUP_CAP:
            logger.warning("暖机读库窗 %d 超 cap %d，裁到 cap（rewarm 回填路径）", len(frame.rows), WARMUP_CAP)
        # 11 字段序（BAR_COLUMNS）：symbol,freq,ts,open,high,low,close,volume,amount,adj_factor,source
        for r in frame.rows[-min(n, WARMUP_CAP):]:
            history.append({
                "ts": r[2],
                "open": float(r[3]), "high": float(r[4]),
                "low": float(r[5]), "close": float(r[6]),
                "volume": float(r[7]) if r[7] else 0,
            })
        logger.info("PG 暖机: 读 %d 根历史 bar（窗 n=%d）", len(history), n)
    except Exception as e:
        logger.warning("PG 暖机失败（因子首次可能不准）: %s", e)
    return history


# ——— SA 稳定性加固（2026-08-17 稳定性检查 SA1/SA2，F-26/F-24/F-25/F-18）———
# 批 4a：_flush_positions / _account_baseline_capital 提取至 trading.py（direct 与 hub worker 单源）

# 2026-08-19 模块归位：guard/sd_notify/session 来自 quant_common（本包禁止依赖告警层，
# alert 回调在此注入——safe_notify 收编三处重复 try/except notify 模式）
from src.quant_common.guard import guard as _guard_base
from src.quant_common.guard import sd_notify as _sd_notify


def _alert(title: str, body: str = "", code: str | None = None) -> None:
    """runner 侧告警：never-raise（safe_notify），绝不影响交易主流程。"""
    from src.alert_notify.notify import safe_notify
    safe_notify("critical", title, body, code=code)


def _guard(name):
    """守卫+告警注入（quant_common.guard 是无告警纯版）。

    alert 用 lambda 晚绑定模块全局 _alert——测试 patch src.strategy_runner.main._alert
    对已装饰 handler 仍生效（P-S6 patch 语义；直接传 _alert 会在装饰期固化=假绿）。
    """
    return _guard_base(name, alert=lambda title, body="": _alert(title, body, code="runtime.guard"))


# 批 65a（D26-A）：TD builder+注册表下沉 td_registry（main 保留分发调用+EX_CONFIG 异常处理）。
# 兼容 re-export：test_d5_account_binding 断言 main._TD_BUILDERS（同对象别名）。
from src.strategy_runner.td_registry import TD_BUILDERS, build_td_runtime

_TD_BUILDERS = TD_BUILDERS


def td_terminal_for_task(tid: int) -> int:
    """批204：live_task 的 TD 会话号（任务号段 3..99，账号级 2 独占常驻 td-exec）。

    真源=session_slot._terminal_for("td", tid, None)；抽此函数供行为断言直接调用，
    避免测试为了验证一行透传而 mock 整条 hub 启动链。
    """
    from src.strategy_runner.session_slot import _terminal_for
    return _terminal_for("td", tid, None)


def _run_hub_mode(sid, tid, name, s_type, symbol, factors, aggregator, params, initial_capital,
                  account_id=None, owner_username=None, is_paper=False, drive_freq=None,
                  signal_freq=None, exec_freq=None, exec_timing=None, exec_vwap_min=None,
                  freqs=None, subscribes_tick=None, execution_rules=None, trigger_on=None):
    """ST7 hub 模式 worker（设计 14 v2 §3）：TD-only 接入 + 流消费，SA/SB/SC 机制全复用。

    owner_username（批15）：live_task 归属人 → strategy.operator 实例属性 → order["operator"]
    → check_order 2.5 市场操作权限判定。旧 --id 路径无值=None → operator 空 → 2.5 拒单
    critical（预期 fail-closed）。
    is_paper（批 86-B）：paper 任务豁免 stub 硬闸 + paper_mode 注入（adapters/strategy）。
    缺省 False=实盘语义——未显式传值的调用路径一律按实盘（fail-safe）。"""
    from vnpy.event import EventEngine

    from src.strategy_framework.broker import get_interface_row
    from src.strategy_framework.strategy import Strategy, StrategyConfig
    from src.strategy_runner.hub_worker import run as hub_worker_run

    logger.info("任务 %s 以 hub 模式启动（策略 %s 标的 %s）", tid or sid, sid, symbol)
    boot_epoch = int(time.time())   # 评审 S8：秒级 epoch（分钟级同分钟重启会撞 id）

    # D5：读 account 行 → provider（行=account_id，禁硬编码 XTP）。取数失败（禁用/凭证缺/DB 异常）
    # raise → 永久配置错误，单次干净 exit 78（RestartPreventExitStatus 豁免，防 on-failure 重启风暴）
    try:
        iface = get_interface_row(code=account_id)
    except Exception as e:
        logger.error("读 account 行失败（id=%s），拒绝启动: %s", account_id, e)
        sys.exit(EX_CONFIG)
    provider = iface["provider"]

    ee = EventEngine()
    ee.start()   # 同 md_hub：直连 EventEngine（不经 MainEngine）须自启

    # 批 6b（EVENT_LOG 修，批 4 迁移遗漏）：TD 会话日志（连接/断开/重登/拒单）走
    # EVENT_LOG——hub 模式此前未注册全被吞（md_hub 批 0 修过同款盲区）。
    from vnpy.trader.event import EVENT_LOG

    @_guard("worker.on_log")
    def on_log(event):
        logger.info("[gw] %s", getattr(event.data, "msg", event.data))
    ee.register(EVENT_LOG, on_log)
    # 批 68：order_log 终态回写（builder 前注册接住 EMT RESTART 当日重放）。
    # 172b：消费改走 ExecutionPort，翻译+回调整体在 ACL 守卫内；adapter 用 holder 惰性绑定
    # （build 返回前为 None，早到事件靠 vt_orderid 认领，不抛 NameError）。
    from vnpy.trader.event import EVENT_ORDER, EVENT_TRADE

    from src.strategy_runner.legacy_exec_port import LegacyExecutionPort
    _adapter_holder: dict = {"a": None}
    # P3 双轨：plugin 账号的端口在 build 时产生（订阅紧随其后）；legacy 维持 build 前订阅
    _impl = "legacy"
    try:
        from src.data_platform.db import get_conn as _gc
        with _gc() as _c:
            _r = _c.execute("SELECT impl FROM trade_interface WHERE code=%s", (account_id,)).fetchone()
        _impl = (_r[0] if _r else "legacy")
    except Exception:   # noqa: BLE001 —— 读不到按 legacy（不阻断启动）
        pass
    exec_port = LegacyExecutionPort(
        ee, lambda: _adapter_holder["a"], _guard, EVENT_ORDER, EVENT_TRADE,
    ) if _impl != "plugin" else None

    @_guard("worker.on_order_status")
    def on_order(d):
        # 批174：拒因由插件 pop_order_error 产出、编排层落 order_log.error（插件不写业务库）
        _err = ""
        try:
            from src.quant_common.domain import OrderStatus
            if getattr(d, "status", None) == OrderStatus.REJECTED:
                _fn = getattr(exec_port, "pop_order_error", None)
                if callable(_fn):
                    _err = _fn(getattr(d, "vt_orderid", "")) or ""
        except Exception:   # noqa: BLE001 —— 取拒因失败不阻断回写
            _err = ""
        trading.write_order_status(d, _adapter_holder["a"], sid, symbol, error=_err)
        # 批 69a：SSE 信号帧（零内容——信任边界立法；重拉 /api/orders 由前端做）
        try:
            from src.quant_common.eventbus import bus  # 惰性导入（notify.py:89 先例）
            bus.publish_cross_process(0, "order_update", {})
        except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
            pass
    if exec_port is not None:
        exec_port.subscribe_order(on_order)

    if is_paper:
        # paper：**任何账户都不建券商连接**——统一 PaperAdapter（不持网关、只记 paper_trade_log）。
        # 2026-12-01 修：此前 paper 走 build_td_runtime(provider)，绑 td-paper（provider=paper）
        # 因无适配器直接 EX_CONFIG；绑真实账户则会建真网关（paper_mode 只在记账分支生效，
        # 存在真发单风险）。现在 paper 与 provider 彻底解耦。
        from src.strategy_framework.adapters import create_adapter
        paper_adapter = create_adapter("paper")
        paper_adapter.paper_mode = True          # send_order → 落 paper_trade_log
        paper_adapter.paper_task_id = tid        # paper_trade_log 外键
        rt = {"gw": None, "td_api": None, "adapter": paper_adapter, "setting": None,
              "td_open": True, "lead": None, "lag": None, "cfg_adapter": provider}
        logger.info("实盘任务 %s 以【纸上交易】模式启动：实时行情 + 完整风控链，订单不进入市场，无券商账户快照", tid)
    else:
        # 批 65a：单入口分发（EX_CONFIG 异常处理留此调用点——78=RestartPrevent 豁免防重启风暴）
        try:
            # 批204：TD 会话按任务号段分配（session_slot.py:4「TD 每任务一个会话」）；
            # 与账号级常驻 td-exec 的 code_terminal(td_code) 固定号分离，避免抢号拒启。
            rt = build_td_runtime(provider, ee, tid, account_id, boot_epoch,
                                  terminal_id=td_terminal_for_task(tid))
        except Exception as e:
            logger.error("TD 运行时组装失败（provider=%s），拒绝启动: %s", provider, e)
            sys.exit(EX_CONFIG)
        if rt is None:
            # 非 XTP：TD 网关未实现（加密 stub / EMT 仅 MD）→ 加密 stub 硬闸（D5 落）
            # 硬闸用「该 account 分项实盘开关」（总闸 AND provider 分项），非全局总闸（盲审 B：跨市场耦合）
            from src.data_platform.settings import is_live_trading_enabled
            if is_live_trading_enabled():
                from src.data_platform.db import get_conn
                with get_conn() as conn:
                    row = conn.execute(
                        "SELECT enabled FROM live_trading_config WHERE market=%s", (provider,)).fetchone()
                if row and row[0]:
                    logger.error("provider %s 的 TD 网关未实现（加密 stub 硬闸），拒绝启动", provider)
                    sys.exit(EX_CONFIG)
            try:
                from src.strategy_framework.adapters import create_adapter
                # stub（is_live 关时仅启动不下单）
                stub_adapter = create_adapter(provider)
            except Exception as e:
                logger.error("provider %s 未注册 TD 适配器，拒绝启动: %s", provider, e)
                sys.exit(EX_CONFIG)
            rt = {"gw": None, "td_api": None, "adapter": stub_adapter, "setting": None,
                  "td_open": True, "lead": None, "lag": None, "cfg_adapter": provider}

    if exec_port is None:
        exec_port = rt.get("exec_port") or LegacyExecutionPort(
            ee, lambda: _adapter_holder["a"], _guard, EVENT_ORDER, EVENT_TRADE)
        exec_port.subscribe_order(on_order)

    gw = rt["gw"]
    td_api = rt["td_api"]
    adapter = rt["adapter"]
    _adapter_holder["a"] = adapter   # 172b：ACL 惰性绑定（早到事件此前为 None）
    setting = rt["setting"]
    _td_open = rt["td_open"]
    _lead, _lag = rt["lead"], rt["lag"]
    cfg_adapter = rt["cfg_adapter"]

    adapter.account_id = account_id   # D2：成交/委托日志 per-account 落库（write_trade_log 读此）
    cfg = StrategyConfig(id=sid, name=name, type=s_type, symbol=symbol, adapter=cfg_adapter,
                         enabled=True, factors=factors or [], aggregator=aggregator or {},
                         params=params or {}, drive_freq=drive_freq,
                         signal_freq=signal_freq or "", exec_freq=exec_freq or "",
                         freqs=list(freqs or []), subscribes_tick=bool(subscribes_tick),
                         exec_timing=exec_timing or "", exec_vwap_min=exec_vwap_min or 5,
                         execution_rules=execution_rules, trigger_on=trigger_on)
    from src.strategy_framework.tick_policy import assert_live_allowed
    try:
        assert_live_allowed(cfg, "paper" if is_paper else "live")
    except ValueError as e:
        logger.error("tick 策略实盘边界拒绝启动: %s", e)
        sys.exit(EX_CONFIG)
    strategy = Strategy.from_config(cfg, adapter)
    strategy.market = iface.get("market")
    strategy.task_id = tid
    # 批15：owner 经实例属性注入（不动构造签名——from_config 调用点含 backtest.py，
    # 改签名会炸回测）；place_order 读 getattr(self, "operator", "")
    strategy.operator = owner_username or ""
    # D2：account 身份经实例属性注入（同 operator 模式）——读方 _held_volume 等按此过滤，
    # 未注入（None）时读方 `account_id=NULL` 恒 false → 返回 0/空（fail-closed 不混仓）
    strategy.account_id = account_id
    # 批 86-B：paper 标记注入（同 operator/account_id 模式）——place_order 读它决定
    # 是否让 check_order 跳过「实盘开关」一级。**未注入时 getattr 默认 False=实盘语义**（fail-safe）。
    strategy.paper_mode = is_paper
    # 批237：注入执行网关（即时直通 / 延迟落 exec_intent）；paper 组合回放注入账户口径
    from src.data_platform.specs import MarketSpec
    from src.strategy_framework.execution_gateway import ExecutionGateway
    _mkt = iface.get("market")
    strategy.execution_gateway = ExecutionGateway(
        task_id=tid, strategy_id=sid, symbol=symbol, market=_mkt,
        execution_rules=execution_rules or {},
        spec=MarketSpec.of(_mkt) if _mkt else None,
        source_default=drive_freq or "bar_1min")
    if is_paper and tid is not None:
        from src.strategy_runner.exec_planner import paper_portfolio
        strategy.portfolio_provider = lambda: paper_portfolio(
            tid, initial_capital, symbol, _mkt, spec=MarketSpec.of(_mkt) if _mkt else None)

    # ——— 批 118：needs 声明真源 → 暖机自适应 + 判定三分支（装载后、暖机前）———
    from src.strategy_framework.factor import NeedsError, aggregate_needs, validate_needs

    from src.strategy_runner import WARMUP_BASELINE, WARMUP_CAP
    needs = aggregate_needs(strategy)
    try:
        # 分支①兜底：拼错键 / L2 占位键 ⇒ EX_CONFIG（词表校验写侧已拦；此处防
        # DB 手改/迁移前旧脏行——启动期响亮失败，消「声明了却静默不供给」）
        validate_needs(needs)
    except NeedsError as e:
        logger.error("策略 %s 因子 needs 声明非法，拒绝启动: %s", sid, e)
        sys.exit(EX_CONFIG)
    _minute_n = int(needs.get("bar_minute", 0))
    if _minute_n > WARMUP_CAP:
        logger.error("bar_minute 声明 %d 超暖机上限 %d，拒绝启动（不静默截）——改小因子窗口或上调上限",
                     _minute_n, WARMUP_CAP)
        sys.exit(EX_CONFIG)
    warmup_n = max(WARMUP_BASELINE, _minute_n)
    logger.info("策略 %s 数据声明 needs=%s（bar_minute=%d）→ 暖机窗 %d", sid, needs, _minute_n, warmup_n)

    history = _warmup_history(symbol, n=warmup_n)
    # 批 119：needs 含 bar_daily ⇒ 暖机补拉日线窗（DataBus 层——A03 路由不可绕；
    # crypto 按 source 过滤对齐 _warmup_history 的 D3 先例）；static 挂 SMClient 单点。
    _daily_n = int(needs.get("bar_daily", 0))
    _daily_rows: list[dict] = []
    if _daily_n > 0:
        _daily_rows = _warmup_daily(symbol, _daily_n)
    _static_attr = None
    if "static_list" in needs:   # 批 119 D1：只收无时序静态行——fundamental_daily（时变，daily_basic 逐日）**不进 static**
        try:
            from src.data_platform.security_master import SMClient
            _static_attr = SMClient().get(symbol)   # 实例方法（盲审 B 审点 7 自补：类直调=TypeError 落 fail-open 恒 None）；SecurityAttr 12 字段 frozen
        except Exception as e:
            logger.warning("static 供给读 SM 失败（fail-open，static=None）: %s", e)
    # 批197：按 needs 一次预取因子数据能力（ctx.data）；raw BarContext/StrategyContext 共用
    from src.data_platform.factor_data import prefetch_factor_data
    from datetime import datetime as _dt197
    _need_factor_data = bool(needs) and (getattr(strategy, "_runtime", None) is None or "static_list" in needs)
    strategy._factor_data = prefetch_factor_data(
        symbol, needs, as_of=_dt197.now(), own_daily=_daily_rows) if _need_factor_data else None

    _data_actual = None
    if strategy._factor_data is not None:
        _store = strategy._factor_data
        _data_actual = {
            "static_list": len(getattr(_store, "_static", []) or []),
            "underlying_bar_daily": len(getattr(_store, "_underlying", []) or []),
        }
    decision = judge_supply(symbol, needs, len(history), daily_actual=len(_daily_rows),
                            data_actual=_data_actual)
    # degraded/reject 信息挂 strategy 实例属性（批 119 BarContext 扩展的读点；
    # 本批消费面=runner 启动日志+告警）
    strategy.warmup_result = decision
    # 批 119：数据面三态注入实例（ctx 构造经 build_bar_ctx 读——基类不触数据层）
    strategy._daily_history = _daily_rows or None
    strategy._static = _static_attr
    strategy._supply_degraded = decision["action"] == "degraded"
    strategy._daily_n = _daily_n   # 批 119：日界滚动钩子读（hub_worker._daily_roll）
    if decision["action"] == "reject":
        logger.error("暖机判定拒启（%s 实得 %s/%s 根）: %s",
                     symbol, decision["actual"], decision["declared"], decision["reason"])
        sys.exit(EX_CONFIG)
    if decision["action"] == "degraded":
        logger.warning("暖机判定降级（%s）: %s——继续启动（瞬态供给不足，同步层追）", symbol, decision["reason"])
        _alert(f"实盘任务 {tid or sid} 暖机供给不足（{symbol}）",
               decision["reason"], code="warmup.degraded")

    # 评审 C2：冻结的真实抓手——包 adapter.send_order（下单唯一咽喉，strategy.place_order 必经）。
    # S6 修订（2026-08-18）：两段判定——①sticky 冻结（untrusted/gap=数据污染事实）BUY 拒/SELL 放；
    # ②动态新鲜度（bar 停更/hub 心跳）在 send_order 时刻按事实判定（ctx["buy_ok"] 由 hub_worker.run
    # 注入），不再依赖后台定时器预计算的 frozen["now"]——日历/节奏预期从动作路径清零。
    # 批 76（F2）：新增 sticky_cause 成因键——"ts_gap"/"seq_gap"/"untrusted"，决定自动化档位
    # （仅 seq_gap 走衔接自动解；真坏两类人工解）。判据仍是 sticky 布尔（frozen_allows 零改动）。
    frozen: dict = {"now": False, "sticky": False, "sticky_cause": None}
    # M4：本任务消费的行情键 = 统一解析入口（实盘走 td_md_map，paper 按市场选 enabled MD）
    try:
        from src.data_platform.iface_store import resolve_task_md_code
        _md_code = resolve_task_md_code(account_id, symbol)
    except Exception as e:
        logger.error("行情接口解析失败（account=%s symbol=%s），拒绝启动: %s", account_id, symbol, e)
        sys.exit(EX_CONFIG)
    strategy.md_code = _md_code
    # 批231/228：启动事件源能力校验（按实际接口/市场 fail-closed，不静默降级）
    try:
        from src.data_platform.capabilities import assert_event_sources_supported
        _req_sources = strategy.required_event_sources()
        if _req_sources:
            assert_event_sources_supported(_req_sources, md_code=_md_code, account_code=account_id)
    except Exception as e:
        logger.error("事件源能力校验失败，拒绝启动: %s", e)
        sys.exit(EX_CONFIG)
    # 批231：combo 多事件源运行时历史预热（emit=False，重启重建；tick 等实时事件填充）
    try:
        strategy.warmup_from_history(
            history=history, daily_rows=_daily_rows, account_id=account_id,
            md_code=_md_code, market=iface.get("market"))
    except Exception as e:
        logger.warning("事件源运行时预热失败（继续启动，首事件前不交易）: %s", e)
    _orig_send = adapter.send_order
    ctx: dict = {}   # hub_worker.run 的上下文（buy_ok 在 run 内注入）

    adapter.send_order = _make_gated_send(ctx, frozen, tid, sid, _alert, _orig_send)

    def _exec_buy_ok() -> bool:
        """批237：延迟意图执行窗的 BUY 事实检查（不绕过 S6 心跳/时段/bar 新鲜度）。"""
        import time as _t237
        from datetime import datetime as _dt237, timezone as _tz237
        if not is_paper:
            fn = ctx.get("buy_ok")
            return bool(fn and fn())
        mkt = ctx.get("market_spec")
        if mkt is None or not mkt.is_open_at(_dt237.now(_tz237.utc)):
            return False
        if ctx.get("exec_basis_fallback"):
            # 分钟 bar 全缺、降级日线 open（window_basis 已实证有价），不因无分钟流误拒
            return True
        last_ts = float(ctx.get("exec_last_bar_ts") or 0)
        if last_ts <= 0:
            return False
        try:
            max_age = max(60.0, mkt.get_default_max_age_ms("bar_1min") / 1000.0)
        except Exception:
            max_age = 300.0
        return (_t237.time() - last_ts) <= max_age

    def _stop_check() -> bool:
        # 4a 单源化：停止判定收口 trading.stop_due（worker 5s 节奏在 hub_worker.run 调用侧保持）
        return trading.stop_due(tid, sid)

    def _reconcile() -> None:
        """hub worker 启动/重连对账（4a 单源化：runner 超集=在场委托+成交补录+WAL 残留，
        知情差异①——worker 由只告警在场委托升级，启动与 TD 重连沿均变化，知情接受）。"""
        trading.reconcile_orders(adapter, sid, symbol)

    if _td_open:
        _reconcile()   # B-P1-1：TD 在线才有对账意义——窗关启动跳过，窗开沿 connect 后由 TD 重连沿触发
    ctx.update({
        "tid": tid if tid is not None else sid, "sid": sid, "symbol": symbol,
        "account_id": account_id, "md_code": _md_code, "market": iface.get("market"),   # md_code=行情键（M4）；market per-market 真源
        "strategy": strategy, "adapter": adapter, "event_engine": ee, "exec_port": exec_port,
        "session_slot": rt.get("session_slot"),
        "td_api": td_api, "history": history, "frozen": frozen,
        "initial_capital": initial_capital,
        "warmup_pg": lambda: _warmup_history(symbol, n=warmup_n),   # 批 118：rewarm 侧同窗（needs 自适应）
        "stop_check": _stop_check, "reconcile": _reconcile,
        "td_connect": (lambda: gw.connect(setting)) if gw is not None else (lambda: None),   # 窗开沿建连（XTP 专属）
        "td_window": (_lead, _lag) if _lead is not None else None,   # 非 XTP=None（_td_connect_due 首行短路）
        "needs": needs,   # 批 118：聚合声明（worker hist_window/rewarm degraded 消费）
        # 批237：exec-planner 钩子上下文
        "exec_is_paper": bool(is_paper),
        "market_spec": MarketSpec.of(iface.get("market")) if iface.get("market") else None,
        "exec_buy_ok": _exec_buy_ok,
        "alert": lambda title, body, code="": _alert(title, body, code=code),
    })
    try:
        hub_worker_run(ctx)
    finally:
        _slot = rt.get("session_slot")
        if _slot is not None:
            try:
                from src.strategy_runner.session_slot import SessionSlotAllocator
                SessionSlotAllocator.release(_slot)
            except Exception as e:   # noqa: BLE001 —— 退出路径不因清理失败阻断
                logger.warning("会话租约释放失败（忽略）: %s", e)


def _log_timeline(tid, level: str, message: str) -> None:
    """实盘任务生命周期事件落 task_logs（wd-20 §1.5 裁定②：时间线数据源，替代 quant-journal
    部署便利通道——最小权限原则该通道后续撤）。task_id=live:{tid} 与 /api/log?task_id= 精确匹配。
    never-raise：审计写入绝不影响交易主流程。"""
    if tid is None:
        return
    try:
        from src.task_manager import log_task
        # 盲审B-P5：level 统一大写（存量/同步侧为大写——Logs.vue 按大写匹配，小写会显示成 info 蓝）
        log_task(f"live:{tid}", level.upper(), message)
    except Exception as e:
        logger.warning("时间线写入失败(不阻断): %s", e)


def main():
    parser = argparse.ArgumentParser(description="策略实盘化入口")
    parser.add_argument("--task-id", help="live_task.id（新架构：策略与标的分离）")
    parser.add_argument("--verbose", action="store_true", help="详细日志")
    args = parser.parse_args()

    # 链条打磨#1：runner 启动加载自定义因子（实盘进程此前永不加载）
    try:
        from src.strategy_framework.factor import load_factors_from_db
        _lf = load_factors_from_db()
        if _lf:
            logger.info("加载自定义因子: %s", ", ".join(_lf))
    except Exception as e:
        logger.warning("自定义因子加载失败: %s", e)

    # #48：启动时列级校验（schema 漂移=本地不复现的服务器 500 源，F-16/0038 实锤）
    try:
        from src.data_platform.db import verify_schema
        from src.health_monitor.monitor import report_schema_findings
        report_schema_findings(verify_schema())
    except Exception as e:
        logger.warning("schema 校验异常（不阻断启动）: %s", e)

    # 批25：system_log 落库（live-task 装配：source=live:{tid}；SIGTERM 链式冲刷）
    import signal as _sig

    from src.data_platform.log_sink import chain_sigterm as _chain
    from src.data_platform.log_sink import install as _log_install
    _log_install(f"live:{args.task_id}" if args.task_id else "live:?")
    _chain(_sig.getsignal(_sig.SIGTERM))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if EventEngine is None:
        logger.error("vnpy 未安装，策略实盘需要 vnpy 环境")
        sys.exit(EX_CONFIG)

    if not args.task_id:
        # 批 66a（D26 #6）：旧 --id 路径（strategy_config 直启）退役——worker 只走 live_task
        logger.error("必须提供 --task-id（旧 --id 路径已退役，批 66a）")
        sys.exit(EX_CONFIG)

    # SA4：启动依赖探活 + 指数退避（服务器重启序 PG 慢启不再 5 连崩打穿 StartLimit）
    if not _wait_for_deps():
        _alert("实盘任务依赖探活退避耗尽",
               "PG 持续不可达超 10 分钟，runner 以 EX_TEMPFAIL 退出待 systemd/reconciler 重试。",
               code="deps.exhausted")
        sys.exit(EX_TEMPFAIL)

    # 1. 读 live_task（批 66a：唯一路径——旧 --id/strategy_config 直启已退役，D26 #6）
    import json as _json

    from src.data_platform.db import get_conn

    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, name, strategy_id, symbol, params, strategy_snapshot, "
            "status, account_code, initial_capital, owner_username, mode, execution_rules "
            "FROM live_task WHERE id=%s",
            (args.task_id,))
        row = cur.fetchone()
    if not row:
        logger.error("实盘任务 %s 不存在", args.task_id)
        sys.exit(EX_CONFIG)
    (tid, task_name, strategy_id, symbol, task_params_raw, snapshot_raw, status, account_id,
     initial_capital, owner_username, task_mode, execution_rules_raw) = row
    if status == "stopped":
        logger.info("实盘任务 %s 已停止，退出", tid)
        sys.exit(0)
    # 批197：模板守门在 stopped 早退之后——停止任务不该因守门失败变成 78。
    try:
        from src.strategy_framework.factor import verify_factor_templates
        verify_factor_templates(strict=True)
    except RuntimeError as e:
        logger.error("因子模板守门失败，拒绝启动: %s", e)
        sys.exit(EX_CONFIG)
    # 批 86-B：纸上交易（paper trading）与实盘的唯一分叉点。
    # 取值由 0125 迁移的 CHECK 锁为 {live, paper}；未定义值理论上不可达，
    # 但按 fail-closed 处理——宁拒勿错（避免未知值被当作 live 真的下单）。
    task_mode = (task_mode or "live")
    if task_mode not in ("live", "paper"):
        logger.error("实盘任务 %s 的 mode 非法: %r（0125 CHECK 应已拦截），拒绝启动", tid, task_mode)
        sys.exit(EX_CONFIG)
    is_paper = task_mode == "paper"
    task_params = _json.loads(task_params_raw) if isinstance(task_params_raw, str) else (task_params_raw or {})
    snapshot = _json.loads(snapshot_raw) if isinstance(snapshot_raw, str) else (snapshot_raw or {})
    # 从快照构建 StrategyConfig 参数
    sid = snapshot.get("id", strategy_id)
    name = snapshot.get("name", task_name)
    s_type = snapshot.get("type", "combo")
    drive_freq = snapshot.get("drive_freq", "bar_minute")   # 批200
    if drive_freq not in ("bar_minute", "bar_daily"):
        drive_freq = "bar_minute"
    signal_freq = snapshot.get("signal_freq", "") or ""       # 批202 MTF
    exec_freq = snapshot.get("exec_freq", "") or ""
    exec_timing = snapshot.get("exec_timing", "") or ""
    exec_vwap_min = snapshot.get("exec_vwap_min", 5) or 5
    freqs = snapshot.get("freqs", []) or []          # 批203
    subscribes_tick = bool(snapshot.get("subscribes_tick", False))
    trigger_on = snapshot.get("trigger_on") or None   # 批231
    factors = snapshot.get("factors", [])
    aggregator = snapshot.get("aggregator", {})
    # params：策略快照的 params（含 python_code 等）+ 任务级参数覆盖
    base_params = snapshot.get("params", {})
    # 任务级参数覆盖策略级（python_code 等保留策略级，数值参数用任务级）
    params = {**base_params, **task_params}
    # 任务级执行规则（列缺失/旧任务回退旧 params 值）
    from src.quant_common.markets import market_of_symbol
    from src.strategy_framework.execution_rules import (
        default_execution_rules_for_market, legacy_execution_rules, normalize_execution_rules,
    )
    try:
        _er = _json.loads(execution_rules_raw) if isinstance(execution_rules_raw, str) and execution_rules_raw else execution_rules_raw
    except ValueError:
        _er = None
    _mkt = market_of_symbol(symbol)
    _def_rules = default_execution_rules_for_market(_mkt)
    execution_rules = (normalize_execution_rules(_er, defaults=_def_rules, strict=False)
                       if isinstance(_er, dict) and _er else legacy_execution_rules(base_params, market=_mkt))
    logger.info("实盘任务 %s (策略 %s, 标的 %s) 启动", tid, sid, symbol)
    _log_timeline(tid, "info", f"任务启动：策略 {sid} 标的 {symbol}（hub 模式，systemd 重启亦走此=重启计数源）")

    # 1.6 D5 三级时点②：worker 启动 account 级品种权限（account_allows）fail-fast（宁拒勿错）
    from src.data_platform.perms import account_allows
    if not account_allows(account_id, symbol):
        logger.error("account %s 不允许交易品种 %s（三维 category/exchange/board 权限），拒绝启动", account_id, symbol)
        sys.exit(EX_CONFIG)

    # 1.5 md_mode 校验（批 6b：direct 退役）：hub 是唯一实盘行情模式。误设 direct
    # 显式 EX_CONFIG fail-fast（盲审 B-P1：静默落入已删代码=任务装死无人知）。
    _md = str(params.get("md_mode") or "").lower()
    if not _md:
        try:
            with get_conn() as conn:
                row = conn.execute("SELECT value FROM system_config WHERE key='md_mode'").fetchone()
                _md = str(row[0] if row else "").lower()
        except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
            pass
    if _md == "direct":
        logger.error("md_mode=direct 已退役（批 6b，2026-09-01）：实盘行情统一 hub 模式。"
                     "请清除 live_task.params.md_mode 或 system_config.md_mode 的 direct 值")
        sys.exit(EX_CONFIG)

    # 批233：tick 策略仅允许 paper；live 启动前独立拦截（不可被 backtest_verified 绕过）
    from src.strategy_framework.tick_policy import assert_live_allowed
    try:
        assert_live_allowed({
            "type": s_type, "factors": factors, "params": params,
            "trigger_on": trigger_on, "subscribes_tick": subscribes_tick,
            "drive_freq": drive_freq,
        }, task_mode)
    except ValueError as e:
        logger.error("tick 策略实盘边界拒绝启动: %s", e)
        sys.exit(EX_CONFIG)

    _run_hub_mode(sid=sid, tid=tid, name=name, s_type=s_type, symbol=symbol,
                  factors=factors, aggregator=aggregator, params=params,
                  initial_capital=initial_capital, account_id=account_id,
                  owner_username=owner_username, is_paper=is_paper,
                  drive_freq=drive_freq, signal_freq=signal_freq, exec_freq=exec_freq,
                  exec_timing=exec_timing, exec_vwap_min=exec_vwap_min,
                  freqs=freqs, subscribes_tick=subscribes_tick, execution_rules=execution_rules,
                  trigger_on=trigger_on)
    return


def _make_gated_send(ctx, frozen, tid, sid, alert, orig_send):
    """下单门包装（批242 U-1）：按订单归属 Order.intent_id 分派 BUY 校验，不依赖调用栈标志。

    - 普通策略 BUY：走 S6 的 ctx["buy_ok"]（bar 新鲜度/hub 心跳/时段）；
    - paper 延迟意图 BUY：在 S6 之上按窗口 bar 事实 ctx["exec_buy_ok"] 判定（不绕过 S6 冻结）；
    - live 意图围栏由执行端 (intent_id, slice_index) + not_after 承担，不在此处放宽。
    """
    from src.strategy_runner import trading

    def _gated_send(order):
        if not trading.frozen_allows(order.action, frozen):
            logger.warning("sticky 冻结拒绝 BUY 委托: %s %s", order.symbol, order.action)
            alert(f"任务 {tid or sid} 冻结期拦截 BUY: {order.symbol}",
                  "不可信 bar / 流序号 gap（数据污染事实）；重启任务解冻。SELL 放行。",
                  code="frozen.intercept")
            return None
        _buy_ok = ctx.get("buy_ok")
        if getattr(order, "intent_id", None) is not None:
            _buy_ok = ctx.get("exec_buy_ok") or _buy_ok
        if str(order.action).upper() == "BUY" and not (_buy_ok and _buy_ok()):
            logger.warning("下单时刻拒 BUY（bar 过期/hub 心跳丢失）: %s", order.symbol)
            alert(f"任务 {tid or sid} 拦截 BUY（数据不新鲜）: {order.symbol}",
                  "bar 停更>300s 或 hub 心跳丢失；SELL 放行，恢复后自动放行。",
                  code="buy.blocked")
            return None
        return orig_send(order)
    return _gated_send


if __name__ == "__main__":
    main()
