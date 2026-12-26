"""共享行情 Hub（ST7，设计 docs/design/D14-共享行情hub设计 v2）。

单进程持 XTP MD 连续 + 全市场合约，tick→MinuteAggregator→Valkey Streams 分发。
纯数据面：无下单/无风控（R-HALT1）；零 TD 会话。
启动: python -m src.md_hub.main；systemd: quant-md-hub@{account_id}（实例名=接口行 id，批 66b 账号级）。

关键机制（对齐需求书 R-*）：租约+gen（R-DL4）/分钟末标注（R-BR9）/累计差分（S3）/
双 flush（S2）/untrusted 双门限（R-BR4）/心跳+看门狗
（R-AV1/S6）——数据面部件在 parts.py。
批 2（2026-08-25）：主循环迁上 runtime 骨架——EngineLoop 到期驱动钩子（废 counter%N
相位耦合），L2 会话自愈五段收编 MdSessionSupervisor；行为值不变（AlertPolicy 默认
=hub 现值，心跳字段超集）。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime

from src.md_hub.parts import (  # 数据面部件（批 2 原样移驻；import 即重导出保测试路径——ThinGateway 批 63 二收编 md_gateway 后不再经 main 重导出）
    _LEASE_RENEW_LUA,
    _release_own_lease,
    LATEST_TICK_PREFIX,
    LEASE_KEY,
    MinuteAggregator,
    _in_bar_session,
    _key,
    _lease_boot,
    _project_symbol,
    _write_latest_tick,
)
from src.quant_common.multifreq import MultiFreqAggregator   # 批203：多周期聚合
from src.data_platform.daily_events import DailyBarAccumulator, publish_daily_event

logger = logging.getLogger("md_hub")

try:
    from vnpy.event import EventEngine
except ImportError:
    EventEngine = None

# 2026-08-19 模块归位：共享工具直连 quant_common（原寄生 strategy_runner.main——连带 vnpy 链）
from src.quant_common.guard import sd_notify as _sd_notify
from src.quant_common.session import in_session
from src.strategy_framework.runtime.alerts import make_alert, make_guard, make_valkey
from src.data_platform.log_sink import exit_process

__all__ = ["LATEST_TICK_PREFIX", "main"]   # LATEST_TICK_PREFIX 仅重导出（test_stock_detail 经 main 取用）

# _alert/_guard/_valkey 三件套批 2 收编 runtime.alerts（hub 原实现逐语句等价，行为不变）
_alert = make_alert()


def tick_event_payloads(tick) -> dict[str, dict]:
    """tick -> 两类独立事件 payload（tick_orderbook / tick_trade，单源严格分离）。"""
    ts = tick.datetime.isoformat() if hasattr(tick.datetime, "isoformat") else str(tick.datetime)
    bid_vol = getattr(tick, "bid_volume_1", None)
    if bid_vol is None:
        bid_vol = getattr(tick, "bid_volume", None)
    ask_vol = getattr(tick, "ask_volume_1", None)
    if ask_vol is None:
        ask_vol = getattr(tick, "ask_volume", None)
    return {
        "tick_orderbook": {
            "ts": ts,
            "bid_vol": bid_vol,
            "ask_vol": ask_vol,
            "bid_price": getattr(tick, "bid_price_1", None),
            "ask_price": getattr(tick, "ask_price_1", None),
        },
        "tick_trade": {
            "ts": ts,
            "last_price": getattr(tick, "last_price", None),
            "volume": getattr(tick, "volume", None),
        },
    }


def write_tick_events(r, account_id, symbol: str, tick) -> None:
    """把一笔 tick 分别写入 tick_orderbook / tick_trade 两个有界事件列表。"""
    import json
    for kind, ev in tick_event_payloads(tick).items():
        key = f"tick:events:{kind}:{account_id}:{symbol}"
        r.lpush(key, json.dumps(ev, default=str))
        r.ltrim(key, 0, 4999)


def filter_symbols_by_market(rows: set[str], iface_market: str | None,
                             deploy_markets: set[str] | tuple[str, ...]) -> set[str]:
    """D32 部署分片：按本 md 接口市场收窄订阅候选（纯函数，供 _desired_symbols 与测试共用）。

    - 双市场（deploy_markets 覆盖全部 MARKETS）⇒ no-op 原集返回。
    - 单市场且接口 market 在 deploy_markets ⇒ 仅保留 market_of_symbol(s)==iface_market 的标的。
    - 接口 market 缺失/不在部署集 ⇒ 不过滤（保守不误伤）。
    """
    from src.quant_common.markets import MARKETS, market_of_symbol_or_none
    if not iface_market or len(set(deploy_markets)) >= len(MARKETS):
        return rows
    if iface_market not in deploy_markets:
        return rows
    out = set()
    for s in rows:
        m = market_of_symbol_or_none(s)
        if m is None:
            logger.warning("订阅过滤跳过未知市场后缀标的（fail-closed）: %s", s)
            continue
        if m == iface_market:
            out.add(s)
    return out


def _guard(name):
    return make_guard(name, _alert)


BAR_STREAM_PREFIX = "hub:bars:"
HB_KEY = "iface:hb:md"
# 批 66c：maxlen 缺省从 MarketSpec channels 读（消声明孤岛——盲审 B-P2-5：注释宣称同源而值
# 双份=静默漂移温床）；≈20 交易日分钟 bar（评审：慢消费者 3 周不读才可能被剪）
def _stream_maxlen(market: str) -> int:
    from src.quant_common.markets import MARKETS
    return MARKETS.get(market, {}).get("channels", {}).get("bar", {}).get("stream_maxlen", 5000)


def _cred_hash(credentials: dict) -> str:
    """凭证摘要（批 66a：凭证/参数轮换触发 exit 9 的比对基——解密后明文 canonical json 的 sha256）。

    只覆盖 credentials（凭证轮换是安全敏感须重启重读）；params 变更不触发（非建连身份）。
    """
    import hashlib
    import json as _json
    return hashlib.sha256(_json.dumps(credentials or {}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _cfg_digest_of(iface: dict) -> dict:
    """对账摘要含启用态——enabled 改动也须重启生效（I4：进程常驻、启停由配置面驱动）。"""
    return {"credentials": iface.get("credentials") or {}, "enabled": bool(iface.get("enabled"))}


def _poll_iface_switch(r, prev_version, row_id, current_provider, prev_cred_hash=None):
    """批 64+66a：对账 trading_account 行——返回 (新版本, 新凭证摘要, 是否切换)。

    prev_version=None=首次读基线（版本与凭证摘要同轮建立；读行失败版本顺延不固化）；
    Valkey 读失败返回原版本不判切换；版本变化才重读接口行（get_interface_row，broker.py）
    比对 provider **与凭证摘要**（66a：凭证轮换不触发 exit 9 的现状缺口闭合——D26 §4.2 待实施项）。
    main() 的 _iface_poll 消费此函数。
    已知边界：只改凭证不 bump cfg:version（绕过 Web 直改 DB）不触发——Web 路径保存必 bump
    （mgmt.py bump_config_version），带外 SQL 属运维越轨由告警体系另行覆盖。
    """
    from src.data_platform.routing import CFG_VERSION_KEY
    from src.strategy_framework.broker import get_interface_row
    try:
        v = r.get(CFG_VERSION_KEY) or "0"
    except Exception:
        return prev_version, prev_cred_hash, False   # Valkey 不可达，跳过本轮
    if prev_version is None:
        # 首发建基线：版本与凭证摘要同轮建立（否则凭证基线要等首次版本变化才建——
        # 第一次真实凭证轮换会被 prev_hash=None 不比对漏掉）
        try:
            iface = get_interface_row(row_id, md_only=True)
            return v, _cred_hash(_cfg_digest_of(iface)), False
        except Exception as e:
            logger.warning("首发凭证基线读取失败（版本不固化，下轮重走首发）: %s", e)
            return None, prev_cred_hash, False   # 版本顺延 None=下轮仍走本分支重建（固化 v 会短路死锁基线——盲审 A-P1）
    if v == prev_version and prev_cred_hash is not None:
        return v, prev_cred_hash, False
    try:
        iface = get_interface_row(row_id, md_only=True)
    except Exception as e:
        logger.warning("对账接口行失败（版本顺延下轮重读——固化新版本+旧摘要会漏掉本轮即轮换的检测）: %s", e)
        return prev_version, prev_cred_hash, False
    new_hash = _cred_hash(_cfg_digest_of(iface))
    switched = (iface["provider"] != current_provider) or (prev_cred_hash is not None and new_hash != prev_cred_hash)
    return v, new_hash, switched


def main() -> None:
    # #48：启动时列级校验（hub 侧同款）
    try:
        from src.data_platform.db import verify_schema
        from src.health_monitor.monitor import report_schema_findings
        report_schema_findings(verify_schema())
    except Exception as e:
        logger.warning("schema 校验异常（不阻断启动）: %s", e)
    # 批25：system_log 落库（md-hub 装配：source=hub；SIGTERM 链式冲刷）
    import signal as _sig

    from src.data_platform.log_sink import chain_sigterm as _chain
    from src.data_platform.log_sink import install as _log_install
    _log_install("hub")
    _prev_term = _sig.getsignal(_sig.SIGTERM)

    def _on_term(signum, frame):   # 停止来源可见化（部署波/人工 stop 都会留日志）
        logger.warning("收到 SIGTERM（hub pid=%s account=%s）——优雅退出",
                       os.getpid(), os.environ.get("MD_CODE", ""))
        if callable(_prev_term):
            _prev_term(signum, frame)
        else:   # 无人接管（SIG_DFL/SIG_IGN）：必须自行退出，否则吞掉停止信号→systemd 90s 后 SIGKILL
            raise SystemExit(0)

    _chain(_on_term)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    # D32 部署分片（批192e）：启动期 fail-fast——日志就绪后、建连（make_valkey）前读
    # deploy_markets；配置错 → SystemExit(78) → md-hub unit RestartPreventExitStatus=0 78。
    # env 闸由 unit 置 1（真服务启动才强制）；测试/工具直调 main() 不触发。
    if os.environ.get("QUANT_ENFORCE_DEPLOY_MARKETS", "") not in ("", "0", "false"):
        from src.quant_common.deploy_config import ensure_deploy_markets
        ensure_deploy_markets()
    if EventEngine is None:
        logger.error("vnpy 未安装")
        raise SystemExit(1)

    r = make_valkey()

    # ——— boot 守卫（批 66a a′：SET NX EX 30 抢自己的键——拆的是 M5 仲裁复杂度，续租原语保留）———
    # M4（批189）：身份 = MD_CODE（行情接口 code，如 md-xtp）。account_id 变量承载 md_code，
    # 下游 parts 键族（lease/latest_tick/heartbeat/stream）通用形参直接复用。
    # legacy @quant concrete（无 MD_CODE）→ exit 78 Prevent，永不复活。
    import re as _re
    _code_env = os.environ.get("MD_CODE", "")
    if not _re.match(r"^md-[a-z0-9-]+$", _code_env or ""):
        logger.error("MD_CODE 缺失/非法: %r（须 ^md-[a-z0-9-]+$），exit 78", _code_env)
        raise SystemExit(78)
    account_id = _code_env
    market = "astock"   # 会话模型分支（加密接入批）：iface 读取后更新为 iface["market"]
    instance_name = os.environ.get("INSTANCE_NAME", "")   # 仅日志标识（a′ 后无仲裁用途）
    my_uuid, gen = _lease_boot(r, account_id)
    logger.info("hub 启动：uuid=%s gen=%d 实例=%s account=%s", my_uuid, gen, instance_name or "(空)", account_id)

    # ——— 行情网关（批 63 二：插件化——XTP 全套收编 md_gateway.XtpMdGateway，hub 只持通用面）———
    from src.providers.xtp.session import is_trading_day
    from src.strategy_framework.runtime.loop import EngineLoop
    from src.strategy_framework.runtime.pulse import HEARTBEAT_TTL_S, HeartbeatWriter, SessionCounters
    from src.strategy_framework.runtime.subs import SubscriptionManager

    agg = MinuteAggregator()
    _mf_agg = MultiFreqAggregator()   # 批203：多周期聚合器
    seqs: dict[str, int] = {}
    seqs_lock = threading.Lock()   # 评审 B4：事件线程 on_tick 与主循环 flush 并发 _publish
    _lt_fail_ts: dict[str, float] = {}   # latest_tick 连败退避表（O 审 M6）
    # ticks/bars/last_tick_wall=进程累计（心跳字段，原渠道保留）；
    # 时段内基线（sess_*/enter_ts/沿清零，S6 修订）批 2 起单点化 SessionCounters（事故 1 根治）
    stats = {"ticks": 0, "bars": 0, "last_tick_wall": 0.0, "sub_fail": 0}
    counters = SessionCounters()

    @_guard("hub.on_tick")
    def on_tick(tick):
        symbol = _project_symbol(tick)
        stats["ticks"] += 1
        stats["last_tick_wall"] = time.time()
        if in_session(market):
            # 只在盘中喂 on_data：旧 sess_last_tick 仅盘中写入——盘外回放不建断流基线，
            # supervisor 的断流症状/告警不会在盘外（夜间回放停止/假日静默）误触（行为值不变铁律）
            # 加密接入批：crypto 24/7 恒喂
            counters.on_data(True)
        _write_latest_tick(r, symbol, tick, _lt_fail_ts, account_id)
        # 批203：tick 事件流供 tick_factor 消费（两管独立事件流，单源严格分离）
        try:
            write_tick_events(r, account_id, symbol, tick)
        except Exception as e:  # noqa: BLE001
            logger.debug("tick 事件流写入跳过: %s", e)
        if not _in_bar_session(tick.datetime, market):
            # P2 修复批（08-28 双轨四分类②④）：盘前/午休尾/收盘后快照不进聚合器。
            # 位置钉死（盲审 A-P1-2/B-P2-3）：latest_tick/stats/counters 已执行照常，
            # 仅拦 agg 喂入——盘前快照照上详情页，心跳字段语义不变。
            return
        bar = agg.on_tick(symbol, tick)
        if bar:
            _publish(bar)

    def _publish(bar: dict) -> None:
        with seqs_lock:
            try:
                # D26 批 66b：全市场统一 per-account 流键 hub:bars:{account_id}:{symbol}
                # （启动断言 account_id 恒数字——旧 A股裸键/条件分支退役）
                stream = f"hub:bars:{account_id}:{bar['symbol']}"
                r.xadd(stream, msg_of(bar, seqs.get(bar["symbol"], 0) + 1),
                       maxlen=_stream_maxlen(market), approximate=True)
                seqs[bar["symbol"]] = seqs.get(bar["symbol"], 0) + 1   # 评审 B1：成功后才占号（失败不留洞）
                # 批203：从 1min bar 正确聚合多周期（max/min/sum），发布到带 freq 的流键
                try:
                    for fbar in _mf_agg.on_bar(bar).values():
                        _publish_multi(fbar.get("symbol") or bar["symbol"], fbar["freq"], fbar)
                except Exception as e:  # noqa: BLE001
                    logger.debug("多周期聚合发布跳过: %s", e)
            except Exception as e:
                logger.error("XADD 失败（bar 丢失，告警）: %s", e)
                _alert("hub XADD 失败（bar 丢失）", f"{bar['symbol']} {bar['ts']}", code="hub.xadd-fail")
                return
        stats["bars"] += 1
        try:
            for dev in _daily_acc.on_bar(bar):
                publish_daily_event(r, account_id, dev)
        except Exception as e:  # noqa: BLE001
            logger.debug("日线事件聚合/发布跳过: %s", e)

    def _publish_multi(fsym: str, ffreq: str, fbar: dict) -> None:
        """批203：发布多周期 bar 到带 freq 的流键（按桶自身 symbol）。"""
        try:
            fstream = f"hub:bars:{account_id}:{fsym}:{ffreq}"
            r.xadd(fstream, msg_of(fbar, seqs.get(fsym, 0) + 1),
                   maxlen=_stream_maxlen(market), approximate=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("多周期尾桶发布跳过: %s", e)

    def msg_of(bar: dict, seq: int) -> dict:
        # payload 契约（批 66b，双盲同判 P0）：account_id 字段全市场无条件写——
        # 键统一而 payload 不统一=A股 bar 被 worker _account_mismatch 全拒（静默全盲）
        m = {
            "gen": gen, "seq": seq,
            "ts": bar["ts"].isoformat(), "pub_ts": time.time(),
            "untrusted": int(bar.get("untrusted", False)),
            "open": bar["open"], "high": bar["high"], "low": bar["low"], "close": bar["close"],
            "volume": bar["volume"], "amount": bar["amount"], "tick_count": bar["tick_count"],
            "md_code": account_id,
        }
        return m

    # ——— 连接 + 订阅（真相源=DB，15s diff + 60s 幂等重放，R-SUB；批 63 二：接口行 provider 选网关插件）———
    # row_id 解析优先序（批 66a 钉死，D26 #6——缺省选行退役，两源皆空 fail-fast）：
    #   HUB_INTERFACE_ROW 在场优先（A 股 @quant 过渡期由 concrete unit 注入——禁入共享模板，
    #   会污染加密 @4/@5 实例；66b unit 换名后随 concrete unit 退役）
    #   → 否则 ACCOUNT_ID 数字（加密 per-account 直取）→ 皆空 = EX_CONFIG(78)
    row_id = account_id   # md_code
    try:
        from src.strategy_framework.broker import get_interface_row
        # md_only=True：MD 数据面空凭证，跳过 required_fields 校验
        iface = get_interface_row(row_id, md_only=True)
        market = iface["market"]   # 会话模型分支真源（crypto/astock）
        _mf_agg.session_anchor = None if market == "crypto" else 570   # 批203：桶锚点随接口市场
        _daily_acc = DailyBarAccumulator(market=market, account_id=account_id, md_code=account_id)
        _iface_enabled = bool(iface.get("enabled", True))   # C4 心跳 enabled/working 真源
        import src.providers as _providers
        from src.registry import DOMAIN_MARKET, pick

        _providers.ensure_registered()   # 插件注册（行情实体由 market_bridge 投影；懒导入 vnpy）
        # 唯一路径：行情实体（domain=market_interface）→ MarketDataPort；无载体=78（不静默回落）
        _plugin = pick(DOMAIN_MARKET, iface["provider"], {"market_data"}, impl="plugin")
        md_gw = _plugin.build(counters, "md", None)
        logger.info("[gw] provider=%s 走行情实体端口（account=%s）", iface["provider"], row_id)
        md_gw.set_on_tick(on_tick)   # tick 喂入（EVENT_TICK 注册收编插件内）
        # I4：停用=常驻空转（进程活着、不建连、不订阅）；启用才建连
        if _iface_enabled:
            md_gw.connect(iface["credentials"], iface["params"])   # 组装/建连异常 → 78（盲审 P2-4）
        else:
            logger.info("行情接口 %s 已停用：hub 空转（不建连/不订阅）", row_id)
    except Exception as e:
        logger.error("行情网关初始化失败（md_code=%s），exit 78: %s", row_id, e)
        raise SystemExit(78)

    # 批 64+66a：对账 trading_account 行变更——Web 拖拽/改行 bump cfg:version，provider 或
    # 凭证摘要变化即带码退出让 systemd 拉起重启读新行（Web 操作切换/凭证轮换自动生效；
    # 不进程内拆原生库，符合铁律）
    _cfg_version = None       # 首次 poll 读基线（避免启动即误触）
    _cred_digest = None       # 基线摘要随首次 poll 建立（None=未建立不比对，防启动误触）

    def _iface_poll() -> None:
        nonlocal _cfg_version, _cred_digest
        _cfg_version, _cred_digest, switched = _poll_iface_switch(
            r, _cfg_version, row_id, md_gw.provider, _cred_digest)
        if switched:
            logger.info("[gw] 接口行 provider/凭证变化（原 provider=%s），主动退出重启", md_gw.provider)
            exit_process(9)   # systemd on-failure 拉起（9 不在 RestartPreventExitStatus——30s 窗承诺载体）

    md_status_was = False   # MD 重连沿基态（SA2 hub 版；connected 由网关插件供）
    reset_cnt = 0           # C4/R6：会话重连次数（心跳 reset_cnt，E2 可观测）
    hb_seq = 0              # C4：心跳序号（seq，单调递增；判活连续性与旧键区分）
    _license_denied_seen: set[str] = set()   # 172d：已告警过的未授权标的（防每 15s 刷屏）

    def _desired_symbols() -> set[str]:
        if not _iface_enabled:
            return set()
        """订阅真相源（四源）：running 任务标的 ∪ 持仓标的 ∪ system_config 白名单 ∪ 临时订阅。

        池源已移除（2026-09-04 分钟数据源重构 21 号 §3.3）：历史分钟数据改腾讯攒
        （bar_1min），hub 不再为攒数据订阅非实盘标的，释放 XTP 订阅额度。
        临时源（2026-08-20 三档详情页"看过即订阅"，用户裁定 XTP 为主路径）：expire_at>now
        的行——过期即不可见=自动退订（30min TTL 由详情页每次打开续期）。
        批 171s 件六：持仓源（`position_snapshot` volume>0、按本 hub 的 account_id 过滤）——
        根本保证「有持仓 ⇒ 有同源行情 ⇒ 能平仓」；经 to_vt_symbol 归一，逐字符对齐
        `hub:latest_tick:{account_id}:{symbol}` 写入键。不改动既有三源语义。
        """
        try:
            from src.data_platform.db import get_conn
            with get_conn() as conn:   # 影子查询必须在 with 内——曾因缩进在块外用到已还池连接被静默吞（2026-08-17 实测 subs=0）
                cur = conn.execute(
                    "SELECT DISTINCT symbol FROM live_task WHERE status='running' AND symbol IS NOT NULL")
                rows = {x[0] for x in cur.fetchall() if x[0]}
                try:
                    cur = conn.execute("SELECT value FROM system_config WHERE key='hub_shadow_symbols'")
                    row = cur.fetchone()
                    if row and row[0]:
                        rows |= {s.strip() for s in row[0].split(",") if s.strip()}
                except Exception as e:
                    logger.warning("读 hub_shadow_symbols 失败: %s", e)
                # 临时源（详情页看过即订阅，TTL 自动退订；顺带清理过期行防表膨胀）
                try:
                    cur = conn.execute(
                        "SELECT symbol FROM hub_transient_subs WHERE expire_at > now()")
                    trans_rows = {x[0] for x in cur.fetchall() if x[0]}
                    if trans_rows:
                        rows |= trans_rows
                        logger.debug("临时源订阅 +%d 标的", len(trans_rows))  # 降噪同上
                    conn.execute("DELETE FROM hub_transient_subs WHERE expire_at <= now()")
                    conn.commit()
                except Exception as e:
                    logger.warning("读临时订阅源失败: %s", e)
                # 批 171s 件六：持仓标的进订阅真相源（按 account_id 过滤，防 N 账号×全量标的
                # 放大 XTP 订阅额度）；to_vt_symbol 归一 .SSE→.SHSE。读失败独立降级不炸 hub。
                try:
                    from src.data_platform.schema import to_vt_symbol
                    cur = conn.execute(
                        "SELECT DISTINCT symbol FROM position_snapshot "
                        "WHERE volume>0 AND account_code IN "
                        "(SELECT td_code FROM td_md_map WHERE md_code=%s)", (account_id,))
                    pos_rows = {to_vt_symbol(x[0]) for x in cur.fetchall() if x[0]}
                    if pos_rows:
                        rows |= pos_rows
                        logger.debug("持仓源订阅 +%d 标的（account=%s）", len(pos_rows), account_id)
                except Exception as e:
                    logger.warning("读 position_snapshot 持仓订阅源失败（account=%s）: %s",
                                   account_id, e)
                # D32 部署分片（批192b）：按本 md 接口 market 收窄订阅候选——全局源
                # （live_task/system_config 白名单/transient）无接口归属，走 market_of_symbol
                # 市场维；持仓源已按 td_md_map 反查本接口（上方 account_id 过滤），不重复。
                # 双市场 deploy_markets 时不过滤（no-op）；运行期读失败降级不过滤、留痕。
                try:
                    from src.quant_common.deploy_config import load_deploy_markets
                    from src.quant_common.markets import MARKETS
                    _deploy_markets = set(load_deploy_markets())
                    if len(_deploy_markets) < len(MARKETS):
                        _mkt = conn.execute(
                            "SELECT market FROM market_interface WHERE code=%s",
                            (account_id,)).fetchone()
                        _mkt_name = _mkt[0] if _mkt else None
                        _before = len(rows)
                        rows = filter_symbols_by_market(rows, _mkt_name, _deploy_markets)
                        if len(rows) != _before:
                            logger.debug("部署分片订阅收窄 +market=%s 后 %d 标的", _mkt_name, len(rows))
                except Exception as e:
                    logger.warning("部署分片订阅过滤失败（不过滤继续）: %s", e)
                # 172d：行情授权门（data_license 白名单；空=不限制）
                try:
                    from src.data_platform.subscription import denied_symbols
                    denied = denied_symbols(account_id, rows)
                    if denied:
                        rows -= denied
                        new_denied = denied - _license_denied_seen
                        if new_denied:
                            _license_denied_seen |= new_denied
                            logger.warning("行情授权拒绝订阅 %d 标的（account=%s，样本=%s）",
                                           len(new_denied), account_id, sorted(new_denied)[:3])
                except Exception as e:
                    logger.warning("行情授权判定失败（按已授权集继续）: %s", e)
                return rows
        except Exception as e:
            logger.warning("读订阅真相源失败（沿用旧集）: %s", e)
            return sm.current   # 旧集=当前已同步集（sm 定义在下方，运行时已存在）

    def _subscribe(sym: str) -> None:
        try:
            md_gw.subscribe([sym])   # 行情端口收 list（内部逐标的转发）
        except Exception as e:
            stats["sub_fail"] += 1          # M7 subscription_fail 信号（心跳 sub_fail 单调计数）
            logger.warning("订阅失败 %s: %s", sym, e)

    def _unsubscribe(sym: str) -> None:
        """退订（生命周期闭环：出池/临时订阅过期/白名单摘除/live_task 停）。

        先 flush 在桶分钟防丢最后一根（hub 通用面），再网关退订原语（插件）——XTP 的
        EXCHANGE 映射/LOGGED_IN 态闸/跳过后重连全量重放兜底语义全在 XtpMdGateway.unsubscribe。
        """
        try:
            bar = agg.flush_symbol(sym)
            if bar:
                _publish(bar)
            md_gw.unsubscribe([sym])
        except Exception as e:
            logger.warning("退订失败 %s: %s", sym, e)

    # 订阅管理收编骨架（批 2）：旧 _sync_subscriptions 的 diff/全量重放/重连沿/退订 flush
    # 语义原样（SubscriptionManager），节奏由下方钩子注册——15s diff / 60s 全量重放
    # （替换 %60<10 窗口法：同效果，无相位耦合）
    sm = SubscriptionManager(desired=_desired_symbols, subscribe=_subscribe, unsubscribe=_unsubscribe)
    md_gw.set_context(lambda: f"订阅 {len(sm.current)} 个标的。")   # 告警上下文（监督器文案；监督器批 63 二收编网关内）
    if md_gw.start_ready():
        sm.replay()   # 启动全量订阅（旧 _sync_subscriptions(force=True)）
        logger.info("hub 就绪，初始订阅 %d", len(sm.current))
    else:
        # 窗关启动（P2 批 08-28）：订阅不预放（guard 非 LOGGED_IN 态 no-op，账实会错）——
        # 窗开沿 relogin → connected True → _md_edge 上升沿强制全量重放，账实自然对齐
        logger.info("hub 窗关启动（provider=%s，defer_login），订阅待窗开沿重放", iface["provider"])

    # ——— 主循环（批 2：EngineLoop 到期驱动；喂狗/事件线程存活检查内建骨架）———
    def _md_edge() -> None:
        """MD 重连沿：connected 上升沿 → 强制全量重放（XTP 重连不恢复订阅；connected 由网关插件供）。"""
        nonlocal md_status_was, reset_cnt
        md_status = md_gw.connected
        if md_status and not md_status_was:
            reset_cnt += 1
            sm.on_reconnect_edge()
        md_status_was = md_status

    def _lease_renew() -> None:
        """租约续期（Lua CAS，a′ 保留原语）：续不上=被抢占/丢失 → 退出重拉（exit 1）；网络异常容忍一轮。

        批 66a：原 exit 5 随 M5 退役（D26 §4.1——退出码矩阵 5/6 唯一生产者均在 M5 路径）；
        续租失败仍须退出（继续跑=无 fencing 运行），归入通用故障码 1。
        """
        try:
            renewed = r.eval(_LEASE_RENEW_LUA, 1, _key(LEASE_KEY, account_id), my_uuid, "30")
            if not int(renewed):
                logger.critical("租约续期失败（被抢占或丢失），退出")
                _alert("行情 hub 租约丢失，实例退出", "另一实例在位或存储异常；systemd 将接管。", code="hub.lease-lost")
                exit_process(1)
        except SystemExit:
            raise
        except Exception as e:
            logger.error("租约续期异常（容忍一轮）: %s", e)

    # 三窗分窗 finalize（P2 修复批 08-28 替代 flush_all 双点；盲审 B-P1-1 加宽 5~30s：
    # 钩子实际间隔 5s+δ>原窗宽 5s，straddle 相位会整窗 miss——pop 语义幂等，宽窗安全）：
    #   11:30 窗收 11:29 桶 / 15:00 窗收 14:59 桶 / 15:01 窗收 15:00 桶（竞价快照聚齐后，
    #   原半熟落库 V=0 即双轨四分类③）
    # 批 66c 收编（D26 §3.2）：三窗值归 MARKETS["astock"]["flush_policy"]="three_window" 声明
    # （消费点挂靠——market_session/骨架单源原则；值不动）
    flush_slots = {1130: 11 * 60 + 29, 1500: 14 * 60 + 59, 1501: 15 * 60}

    def _flush() -> None:
        now = datetime.now()
        hm = now.hour * 100 + now.minute
        slot = flush_slots.get(hm)
        if slot is not None and 5 <= now.second < 30:
            for bar in agg.flush_minute(slot):
                _publish(bar)
            if hm == 1501:
                # 日终兜底（代码盲审 A-P2-b）：收当日一切滞留桶（断流标的尾根），防次日丢根
                for bar in agg.flush_rest():
                    _publish(bar)
                # 批203：多周期尾桶日终收口
                for fsym, ffreq, fbar in _mf_agg.flush():
                    _publish_multi(fsym, ffreq, fbar)
                # 批227：日线收盘事件收口
                try:
                    for dev in _daily_acc.flush():
                        publish_daily_event(r, account_id, dev)
                except Exception as e:  # noqa: BLE001
                    logger.debug("日线收盘事件 flush 跳过: %s", e)
        elif market == "crypto" and now.minute % 5 == 0 and 5 <= now.second < 30:
            # 加密 24/7 无 A股三窗/日终：每 5 分钟 flush_stale 收陈旧桶（不碰当前分钟在途桶，盲审 A/B P0）
            for bar in agg.flush_stale(now):
                _publish(bar)

    hb = HeartbeatWriter(r, _key(HB_KEY, account_id), ttl=HEARTBEAT_TTL_S)   # R-OBS1；超集原则：旧字段名一字不改，只增 ts

    def _heartbeat() -> None:
        # 批 69b：connected 导出（int(bool) 形态立法——L2 真连探测/检查单消费；窗外挂起=False 属预期态）
        nonlocal hb_seq
        hb_seq += 1
        _connected = bool(md_gw.connected)
        # C4 字段全集：market/conn/reset_cnt/seq 补齐（connected 保留兼容旧读者）
        hb.beat(pid=os.getpid(), gen=gen, seq=hb_seq, subs=len(sm.current),
                ticks=stats["ticks"], bars=stats["bars"], sess_ticks=counters.sess_count,
                last_tick_ts=stats["last_tick_wall"] or 0, dropped_pg=0,
                enabled=int(_iface_enabled), working=int(_iface_enabled and _connected),
                connected=int(_connected), conn=int(_connected),
                market=iface["market"], reset_cnt=reset_cnt, sub_fail=stats["sub_fail"] + int(getattr(md_gw, "_sub_fail_cnt", 0)),
                provider=getattr(md_gw, "provider", ""))

    loop = EngineLoop(name="md-hub", step=5.0,
                      watchdog=lambda: _sd_notify("WATCHDOG=1"),   # systemd 看门狗喂狗
                      event_engines=md_gw.event_engines,            # 事件线程存活（R-BR12，死→exit 1；批 63 二：网关插件供）
                      on_fatal=lambda reason: _alert(f"行情 hub {reason}，自动重启",
                                                     "实例退出由 systemd 接管；请查 journalctl 定位首个异常。",
                                                     code="runtime.fatal"),
                      fatal_exit_code=1)
    loop.every("lease-renew", 5.0, _lease_renew)    # 租约 30s TTL，5s 一续（TTL/6 对齐 D26 §4.1 a′；失败 exit 1 在钩子内自带）
    loop.every("md-edge", 0.0, _md_edge)            # 重连沿检测：每步
    loop.every("subs-poll", 15.0, sm.poll)          # 订阅 diff（旧 counter%3 = 15s）
    loop.every("subs-replay", 60.0, sm.replay)      # 全量幂等重放（旧 %60<10 窗口法 = 60s）
    loop.every("flush", 5.0, _flush)                # 三窗分窗 finalize（P2 修复批 08-28）
    loop.every("heartbeat", 5.0, _heartbeat)        # 心跳（R-OBS1）
    loop.every("iface-poll", 15.0, _iface_poll)     # 批 64：对账接口行 provider 变更（Web 切换自动生效）
    loop.every("md-supervise", 0.0,                # 会话监督：每步（批 63 二收编网关内——XTP=L2 五段续航/重登/告警）
               # 批 4b D2：交易日按日缓存下沉 md_session.is_trading_day 本体（等值消重：
               # schedule_due 内部裸打 DB 一并消掉）
               lambda: md_gw.poll_supervise(in_session=(in_session(market)), trading_day=is_trading_day()))
    try:
        loop.run()   # 永续（到期驱动；进程域退出在钩子/骨架内 os._exit 带码）
    except KeyboardInterrupt:
        pass
    finally:
        # P3：优雅停止释放租约（否则新实例在 TTL 30s 内被拒 → 部署 dwell 抖动）
        try:
            _release_own_lease(r, account_id, my_uuid)
        except Exception:   # noqa: BLE001 —— 退出路径禁抛
            pass
        exit_process(0)   # 原生库拆除规避（同 runner）；SystemExit 路径已直接 exit_process 带码


if __name__ == "__main__":
    main()
