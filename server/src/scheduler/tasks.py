"""Celery 定时任务实现。"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone

from src.data_platform.db import get_conn
from src.data_platform.tier_tables import TIER1_SYNC_IDS, TIER2_INCREMENTAL_TABLES

from .app import app
from src.quant_common.redis_client import business_redis


logger = logging.getLogger("scheduler")


def _jsonb(value, default):
    """jsonb 列经 psycopg3 解码为 dict/list；兼容历史 JSON 字符串写法。"""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def _resolve_backtest_drive_freq(sc_drive_freq, per_symbol):
    """回测驱动频率解析（纯函数）：逐标的覆盖优先，策略级配置兜底，缺省 bar_minute。
    数据层 kind/freq 与 StrategyConfig.drive_freq 共用本函数，保证数据/ctx 不错位。"""
    if isinstance(per_symbol, dict) and per_symbol.get("drive_freq") in ("bar_minute", "bar_daily"):
        return per_symbol["drive_freq"]
    if sc_drive_freq in ("bar_minute", "bar_daily"):
        return sc_drive_freq
    return "bar_minute"


def _is_trading_day() -> bool:
    """从数据中台判断是否交易日；日历缺失时保守按工作日。"""
    try:
        from src.data_platform import platform
        return platform.is_trading_day(date.today())
    except Exception as e:
        # 批9 盲审 A-P2：platform 惰性化后加载失败从「启动崩溃」变为运行期首调——
        # 静默降级 weekday 启发式（假日盲）必须有日志，否则假日照跑无人知
        logger.warning("交易日判定降级为 weekday 启发式（platform 不可用: %s）", e)
        return date.today().weekday() < 5


def _is_trading_hours() -> bool:
    """A 股连续竞价时段（9:30-11:30, 13:00-15:00）。非交易日+非时段返回 False。"""
    if not _is_trading_day():
        return False
    now = datetime.now()
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)


def _merge_run_lineage(run_id, frame) -> None:
    """批 62a（A03 §15.4/B-P1-1 裁定）：per-symbol 回测任务→run 级血缘合并（行锁串行）。

    source=逗号集去重并集；fetched_at=GREATEST（最晚读取）；dataset_version=首值保持
    （store:{kind}:{version}——同 run 同 kind 版本一致）。never-raise（血缘不阻断回测主流程）。
    """
    try:
        from src.data_platform.db import get_conn
        src_new = frame.source or ""
        fat_new = frame.fetched_at
        kind = "bar_daily"
        with get_conn() as conn:
            cur = conn.execute("SELECT source, dataset_version FROM backtest_runs WHERE id=%s FOR UPDATE", (run_id,))
            row = cur.fetchone()
            if not row:
                return
            old_set = {x for x in (row[0] or "").split(",") if x}
            new_set = {x for x in src_new.split(",") if x}
            merged = ",".join(sorted(old_set | new_set)) or None
            ver = row[1]
            if ver is None:
                try:
                    cur2 = conn.execute("SELECT max(dataset_version) FROM bar_1D")
                    v = cur2.fetchone()[0]
                except Exception:
                    v = None
                ver = f"store:{kind}:{v}" if v is not None else None
            if fat_new is not None:
                conn.execute(
                    "UPDATE backtest_runs SET source=%s, fetched_at=GREATEST(COALESCE(fetched_at, %s), %s), "
                    "dataset_version=%s WHERE id=%s",
                    (merged, fat_new, fat_new, ver, run_id))
            else:
                conn.execute("UPDATE backtest_runs SET source=%s, dataset_version=%s WHERE id=%s",
                             (merged, ver, run_id))
            conn.commit()
    except Exception as e:
        logger.warning("血缘合并失败(不阻断回测) run=%s: %s", run_id, e)


@app.task(name="src.scheduler.tasks.astock_select_daily", bind=True, max_retries=1)
def astock_select_daily(self):
    """每日 A 股选股；非交易日跳过。"""
    if not _is_trading_day():
        return {"status": "skipped", "reason": "非交易日"}
    try:
        from src.astock_analysis import DailySelectionEngine
        results = DailySelectionEngine(top_n=20).run(date.today().strftime("%Y%m%d"))
        return {
            "status": "ok",
            "count": len(results),
            "symbols": [r.symbol for r in results],
        }
    except Exception as exc:
        logger.exception("每日选股失败")
        raise self.retry(exc=exc, countdown=30)


@app.task(name="src.scheduler.tasks.risk_sweep")
def risk_sweep():
    """扫描全局风控状态。"""
    from src.risk_control import RiskControl
    rc = RiskControl.get()
    return {
        "status": "ok",
        "halted": rc.is_halted(),
        "reason": rc.halt_reason(),
    }


# 批187（v11）：熔断触发→执行解耦的派发键（仅本任务生产+消费，单一真源）
_HALT_TRIGGER_LIST = "risk:halt:trigger"
_HALT_DISPATCHED_KEY = "risk:halt:dispatched:{halt_ts}"
_ACTIVE_SRC_KEY = "risk:cmd:active:src:{source}"


@app.task(name="src.scheduler.tasks.halt_dispatch")
def halt_dispatch():
    """消费 `risk:halt:trigger`，把非 web 源的熔断转成 cancel-all 命令（统一执行链）。

    web 源 sync_dispatched=True（端点已同步派发）⇒ 跳过，避免双派发。
    同 halt_ts 去重（SETNX），防事件重投/沿兜底重复。写命令走数据面
    （config_store.enabled_exec_accounts + business_redis），不 import web_api（分层铁律）。
    progress 由 td_exec 执行时写（_close_all_positions），本任务只负责"下发+登记 active"。
    批188：枚举 exec-capable 账号（enabled ∩ execution 能力域，与 web/SA4 同源），写 td:cmd:{account}。
    """
    import uuid as _uuid
    import time as _t
    from src.data_platform.config_store import exec_interface_codes
    raw = None
    try:
        raw = business_redis().lpop(_HALT_TRIGGER_LIST)
    except Exception as e:
        logger.warning("halt_dispatch 读 trigger 失败: %s", e)
        return {"status": "skip", "reason": "trigger_read_failed"}
    if not raw:
        return {"status": "idle"}
    try:
        ev = json.loads(raw) if isinstance(raw, (str, bytes)) else {}
    except (ValueError, TypeError):
        logger.warning("halt_dispatch 坏事件（跳过）: %r", raw[:80] if raw else raw)
        return {"status": "skip", "reason": "bad_event"}
    if ev.get("sync_dispatched"):
        return {"status": "skip", "reason": "web_synced"}
    _halt_ts = str(ev.get("halt_ts") or "")
    _source = str(ev.get("source") or "system")
    _reason = str(ev.get("reason") or "system")
    _uid = ev.get("operator_uid")
    try:
        _uid = int(_uid) if _uid is not None else None
    except (TypeError, ValueError):
        _uid = None
    r = business_redis()
    try:
        if not r.set(_HALT_DISPATCHED_KEY.format(halt_ts=_halt_ts), "1", nx=True, ex=300):
            return {"status": "skip", "reason": "deduplicated"}
    except Exception as e:
        logger.warning("halt_dispatch 去重键写失败（继续下发）: %s", e)
    # 批188：下发零判活——枚举 exec-capable 账号（与 web/SA4 同源），写账号队列 td:cmd:{account}
    _seen, targets = set(), []
    for acct in exec_interface_codes():
        if acct not in _seen:
            _seen.add(acct)
            targets.append(acct)
    _dispatched = []
    for acct in targets:
        req_id = _uuid.uuid4().hex[:12]
        try:
            r.lpush(f"td:cmd:{acct}", json.dumps({
                "id": req_id, "verb": "cancel-all", "operator": _reason,
                "ts": _t.time(), "operator_uid": _uid,
            }, ensure_ascii=False))
            r.expire(f"td:cmd:{acct}", 600)
            _dispatched.append(req_id)
        except Exception as e:
            logger.warning("halt_dispatch 写 cmd 失败 account=%s: %s", acct, e)
    # 非 web 源按 source 登记 active（无 uid 时不污染 uid 索引）
    try:
        _idx = _ACTIVE_SRC_KEY.format(source=_source)
        r.lpush(_idx, *_dispatched)
        r.ltrim(_idx, 0, 19)
        r.expire(_idx, 1800)
    except Exception as e:
        logger.warning("halt_dispatch active 索引写失败: %s", e)
    audit_logish = {"status": "dispatched", "source": _source, "reason": _reason,
                    "runners": len(_dispatched), "req_ids": _dispatched}
    logger.info("halt_dispatch: %s", audit_logish)
    return audit_logish


@app.task(name="src.scheduler.tasks.daily_report", bind=True, max_retries=1)
def daily_report(self):
    """盘后报告。LLM key 未配置时生成确定性摘要，不阻塞任务。"""
    from src.risk_control import RiskControl
    rc = RiskControl.get()
    body = f"日期: {date.today().isoformat()}\n风控: {'熔断' if rc.is_halted() else '正常'}"
    try:
        from src.llm_gateway.gateway import gateway
        response = gateway.chat(
            [{"role": "user", "content": f"请生成简短盘后报告：\n{body}"}],
            role="viewer",
            timeout=30,
            retries=0,
            caller="daily_report",
        )
        if response.content:
            body = response.content
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass

    from src.alert_notify import report
    report("盘后报告", body)
    return {"status": "ok", "body": body[:200]}


@app.task(name="src.scheduler.tasks.health_check")
def health_check():
    """定时探测 LLM/PG/Valkey/交易所连通性，异常告警。"""
    import time

    results = {}

    # PG
    try:
        with get_conn() as c:
            c.execute("select 1")
        results["postgresql"] = {"status": "ok"}
    except Exception as e:
        results["postgresql"] = {"status": "error", "msg": str(e)[:100]}

    # Valkey
    try:
        r = business_redis(socket_timeout=3)
        results["valkey"] = {"status": "ok" if r.ping() else "error"}
    except Exception as e:
        results["valkey"] = {"status": "error", "msg": str(e)[:100]}

    # LLM (DeepSeek)
    try:
        from src.llm_gateway.gateway import gateway
        resp = gateway.chat([{"role":"user","content":"ping"}], timeout=10, retries=0, caller="health_check")
        # 批 171k（A-P1-2）：gateway 全链挂**不抛异常返 content=""**（gateway.py :390
        # 「所有 provider 不可用」）——原判 empty=非 error ⇒ LLM 主备全挂现状零告警。
        # 修实：空串=error（主备全挂信号，critical——N 行容灾链只吸收单点抖动，
        # 健康面见到的失败本就是全挂）。
        if resp.content:
            results["llm"] = {"status": "ok", "model": resp.usage.get("model", "")}
        else:
            results["llm"] = {"status": "error", "msg": "主备全挂（gateway 返回空——所有 provider 不可用）"}
            from src.alert_notify import notify
            notify("critical", "system", "LLM 网关主备全挂",
                   "gateway.chat 返回空内容（N 行容灾链全失败）——查 /observe 健康页与 llm_gateway 日志",
                   code="health.llm-degraded")
    except Exception as e:
        results["llm"] = {"status": "error", "msg": str(e)[:100]}
        from src.alert_notify import notify
        notify("critical", "system", "LLM 网关主备全挂",
               f"health_check 调用异常: {str(e)[:100]}",
               code="health.llm-degraded")

    # 异常告警（PG/Valkey——真依赖离线保持 iface-down；LLM 已单独拆 health.llm-degraded）
    errors = [k for k, v in results.items() if v["status"] == "error" and k != "llm"]
    if errors:
        from src.alert_notify import notify
        notify("critical", "system", "接口健康异常", f"离线: {errors}", code="health.iface-down")

    return {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "results": results}


@app.task(name="src.scheduler.tasks.drift_check")
def drift_check():
    """F-MON-005 每日比对实盘因子值 vs 回测复刻因子值，偏差超限告警。

    实盘开始后自动运行。无实盘数据时跳过。
    """
    # 检查是否有实盘运行中的策略
    try:
        with get_conn() as conn:
            cur = conn.execute("SELECT id FROM strategy_config WHERE enabled=true AND backtest_verified=true")
            running = cur.fetchall()
        if not running:
            return {"status": "skipped", "reason": "无实盘策略运行"}
    except Exception:
        return {"status": "skipped", "reason": "DB不可用"}

    # P4-7 drift_check 实现：取当日 astock_analysis 结果 vs 回测同时段因子比对
    issues = []
    try:
        with get_conn() as conn:
            # 取最新实盘分析
            cur = conn.execute("""SELECT symbol, score, rating, factors FROM astock_analysis
                WHERE (ts AT TIME ZONE 'Asia/Shanghai')::date = (now() AT TIME ZONE 'Asia/Shanghai')::date ORDER BY ts DESC""")
            live_rows = cur.fetchall()
            if not live_rows:
                return {"status": "skipped", "reason": "今日无实盘分析数据"}
            # 逐标的比对回测结果
            # P2 修复（2026-08-20 双盲审计 B4）：原"因子 score vs 回测收益率"量纲错位——
            # 告警恒噪或恒哑。改两维各按量纲阈值：评级背离（方向性）+收益率偏差>15pct。
            for symbol, live_score, live_rating, live_factors in live_rows:
                cur2 = conn.execute(
                    "SELECT result FROM backtest_symbols WHERE symbol=%s AND status='done' ORDER BY id DESC LIMIT 1",
                    (symbol,))
                bt = cur2.fetchone()
                if bt and bt[0]:
                    import json
                    bt_data = json.loads(bt[0])
                    bt_ret = bt_data.get('total_return_pct', 0)
                    # 维度 1：评级背离（回测正收益 vs 实盘 AVOID / 回测负收益 vs 实盘 BUY）
                    if (bt_ret > 5 and live_rating == "AVOID") or (bt_ret < -5 and live_rating == "BUY"):
                        issues.append(f"{symbol}: 评级背离 实盘={live_rating} vs 回测收益 {bt_ret:.1f}%")
                    # 维度 2：因子分异常（|score|>1.5 出界的坏数据面）
                    if abs(live_score) > 1.5:
                        issues.append(f"{symbol}: 实盘因子分出界 {live_score:.3f}")
    except Exception as e:
        issues.append(f"drift_check 异常: {str(e)[:80]}")

    if issues:
        from src.alert_notify import notify
        notify("critical", "risk", "因子漂移告警", f"实盘-回测因子偏差超限: {issues}", code="factor.drift")

    return {"status": "ok", "running_strategies": len(running), "drift_issues": issues}


# 批176：持仓账实分离比对（比对键=裸码兼容 trade_log 历史；落库键=sym_vt canonical）
_POSITION_DIFF_SQL = """
    SELECT COALESCE(CASE WHEN d.sym_vt LIKE '%.%' THEN d.sym_vt END,
                    sm.vt_symbol, d.sym_vt) AS sym,
           d.vid, d.snap_vol, d.derived_vol
    FROM (
        SELECT COALESCE(s.sym, t.sym) AS sym,
               COALESCE(s.sym_vt, t.sym_vt) AS sym_vt,
               COALESCE(s.vid, t.vid) AS vid,
               COALESCE(s.snap_vol, 0) AS snap_vol,
               COALESCE(t.derived_vol, 0) AS derived_vol
        FROM (SELECT account_code AS vid, split_part(symbol, '.', 1) AS sym,
                     min(symbol) AS sym_vt, SUM(volume) AS snap_vol
              FROM position_snapshot WHERE direction != 'direction_short'
              GROUP BY 1, 2) s
        FULL OUTER JOIN (
            SELECT account_code AS vid, split_part(symbol, '.', 1) AS sym,
                   min(symbol) AS sym_vt,
                   SUM(CASE WHEN action='BUY' THEN volume ELSE -volume END) AS derived_vol
            FROM trade_log GROUP BY 1, 2) t
          ON s.sym = t.sym AND s.vid IS NOT DISTINCT FROM t.vid
        WHERE COALESCE(s.snap_vol, 0) != COALESCE(t.derived_vol, 0)
    ) d
    LEFT JOIN LATERAL (
        SELECT m.vt_symbol FROM security_master m
        WHERE split_part(m.vt_symbol, '.', 1) = d.sym AND m.category = 'stock'
        ORDER BY m.vt_symbol LIMIT 1
    ) sm ON true
"""


@app.task(name="src.scheduler.tasks.reconcile_three_books")
def reconcile_three_books():
    """S-ACC-003 信号-委托-成交三账对账。

    定时核对：模型信号日志、系统委托日志、交易所成交日志。
    识别：信号无委托、委托不成交、滑点异常、成交偏差。
    """
    issues = []

    try:
        with get_conn() as conn:

            # 4. ST2 持仓双源 diff（2026-08-18，N 建议：快照真相 vs trade_log 推导=账实分离持续验证器）
            try:
                # O-F2：两侧符号命名空间不同（快照=vt_symbol "600000.SSE" vs trade_log=裸 "600000"）
                # ——join 前必须归一，否则永不命中→每小时误报
                cur = conn.execute("SELECT code, name FROM trade_interface")
                account_names = {r[0]: r[1] for r in cur.fetchall()}
                # 批176：比对键仍用裸码（trade_log 历史行可能不带后缀），但**落库键**取 canonical：
                # position 侧快照已 vt（min(symbol)）；trade_log-only 行用 LATERAL 查主档补 vt
                # （只对差异行 lookup——不在全表 join，避免逐行扫 security_master）。
                cur = conn.execute(_POSITION_DIFF_SQL)
                for sym, vid, sv, dv in cur.fetchall():
                    # trade_log-only 且主档查不到（已退市/非股票）→ 保原始裸码，日志留痕
                    if not sym or "." not in sym:
                        logging.getLogger("scheduler").warning(
                            "对账差异单 symbol 无法归一（主档无行）: %r account=%s", sym, vid)
                        sym = sym or f"account#{vid}"
                    # O-S2：trade_log 全历史推导（含上线前底仓/场外单）天然有持续差异——
                    # 展示给对账页（issues）即可，归因与处置靠人；不加码告警频率。
                    # D2：per-account 分组对账（trade_log 历史 account_id=NULL 用 IS NOT DISTINCT FROM 保留）
                    vn = account_names.get(vid, f"account#{vid}")
                    issues.append(f"持仓账实分离[{vn}]: {sym} 券商快照={sv} trade_log推导={dv}")
                    # P1-2（web-design 05 §5.4）：结构化差异单双写（旧字符串兼容期保留，勿误修#11）。
                    # upsert 语义：open 单在位则刷新数量/时间（first_seen 保留）；豁免基准内
                    # （|diff|<=exempt_qty 且豁免期内）不再开新单。
                    # 批27-3：逐单 commit——原实现零 commit，with 退出=还池回滚，差异单自 fd5543a 起
                    # 永不落库（对账处置台"自动检测"恒空）。逐单而非循环外：任一 INSERT 失败事务即
                    # aborted，循环外 commit 实为 rollback 全批丢弃（含成功的）；单条失败 rollback
                    # 只丢自己且保住后续比对 SELECT 存活。
                    try:
                        conn.execute("""
                            INSERT INTO reconcile_issue (symbol, issue_type, detail, broker_qty, derived_qty)
                            SELECT %s, 'position_diff', %s, %s, %s
                            WHERE NOT EXISTS (   -- 终审 P1-5：豁免基准内不开新单（差异较基准扩大才再告警）
                              SELECT 1 FROM reconcile_issue e
                              WHERE e.symbol = %s AND e.issue_type = 'position_diff'
                                AND e.status = 'exempt'
                                AND (e.exempt_until IS NULL OR e.exempt_until >= current_date)
                                AND ABS(%s - %s) <= COALESCE(e.exempt_qty, 0))
                            ON CONFLICT (symbol, issue_type) WHERE status = 'open'
                            DO UPDATE SET broker_qty = EXCLUDED.broker_qty,
                                          derived_qty = EXCLUDED.derived_qty,
                                          detail = EXCLUDED.detail,
                                          updated_at = now()
                            """,
                            (sym, f"[{vn}] 券商快照={sv} trade_log推导={dv}", sv, dv, sym, sv, dv))
                        conn.commit()
                    except Exception as _e:
                        try:
                            conn.rollback()   # 终止 aborted 态——后续 INSERT/SELECT 存活
                        except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                            pass
                        logging.getLogger("scheduler").warning("reconcile_issue 双写失败（不阻断）: %s", _e)
            except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                pass   # 表未就绪静默（与上方三表探测一致，O-S2）

            # 5. D4 资金对账（现金口径）：本地推导现金 vs 券商查询可用现金，差异=漏记+费用误差+出入金。
            # 现金口径（available_cash）而非总资产——总资产含持仓市值，浮盈浮亏会误报（盲审 A-1）。
            try:
                from src.quant_common.fees import calc_trade_fee
                # 每 account baseline 现金（首条快照 available_cash + ts）+ 券商现金（最新快照 available_cash）
                cur = conn.execute(
                    "SELECT DISTINCT ON (account_code) account_code, available_cash, ts "
                    "FROM account_snapshot ORDER BY account_code, ts ASC")
                baseline = {r[0]: (float(r[1]) if r[1] is not None else None, r[2])
                            for r in cur.fetchall()}
                cur = conn.execute(
                    "SELECT DISTINCT ON (account_code) account_code, available_cash "
                    "FROM account_snapshot ORDER BY account_code, ts DESC")
                latest = {r[0]: (float(r[1]) if r[1] is not None else None)
                          for r in cur.fetchall()}
                for vid in set(baseline) | set(latest):
                    base_cash, base_ts = baseline.get(vid, (None, None))
                    actual_cash = latest.get(vid)
                    if base_cash is None or actual_cash is None:
                        continue   # 无现金数据（历史快照无 available_cash），跳过（盲审 B-7）
                    # 成交流水（baseline 之后的成交，BUY 现金流出 / SELL 现金流入，窗口对齐盲审 A-3/B-1）
                    cur = conn.execute(
                        "SELECT symbol, action, volume, price FROM trade_log "
                        "WHERE account_code=%s AND ts > %s", (vid, base_ts))
                    net = 0.0
                    fees = 0.0
                    for sym, act, vol, px in cur.fetchall():
                        amount = float(px or 0) * float(vol or 0)
                        net += amount if str(act).upper() == "SELL" else -amount
                        fees += calc_trade_fee(sym, act, amount)
                    local = base_cash + net - fees
                    diff = actual_cash - local
                    if abs(diff) > 1.0:   # 阈值 1 元（浮点噪音容忍）
                        sym = f"account#{vid}"
                        detail = (f"[account#{vid}] 券商现金={actual_cash:.2f} 本地推导={local:.2f} "
                                  f"差异={diff:.2f}（成交净额={net:.2f} 费用={fees:.2f}）")
                        issues.append(f"资金对账差异: {detail}")
                        conn.execute("""
                            INSERT INTO reconcile_issue (symbol, issue_type, detail, broker_qty, derived_qty)
                            SELECT %s, 'funding_diff', %s, %s, %s
                            WHERE NOT EXISTS (SELECT 1 FROM reconcile_issue e WHERE e.symbol=%s AND e.issue_type='funding_diff' AND e.status='exempt' AND (e.exempt_until IS NULL OR e.exempt_until >= current_date))
                            ON CONFLICT (symbol, issue_type) WHERE status='open'
                            DO UPDATE SET broker_qty=EXCLUDED.broker_qty, derived_qty=EXCLUDED.derived_qty, detail=EXCLUDED.detail, updated_at=now()
                        """, (sym, detail, actual_cash, local, sym))
                        conn.commit()
            except Exception as _e:
                try:
                    conn.rollback()
                except Exception:  # noqa: S110
                    pass  # 失败不阻断（fail-open 降级）  # noqa: S110
                logging.getLogger("scheduler").warning("资金对账失败（不阻断）: %s", _e)

            # 6. D4 跨 account 反向识别（对敲）：同 symbol 一 account long 一 account short（默认告警不拦截）
            try:
                cur = conn.execute("""
                    SELECT a.symbol, a.account_code, b.account_code
                    FROM position_snapshot a
                    JOIN position_snapshot b ON a.symbol=b.symbol AND a.account_code < b.account_code
                    WHERE a.direction IN ('direction_long','direction_short')
                      AND b.direction IN ('direction_long','direction_short')
                      AND a.direction != b.direction
                      AND a.volume > 0 AND b.volume > 0""")
                pairs: dict = {}
                for sym, va, vb in cur.fetchall():
                    pairs.setdefault(sym, []).append(f"account#{va}↔account#{vb}")
                for sym, plist in pairs.items():
                    detail = f"跨 account 反向持仓: {sym}（{'、'.join(plist)}）"
                    issues.append(detail)
                    conn.execute("""
                        INSERT INTO reconcile_issue (symbol, issue_type, detail)
                        SELECT %s, 'cross_account_reverse', %s
                        WHERE NOT EXISTS (SELECT 1 FROM reconcile_issue e WHERE e.symbol=%s AND e.issue_type='cross_account_reverse' AND e.status='exempt' AND (e.exempt_until IS NULL OR e.exempt_until >= current_date))
                        ON CONFLICT (symbol, issue_type) WHERE status='open'
                        DO UPDATE SET detail=EXCLUDED.detail, updated_at=now()
                    """, (sym, detail, sym))
                    conn.commit()
            except Exception as _e:
                try:
                    conn.rollback()
                except Exception:  # noqa: S110
                    pass  # 失败不阻断（fail-open 降级）  # noqa: S110
                logging.getLogger("scheduler").warning("跨 account 反向识别失败（不阻断）: %s", _e)

            # 比对逻辑（实盘数据接入后实现具体核对）
            # 1. 信号无委托：signal_log 中有记录但 order_log 中无对应 signal_id
            cur = conn.execute("""
                SELECT count(*) FROM signal_log s
                WHERE NOT EXISTS (SELECT 1 FROM order_log o WHERE o.signal_id = s.id)
            """)
            orphan_signals = cur.fetchone()[0]
            if orphan_signals > 0:
                issues.append(f"信号无委托: {orphan_signals} 笔")

            # 2. 委托不成交（F-50 口径收紧：只告警「已提交/提交中 未成交」——原 status!='filled'
            # 恒真，把 send_failed 失败单也误报成噪音；submitting 覆盖「写 WAL 后、send_order 回写
            # 前崩溃」的僵尸单，不因收紧而漏报）
            # 批 70（P0-1 终版）：翻 status 判定+当日窗——NOT EXISTS 反查退役（终态真实化后
            # 冗余且 partial 被漏报）；当日窗=存量滞留 submitted 的历史单自然出窗（0111 另有
            # 存量治愈）。partial 计入=口径修正（真实开放单）。
            cur = conn.execute("""
                SELECT count(*) FROM order_log o
                WHERE o.status IN ('submitted','submitting','partial')
                AND (o.ts AT TIME ZONE 'Asia/Shanghai')::date = (now() AT TIME ZONE 'Asia/Shanghai')::date
            """)
            unfilled = cur.fetchone()[0]
            if unfilled > 0:
                issues.append(f"委托未全部成交: {unfilled} 笔")

            # 3. 滑点异常（成交价 vs 委托价偏差 > 1%）
            cur = conn.execute("""
                SELECT count(*) FROM order_log o
                JOIN trade_log t ON t.order_id = o.id
                WHERE abs(t.price - o.price) / o.price > 0.01
            """)
            slippage = cur.fetchone()[0]
            if slippage > 0:
                issues.append(f"滑点异常(>1%): {slippage} 笔")

    except Exception as e:
        issues.append(f"对账异常: {str(e)[:100]}")

    if issues:
        from src.alert_notify import notify
        notify("critical", "risk", "三账对账异常", "\n".join(issues), code="reconcile.error")

    return {"status": "ok" if not issues else "issues", "issues": issues}


# ── 项 18 三档新表新鲜度检测 ──
# 表清单单一真相源：src/data_platform/tier_tables.py（collector.py 同源，盲审遗留收敛）
# 二档仅 4 张增量表有游标（盲审 A-2：_advance_cursors 只推 incremental 表，
# 其余 6 张非增量表每次全量拉、无游标无 per-table sync_log--由 pool_data 任务心跳覆盖）

_TIER1_THRESHOLD_HOURS = 48   # 日频盘后族，跨周末/节假日容忍
_TIER2_THRESHOLD_HOURS = 192  # 8 天，财务季频大容忍

def _check_tier_freshness() -> list[dict]:
    """三档 19 张新表新鲜度检测。

    一档 9 表：查 sync_log 最新 status='success' 行 ts，超 48h 告警。
    二档 10 表：查 pool_data_cursor 最新游标日期，超 8 天告警。
    异常返回空列表不抛。

    返回 [{"sync_id": str, "last_ts": str|None, "age_hours": float|None, "kind": str}]，
    仅含超阈值条目。
    """
    from datetime import datetime
    try:
        from src.data_platform.db import get_conn
        stale = []
        now = datetime.now(timezone.utc)

        with get_conn() as conn:
            # 已停采（sync_config.enabled=false）的 sync 不参与断流检测——「禁用」＝平台主动
            # 放弃该数据，再报「断流」是语义噪音。恢复 enabled 即自动回归监控（实时读，无缓存）。
            # 通用停采机制（批 96 收口：原 TRANSITION-0129 哨兵已撤——concept_sync 从
            # TIER1_SYNC_IDS 移除；enabled 过滤保留为通用 guard，未来停采任一 tier1 sync 同样生效）。
            # fail-open：读不到任何 enabled 行（表空/异常环境）⇒ 退回全量检查，宁可按清单
            # 全查（可能误报）也不静默失效（对齐 _tier_alert_filter 的 fail-open 立法）。
            cur = conn.execute("SELECT id FROM sync_config WHERE enabled")
            enabled_ids = {r[0] for r in cur.fetchall()}
            skip_disabled = bool(enabled_ids)
            # 一档：按 sync_id 取最新 success 行 ts
            cur = conn.execute(
                "SELECT DISTINCT ON (sync_id) sync_id, ts "
                "FROM sync_log WHERE sync_id = ANY(%s) AND status = 'success' "
                "ORDER BY sync_id, ts DESC",
                 (TIER1_SYNC_IDS,))
            rows = cur.fetchall()
            seen = {r[0] for r in rows}
            for sid in TIER1_SYNC_IDS:
                if skip_disabled and sid not in enabled_ids:
                    continue
                if sid in seen:
                    last_ts = rows[[r[0] for r in rows].index(sid)][1]
                    if last_ts.tzinfo is None:
                        last_ts = last_ts.replace(tzinfo=timezone.utc)
                    age_h = (now - last_ts).total_seconds() / 3600
                    if age_h > _TIER1_THRESHOLD_HOURS:
                        stale.append({
                            "sync_id": sid, "last_ts": last_ts.isoformat(),
                            "age_hours": round(age_h, 1), "kind": "tier1"})
                else:
                    stale.append({
                        "sync_id": sid, "last_ts": None,
                        "age_hours": None, "kind": "tier1"})

            # 二档：pool_data_cursor 各表最新游标日期（仅 4 张增量表）
            cur = conn.execute("SELECT table_name, last_pull_date FROM pool_data_cursor")
            cursor_rows = {r[0]: r[1] for r in cur.fetchall()}
            for tbl in TIER2_INCREMENTAL_TABLES:
                last_date = cursor_rows.get(tbl)
                if last_date:
                    last_dt = datetime.strptime(last_date, "%Y%m%d").replace(tzinfo=timezone.utc)
                    age_h = (now - last_dt).total_seconds() / 3600
                    if age_h > _TIER2_THRESHOLD_HOURS:
                        stale.append({
                            "sync_id": f"pool_data:{tbl}", "last_ts": last_dt.isoformat(),
                            "age_hours": round(age_h, 1), "kind": "tier2"})
                else:
                    stale.append({
                        "sync_id": f"pool_data:{tbl}", "last_ts": None,
                        "age_hours": None, "kind": "tier2"})

            # 二档任务心跳（盲审 A-2）：非增量 6 表无游标，由 pool_data 任务整体
            # done 心跳覆盖（任务 done = 全部 10 表都拉过一轮）。
            # 批 83b：池数据收编进 sync() 后终态词统一为 success（原独立实现写 'done'），
            # 故两词并收——否则收编后心跳永查不到行，tier2 会永久误报 stale。
            # （timeout/skipped 两词刻意不在此列：时间盒中断与撞锁轮次不算健康心跳，同原口径）
            cur = conn.execute(
                "SELECT ts FROM sync_log WHERE sync_id='pool_data' AND status IN ('done','success') "
                "ORDER BY ts DESC LIMIT 1")
            row = cur.fetchone()
            if row and row[0]:
                pd_ts = row[0] if row[0].tzinfo else row[0].replace(tzinfo=timezone.utc)
                age_h = (now - pd_ts).total_seconds() / 3600
                if age_h > _TIER2_THRESHOLD_HOURS:
                    stale.append({
                        "sync_id": "pool_data", "last_ts": pd_ts.isoformat(),
                        "age_hours": round(age_h, 1), "kind": "tier2"})
            else:
                stale.append({
                    "sync_id": "pool_data", "last_ts": None,
                    "age_hours": None, "kind": "tier2"})

        return stale
    except Exception as e:
        logger.warning("三档新鲜度检测异常（降级跳过）: %s", e)
        return []


def _tier_alert_filter(stale: list[dict]) -> tuple[list[dict], set[str]]:
    """tier stale 状态翻转过滤（盲审遗留 2026-08-22）。

    检测 1h 一跑、notify 去重仅 60s：持续 stale 会逐小时重报（每天 24 条噪音/表）。
    改电平语义：仅「新变 stale」的条目参与告警；全部恢复时返回恢复集（发一条恢复行）。
    状态存 Valkey（无 TTL）；Valkey 不可用 fail-open 退回全量报（告警宁可重复不可丢）。

    返回 (参与告警的条目, 恢复的 sync_id 集合)。
    """

    key = "tier_stale:prev"
    try:
        r = business_redis(socket_timeout=3, decode_responses=True)
        prev = set(r.smembers(key))
        cur = {t["sync_id"] for t in stale}
        r.delete(key)
        if cur:
            r.sadd(key, *cur)
        return [t for t in stale if t["sync_id"] not in prev], prev - cur
    except Exception as e:
        logger.warning("tier 告警状态存取失败（fail-open 全量报）: %s", e)
        return stale, set()


def _bar_gap_symbols(rows, expected_map):
    """批 171k：bar 缺量判定纯函数——**cnt=0（整周零根）才算断连**。

    实证（A-P0-2）：66 标的分布 cnt4×31/cnt3×18/cnt2×10/cnt1×7——低频 ETF 的「缺量」
    是分布尾部（161614 近 120 日仅 ~30 根）非固定边界可豁免；cnt=0=有历史但整周无
    新增（真断连），其余交给当日去重收口。返回 [(symbol, 0, expected)] 列表。
    """
    return [(sym, 0, expected_map.get(sym, 0))
            for sym, cnt in rows.items() if cnt == 0]


@app.task(name="src.scheduler.tasks.data_continuity_check",
          bind=True, soft_time_limit=2400, time_limit=2700)   # 批 145：慢轮实测峰 2093s+~15% 余量
def data_continuity_check(self):
    """P-MON-006 数据断连自愈与断点补采。

    检测 K 线断点 -> 自动补采 -> 重算缺失因子。
    断线检测（Valkey 心跳）+ 因子重算触发补采。
    三档新表新鲜度检测（项 18，2026-08-21）。

    时限显式声明（批 145，沿批 110·D 制）：实测双峰——慢轮 1664~2093s（带补采动作）、
    快轮 24~63s；soft=2400 后慢轮不再触发全局 300s 软限的 SoftLimitExceeded 告警。
    机制注：原告警后任务「跑完不熔断」的真因=软限异常在补采段被 except Exception
    吞除（SoftLimitExceeded 继承 Exception），非「未捕则直达完成」。若实跑峰 >2400s
    改本常量并重跑门（校准规则同批 110·D）。
    """
    from datetime import date, timedelta


    issues = []
    repaired = 0
    reconnected = 0
    r = None

    # 1. 断线检测（Valkey 心跳网关）
    try:
        r = business_redis(socket_timeout=3, decode_responses=True)
        beat = r.get("heartbeat:gateway")
        if beat is None:
            reconnected += 1
            issues.append("Valkey 网关心跳丢失，尝试重建连接")
            # 心跳重建由各网关 _init 时写入，此处只检测
    except Exception as e:
        issues.append(f"Valkey 检测异常: {str(e)[:60]}")

    # 2. 三档新表新鲜度检测（项 18，2026-08-21；状态翻转告警 2026-08-22）
    tier_stale, tier_recovered = _tier_alert_filter(_check_tier_freshness())
    for t in tier_stale:
        sid = t["sync_id"]
        last = t["last_ts"] or "从未同步"
        age = f"{t['age_hours']}h" if t['age_hours'] else "N/A"
        issues.append(f"[{t['kind']}] {sid}: 最新={last}, 距今={age}")
    if tier_recovered:
        issues.append(f"[tier] 新鲜度恢复: {', '.join(sorted(tier_recovered))}")

    # 3. K 线断点检测 + 补采（已有逻辑）
    # DB 优化（2026-08-21 盘点重灾 #2）：原 SELECT 开事务后循环内逐标的 Tushare 网络拉取+补写
    # ——事务悬挂到函数尾随标的数放大（idle in transaction + 事务跨网络）。改：检测查询先
    # 关连接（fetchall 后块内无活事务），补采的 save_bars 各自短事务。
    # P1 顺带修（审计 B5 当日必误报）：expected 原含"今天"——盘中跑恒报"缺今天"。
    try:
        with get_conn() as conn:
            today = date.today()
            week_ago = today - timedelta(days=7)
            cur = conn.execute("""
                SELECT symbol, MAX(ts) as last_ts, COUNT(*) as cnt
                FROM bar_1D
                WHERE ts >= %s
                GROUP BY symbol
            """, (week_ago,))
            rows = cur.fetchall()

        from src.data_platform.db import is_trading_day as _is_td
        _days = [week_ago + timedelta(days=i) for i in range((today - week_ago).days)]
        expected = sum(1 for d in _days if d.weekday() < 5 and _is_td(d))   # 不含今天
        # 批 171b：停牌净化（DEF-10 活体受害点）——scope 级一次取图（零 N+1），per-symbol
        # 期望减窗内停牌日数；副收益＝停牌股不再触发下方无效补采。窗上界＝**昨天**
        # （expected 口径「不含今天」——含今天会把阈值压低 1 天漏报向，步4 盲审 A-P1-1）。
        try:
            from src.data_platform.integrity import suspend_days_bulk
            _susp = (suspend_days_bulk(week_ago, today - timedelta(days=1),
                                       {r[0] for r in rows}) or {})
        except Exception:
            _susp = {}
        repaired_any = False   # F-55：循环内逐标的写触发会导致 N 次 rewarm，改为循环外只写一次
        # 批 171e（DEF-13）：补采写段罩锁——防 beat 重叠/手动+beat 并发双跑（重复重拉/
        # recalc 键重复触发）。锁只罩**写段**（上方检测查询/suspend 净化只读不罩）；
        # 未获 ⇒ 跳过补采循环（缺量 issue 当轮不报，以一条锁跳过行替代；repaired_any
        # 恒 False ⇒ recalc 键结构性不写）。**过渡护栏**：本补采段是 171 对账体系外平行
        # 旧路径，收编评估随 171c 腿 3 裁定（任务文件长期方向声明）。
        from src.data_sync.sync_lock import SyncLock
        with SyncLock("reconcile:continuity") as clock:
            if not clock.acquired:
                logger.warning("补采锁被持(reconcile:continuity)，本轮跳过补采")
                issues.append("补采锁被持(reconcile:continuity)，本轮跳过补采")
            else:
                # 批 171k：cnt=0 才算断连（A-P0-2——低频 ETF 缺量是分布尾部非固定边界
                # 可豁免）。**真断连=SM 全集−本周有行集的差集**（检测 SQL GROUP BY 只出
                # 有行标的——cnt=0 标的本就不在 rows 里，纯函数的 0 分支只服务测试直调；
                # 差集口径下 cnt 恒 0）。豁免同时跳过补采（低频标的「缺量」是正常形态，
                # 补采=纯 API 浪费；真断连差集标的仍补采）。
                _cnt_map = {sym: cnt for sym, _ts, cnt in rows}
                _exp_map = {sym: expected - len(_susp.get(sym) or []) for sym in _cnt_map}
                # SM 全集（stock+listed_fund——本检测面=bar_1D 日线域）差集
                try:
                    with get_conn() as conn:
                        _sm_syms = {r[0] for r in conn.execute(
                            "SELECT vt_symbol FROM security_master "
                            "WHERE category IN ('stock','listed_fund')").fetchall()}
                    _zero_syms = _sm_syms - set(_cnt_map)
                    for _zs in _zero_syms:
                        _cnt_map[_zs] = 0
                        _exp_map[_zs] = expected - len(_susp.get(_zs) or [])
                except Exception as _e:
                    logger.warning("SM 全集差集读取失败（断连检测退化为仅存量行）: %s", _e)
                _gaps = _bar_gap_symbols(_cnt_map, _exp_map)
                bar_gap_lines = []
                for symbol, _zero, _exp_sym in _gaps:
                    bar_gap_lines.append(f"{symbol}: 整周零根(预期~{_exp_sym})")
                    try:
                        ts_code = (symbol.replace(".XSHG", ".SH").replace(".XSHE", ".SZ").replace(".BJSE", ".BJ")
                                   .replace(".SHSE", ".SH").replace(".SZSE", ".SZ").replace(".BSE", ".BJ"))
                        from src.data_platform.adapters.base import TushareAdapter
                        from src.data_platform.adapters.tushare_adapter import pull_daily
                        from src.data_platform.db import save_bars_overwrite
                        # 批 171e（A-P1-1）：裸 pull_daily 零限速——包 rate_limit_context
                        #（每小时轮补采与增量波次叠加时该侧无闸）。
                        from src.data_platform.rate_limit import rate_limit_context
                        from src.data_sync.engine import _get_rate_ds
                        with rate_limit_context(_get_rate_ds("tushare"), "daily"):
                            df = pull_daily(ts_code, week_ago.strftime("%Y%m%d"), today.strftime("%Y%m%d"))
                        if not df.empty:
                            rws = TushareAdapter().to_bar_rows(df, "1D")
                            repaired = save_bars_overwrite("1D", rws)
                            if repaired > 0:
                                repaired_any = True
                    except Exception as e:
                        issues.append(f"{symbol} 补采失败: {str(e)[:60]}")
                # 批 171k（A-P1-1）：bar 缺量段聚合独立 notify+当日电平去重（issues 里
                # 其余事件——Valkey 心跳/tier/补采锁——语义各异，按 code 整体去重会吞
                # 同日后发的真事件；本地日期键与 :604 窗口同源）。
                if bar_gap_lines:
                    try:
                        _rk = business_redis(socket_timeout=3)
                        _dk = f"alert:dedup:data.disconn:{date.today().isoformat()}"
                        if _rk.exists(_dk):
                            logger.info("bar 缺量告警当日已发（%d 标的），跳过: %s",
                                        len(bar_gap_lines), _dk)
                            bar_gap_lines = []
                        else:
                            _rk.set(_dk, "1", ex=2 * 86400)
                    except Exception as _e:
                        logger.warning("缺量当日去重键不可用（跳过去重继续发）: %s", _e)
                    issues.extend(bar_gap_lines)
                # F-55（2026-09-03）：运行级只写一次触发标记（原循环内逐标的写，多 worker 每次 poll 读到
                # 新值就 rewarm，N 个修复标的 → N 次重暖机）。写变化值（isoformat 微秒级唯一）
                if repaired_any and r is not None:
                    r.set("factor:recalc:triggered", datetime.now().isoformat(), ex=3600)
    except Exception as e:
        issues.append(f"检测异常: {str(e)[:100]}")

    if issues:
        from src.alert_notify import notify
        notify("warn", "data", "数据断连检测", "\n".join(issues), code="data.disconn")

    return {"status": "ok", "issues": issues, "repaired_bars": repaired, "reconnected": reconnected}


@app.task(name="src.scheduler.tasks.adj_factor_backfill_task",
          bind=True, soft_time_limit=7200, time_limit=7500)   # F-F1：全量 ~50min，留余量；被杀可重触发续填
def adj_factor_backfill_task(self, start_date: str | None = None, end_date: str | None = None):
    """复权因子回填（A/B-F1：bar_1D 历史全 NULL）。手动触发（积分到账后），降级即返回不抛。"""


    from src.data_sync.engine import backfill_adj_factor
    from src.data_sync.sync_lock import SyncLock
    from src.task_manager import complete_task, create_task, update_heartbeat
    task_id = self.request.id
    # 任务级防重入（与提交端点守卫 sync:lock:adj-factor 同键）——全程持锁，finally 释放
    lock = SyncLock("adj-factor")
    lock.acquire()
    if not lock.acquired:
        return {"status": "skipped", "reason": "复权因子回填正在运行（防重入）"}
    lock.start_heartbeat()
    create_task(task_id, "复权因子回填", "sync", "manual", "system",
                {"start": start_date, "end": end_date})
    r = business_redis(socket_timeout=2, socket_connect_timeout=2)
    key = "sync:adj-factor"

    def progress_cb(i: int, total: int, current: str):
        r.hset(key, mapping={"status": "running", "done": i, "total": total, "current": current,
                             "pct": round(i / total * 100, 1) if total else 0})
        r.expire(key, 7200)
        update_heartbeat(task_id, {"current": i, "total": total, "step": current})

    try:
        result = backfill_adj_factor(start_date, end_date, progress_cb=progress_cb)
        result["rows_saved"] = result.pop("updated", 0)
        r.hset(key, mapping={"status": result["status"],
                             "done": result.get("processed", 0), "total": result.get("days", 0)})
        r.expire(key, 7200)
        complete_task(task_id, "completed" if result["status"] == "success" else "failed",
                      None if result["status"] == "success" else str(result.get("reason", ""))[:200])
        return result
    except Exception as e:
        r.hset(key, mapping={"status": "error", "error": str(e)[:100]})
        r.expire(key, 7200)
        complete_task(task_id, "failed", str(e)[:200])
        raise
    finally:
        lock.release()


@app.task(name="src.scheduler.tasks.pool_data_sync_task",
          bind=True, soft_time_limit=320, time_limit=350)
def pool_data_sync_task(self, full=False, symbols=None):
    """池内深度数据同步——**手动/定向回补入口**（批 83b 收编后本任务只剩这两路）。

    定时两路已收编为配置驱动：`sync_config` 的 `pool_data`（每 5 分钟增量）/
    `pool_data_full_calibrate`（周日 04:07 全量），由 data_sync_scheduler 扫描并异步派发
    `sync()`（迁移 0119）；本任务不再承担定时职责。
    - `symbols=[ts_code...]` 定向回补（入池触发 / 前端 pool_id）：无窗口全量、不推进游标，
      无 sync_config 行可驱动 → 直调 `run_pool_sync` + `log_round` 留痕（原口径）。
    - `full=True` 手动全量校准：走 `sync('pool_data_full_calibrate')`——与定时路径同一条链
      （统一 sync_log 留痕 / 防重锁 / 失败告警）。
    撞锁（资源锁或 sync() 防重锁）→ 状态 skipped → 有限重试（O 复审 G1：一次性触发丢一轮
    = 校准丢一周，不重试不可接受）。
    """
    from src.data_sync.engine import sync
    from src.data_sync.pool_data import log_round, run_pool_sync
    if symbols:
        result = run_pool_sync(None, symbols=symbols)
        log_round(result, mode="backfill")
    else:
        result = sync("pool_data_full_calibrate" if full else "pool_data")
    if result.get("status") == "skipped" and (full or symbols):
        raise self.retry(countdown=60, max_retries=5)
    return result


@app.task(name="src.scheduler.tasks.health_monitor_check")
def health_monitor_check():
    """15-服务监控：30s 采集判定（unit 状态/依赖/心跳 + 沿检测 + health_event 落库 + 告警）。

    S6 修订的配套观测面——断流类问题只告警不动作，这里是告警的聚合点之一。
    """
    from src.health_monitor.monitor import run_check
    return run_check()


def _security_tmp_sweep() -> list[str]:
    import os
    """扫描类临时残件清理（2026-10-31 用户裁定合并实施——三类一次性写不回收的病同源）。

    ① grype-db 孤儿 download* 目录：db update 被腰斩（worker 重启/盘满）后 3.2G 残留不自愈
       （10-31 实证）；mtime>24h 护栏——当日正在写的活下载不误删。
    ② /tmp/quant-sbom.json：syft 扫描产物（30M/次）写后不回收。
    ③ /tmp/quant-req-*.lock 旧锁：部署/依赖审计每次新建旧的不清（曾堆积 1.9 万个）——
       mtime>7d（活跃锁是当前 release 的，<24h 恒新，安全）。
    失败容错：清理是卫生不是关键路径——单项 OSError 记 warning 继续。
    """
    import shutil
    import time as _time
    from pathlib import Path as _Path

    cleaned: list[str] = []
    now = _time.time()
    _tmp = _Path(os.environ.get("QUANT_TMP_DIR", "/tmp"))   # env 注入=测试面
    # ① grype 孤儿
    grype_dir = _Path(os.environ.get("QUANT_GRYPE_DIR",
                                     "/data/websites/snailtrail.cc/quant/shared/grype-db"))
    try:
        for d in grype_dir.glob("grype-db-download*"):
            try:
                if now - d.stat().st_mtime < 24 * 3600:
                    continue   # 活下载（当日）不删
                shutil.rmtree(d, ignore_errors=True)
                cleaned.append(f"grype:{d.name[:40]}")
            except OSError:
                pass
    except OSError:
        pass
    # ②③ /tmp 残件
    try:
        sbom = _tmp / "quant-sbom.json"
        if sbom.exists() and now - sbom.stat().st_mtime > 24 * 3600:
            sbom.unlink(missing_ok=True)
            cleaned.append("tmp:quant-sbom.json")
        import glob as _glob
        for f in _glob.glob(str(_tmp / "quant-req-*.lock")):
            try:
                if now - _Path(f).stat().st_mtime > 7 * 86400:
                    _Path(f).unlink(missing_ok=True)
                    cleaned.append(f"tmp:{_Path(f).name[:40]}")
            except OSError:
                pass
    except OSError:
        pass
    logger.info("security_tmp_sweep: 清理 %d 项 %s", len(cleaned), cleaned[:10])   # 空清单也留痕=跑了可证
    return cleaned


@app.task(name="src.scheduler.tasks.security_scan",
          bind=True, soft_time_limit=2400, time_limit=2500)
# 批120：覆盖全局 300s；批124 提至 2400s——扫描前置 grype db update（每次先更新，
# 首次/大版本全量 ~3.1GB，prod 带宽 2.8MB/s ⇒ 最长 ~20min）+ syft/grype 链 + 五分区
def security_scan(self):
    """批 120：每日安全态势扫描（六分区 → 快照落库 + 基线 diff 告警 + AI 摘要
    fail-soft）。批 190：入口 SET NX 抢锁=定时/手动互斥单一判定源（路由只预检）。
    尾部卫生（2026-10-31）：_security_tmp_sweep 清扫描类临时残件（grype 孤儿/sbom/旧锁）。"""
    from src.health_monitor.security_collector import run_security_scan
    from src.quant_common.redis_client import business_redis
    br = business_redis()
    lock = "sec:scan_lock"
    token = str(getattr(self.request, "id", "") or "manual")
    try:
        got = br.set(lock, token, nx=True, ex=2700)
    except Exception:
        got = False
    if not got:
        return {"status": "busy"}
    try:
        return run_security_scan()
    finally:
        try:
            cur = br.get(lock)
            if isinstance(cur, bytes):
                cur = cur.decode()                    # redis-py bytes vs str 恒不等（409 的 b'' 铁证）
            if cur == token:
                br.delete(lock)
        except Exception:
            pass   # 锁 TTL 2700s 兜底，释放失败不炸任务
        try:
            _security_tmp_sweep()
        except Exception:
            pass   # 卫生失败不影响扫描


@app.task(name="src.scheduler.tasks.grype_db_update",
          bind=True, soft_time_limit=1800, time_limit=1900)
def grype_db_update(self):
    """漏洞库更新（beat 05:00 / 手动按钮）——与 security_scan 解耦、幂等（锁+状态键）。

    失败告警（system/warn），不抛给调用方重试（下次 beat/手动重跑即可）。
    """
    from src.health_monitor.security_collector import update_grype_db
    from src.quant_common.redis_client import business_redis
    br = business_redis()
    lock, token = "sec:grype_db_lock", str(getattr(self.request, "id", "") or "manual")
    try:
        got = br.set(lock, token, nx=True, ex=2100)   # 批190：TTL>time_limit 1900，超时不提前解锁
    except Exception:
        got = False
    if not got:
        return {"status": "busy"}
    try:
        out = update_grype_db()
        if out.get("state") != "updated":
            try:
                from src.alert_notify import notify
                notify("warn", "system", "漏洞库更新失败",
                       f"state={out.get('state')} {out.get('error') or ''}".strip(),
                       source_ref="grype_db_update")
            except Exception:
                pass
        return out
    finally:
        try:
            cur = br.get(lock)
            if isinstance(cur, bytes):
                cur = cur.decode()
            if cur == token:
                br.delete(lock)
        except Exception:
            pass


# data_sync_scheduler 进程内联跑，池轮 280s 时间盒会逼近该 beat 的 300s 软超时，并挤掉
# 同周期其他到期同步项（内联路径 = tier1 九键用的小任务，秒级完成）。
# 批 157：crypto 盘中档 sid 集（变体任务路由单源——web trigger 与 scheduler dispatch 共用）
_CRYPTO_INTRADAY_SIDS = frozenset({
    "binance_perp_1min", "binance_perp_15min", "binance_perp_hourly",
    "okx_perp_1min", "okx_perp_15min", "okx_perp_hourly",
})

_SYNC_ASYNC_DISPATCH: dict[str, int] = {
    "pool_data": 290,
    "pool_data_full_calibrate": 3600,
    # 批 116（步 0-A 挂账收口）：crypto 日线档内联实测 135~1660s（dev sync_log）——
    # 300s 软限下无保护且挤占同轮其他项；派发后由 sync_via_celery（soft 3600）承接。
    "okx_perp_daily": 3600,
    "binance_perp_daily": 3600,
    # 批 157：盘中三档入异步派发——防将来 cron 化误配置内联饿死调度轮（当下仍 manual-only，
    # 存储闸门裁定不翻案）；派发路由到宽时限变体 sync_via_celery_crypto。
    "binance_perp_1min": 5400,
    "binance_perp_15min": 5400,
    "binance_perp_hourly": 5400,
    "okx_perp_1min": 5400,
    "okx_perp_15min": 5400,
    "okx_perp_hourly": 5400,
}


@app.task(name="src.scheduler.tasks.dep_audit",
          soft_time_limit=172800, time_limit=172800)   # 批 161：名义保命值（48h 永不日常触达）——真实控制=心跳+僵死判定（方案批161 v2 §2.1；None 豁免在 celery 5.6/billiard 回落全局 300s，双盲审铁证）
def dep_audit():
    """入口互斥（批190）：SET NX 抢锁=定时/手动单一判定源；拿不到返回 busy。"""
    import datetime as _dt
    import uuid as _uuid
    from src.quant_common.redis_client import business_redis
    br = business_redis(socket_timeout=3, socket_connect_timeout=2)
    lock = "sec:dep_audit_lock"
    token = _dt.datetime.now(_dt.timezone.utc).isoformat() + "-" + _uuid.uuid4().hex[:8]
    try:
        got = br.set(lock, token, nx=True, ex=172800 + 300)
    except Exception:
        got = False
    if not got:
        # 批190：锁在但心跳停/终态=僵尸（SIGKILL 无 finally）——清锁重抢一次，
        # 否则 48h TTL 内手动/beat 全被挡（原三态重开语义不能因加锁倒退）。
        # 无 beat 时用锁值内嵌时间判定（抢锁→首次心跳之间仍视为活，不清）。
        try:
            import json as _json
            raw = br.get("sec:dep_audit:beat")
            b = _json.loads(raw.decode() if isinstance(raw, bytes) else raw) if raw else None
            now = _dt.datetime.now(_dt.timezone.utc)
            if b:
                stale = b.get("status") == "done" or (
                    b.get("ts") and (now - _dt.datetime.fromisoformat(b["ts"])).total_seconds() > 600)
            else:
                lv = br.get(lock)
                if isinstance(lv, bytes):
                    lv = lv.decode()
                stale = False
                if lv:
                    try:
                        stale = (now - _dt.datetime.fromisoformat(
                            str(lv).rsplit("-", 1)[0])).total_seconds() > 600
                    except Exception:
                        stale = False
            if stale:
                br.delete(lock)
                got = br.set(lock, token, nx=True, ex=172800 + 300)
        except Exception:
            pass
    if not got:
        return {"status": "busy"}
    try:
        return _dep_audit_impl(token)
    finally:
        try:
            cur = br.get(lock)
            if isinstance(cur, bytes):
                cur = cur.decode()
            if cur == token:
                br.delete(lock)
        except Exception:
            pass


def _dep_audit_impl(run_id: str):
    """依赖健康审计 v3（批 161：异步幂等心跳化——用户原则立法首个应用；批190 主体拆出）。

    单线程全量+按批落库（25 包 executemany）+心跳三态+续跑跳网。四件套：
    异步（beat 派发）/心跳（sec:dep_audit:beat ts+n，TTL 26h）/僵死才杀（下轮入口
    三态判定：done|zombie(beat 停>10min)|interrupted）/幂等续跑（表 last_seen 本轮
    已刷的包跳网络查询——缓存+表双命中）。

    数据真源=security_component 表（judge 随行落列）；契约 sec:dep_audit 降级为
    轮次摘要（last_complete/os 段/constraints/dev/group 映射 + pip rows 惰性写一个
    发布周期=回滚兼容窗，批 162+ 删）。
    """
    import datetime as _dt
    import json as _json
    import os as _os
    import uuid as _uuid

    from src.health_monitor import os_pkg
    from src.quant_common.depjudge import judge as _judge
    from src.quant_common.depjudge import in_constraint_max as _icm_fn
    from src.quant_common.depjudge import parse_constraints
    from src.quant_common.depjudge import _v as _pep440
    from src.quant_common.redis_client import business_redis

    CACHE_KEY = "sec:dep_audit"
    BEAT_KEY = "sec:dep_audit:beat"
    BATCH = 25
    # run_id 由入口锁 token 传入（批190）
    br = business_redis(socket_timeout=3, socket_connect_timeout=2)   # 批182：单次 IO 上限（非任务级超时）

    # —— 入口三态判定（批 161 纯函数语义，僵死才杀的眼睛）——
    prev_state = "none"
    try:
        beat_raw = br.get(BEAT_KEY)
        beat = _json.loads(beat_raw) if beat_raw else None
        if beat:
            if beat.get("status") == "done":
                prev_state = "done"
            else:
                age = (_dt.datetime.now(_dt.timezone.utc)
                       - _dt.datetime.fromisoformat(beat["ts"])).total_seconds()
                prev_state = "zombie" if age > 600 else "running"
        else:
            prev_state = "interrupted"   # 无 done 无 beat：上轮中途消失（kill/重启）
        if prev_state == "running":
            return {"status": "skipped", "reason": "上轮仍在跑（beat 活）——互斥（步4盲审 B-P1）"}
        if prev_state in ("zombie", "interrupted"):
            logger.warning("dep_audit 上轮终态=%s（%s）——幂等落库无损失，本轮重开",
                           prev_state, beat.get("n") if beat else "无beat键")
        elif prev_state == "unknown":
            logger.warning("dep_audit beat 键损坏/不可解析（步4盲审）——按中断重开")
    except Exception:
        prev_state = "unknown"

    errors = []

    constraints, dev_names = {}, []
    try:
        here = _os.path.dirname(_os.path.abspath(__file__))
        server_dir = _os.path.dirname(_os.path.dirname(here))
        # 批191：requirements-dev.txt 退役——生产附加依赖已并入 requirements.txt；
        # dev 专用工具不再进 venv，组别统一 runtime（dev_names 恒空，保留变量供下游形状稳定）
        path = _os.path.join(server_dir, "requirements.txt")
        try:
            text = open(path, encoding="utf-8").read()
            constraints.update(parse_constraints(text))
        except Exception as e1:
            errors.append(f"constraints: {e1}"[:120])
    except Exception as e:
        errors.append(f"constraints: {e}"[:120])

    try:
        installed = os_pkg.pip_installed()
    except Exception as e:
        installed = []
        errors.append(f"pip-enum: {e}"[:120])

    # —— 续跑判据（步4盲审 B-P1：26h 窗替代当日零点——跨零点中断重触发不再自取消）——
    round_start = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)   # 批182c：续跑窗=单轮上限 2h（原 26h 会让 24h 后的新轮被上轮罩住）

    _beat_fails = 0
    def _beat(n, total, done=False):
        # 步4盲审 B-P1-3：心跳是时限拆除后唯一活性信号——写失败须留痕（连续≥3 次 error+errors 追加）
        nonlocal _beat_fails
        try:
            payload = {"ts": _dt.datetime.now(_dt.timezone.utc).isoformat(), "n": n}
            if done:
                payload["status"] = "done"
            br.set(BEAT_KEY, _json.dumps(payload), ex=26 * 3600)
            _beat_fails = 0
        except Exception as _be:
            _beat_fails += 1
            if _beat_fails >= 3:
                logger.error("dep_audit 心跳写连续失败 %d 次: %s", _beat_fails, _be)
                errors.append(f"beat-write-failed: {str(_be)[:80]}")

    from src.data_platform.db import get_conn
    # 批 180：续跑判据按「轮次」而非固定时间窗——契约是「本轮已刷的包跳网」（docstring）。
    # 原实现 last_seen >= now-26h + beat 每日 05:00（间隔 24h < 26h）⇒ 新轮 done_names
    # 命中上一轮全部行 ⇒ n_remote=0、上游版本永不刷新（批155 §4.4 的实现偏离）。
    # prev_state 是现成轮次标识：仅续跑（zombie/interrupted/unknown）复用已刷包；
    # 新轮（done/none）全量走 pypi_versions_cached（TTL=0 ⇒ 每包直查 PyPI，无缓存轮转）。
    done_names = set()
    if prev_state in ("zombie", "interrupted", "unknown"):
        try:
            with get_conn() as conn:
                rows_prev = conn.execute(
                    "SELECT name FROM security_component WHERE source='pip' "
                    "AND last_seen >= %s", (round_start,)).fetchall()
                done_names = {r[0] for r in rows_prev}
        except Exception:
            done_names = set()

    def _flush_batch(batch_rows):
        """25 包一批 executemany（批=断点粒度，幂等覆盖写）。

        批190：取到上游的包才写判定；本轮未取到（网络错/额度用尽）只推 last_seen，
        latest/judge/checked_at 保持上次成功值——否则一次网络失败会把昨日正确判定
        降级成 unknown。
        """
        if not batch_rows:
            return
        SQL = ("INSERT INTO security_component (source, name, version, origin, "
               "first_seen, last_changed, last_seen, checked_at, latest_version, latest_source, "
               "judge_class, judge_why) VALUES ('pip', %s, %s, 'pip 安装', now(), now(), now(), now(), %s, 'pypi', %s, %s) "
               "ON CONFLICT (source, name) DO UPDATE SET version=EXCLUDED.version, "
               "last_changed=CASE WHEN security_component.version <> EXCLUDED.version THEN now() ELSE security_component.last_changed END, "
               "last_seen=now(), checked_at=now(), latest_version=EXCLUDED.latest_version, "
               "latest_source='pypi', judge_class=EXCLUDED.judge_class, judge_why=EXCLUDED.judge_why")
        # 批191 修：INSERT 分支必须给 last_changed（NOT NULL）——新包首次即"未取到上游"时
        # 走本语句（如 lazy-importer 新依赖），漏列会整轮 NotNullViolation（16:16 prod 实证）。
        SQL_KEEP = ("INSERT INTO security_component "
                    "(source, name, version, origin, first_seen, last_changed, last_seen) "
                    "VALUES ('pip', %s, %s, 'pip 安装', now(), now(), now()) "
                    "ON CONFLICT (source, name) DO UPDATE SET last_seen=now()")
        ok_rows = [r[:5] for r in batch_rows if not r[5]]
        keep_rows = [(r[0], r[1]) for r in batch_rows if r[5]]
        with get_conn() as conn:
            with conn.cursor() as cur:
                if ok_rows:
                    cur.executemany(SQL, ok_rows)
                if keep_rows:
                    cur.executemany(SQL_KEEP, keep_rows)
            conn.commit()

    # 批181：scan 落的漏洞包优先刷新清单（只影响刷新频率，不改变判定）
    _priority = set()
    try:
        _praw = br.get("sec:dep_refresh:priority")
        if isinstance(_praw, bytes):
            _praw = _praw.decode()
        if _praw:
            _priority = set(_json.loads(_praw) or [])
    except Exception:
        _priority = set()

    # 批182：批量读缓存（1 次往返）得到 miss 集合；miss 包按额度联网（有界工作单元，
    # 避免单包阻塞时整轮被拖死——175 个无缓存包一次全查曾卡在单个包 7 分钟）。
    _REFILL_MAX = 500   # 用户裁定 2026-12-08：覆盖全量 350 包（每轮全量直查）；仍留有界保护防失控
    _miss = set()
    try:
        _keys = [f"sec:pypi:{row['name']}" for row in installed]
        if _keys:
            _vals = br.mget(_keys)
            _miss = {row["name"] for row, v in zip(installed, _vals) if not v}
    except Exception:
        _miss = {row["name"] for row in installed}

    pip_rows, n_fail, n_remote, n_reuse = [], 0, 0, 0
    batch = []
    _reuse_judge = None
    total = len(installed)
    for i, row in enumerate(installed, 1):
        name, cur, local = row["name"], row["cur"], row["local"]
        grp = "dev" if name in dev_names else "runtime"
        constraint = constraints.get(name)   # 步4修复：提前（icm 计算依赖——原序 UnboundLocalError）
        latest, icm = None, None
        _skip_write = False   # 批190：本轮未取到上游 ⇒ 不写判定列（保留上次成功结果）
        _reuse_judge = None   # 批182：每轮重置（原漏重置 → 上包 judged 污染本包）
        if local:
            managed = "local"
        elif name in done_names:
            # 续跑（步4盲审 A-P1-2 修复）：读回已落 jc/jw 直接沿用——重算 icm=None 会把
            # in_constraint 降级覆盖成 pinned（judge_class 漂移）
            managed = "pypi"
            n_reuse += 1
            with get_conn() as conn:
                prev = conn.execute(
                    "SELECT latest_version, judge_class, judge_why FROM security_component "
                    "WHERE source='pip' AND name=%s", (name,)).fetchone()
                latest = prev[0] if prev else None
                _reuse_judge = (prev[1], prev[2]) if prev and prev[1] else None
        else:
            managed = "pypi"
            _budget_out = (name in _miss and name not in _priority
                           and n_remote >= _REFILL_MAX)
            if _budget_out:
                # 批182：本轮联网额度用尽——不查上游（下轮补）
                # 批190：不写判定列（旧判定保留，不当成 unknown 降级）
                _reuse_judge = ("unknown", "本轮上游刷新额度用尽，下轮补")
                _skip_write = True
            else:
                try:
                    if name in _priority:
                        pv = os_pkg.pypi_versions_refresh(name)   # 批181：漏洞包当天刷新
                    else:
                        pv = os_pkg.pypi_versions_cached(name)
                    vers = pv["versions"] if pv else None
                    n_remote += 1
                    if vers:
                        best, best_v = None, None
                        for v in vers:
                            pvv = _pep440(v)
                            if pvv is not None and (best_v is None or pvv > best_v):
                                best, best_v = v, pvv
                        latest = best
                        icm = _icm_fn(vers, constraint, cur)   # 步4盲审 B-P0-2：in_constraint 分支输入断供修复（v2 重构迁移遗漏）
                except Exception as ex:
                    n_fail += 1
                    _skip_write = True   # 批190：网络错≠上游无版本，旧判定保留
                    if n_fail <= 3:
                        errors.append(f"pypi {name}: {str(ex)[:100]}")
        if _reuse_judge is not None:
            jc, jw = _reuse_judge            # 续跑沿用（不重算）
        else:
            jc, jw = _judge(cur, constraint, latest, icm, True, managed)
        batch.append((name, cur, latest, jc, jw, _skip_write))
        pip_rows.append({"name": name, "cur": cur, "latest": latest,
                         "in_constraint_max": icm, "local": local, "group": grp,
                         "judge_class": jc, "judge_why": jw})
        if len(batch) >= BATCH:
            _flush_batch(batch)
            batch = []
            _beat(i, total)
            logger.info("dep_audit 心跳 %d/%d（最新 %s）", i, total, name)
    _flush_batch(batch)
    _beat(total, total, done=True)

    # —— OS 域随行落表（步4盲审 P0 同撞修复：原 os_installed/os_upgrades 为不存在的 API——
    # hasattr 假完工；真源=provider.list_installed()/upgrade_candidates()）——
    os_installed, os_upgrades = [], []
    _repo: set = set()       # 批185：仓库中存在的包名（判断 current vs unknown 的分界）
    _pm = "unknown"          # 批184a：实现标识（dnf/apt）——域恒 'os'，实现可变
    try:
        provider = os_pkg.detect_provider()
        _pm = getattr(provider, "id", "unknown") or "unknown"
        def _evr(p):
            # 保留 RPM release：只存 version 会与 latest（version-release）不可比
            base = p.version + (("-" + p.release) if getattr(p, "release", "") else "")
            e = getattr(p, "epoch", "") or ""
            return f"{e}:{base}" if e not in ("", "0", "(none)") else base
        os_installed = [{"name": p.name, "version": _evr(p)} for p in provider.list_installed()]
        _upg = provider.upgrade_candidates() or {}
        os_upgrades = _upg if isinstance(_upg, dict) else {}
        try:
            # 全量 repoquery 较慢（秒级~十几秒）：失败只告警，不影响本轮判定（落 unknown）
            # getattr 兜底：老 provider 实现/测试桩没有该接口 ⇒ 空集（判定回落 unknown）
            _repo = (getattr(provider, "repo_packages", lambda: set())() or set())
        except Exception as e2:
            errors.append(f"os-repo: {e2}"[:120])
    except Exception as e:
        errors.append(f"os-enum: {e}"[:120])
    if os_installed:
        os_batch = []
        for r in os_installed:
            nm, ver = r.get("name", ""), str(r.get("version") or "")
            _lat = None
            if isinstance(os_upgrades, dict):
                _c = os_upgrades.get(nm)
                if isinstance(_c, dict):
                    _lat = _c.get("version") or _c.get("latest") or None
                elif isinstance(_c, str):
                    _lat = _c
            # managed_by 由域派生（os→repo），不再按「有无 latest」猜
            # 批185：仓库里有此包但无升级候选 = **已最新**（current）——否则全部落
            # 「unknown（上游不可达）」，这正是 prod unknown 的主要噪声源。
            if _lat is None and nm in _repo:
                jc, jw = "current", ""
            else:
                jc, jw = _judge(ver, None, _lat, None, True, "repo")
            os_batch.append((nm, ver, "OS " + _pm, _lat, _pm, jc, jw, _pm))
        try:
            # 批184a：source='os'（域）而非 'system'（判定来源）；origin/latest_source/pkg_mgr
            # 由 provider.id 派生 —— apt 环境同一域、只换实现。顺带补 latest 两列到 DO UPDATE
            #（原遗漏 ⇒ OS 行的 latest 永远停在首插值）。
            SQL_OS = ("INSERT INTO security_component (source, name, version, origin, "
                      "first_seen, last_changed, last_seen, checked_at, latest_version, latest_source, judge_class, judge_why, managed_by, pkg_mgr) "
                      "VALUES ('os', %s, %s, %s, now(), now(), now(), now(), %s, %s, %s, %s, 'repo', %s) "
                      "ON CONFLICT (source, name) DO UPDATE SET version=EXCLUDED.version, "
                      "last_changed=CASE WHEN security_component.version <> EXCLUDED.version THEN now() ELSE security_component.last_changed END, "
                      "last_seen=now(), latest_version=EXCLUDED.latest_version, "
                      "latest_source=EXCLUDED.latest_source, judge_class=EXCLUDED.judge_class, "
                      "judge_why=EXCLUDED.judge_why, managed_by='repo', pkg_mgr=EXCLUDED.pkg_mgr")
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.executemany(SQL_OS, os_batch)
                conn.commit()
        except Exception as e:
            errors.append(f"os-upsert: {e}"[:120])

    undeclared = [r["name"] for r in pip_rows
                  if r["group"] == "runtime" and r["name"] not in constraints]
    n_null_latest = sum(1 for r in pip_rows if not r["latest"])
    ok = bool(pip_rows or os_installed) and (not errors or n_fail < max(1, len(installed) // 5))   # 步4盲审 A-P1-5：枚举全挂不再 ok=True

    # 批 180：调试自证——本轮查了多少上游（n_remote）/ 续跑复用多少（n_reuse）/
    # 多少包上游不可得（n_null_latest）。日志与 /dep-audit-debug 两条消费面共用。
    logger.info("dep_audit done run_id=%s prev_state=%s total=%d n_remote=%d "
                "n_reuse=%d n_fail=%d n_null_latest=%d ok=%s",
                run_id, prev_state, total, n_remote, n_reuse, n_fail,
                n_null_latest, ok)

    # —— 契约瘦身（B-P1 屏草+映射+A-P0 兼容窗：pip rows 惰性写一个发布周期，批 162+ 删）——
    payload = {
        "schema_version": 2, "run_id": run_id, "ts": run_id.split("+")[0] + "+00:00",
        "n": total, "prev_state": prev_state, "ok": ok,
        "counts": {"n_pip": len(pip_rows), "n_fail": n_fail, "n_remote": n_remote,
                   "n_reuse": n_reuse, "n_null_latest": n_null_latest,
                   "n_os": len(os_installed), "n_os_upgrades": len(os_upgrades),
                   "n_undeclared": len(undeclared)},
        # last_complete 仅完整轮写入（批190）：失败轮推进锚会让读取侧切面落到半轮
        # 批184a：pkg_mgr/installed_n 随契约下发——此前缺这两个键 ⇒ 台账 pkg_mgr 永远 NULL
        # （生态列只能显示「系统包」）、且 `pkg_mgr == "unsupported"` 降级分支永不触发（fail-open）
        # all_repos 只收「已装且在仓库里」的名字（≤ installed，不膨胀契约）：
        # 判定用它区分「已最新 current」与「仓库无坐标 unknown」
        "os": {"installed": os_installed, "upgrades": os_upgrades,
               "pkg_mgr": _pm, "installed_n": len(os_installed),
               "all_repos": {r["name"]: True for r in os_installed
                             if r["name"] in _repo}},
        "constraints": constraints, "dev_names": dev_names,
        "errors": errors[:5],
    }
    if pip_rows or os_installed:
        if ok:
            payload["last_complete"] = {"run_id": run_id,
                                        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat()}
        try:
            br.set(CACHE_KEY, _json.dumps(payload))
        except Exception:
            pass
    else:
        # 枚举全挂：不覆盖上一份契约（无数据可写成"完整轮"），失败事实走 errors/日志
        logger.error("dep_audit 枚举全挂，保留上一份契约 errors=%s", errors[:3])

    return {"status": "ok" if ok else "partial",
            "n_pip": len(pip_rows), "n_local": len([r for r in pip_rows if r["local"]]),
            "n_remote": n_remote, "n_reuse": n_reuse, "n_fail": n_fail,
            "n_null_latest": n_null_latest,
            "n_os": len(os_installed), "n_os_upgrades": len(os_upgrades),
            "n_undeclared": len(undeclared), "prev_state": prev_state, "errors": errors[:5]}


@app.task(name="src.scheduler.tasks.data_sync_scheduler")
def data_sync_scheduler():
    """扫描 sync_config，按 cron 表达式 + 交易日日历触发同步任务。

    schedule: cron 表达式（如 "30 16 * * 1-5" = 工作日16:30）
    trade_day_filter: none（不过滤）/ workday（工作日）/ trade_day（交易日，用 is_trading_day）
    从 last_sync_ts 算下次 cron 到点，<= now 则触发（不错过）。
    manual/空 schedule 跳过。

    Returns: {status, triggered: [{"id", "result"|"dispatched"}], n_triggered, skipped[]}
    ——triggered 原来的整型计数在 OBS-1 修复中换成明细列表（见下方注释）。
    """
    from datetime import datetime, timedelta

    from croniter import croniter

    from src.data_platform.db import get_conn, is_trading_day

    triggered = []
    skipped = []

    try:
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT id, schedule, enabled, last_status, last_sync_date, last_sync_ts, trade_day_filter "
                "FROM sync_config WHERE enabled=true"
            )
            configs = cur.fetchall()
    except Exception:
        return {"status": "error", "reason": "DB不可用"}

    # P1 修复（2026-08-20 双盲审计 A2）：cron 全链统一北京时区——原 now=UTC 而 last_sync_ts
    # 是 timestamptz（psycopg 返回 UTC aware），croniter 拿表面值算 → "工作日 16:30" 实际
    # 北京次日 00:30 触发（8 条任务全在凌晨跑，cron 1-5 还按 UTC 星期）。init-seed 的
    # cron 值全部按北京时间书写，此处归一后语义即恢复声明。
    TZ_CN = timezone(timedelta(hours=8))
    now = datetime.now(TZ_CN)

    for sid, schedule, enabled, last_status, last_sync_date, last_sync_ts, trade_day_filter in configs:
        if last_status == "running":
            # P1 修复（2026-08-20 双盲审计 A2）：僵尸 running 复位——OOM/SIGKILL 后无代码
            # 复位（_mark_running(False) 只在进程活着时执行）→ beat 永久 skip 该同步。
            # 判定：last_sync_ts 超 2h 未更新（最长任务 sync_all ~70min 留余量）=进程已死。
            # 批 117 步 8 补：last_sync_ts **为 NULL** 且 running ⇒ 同判僵尸——NULL＝从未
            # 成功写终态（新 sync 项首跑被杀的形态，st_list_sync 2026-10-10 实证：进程
            # 11:15 被回滚重启杀死、ts 停 NULL ⇒ 原 `if last_sync_ts:` 恒假 ⇒ **永不复位**，
            # 本修复自己注释批判的「永久 skip」在 NULL 分支复活）。
            # 批 144：running 心跳锚点=置位/运行中刷新的 last_sync_ts（_mark_running(True)
            # 同刷 ts）——运行中任务 ts 恒新鲜，仅进程死亡后才停摆 ⇒ >7200s 恢复「进程已死」
            # 本义。last_sync_ts 语义=活跃时刻（running 中=置位时刻，DataManage「同步时间」
            # 列同此），勿误当前端展示 bug。
            _stale = False
            if last_sync_ts is None:
                _stale = True
            elif last_sync_ts:
                try:
                    _age = (now - last_sync_ts.astimezone(TZ_CN)).total_seconds()
                    _stale = _age > 7200
                except Exception:
                    _stale = False
            if _stale:
                try:
                    from src.data_platform.db import get_conn as _gc
                    with _gc() as _c:
                        _c.execute("UPDATE sync_config SET last_status='idle' WHERE id=%s", (sid,))
                        _c.commit()
                    skipped.append(f"{sid}(僵尸running已复位)")
                    logger.warning("同步 %s 僵尸 running（%.0f 分钟未更新）已复位 idle", sid,
                                   (now - last_sync_ts.astimezone(TZ_CN)).total_seconds() / 60)
                except Exception:
                    skipped.append(f"{sid}(运行中)")
            else:
                skipped.append(f"{sid}(运行中)")
            continue
        # 空状态（数据被删/从未初始化）跳过增量，需用户手动全量重建
        if last_sync_date is None and sid in ("astock_daily", "listed_fund_daily", "cb_daily",
                                               "astock_minute", "astock_minute_5min"):
            skipped.append(f"{sid}(空状态,需全量重建)")
            continue
        # manual/空 schedule 跳过
        if not schedule or schedule == "manual":
            skipped.append(f"{sid}(手动)")
            continue

        # cron 解析：从上次同步时间算下次到点（P1：base 也归一北京时区，与 now 同基准）
        base = last_sync_ts.astimezone(TZ_CN) if last_sync_ts else (now - timedelta(days=7))
        # F-51（2026-09-03）：游标在未来（时钟回拨/手工改大）视为不可信，base 锚回 7 天前等同
        # 空游标——原「钳回 now」是空操作：croniter.get_next 从 now 算恒返回 now 之后的到点，
        # next_run > now 恒真，同步仍永久停摆。锚回过去让 croniter 算最近到点判断是否逾期。
        if base > now:
            base = now - timedelta(days=7)
        base = base.replace(tzinfo=None) if hasattr(base, "tzinfo") else base   # croniter 用 naive 本地时
        try:
            cron = croniter(schedule, base)
            next_run = cron.get_next(datetime)
        except Exception:
            skipped.append(f"{sid}(cron无效:{schedule})")
            continue

        if next_run > now.replace(tzinfo=None):   # 同基准 naive 比较（P1 时区归一）
            skipped.append(f"{sid}(未到周期)")
            continue

        # 交易日/工作日日历过滤
        tf = trade_day_filter or "none"
        if tf in ("trade_day", "workday"):
            # 滚到 ≤now 的下一个交易日/工作日：next_run 可能停在节假日/周末（cron 匹配但过滤
            # 跳过不推进游标 → next_run 恒停此日 → 同步卡死，如 09-25 中秋周五；2026-09-29 实测）。
            # 只改读侧（滚 next_run）不写游标——游标推进仍由 sync() 成功后内部管理（engine.py:162）。
            _guard = 0
            try:
                while _guard < 20:
                    _bad = (not is_trading_day(next_run.date())) if tf == "trade_day" \
                        else (next_run.weekday() >= 5)
                    if not _bad:
                        break
                    _nxt = cron.get_next(datetime)
                    if _nxt > now.replace(tzinfo=None):   # 下一个到点还没到，交给下次调度
                        break
                    next_run = _nxt
                    _guard += 1
                if _guard >= 20:
                    # 20 个 cron 匹配仍非交易日（日历缺失/超长休市）——告警防静默卡死
                    logger.warning("sync %s: next_run 连续 %s 个非交易日未滚到交易日（calendar 缺失？），本 beat 跳过", sid, _guard)
            except Exception:  # noqa: S110
                pass   # 异常保持 next_run 原值，下方 is_trading_day 会再抛（同原暴露，fail-loud 非 fail-open）

        if tf == "trade_day" and not is_trading_day(next_run.date()):
            skipped.append(f"{sid}(非交易日)")
            continue
        if tf == "workday" and next_run.weekday() >= 5:
            skipped.append(f"{sid}(非工作日)")
            continue

        # 到点 + 过滤通过，触发同步
        if sid in _SYNC_ASYNC_DISPATCH:
            # 长任务异步派发：独立 celery 任务执行，不阻塞本 beat（见常量处说明）。
            # 手动/定时同源提交（I11）：均走 M0 守卫，撞锁→skipped 不排队，不绕过 409。
            from .submit import submit_job
            _res = submit_job(
                {"sid": sid, "action": "sync", "scope": "dataset",
                 "target": {}, "origin": "scheduler"},
                queue="data", expires=_SYNC_ASYNC_DISPATCH[sid])
            if _res.ok:
                triggered.append({"id": sid, "dispatched": "async"})
            else:
                triggered.append({"id": sid, "skipped": _res.error_code or "reentry"})
                skipped.append(sid)
            continue
        from src.data_sync import sync
        result = sync(sid)
        triggered.append({"id": sid, "result": result})

    # OBS-1 修复（2026-10-03 数据同步验证）：返回**触发明细**而非仅数量。原
    # `len(triggered)` 把上面 append 已带的 {"id","result"}（或 {"id","dispatched"}）
    # 抹掉，生产日志只剩 `triggered: 2` ⇒ 判不出发起的 sync 到底是被 SyncLock 秒回
    # 的 skipped 还是真发的 error（诊断 concept_sync 重试风暴时为此绕道）。
    # 明细含 id 与 handler 返回值（error 摘要亦在其中），n_triggered 保留计数供聚合。
    return {"status": "ok", "triggered": triggered,
            "n_triggered": len(triggered), "skipped": skipped}


@app.task(name="src.scheduler.tasks.task_stuck_check")
def task_stuck_check():
    """卡死检测巡检：last_heartbeat 超时 + running -> stuck（PT1）。"""
    from src.task_manager import detect_stuck
    count = detect_stuck()
    return {"stuck_count": count}


# ====================================================================
# 回测组任务（B3 #1）：run 分发 + symbol 子任务 + Valkey pub
# ====================================================================

@app.task(name="src.scheduler.tasks.backtest_run_task",
          bind=True, soft_time_limit=3600, time_limit=4200)
def backtest_run_task(self, run_id: int):
    """回测组任务：读 run + 写 backtest_symbols pending + 按 mode 分发子任务（B3）。"""
    import json

    from src.task_manager import complete_task, create_task, update_heartbeat
    task_id = self.request.id
    create_task(task_id, f"回测 run {run_id}", "backtest", "manual", "system", {"run_id": run_id})

    with get_conn() as conn:
        cur = conn.execute(
            "SELECT strategy_config_id, symbols, params, mode FROM backtest_runs WHERE id=%s", (run_id,))
        r = cur.fetchone()
    if not r:
        complete_task(task_id, status="failed", error="run 不存在")
        return {"status": "error", "error": "run 不存在"}
    strat_id, symbols_json, params_json, mode = r
    symbols = json.loads(symbols_json)

    with get_conn() as conn:
        for sym in symbols:
            conn.execute(
                "INSERT INTO backtest_symbols (run_id, symbol, status) VALUES (%s,%s,'pending') "
                "ON CONFLICT (run_id, symbol) DO NOTHING", (run_id, sym))
        conn.execute("UPDATE backtest_runs SET status='running', task_id=%s WHERE id=%s", (task_id, run_id))
        conn.commit()
    update_heartbeat(task_id, {"step": "dispatching", "total": len(symbols)})

    # 按 mode 分发
    if mode == "single" or len(symbols) == 1:
        for sym in symbols:
            backtest_symbol_task.delay(run_id, sym)
    elif mode == "parallel":
        from celery import group
        group([backtest_symbol_task.s(run_id, s) for s in symbols])()
    elif mode == "serial":
        from celery import chain
        chain(*[backtest_symbol_task.s(run_id, s) for s in symbols])()
    return {"status": "running", "run_id": run_id, "symbols": len(symbols)}


def _finalize_backtest_run_status(conn, run_id: int):
    """单标的终态收口：全部子任务到终态后置 run done/failed（全败= failed，R-S5）。"""
    cur = conn.execute(
        "SELECT count(*) FROM backtest_symbols WHERE run_id=%s AND status NOT IN ('done','failed','error')",
        (run_id,))
    if cur.fetchone()[0] != 0:
        return None
    cur2 = conn.execute(
        "SELECT count(*) FROM backtest_symbols WHERE run_id=%s AND status='done'", (run_id,))
    ok_cnt = cur2.fetchone()[0]
    run_status = 'done' if ok_cnt > 0 else 'failed'
    conn.execute("UPDATE backtest_runs SET status=%s, finished_at=now() WHERE id=%s",
                 (run_status, run_id))
    if run_status == 'done':
        write_summary_metrics(conn, run_id)
    else:
        write_failure_summary(conn, run_id)
    return run_status


def build_exec_basis_by_day(minute_bars: list[dict], plan, *, tzinfo) -> dict[str, dict]:
    """批236：bar_1min → 按业务日的执行窗口基准（VWAP/open/high/low/suspended）。

    窗口按 plan.sessions 的 (HH:MM, HH:MM) 时钟段逐日求交（跨午休多段）；
    VWAP=sum(amount)/sum(volume)，金额缺失用 sum(close*volume)/sum(volume)。
    """
    from src.strategy_framework.backtest import _bar_ts_aware

    windows: list[tuple[int, int]] = []
    for s, e in (getattr(plan, "sessions", None) or []):
        ds, de = _bar_ts_aware(s, tzinfo), _bar_ts_aware(e, tzinfo)
        if ds is not None and de is not None:
            windows.append((ds.hour * 60 + ds.minute, de.hour * 60 + de.minute))
    by_day: dict[str, dict] = {}
    for b in minute_bars or []:
        dt = _bar_ts_aware(b.get("ts"), tzinfo)
        if dt is None:
            continue
        day = dt.astimezone(tzinfo).strftime("%Y-%m-%d")
        item = by_day.setdefault(day, {"open": None, "bars": 0, "positive_bars": 0,
                                       "volume_sum": 0.0, "amount_sum": 0.0,
                                       "close_vol_sum": 0.0, "highs": [], "lows": []})
        item["bars"] += 1
        vol = float(b.get("volume") or 0)
        px = float(b.get("close") or 0)
        if item["open"] is None and px > 0:
            item["open"] = float(b.get("open") or px)
        if vol > 0 and px > 0:
            item["positive_bars"] += 1
        hm = dt.hour * 60 + dt.minute
        if windows and not any(o <= hm < c for o, c in windows):
            continue
        if vol > 0:
            item["volume_sum"] += vol
            item["amount_sum"] += float(b.get("amount") or 0)
            item["close_vol_sum"] += px * vol
            item["highs"].append(float(b.get("high") or px))
            item["lows"].append(float(b.get("low") or px))
    out: dict[str, dict] = {}
    for day, item in by_day.items():
        if item["open"] is None or item["positive_bars"] == 0:
            # 无正价分钟=停牌（expired）；有正价但零量=no_volume 降级到分钟 open（非停牌）
            suspended = item["open"] is None
            out[day] = {"open": item["open"], "vwap": None, "basis": "open",
                        "fallback_reason": "no_minute_bars" if suspended else "no_volume",
                        "high": None, "low": None, "suspended": suspended}
            continue
        v = item["volume_sum"]
        vwap = (item["amount_sum"] / v if item["amount_sum"] > 0
                else item["close_vol_sum"] / v) if v > 0 else None
        ok = bool(vwap and vwap > 0)
        out[day] = {"open": item["open"], "vwap": vwap if ok else None,
                    "basis": "vwap" if ok else "open",
                    "fallback_reason": "" if ok else "no_volume",
                    "high": max(item["highs"]) if item["highs"] else None,
                    "low": min(item["lows"]) if item["lows"] else None,
                    "suspended": False}
    return out


@app.task(name="src.scheduler.tasks.backtest_symbol_task",
          bind=True, soft_time_limit=3600, time_limit=4200)
def backtest_symbol_task(self, run_id: int, symbol: str):
    """单标的回测子任务：跑 BacktestEngine + on_bar publish Valkey + 存 result（B3）。"""
    import json
    from datetime import date, timedelta


    from src.strategy_framework.backtest import BacktestEngine
    from src.strategy_framework.strategy import StrategyConfig

    r = business_redis(socket_timeout=2, socket_connect_timeout=2)
    pub_key = f"backtest:run:{run_id}:{symbol}"

    with get_conn() as conn:
        cur = conn.execute(
            "SELECT strategy_config_id, params, symbol_params, execution_rules FROM backtest_runs WHERE id=%s",
            (run_id,))
        rr = cur.fetchone()
        if rr:
            cur = conn.execute("SELECT factors, aggregator, params, drive_freq, signal_freq, exec_freq, exec_timing, exec_vwap_min, type, adapter, freqs, subscribes_tick, trigger_on FROM strategy_config WHERE id=%s", (rr[0],))
            sc = cur.fetchone()
    if not rr or not sc:
        _msg = "策略/run 不存在"
        _detail = json.dumps({"error": _msg,
                              "logs": [{"ts": datetime.now().isoformat(timespec="seconds"),
                                        "level": "error", "msg": _msg}]}, ensure_ascii=False)
        logger.error("回测子任务失败 run=%s symbol=%s: %s", run_id, symbol, _msg)
        with get_conn() as conn:
            conn.execute(
                "UPDATE backtest_symbols SET status='error', result=%s WHERE run_id=%s AND symbol=%s",
                (_detail, run_id, symbol))
            _finalize_backtest_run_status(conn, run_id)
            conn.commit()
        r.set(pub_key + ":error", _msg)
        return {"status": "error", "error": _msg}

    # 批233：tick 策略禁止回测（提交侧与执行侧双闸，防旧 job/直调绕过）
    from src.strategy_framework.tick_policy import assert_backtest_allowed
    try:
        _probe_factors = _jsonb(sc[0], [])
    except (ValueError, TypeError):
        _probe_factors = []
    try:
        _probe_params = _jsonb(sc[2], {})
    except (ValueError, TypeError):
        _probe_params = {}
    try:
        assert_backtest_allowed({
            "type": sc[8] if len(sc) > 8 and sc[8] else "combo",
            "factors": _probe_factors,
            "params": _probe_params,
            "trigger_on": sc[12] if len(sc) > 12 else None,
            "subscribes_tick": bool(sc[11]) if len(sc) > 11 else False,
        })
    except ValueError as _e:
        _msg = str(_e)
        from datetime import datetime as _dtnow
        _detail = json.dumps({"error": _msg, "logs": [{
            "ts": _dtnow.now().isoformat(timespec="seconds"),
            "level": "error", "msg": _msg}]}, ensure_ascii=False)
        logger.error("回测子任务拒绝（tick 策略） run=%s symbol=%s: %s", run_id, symbol, _msg)
        with get_conn() as conn:
            conn.execute(
                "UPDATE backtest_symbols SET status='error', result=%s WHERE run_id=%s AND symbol=%s",
                (_detail, run_id, symbol))
            _finalize_backtest_run_status(conn, run_id)
            conn.commit()
        r.set(pub_key + ":error", _msg)
        return {"status": "error", "error": _msg}

    params = json.loads(rr[1])
    # per-symbol 参数覆盖（symbol_params 列，可能为 NULL）
    symbol_params_all = json.loads(rr[2]) if rr[2] else {}
    per_symbol = symbol_params_all.get(symbol, {}) if isinstance(symbol_params_all, dict) else {}
    # R-S4：任务级因子 lazy 重载——celery 启动早于 PG 时 import 期加载静默失败，
    # 且 Web 改因子只更新 web 进程注册表；每次回测任务头重读 DB（幂等，代价一次 SELECT）
    try:
        from src.strategy_framework.factor import load_factors_from_db, verify_factor_templates
        load_factors_from_db()
        for _issue in verify_factor_templates(strict=False):
            logger.warning("因子模板守门: %s", _issue)
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass

    start = params.get("start", (date.today() - timedelta(days=365)).isoformat())
    end = params.get("end", date.today().isoformat())
    # 批 59 M4：回测读 bar 走 DataBus（local_pg 候选 + fetch-on-miss），等价 db.get_bars
    from datetime import datetime as _dt

    from src.data_platform.databus import DataBus
    from src.quant_common.contract import BAR_COLUMNS, DataRequest
    # 批200：回测驱动频率与 cfg 同源——逐标的覆盖优先于策略级配置（数据层与 ctx 不错位）
    _drive_freq = _resolve_backtest_drive_freq(
        sc[3] if sc and len(sc) > 3 else None, per_symbol)
    _kind = "bar_daily" if _drive_freq == "bar_daily" else "bar_minute"
    _freq = "1D" if _drive_freq == "bar_daily" else "1min"
    req = DataRequest(kind=_kind, symbols=(symbol,), temporality="historical",
                      freq=_freq, range_=(_dt.fromisoformat(start), _dt.fromisoformat(end)))
    frame, _wm = DataBus().get_bars(req)
    bars = [dict(zip(BAR_COLUMNS, r)) for r in frame.rows]
    # 批202 MTF / needs bar_daily：日线决策另取一段（与驱动 bars 分离；pre_open 只用严格昨日）
    mtf_daily_bars = []
    _mtf_signal = (sc[4] if sc and len(sc) > 4 else "") if sc else ""
    _merge_run_lineage(run_id, frame)   # 批 62a：血缘合并（never-raise）

    # 基准数据（ptrade 批 1）：沪深300 指数日线，对齐回测窗口；缺失降级（α/β 返回 0，不崩回测）
    benchmark_bars = []
    try:
        from src.data_platform.db import get_index_bars
        bench_df = get_index_bars("000300.XSHG", start, end)
        benchmark_bars = bench_df.to_dict("records") if not bench_df.empty else []
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass

    # 合并参数（链条打磨#14）：parameter_defs 默认值 → 策略级 params → per-symbol 覆盖。
    # 此前不合并默认值——同一策略缺省参数下回测与实盘（live_task 走 build_default_params）行为不同
    strategy_params = _jsonb(sc[2], {})
    from src.strategy_framework.strategy import build_default_params
    defs = strategy_params.get("parameter_defs") or []
    merged_params = {**build_default_params(defs), **strategy_params, **per_symbol}
    merged_params.pop("parameter_defs", None)

    cfg = StrategyConfig(
        id=rr[0], name=str(rr[0]),
        type=(sc[8] if sc and len(sc) > 8 and sc[8] else "combo"),
        symbol=symbol,
        adapter=(sc[9] if sc and len(sc) > 9 and sc[9] else "xtp"),
        factors=_jsonb(sc[0], []),
        aggregator=_jsonb(sc[1], {}),
        params=merged_params,
        drive_freq=_drive_freq,
        signal_freq=(sc[4] if sc and len(sc) > 4 else "") or "",
        exec_freq=(sc[5] if sc and len(sc) > 5 else "") or "",
        freqs=(_jsonb(sc[10], []) if sc and len(sc) > 10 else []),
        subscribes_tick=bool(sc[11]) if sc and len(sc) > 11 else False,
        exec_timing=(sc[6] if sc and len(sc) > 6 else "") or "",
        exec_vwap_min=(sc[7] if sc and len(sc) > 7 else 5) or 5,
        execution_rules=(json.loads(rr[3]) if rr[3] else None),
        trigger_on=(sc[12] if sc and len(sc) > 12 else None))

    # 预置策略回测：按 aggregate_needs（因子 needs + 策略级 needs）预取日线段
    from types import SimpleNamespace
    from src.strategy_framework.factor import aggregate_needs
    _needs_cfg = aggregate_needs(SimpleNamespace(config=cfg))
    _daily_need = int(_needs_cfg.get("bar_daily", 0))
    if (_mtf_signal == "bar_daily" or _daily_need > 0) and not mtf_daily_bars:
        _d_lookback = timedelta(days=_daily_need * 2 + 30) if _daily_need > 0 else timedelta(0)
        dreq = DataRequest(kind="bar_daily", symbols=(symbol,), temporality="historical",
                           freq="1D", range_=(_dt.fromisoformat(start) - _d_lookback, _dt.fromisoformat(end)))
        dframe, _ = DataBus().get_bars(dreq)
        mtf_daily_bars = [dict(zip(BAR_COLUMNS, r)) for r in dframe.rows]

    engine = BacktestEngine(
        initial_capital=params.get("capital", 100000),
        commission_rate=params.get("commission", 0.0005),
        slippage=params.get("slippage", 0))

    # 批236：延迟执行（next_vwap）回测预取 bar_1min 窗口基准（其余策略零额外拉取）
    exec_basis_by_day = None
    if bars:
        from src.data_platform.specs import MarketSpec
        from src.quant_common.event_sources import normalize_source
        from src.quant_common.markets import market_of_symbol
        from src.strategy_framework.backtest import _bar_ts_aware, _close_anchor_ts
        from src.strategy_framework.execution_policy import resolve_execution_plan
        from src.strategy_framework.execution_rules import normalize_execution_rules
        _market = market_of_symbol(symbol)
        _spec = MarketSpec.of(_market)
        _eff_rules = normalize_execution_rules(cfg.execution_rules, strict=False)
        _daily_driven = _kind == "bar_daily"
        _trigger_on = sc[12] if len(sc) > 12 and sc[12] and sc[12] != "any" else ""
        try:
            _probe_source = ("bar_daily" if _daily_driven else
                             normalize_source(_trigger_on or _drive_freq))
        except ValueError:
            _probe_source = normalize_source(_drive_freq)
        if _daily_driven:
            _first_dt = _close_anchor_ts(bars[0].get("ts"), _spec)
            _last_dt = _close_anchor_ts(bars[-1].get("ts"), _spec)
        else:
            _first_dt = _bar_ts_aware(bars[0].get("ts"), _spec.tzinfo())
            _last_dt = _bar_ts_aware(bars[-1].get("ts"), _spec.tzinfo())
        if _last_dt is not None:
            try:
                _plan_probe = resolve_execution_plan(
                    _market, _probe_source, _last_dt.isoformat(timespec="seconds"),
                    exec_timing=_eff_rules["exec_timing"],
                    exec_vwap_min=_eff_rules["exec_vwap_min"], spec=_spec)
                if _plan_probe.policy == "next_vwap":
                    _mreq = DataRequest(
                        kind="bar_1min", symbols=(symbol,), temporality="historical", freq="1min",
                        range_=(_dt.fromisoformat(start) - timedelta(days=1),
                                _dt.fromisoformat(end) + timedelta(days=1)))
                    _mframe, _ = DataBus().get_bars(_mreq)
                    _first_day = _spec.day_key(_first_dt)
                    _last_day = _spec.day_key(_last_dt)
                    _minute_bars = [
                        b for b in (dict(zip(BAR_COLUMNS, r)) for r in _mframe.rows)
                        if (lambda d: d is not None and _first_day <= d <= _last_day)(
                            _spec.day_key(_bar_ts_aware(b.get("ts"), _spec.tzinfo())))
                    ]
                    exec_basis_by_day = build_exec_basis_by_day(
                        _minute_bars, _plan_probe, tzinfo=_spec.tzinfo())
                    _expected_days = {
                        _spec.day_key(_bar_ts_aware(b.get("ts"), _spec.tzinfo())) for b in bars}
                    _expected_days.discard(None)
                    _missing = sum(1 for d in _expected_days
                                   if (exec_basis_by_day.get(d) or {}).get("basis") != "vwap")
                    if _missing:
                        logger.warning(
                            "回测 next_vwap 窗口分钟基准缺失 %d/%d 日，执行时降级 open: %s %s",
                            _missing, len(_expected_days), run_id, symbol)
            except Exception as _pe:
                logger.warning("回测执行计划预检失败（引擎内 fail-closed）: %s %s: %s",
                               run_id, symbol, _pe)

    def on_bar_cb(bar, ctx):
        r.set(pub_key, json.dumps({
            "progress": ctx["progress"],
            "bar": {"ts": str(bar.get("ts"))[:19], "open": bar.get("open"), "high": bar.get("high"),
                    "low": bar.get("low"), "close": bar.get("close"), "volume": bar.get("volume")},
            "equity": ctx["equity"], "position": ctx["position"],
            "avg_price": ctx.get("avg_price"), "trades": ctx["trades"],
        }), ex=3600)

    try:
        result = engine.run(cfg, bars, on_bar_callback=on_bar_cb, benchmark_bars=benchmark_bars,
                            daily_bars=mtf_daily_bars or None, exec_basis_by_day=exec_basis_by_day)
        # 链条打磨#15：预检/防未来失败（engine 返回 metrics.error 而非抛异常）→ 置 failed
        # 此前照常 status='done' + 存全 0 指标——预检形同虚设
        _pc_err = (result.metrics or {}).get("error")
        if _pc_err:
            _issues = (result.metrics or {}).get("issues") or (result.metrics or {}).get("details") or []
            _msg = _pc_err + (": " + "; ".join(str(x) for x in _issues) if _issues else "")
            _detail = json.dumps({"error": _pc_err, "issues": _issues,
                                  "logs": [{"ts": datetime.now().isoformat(timespec="seconds"),
                                            "level": "error", "msg": _msg}]},
                                 ensure_ascii=False)
            logger.warning("回测预检失败 run=%s symbol=%s: %s", run_id, symbol, _msg)
            with get_conn() as conn:
                conn.execute(
                    "UPDATE backtest_symbols SET status='failed', result=%s WHERE run_id=%s AND symbol=%s",
                    (_detail, run_id, symbol))
                _finalize_backtest_run_status(conn, run_id)
                conn.commit()
            r.set(pub_key + ":error", _pc_err, ex=3600)
            return {"status": "failed", "symbol": symbol, "error": _msg}
        result_json = json.dumps({
            "total_return_pct": result.total_return_pct, "win_rate": result.win_rate,
            "max_drawdown_pct": result.max_drawdown_pct, "sharpe_ratio": result.sharpe_ratio,
            "volatility": result.volatility, "sortino_ratio": result.sortino_ratio,
            "alpha": result.alpha, "beta": result.beta,
            "information_ratio": result.information_ratio,
            "benchmark_return": result.benchmark_return,
            "benchmark_volatility": result.benchmark_volatility,
            "total_trades": result.total_trades, "daily_values": result.daily_values,
            "trades": result.trades, "metrics": result.metrics, "logs": result.logs}, ensure_ascii=False)
        with get_conn() as conn:
            conn.execute(
                "UPDATE backtest_symbols SET status='done', result=%s WHERE run_id=%s AND symbol=%s",
                (result_json, run_id, symbol))
            _finalize_backtest_run_status(conn, run_id)
            conn.commit()
        r.set(pub_key + ":done", result_json, ex=3600)
        return {"status": "done", "symbol": symbol, "return": result.total_return_pct}
    except Exception as e:
        _msg = str(e)[:200]
        _detail = json.dumps({"error": _msg,
                              "logs": [{"ts": datetime.now().isoformat(timespec="seconds"),
                                        "level": "error", "msg": _msg}]}, ensure_ascii=False)
        logger.exception("回测子任务异常 run=%s symbol=%s", run_id, symbol)
        with get_conn() as conn:
            conn.execute(
                "UPDATE backtest_symbols SET status='error', result=%s WHERE run_id=%s AND symbol=%s",
                (_detail, run_id, symbol))
            _finalize_backtest_run_status(conn, run_id)
            conn.commit()
        r.set(pub_key + ":error", _msg, ex=3600)
        return {"status": "error", "symbol": symbol, "error": _msg}


def write_failure_summary(conn, run_id: int) -> None:
    """失败 run 的成绩单写入失败原因（summary_metrics.error）→ 列表 Failure 列/详情可读。"""
    cur = conn.execute(
        "SELECT symbol, result FROM backtest_symbols WHERE run_id=%s AND status IN ('failed','error') ORDER BY symbol",
        (run_id,))
    msgs = []
    for sym, rj in cur.fetchall():
        try:
            r = json.loads(rj) if rj else {}
        except Exception:
            r = {}
        err = str(r.get("error") or "回测失败")
        issues = r.get("issues") or []
        if issues:
            err = f"{err}: {'; '.join(str(x) for x in issues)}"
        msgs.append(f"{sym}: {err}")
    if msgs:
        conn.execute("UPDATE backtest_runs SET summary_metrics=%s WHERE id=%s",
                     (json.dumps({"error": " | ".join(msgs)}, ensure_ascii=False), run_id))


def write_summary_metrics(conn, run_id: int) -> None:
    """wd-20 §1.3：run 终态时聚合 done 符号成绩单（单点写入方——此前 summary_metrics 无写入方，
    前端成绩单恒空）。键名（summary 层缩写约定，前端消费此层）：total_return_pct/max_drawdown_pct/
    sharpe(←sharpe_ratio)/sortino(←sortino_ratio)/win_rate/trade_count(←total_trades)；
    ptrade 批 1 新增 volatility/alpha/beta/information_ratio/benchmark_return/benchmark_volatility 用全名（与 result_json 一致）。"""
    import json  # 该文件惯例：函数内导入（模块级无 json——原 NameError 盲审复验抓出）
    cur = conn.execute(
        "SELECT result FROM backtest_symbols WHERE run_id=%s AND status='done'", (run_id,))
    rows = [json.loads(r[0]) for r in cur.fetchall() if r[0]]
    if not rows:
        return

    def _avg(key):
        vals = [float(r.get(key) or 0) for r in rows]
        return round(sum(vals) / len(vals), 4) if vals else None

    conn.execute(
        "UPDATE backtest_runs SET summary_metrics=%s WHERE id=%s",
        (json.dumps({
            "total_return_pct": _avg("total_return_pct"),
            "max_drawdown_pct": _avg("max_drawdown_pct"),
            "sharpe": _avg("sharpe_ratio"),
            "win_rate": _avg("win_rate"),
            "volatility": _avg("volatility"),
            "sortino": _avg("sortino_ratio"),
            "alpha": _avg("alpha"),
            "beta": _avg("beta"),
            "information_ratio": _avg("information_ratio"),
            "benchmark_return": _avg("benchmark_return"),
            "benchmark_volatility": _avg("benchmark_volatility"),
            "trade_count": int(sum(int(r.get("total_trades") or 0) for r in rows)),
        }), run_id))
    from src.data_platform.backtest_store import sync_strategy_last_backtest
    sync_strategy_last_backtest(conn, run_id)


# ====================================================================
# Phase 1 小任务（#37 通道监控等）
# 批 83b：D3 条款同步（convertible_terms_sync）与 F-DATA-004 静态清单
# （static_list_sync）已收编为 sync_config 驱动——逻辑迁 src/data_sync/engine.py
# 的 _sync_convertible_terms / _sync_static_list，beat 条目退役（迁移 0118 补 cfg 行）。
# ====================================================================


@app.task(name="src.scheduler.tasks.broker_health_check")
def broker_health_check():
    """#37 通道用量监控：检查各 broker 连通性，异常告警。

    P1 修复（2026-08-20 双盲审计）：原 cls() 裸构造无凭证必 test_connection=False——
    每 6h 必报"全通道离线"假告警（告警疲劳）。改走 get_broker()（Broker DB 真凭证），
    未配置的通道报 skipped 不告警。
    """
    from src.alert_notify import notify
    from src.strategy_framework.broker import get_broker
    results = {}
    for provider in ("xtp", "binance_perp", "okx_perp"):   # 26 号收尾批 C：与 broker._REGISTRY *_perp 对齐
        try:
            broker = get_broker(provider)
            if broker is None:
                results[provider] = {"status": "skipped", "msg": "未配置凭证"}
                continue
            ok = broker.test_connection()
            results[provider] = {"status": "ok" if ok else "error"}
        except Exception as e:
            results[provider] = {"status": "error", "msg": str(e)[:100]}
    errors = [k for k, v in results.items() if v["status"] == "error"]
    if errors:
        notify("warn", "system", "通道连通异常", f"离线: {errors}", code="health.channel-down")
    return {"status": "ok" if not errors else "issues", "results": results}





@app.task(name="src.scheduler.tasks.email_outbox_sweep")
def email_outbox_sweep():
    """发件箱扫描：重发到期待发邮件（指数退避由 next_attempt_at 控制，beat 每分钟调）。"""
    from src.email_service import sweep
    try:
        return {"processed": sweep(3)}
    except Exception as e:
        logger.exception(f"email outbox sweep failed: {e}")
        return {"processed": 0, "error": str(e)}


def _read_int_cfg(key: str, default: int) -> int:
    """批28-7：读 system_config 整数键（独立短连接——27-29 _quota_limits 先例；读不到/
    解析失败回落缺省，im_bots.py:203 try/except 回落范式）。"""
    from src.data_platform.db import get_conn
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM system_config WHERE key = %s", (key,)).fetchone()
        return int(row[0]) if row and row[0] is not None else default
    except Exception as e:
        logger.warning("读取配置 %s 失败回落缺省 %s（盲审 A P2-3：audit 清理静默转永久保留须可感知）: %s",
                       key, default, e)
        return default


def _batch_delete_until(table: str, cutoff) -> int:
    """按截止时刻批删（5000/批独立短事务，18 号规范）。table 由调用点白名单常量传入
    （system_log/audit_log——非用户输入，f-string 安全）。"""
    from src.data_platform.db import get_conn
    total = 0
    while True:
        with get_conn() as conn:
            cur = conn.execute(
                f"DELETE FROM {table} WHERE id IN "
                f"(SELECT id FROM {table} WHERE ts < %s LIMIT 5000)", (cutoff,))
            n = cur.rowcount
            conn.commit()
        total += n
        if n < 5000:
            break
    return total


@app.task(name="src.scheduler.tasks.cleanup_logs")
def cleanup_logs():
    """批25 留存清理（批28-7 配置化）：保留天数走 system_config——log_retention_days
    缺省 30 / audit_retention_days 缺省 0=永久保留。**两键 0=不清理**（盲审 P0：杜绝
    "0=保留 0 天"误读=全表清空——任务侧纵深，API 校验+UI :min 是前两道）。截止时刻
    Python 侧算+参数化（盲审 A P1-5：禁 f-string interval——注入面）。audit 并入本任务
    （零 beat 改动）。"""
    from datetime import datetime, timedelta
    log_days = _read_int_cfg("log_retention_days", 30)
    audit_days = _read_int_cfg("audit_retention_days", 0)
    result = {"deleted": 0, "audit_deleted": 0}
    now = datetime.now(timezone.utc)
    try:
        if log_days > 0:
            result["deleted"] = _batch_delete_until("system_log", now - timedelta(days=log_days))
        else:
            logger.warning("log_retention_days=%s：system_log 不清理（0=不清理语义）", log_days)
        if audit_days > 0:
            result["audit_deleted"] = _batch_delete_until("audit_log", now - timedelta(days=audit_days))
        # audit_days<=0=永久保留缺省——正常态不打日志
    except Exception as e:
        logger.exception(f"cleanup_logs failed（system_log/audit_log 批28-7 并入后统称）: {e}")
        result["error"] = str(e)
    return result


@app.task(name="src.scheduler.tasks.notifications_cleanup")
def notifications_cleanup():
    """通知留存清理（每日）：已确认>7天、全部>30天删除。"""
    from src.alert_notify import cleanup
    try:
        return cleanup()
    except Exception as e:
        logger.exception(f"notifications cleanup failed: {e}")
        return {"error": str(e)}


# --- SA4：Failed 实盘单元 reconciler（CrashLoopBackOff，2026-08-23）---

SA4_BACKOFF_BASE = 300   # 首次自动拉起后退避基数（秒）
SA4_BACKOFF_CAP = 3600   # 退避封顶 1h
SA4_STABLE_SECS = 600    # 单元稳定 active 超此时长清退避计数（短暂失败不累积惩罚）
SA4_KEY_PREFIX = "quant:sa4:backoff:"
# 批5 L3 扩面（2026-08-27，docs/obsolete/任务归档/批5-L3扩面与polkit配套.md）：
# 三重熔断键（D1）；strategy@* 以 is-enabled 显式意图为判定源（D2）。
# 批 66b（D26）：hub 期望源=DB 行驱动全市场（builtin @quant 常开条目+SA4_HUB_UNIT 常量退役——
# 旧 @quant 过渡实例的 stop/mask 由 deploy 波次承担，SA4 不越权停非数字实例名）
SA4_HUB_LEASE_KEY = "hub:lease"                  # 租约 fencing 键（在场=对端实例持有 -> 让位）
SA4_HUB_MAINT_KEY = "quant:maintenance:md-hub"   # 维护标记（人工停 hub 前打，默认 TTL 4h 防遗忘）
SA4_ALERT_TTL = 3600                             # 维护/78 告警去重窗（防 300s 周期刷屏）


def _sa4_systemctl(*args):
    """systemctl 调用（quant 用户经 polkit）；异常/超时返回 None（D-F5：采集失败≠健康）。"""
    import subprocess
    try:
        return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=10)
    except Exception as e:
        logger.warning("sa4: systemctl %s 失败: %s", " ".join(args), e)
        return None


def _sa4_units(state: str) -> list[str]:
    """按状态列受管单元名（批188 四源：live-task + md-hub + strategy + td-exec，含 .service 后缀）。

    一次 list-units 传四模式（systemctl 支持多 pattern，省多次调用）；采集失败返回空（D-F5）。
    **td-exec 必须在本扫描面**：漏掉会让 L3 每周期把 active 的 td-exec 当"缺失"重复 start
    （告警刷屏 + attempts 无界增长），且 failed 态进不了 78 配置错分流。
    """
    r = _sa4_systemctl("list-units", "quant-live-task@*", "quant-md-hub@*", "quant-strategy@*",
                       "quant-td-exec@*",
                       "--state", state, "--no-legend", "--plain", "--no-pager")
    if r is None or r.returncode != 0:
        return []
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.strip()]


def _sa4_strategy_unit_files() -> list[str]:
    """列 quant-strategy@* 单元文件名（D2 v2 候选集；是否期望在跑由 is-enabled 显式意图决定）。"""
    r = _sa4_systemctl("list-unit-files", "quant-strategy@*", "--no-legend", "--no-pager")
    if r is None or r.returncode != 0:
        return []
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.strip()]


def provider_of_td_code(code: str) -> str:
    """D32 部署分片：从 td-exec code 解析 provider（纯函数，供 _desired_units 与测试共用）。

    code 形如 td-xtp / td-binance-perp / td-xtp-2（多账号序号，迁移 0192 生成）：
    去 td- 前缀 → 剥尾部 -<n> 序号 → 连字符转下划线（PROVIDER_MARKET 键为下划线形态）。
    """
    import re as _re
    raw = code[3:] if code.startswith("td-") else code
    return _re.sub(r"-\d+$", "", raw).replace("-", "_")


def _desired_units(conn) -> list[tuple[str, str]]:
    """声明式期望表（批5 目标 2）：三处真相源归一为 [(unit, source)]，L3 调和循环统一消费。

    - live_task running -> quant-live-task@{tid}（source=live_task，DB 行）
    - quant-strategy@* -> systemctl is-enabled=enabled 且无 live_task 关联（source=strategy）。
      废架构兼容单元：**enabled DB 行不作拉起依据**（D2 v2——镜像实锤 2-3 行 enabled 无
      live_task 关联，按 DB 拉会部署首周期即拉废 runner）；仅显式 enable 过且无关联才期望在跑，
      is-enabled 与 live_task 并存时排除防双拉（v2.1 去重护栏）
    - md-hub -> trading_account enabled 行（source=hub，**全市场**——批 66b/D26：
      一行=一 hub=quant-md-hub@{row.id}；去 crypto 过滤+builtin 常开条目退役）。
      provider 白名单保留（未实现 MD 网关的 provider 不进期望表——防「拉起→78→告警」死循环）
    """
    # D32 部署分片（批192b）：deploy_markets 单机市场过滤——按 market 维，不按 provider 维。
    # 双市场 ("astock","crypto") 时 no-op；单市场时非本市场的 unit/symbol 不入期望集。
    # load_deploy_markets 失败向上传播（不吞），由入口 ensure_deploy_markets 统一 78（192e）。
    try:
        from src.quant_common.deploy_config import load_deploy_markets
        from src.quant_common.markets import market_of_symbol
        _deploy_markets = set(load_deploy_markets())
    except Exception as e:
        # 运行期重读失败：降级放行（沿用旧集语义），不炸 reconciler；启动期 78 在 192e。
        logger.warning("deploy_markets 读取失败（期望态降级不过滤）: %s", e)
        _deploy_markets = None
    cur = conn.execute("SELECT id, symbol FROM live_task WHERE status='running'")
    desired = []
    for row in cur.fetchall():
        if _deploy_markets is not None and row[1] and market_of_symbol(row[1]) not in _deploy_markets:
            continue
        desired.append((f"quant-live-task@{row[0]}.service", "live_task"))
    cur = conn.execute(
        "SELECT DISTINCT strategy_id FROM live_task WHERE strategy_id IS NOT NULL")
    linked_sids = {str(row[0]) for row in cur.fetchall()}
    for unit in _sa4_strategy_unit_files():
        sid = unit.split("@", 1)[1].rsplit(".service", 1)[0]
        if sid in linked_sids:
            continue  # 该策略已有 live_task 承载（live-task@{tid} 在跑），strategy@{id} 不双拉
        r = _sa4_systemctl("is-enabled", unit)
        if r is not None and r.returncode == 0 and r.stdout.strip() == "enabled":
            desired.append((unit, "strategy"))
    # 批 66b（D26 账号级 hub）：行情载体行驱动期望（unit 名=code）
    # P3 补（2026-11-13 P0）：XTP MD 已迁 registry 插件，legacy 注册表不再含 xtp；
    # 期望源须并入 registry(trading, market_data) provider，否则账号 1 的 hub 被判多余、
    # 每 300s 被本 reconciler 停掉（开盘即无 XTP 行情）。并集保留 legacy 双轨（EMT/加密）。
    from src.strategy_framework.md_gateway import list_md_gateway_providers
    import src.providers as _providers
    from src.registry import DOMAIN_MARKET, registered
    _providers.ensure_registered()   # 幂等：保证 scheduler 进程内 registry 已填充
    md_providers = set(list_md_gateway_providers())
    md_providers |= {prov for (dom, prov) in registered() if dom == DOMAIN_MARKET}
    # I4：期望单元=行存在 ∧ provider 有行情载体；enabled 只管干活/空转，不参与起停
    cur = conn.execute(
        "SELECT code, market FROM market_interface WHERE provider = ANY(%s)", (sorted(md_providers),))
    for row in cur.fetchall():
        if _deploy_markets is not None and row[1] not in _deploy_markets:
            continue
        desired.append((f"quant-md-hub@{row[0]}.service", "hub"))
    # 批188：账号级 TD 执行进程（enabled ∩ execution 能力域；与 web 下发同源 enabled_exec_accounts）
    from src.data_platform.config_store import exec_interface_codes as _exec_codes
    from src.quant_common.markets import MARKETS, PROVIDER_MARKET
    for code in _exec_codes():
        if _deploy_markets is not None and len(_deploy_markets) < len(MARKETS):
            provider = provider_of_td_code(code)
            # 单市场 fail-closed：未知 provider 也 skip（防序号/命名漂移导致分片机误拉起
            # 非本市场 unit）——双市场 no-op 时不进此分支，故不影响现状。
            if PROVIDER_MARKET.get(provider) not in _deploy_markets:
                logger.warning("部署分片：td-exec %s(provider=%s) 不在 deploy_markets=%s，跳过",
                               code, provider, sorted(_deploy_markets))
                continue
        desired.append((f"quant-td-exec@{code}.service", "td_exec"))
    return desired


def _sa4_exec_status(unit: str):
    """读单元 ExecMainStatus（最后退出码；信号死=信号号）。采集失败返回 None（按崩溃处理）。"""
    r = _sa4_systemctl("show", unit, "--property=ExecMainStatus", "--value")
    if r is None or r.returncode != 0:
        return None
    try:
        return int(r.stdout.strip())
    except (ValueError, AttributeError):
        return None


def _sa4_hub_guards(r, account_id=None):
    """md-hub 拉起前置熔断（D1 三重的前两重；第三重退避与 L1 共键，在调用方）。

    返回 (ok, reason)：
    - Valkey 不可达/键操作异常 -> fail-closed 跳过（分区期盲拉第二实例会短暂破坏 fencing）
    - 租约键在场 -> 让位跳过（对端实例持有，正常运维态不告警；批 66a a′ 后=boot 守卫 SET NX 键，
      语义不变——期望源恒数字 account_id，None 全局键分支为遗留防御）
    - 维护标记在场 -> 跳过 + 告警（人工维护窗；标记自带 TTL 4h 防裸奔遗忘）
    """
    if r is None:
        return False, "valkey-down"
    lease_key = f"{SA4_HUB_LEASE_KEY}:{account_id}" if account_id is not None else SA4_HUB_LEASE_KEY
    maint_key = f"{SA4_HUB_MAINT_KEY}:{account_id}" if account_id is not None else SA4_HUB_MAINT_KEY
    try:
        if r.exists(lease_key):
            return False, "lease-held"
        if r.exists(maint_key):
            return False, "maintenance"
    except Exception as e:
        logger.warning("sa4: hub 熔断键查询异常（fail-closed 跳过）: %s", e)
        return False, "valkey-error"
    return True, ""


def _sa4_alert_once(r, dedup_key: str, title: str, body: str, code: str | None = None):
    """去重告警（Valkey 键 TTL 内只发一次）——维护标记/78 配置错防 300s 周期刷屏。

    r 不可用或键操作失败时退化为本周期直发一次（由 beat 周期天然限频）。
    """
    try:
        from src.alert_notify import notify
        if r is not None:
            try:
                if r.set(dedup_key, "1", nx=True, ex=SA4_ALERT_TTL) is None:
                    return  # 去重窗内已发过
            except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                pass
        notify("warn", "system", title, body, code=code)
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass


def _sa4_backoff_delay(attempts: int) -> float:
    """第 attempts 次自动拉起后、下次允许拉起前须等待的时长（指数退避封顶）。"""
    if attempts <= 0:
        return 0.0
    return min(SA4_BACKOFF_BASE * (2 ** (attempts - 1)), SA4_BACKOFF_CAP)


@app.task(name="src.scheduler.tasks.sa4_reconciler")
def sa4_reconciler():
    """SA4 reconciler：L1 Failed 恢复（live-task）+ L3 期望表调和（三源，批5 扩面）。

    - L1（现状逻辑零改动，仅扫描面随三源扩）：Failed live-task 单元，live_task 已停/已删只清
      状态不拉起；退避计数 Valkey（quant:sa4:backoff:{unit}，TTL 1 天）300s*2^(n-1) 封顶 1h
    - L3（批5）：_desired_units 三源归一（live_task running / strategy is-enabled 且无关联 /
      hub 常开）-> systemd 实际状态调和。覆盖 active 缺失漂移 + **failed 态**（ExecMainStatus
      区分：78=配置错跳过告警人工，其他=崩溃 reset-failed+start 走熔断，D1 v2 P0-1）；
      md-hub 拉起前三重熔断：租约（Valkey 不可达 fail-closed）+ 维护标记 + 退避共键
    - PG 不可达：本轮整体跳过（fail-safe--依赖未恢复不盲拉，runner 自身有 systemd Restart 兜底）
    - 单元稳定 active 超 10min 清退避计数（批5 随扫描面泛化到 hub/strategy）
    """
    import time as _time


    failed = _sa4_units("failed")
    active = _sa4_units("active")
    result = {"failed": len(failed), "restarted": [], "reset_only": [], "skipped": {}}

    # fail-safe：PG 不可达时 runner 的探活也过不了，盲拉只添乱
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1")
    except Exception as e:
        return {"status": "skipped", "reason": f"PG 不可达: {e}"}

    r = None
    try:
        r = business_redis(decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
        r.ping()
    except Exception as e:
        logger.warning("sa4: Valkey 不可达（退避计数不可用，按首档拉起）: %s", e)

    now = _time.time()
    # 稳定 active -> 清退避计数（下次失败从 300s 重新起算；批5 随扫描面泛化到 hub/strategy）
    if r is not None:
        for unit in active:
            try:
                key = SA4_KEY_PREFIX + unit
                data = r.hgetall(key)
                if data and now - float(data.get("ts", 0)) >= SA4_STABLE_SECS:
                    r.delete(key)
            except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                pass

    from src.alert_notify import notify
    for unit in failed:
        # 职责边界（v2.1）：L1 只处理 live-task Failed（退避/清零/已停检查现状不动）；
        # md-hub/strategy 的 failed 归下方 L3 段（三重熔断 + ExecMainStatus 区分）
        if not unit.startswith("quant-live-task@"):
            continue
        # 用户意图校验：live_task 已停/已删 -> 只清状态不拉起
        tid = unit.split("@", 1)[1].rsplit(".service", 1)[0]
        try:
            with get_conn() as conn:
                cur = conn.execute("SELECT status FROM live_task WHERE id=%s", (tid,))
                row = cur.fetchone()
        except Exception as e:
            result["skipped"][unit] = f"查 live_task 失败: {e}"
            continue
        if row is None or row[0] != "running":
            _sa4_systemctl("reset-failed", unit)
            result["reset_only"].append(unit)
            logger.info("sa4: %s live_task=%s，只清 Failed 状态不拉起", unit, row[0] if row else "已删")
            continue
        # 退避窗口
        key = SA4_KEY_PREFIX + unit
        data = r.hgetall(key) if r is not None else {}
        attempts = int(data.get("attempts", 0))
        if attempts and now - float(data.get("ts", 0)) < _sa4_backoff_delay(attempts):
            result["skipped"][unit] = "退避窗口内"
            continue
        _sa4_systemctl("reset-failed", unit)
        sr = _sa4_systemctl("start", unit)
        if sr is None or sr.returncode != 0:
            result["skipped"][unit] = f"start 失败: {(sr.stderr or '').strip()[:100] if sr else 'timeout'}"
            continue
        if r is not None:
            r.hset(key, mapping={"attempts": attempts + 1, "ts": _time.time()})
            r.expire(key, 86400)
        result["restarted"].append(unit)
        logger.warning("sa4: %s 自动拉起（第 %d 次，下次退避 %.0fs）",
                       unit, attempts + 1, _sa4_backoff_delay(attempts + 1))
        try:
            notify("warn", "system", f"SA4 自动重启实盘单元: {unit}",
                   f"第 {attempts + 1} 次自动拉起；若再失败将退避 {_sa4_backoff_delay(attempts + 1):.0f}s。",
                   code="sa4.restart")
        except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
            pass
    # --- L3 意图调和（2026-08-24 韧性分层模型；批5 扩面三源）：期望表 -> systemd 实际状态 ---
    # 任务 8 躺 2.5 天实锤（systemctl stop 后 DB 残留 running 无人拉起）；hub 停 2.5 天同类
    # 事故（2026-08-25 SEGV 后 failed 15 分钟无人拉起）证明覆盖面必须从 live-task 扩至三源。
    # 期望表 _desired_units（三处真相源归一）：live_task running / strategy is-enabled / hub 常开。
    # 退避计数与 L1 的 Failed 恢复共用（quant:sa4:backoff:{unit}，同键幂等防双拉：
    # 先到者写计数，后到者在退避窗内跳过）。
    try:
        with get_conn() as conn:
            desired = _desired_units(conn)
        # 复用本轮已采集的 active/failed 列表（不重复 systemctl 调用）
        actives = set(active)
        faileds = set(failed)
        for unit, source in desired:
            if unit in actives:
                continue
            need_reset = False
            if unit in faileds:
                if source == "live_task":
                    continue  # L1 段已处理（v2.1 职责边界）
                # md-hub/strategy failed：ExecMainStatus 区分（D1 v2 P0-1——failed 黑洞根修）
                if _sa4_exec_status(unit) == 78:
                    # EX_CONFIG 永久配置错：自动拉起无意义，跳过 + 告警人工（去重窗内一次）
                    result.setdefault("l3_config_failed", []).append(unit)
                    _sa4_alert_once(r, f"quant:sa4:alert78:{unit}",
                                    f"L3 跳过配置错单元: {unit}",
                                    "ExecMainStatus=78（EX_CONFIG）自动拉起无意义，"
                                    "请人工修复后 systemctl reset-failed + start。",
                                    code="unit.config-err")
                    logger.warning("L3: %s ExecMainStatus=78 配置错，跳过拉起待人工", unit)
                    continue
                need_reset = True  # 崩溃 failed（含 StartLimit 打穿）-> 拉起前先清 failed 态
            # md-hub 前置熔断（D1 前两重）：租约（Valkey 不可达 fail-closed）/维护标记。
            # 批 66b：期望源统一 source="hub"，按 account_id 分键（从 unit 名 quant-md-hub@{account_id}.service 解析）
            if source == "hub":
                # M4：实例名=接口 code（md-xtp 等），租约/维护键按 code 分键（非 int id）
                vid = unit.split("@", 1)[1].rsplit(".service", 1)[0]
                ok, reason = _sa4_hub_guards(r, vid)
                if not ok:
                    if reason == "maintenance":
                        _sa4_alert_once(r, f"quant:sa4:alert-maint:{unit}",
                                        f"L3 维护窗跳过拉起: {unit}",
                                        f"维护标记 {SA4_HUB_MAINT_KEY} 在场，hub 不自动拉起；"
                                        "维护完成请删标记（标记 TTL 4h 自动过期）。",
                                        code="hub.maint")
                    elif reason == "valkey-down":
                        # fail-closed 但要让植物人可见：直发一次（r 不可用无法跨周期去重，
                        # 由 beat 300s 周期限频）
                        logger.warning("L3: %s Valkey 不可达，fail-closed 跳过拉起", unit)
                        try:
                            notify("warn", "system", f"L3 fail-closed 跳过拉起: {unit}",
                                   "Valkey 不可达无法验 hub 租约，本轮不拉起"
                                   "（防盲拉第二实例短暂破坏 fencing）。",
                                   code="l3.skip-valkey")
                        except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                            pass
                    result.setdefault("l3_guards", {})[unit] = reason
                    continue
            # 退避窗口（与 L1 共键；r 不可用按首档——hub 已被上方 fail-closed 拦下，
            # 此处仅 live-task/strategy 走到）
            key = SA4_KEY_PREFIX + unit
            data = r.hgetall(key) if r else {}
            attempts = int(data.get("attempts", 0))
            if attempts and _time.time() - float(data.get("ts", 0)) < _sa4_backoff_delay(attempts):
                result.setdefault("l3_skipped", []).append(unit)
                continue
            if need_reset:
                _sa4_systemctl("reset-failed", unit)
            sr = _sa4_systemctl("start", unit)
            if sr is None or sr.returncode != 0:
                # P2(G4 ④a): stderr 采集+告警——原版静默丢弃,持续失败会 300s 重试无人知
                stderr = (sr.stderr or '').strip()[:100] if sr else 'timeout'
                result.setdefault("l3_failed", []).append(f"{unit}: {stderr}")
                try:
                    notify("critical", "system", f"L3 拉起失败: {unit}",
                           f"systemctl start 非零退出。stderr: {stderr}；"
                           "L3 将按 beat 周期重试，持续失败请手动 journalctl -u {unit} 定位。",
                           code="l3.failed")
                except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                    pass
                continue
            if r is not None:
                r.hset(key, mapping={"attempts": attempts + 1, "ts": _time.time()})
                r.expire(key, 86400)
            result.setdefault("l3_restarted", []).append(unit)
            logger.warning("L3 意图调和：期望源=%s 在但单元缺失/崩溃 failed，拉起 %s", source, unit)
            try:
                notify("warn", "system", f"L3 拉起单元: {unit}",
                       f"期望源={source}，systemd 无实例或崩溃 failed，已自动拉起。"
                       "若预期停用：live-task 先在 Web 停止任务；hub 打维护标记或 systemctl mask。",
                       code="l3.pull")
            except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
                pass
        # 停非期望的账号 hub（account 禁用/删除后实例仍在跑 → stop，防 SA4 反拉）。
        # 必须在外层 for 循环之外（否则期望单元全健康时 continue 跳过——盲审 A BUG#2）；
        # 判定用「实例名解析纯数字 account_id」而非名字形似（防误停遗留形态——盲审 B P1）；
        # 批 66b：非数字实例名（@quant 过渡实例）SA4 不越权停——退役 stop/mask 由 deploy 波次承担
        # （波次清单=DB 驱动新名单，不含 @quant=不重启不误判）
        # 不打维护键（反拉保护已由 desired 集合+租约提供，维护键 TTL 4h 会挡重新启用——盲审 B P2）
        desired_units = {u for u, _ in desired}
        for unit in actives:
            if unit.startswith("quant-md-hub@"):
                vid = unit.split("@", 1)[1].rsplit(".service", 1)[0]
                if vid == "quant" or unit in desired_units:
                    continue   # @quant 遗留过渡态由 deploy 波次退役；仍在期望表=健康
                try:
                    _sa4_systemctl("stop", unit)
                    result.setdefault("l3_stopped", []).append(unit)
                    logger.warning("L3 停非期望账号 hub: %s（account %s 已禁用/删除）", unit, vid)
                except Exception as e:
                    logger.warning("L3 停账号 hub %s 失败: %s", unit, e)
            elif unit.startswith("quant-td-exec@"):
                # 批188：账号禁用/删除后 td_exec 常驻进程随之停（否则遗留 TD 会话无人管）
                vid = unit.split("@", 1)[1].rsplit(".service", 1)[0]
                if not vid.isdigit() or unit in desired_units:
                    continue
                try:
                    _sa4_systemctl("stop", unit)
                    result.setdefault("l3_stopped", []).append(unit)
                    logger.warning("L3 停非期望账号 td-exec: %s（account %s 已禁用/删除）", unit, vid)
                except Exception as e:
                    logger.warning("L3 停账号 td-exec %s 失败: %s", unit, e)
    except Exception as e:
        logger.warning("L3 意图调和失败: %s", e)

    return result


# ── 批 62c：SM 对账任务（批 79 起 shadow 行情对账已删） ────────────────────────
@app.task(name="src.scheduler.tasks.data_gap_reconcile",
          soft_time_limit=1800, time_limit=1980)
def data_gap_reconcile():
    """每周日 03:33 标的级缺口对账（批 109 · 设计 §7.1/§7.2 输出闭环；批 110 判据地基）。

    对账/维护性质、低频、**无游标** ⇒ 走 beat 独立
    条目（裁定 Q2：批 83b 的「收编进 sync_config」针对**拉取**任务——需要 provider/限速/游标
    配置；对账无这些，故与本决策无冲突）。
    结果落 `sync_gap`（新 `open` 触发**聚合**告警）；单 scope 异常不阻断其余（engine 内逐 scope
    收编，本任务只做入口）。

    **时限显式声明（批 110·D）**：消除「隐式继承全局 `task_soft_time_limit=300`」的**沉默态**
    （`app.py` 全局默认 300s，而 worker 未加 `--soft-time-limit` ⇒ 真生效）。初值
    `1800/1980`（与仓内重任务同制：`sync_all_symbols`/`backtest_run_task` = 3600/4200）。
    **校准机制**：触发＝首个实跑轮（2026-10-11）；归属＝批 110 步 8 集成观察——主会话读 journal
    实测单轮耗时，若 > 1800s 则**改此常量**并重跑门。
    超时语义（契约，见 `engine._reconcile_symbols`）：软限**直抛**（per-symbol `except` 不吞）
    ⇒ **中止整轮**（失去 per-symbol 隔离）＝「整轮放弃、幂等、下轮续」。

    批 171e（DEF-13）：入口罩 `SyncLock("reconcile:symbols")`——防 beat 重叠/手动+beat
    并发双跑（sync_gap 行读写竞态+重复重拉）。未获 ⇒ skipped 平铺体（与 sync() 同词；
    消费方零命中已核）。锁键与 sync_id/provider 键无碰撞；`__enter__` 自动心跳
    （TTL 60s vs 慢轮 2093s）。
    """
    from src.data_sync.engine import _reconcile_symbols
    from src.data_sync.sync_lock import SyncLock
    with SyncLock("reconcile:symbols") as rlock:
        if not rlock.acquired:
            return {"status": "skipped", "reason": "上次对账仍在运行"}
        return {"reconcile": _reconcile_symbols()}


@app.task(name="src.scheduler.tasks.bar_retention_sweep",
          bind=True, soft_time_limit=3600, time_limit=4200)   # 批 158：显式时限（批 110 清单同登记）
def bar_retention_sweep(self):
    """bar 表滚动保留清道夫（批 158）——日轮 04:37 低峰（app.py beat）。

    规则（方案批158，2026-10-31 修订）：
    - 逐 sync_config 行：retention_days 非 NULL ⇒ 按该行 provider 精确裁其共写 bar 表
      （DELETE WHERE source=<provider> AND ts < now() - N days）。
    - NULL 的语义=该档自己的行不裁（共写表内按 source 隔离，互不可见——无表级否决层，
      旧 veto 设计 2026-10-31 删除：它锁死共写表且保护的误裁在 source 匹配下不可能发生）。
    - 分批 DELETE（ctid 子查询 5 万/批+逐批 commit——D18 写路径规范）；单档单轮上限
      500 万行（防长事务锁表），超限本轮止（下轮续）。
    - 落 sync_log：sync_id='bar_retention_sweep'，status='pruned'（新词，删除量在 error
      字段注记——不复用 rows_saved 入库语义）。
    - 每轮实时读配置（窗口收紧即清：Web 改小后下轮/手动触发即刻按新窗多删）。
    """
    from src.data_platform.db import get_conn

    _BATCH = 50_000
    _CAP = 5_000_000
    _log_lines: list[str] = []

    def _note(msg):
        _log_lines.append(msg)
        logger.info("bar_retention_sweep: %s", msg)

    with get_conn() as conn:
        # NULL 档的自然语义=「自己的行不裁」——DELETE 谓词按 source 精确匹配（批 158 设计），
        # 共写表内各档互不可见，无需（也不应有）表级否决层：2026-10-31 复盘，veto 层保护的
        # 「NULL 档数据被误裁」在 source 匹配下物理不可能发生，属过度保守双保险——
        # 它的副作用（bar_1min 被 astock_minute 的 NULL 锁死=结构性永不裁）比假想风险更有害。
        rows = conn.execute(
            "SELECT s.id, s.pg_table, s.provider, s.retention_days FROM sync_config s "
            "WHERE s.retention_days IS NOT NULL AND s.pg_table LIKE 'bar_%' "
            "ORDER BY s.id").fetchall()
        by_table: dict[str, list] = {}
        for r in rows:
            by_table.setdefault(r[1], []).append(r)
        import re as _re
        _TBL_OK = _re.compile(r"^bar_[0-9a-z_]+$")   # 盲审 P2：pg_table 是 DB 值直拼 SQL——白名单封死
        total_deleted = 0
        for tbl, entries in sorted(by_table.items()):
            if not _TBL_OK.match(tbl):
                _note(f"表 {tbl} 跳过（表名不符 bar_* 白名单）")
                continue
            # 盲审 P1-2：逐表容错——单表异常不炸整轮（pruned 日志照落，其余表继续）
            try:
                # V2 约束单源：同表共写按**最长保留期**（min cutoff）裁，保证任一 sid 窗口内不删。
                # retain_ceiling：组内任一 sid retention_ceiling=None（永不裁）→ 整组不裁（fail-safe）。
                from src.data_platform.sync_constraints import retain_ceiling
                valid_entries = [(s, t, p, d) for s, t, p, d in entries
                                 if isinstance(d, int) and d >= 1]
                invalid = [(s, d) for s, t, p, d in entries
                           if not (isinstance(d, int) and d >= 1)]
                for s, d in invalid:
                    _note(f"{s} 跳过（retention_days 非法：{d!r}）")
                group_cutoff = retain_ceiling([s for s, _, _, _ in valid_entries]) if valid_entries else None
                if group_cutoff is None:
                    _note(f"表 {tbl} 组内存在永不裁档或无可裁项，整组跳过")
                    continue
                import datetime as _dt
                cutoff_date = _dt.datetime.strptime(group_cutoff, "%Y%m%d").date()
                for sid, _tbl, provider, days in valid_entries:
                    deleted = 0
                    while deleted < _CAP:
                        cur = conn.execute(
                            f"DELETE FROM {tbl} WHERE ctid IN ("
                            f"  SELECT ctid FROM {tbl} WHERE source=%s AND ts < %s "
                            f"  LIMIT {_BATCH} FOR UPDATE SKIP LOCKED)", (provider, cutoff_date))
                        n = cur.rowcount if cur.rowcount is not None else 0
                        conn.commit()
                        if n == 0:
                            break
                        deleted += n
                        if deleted >= _CAP:
                            _note(f"{sid} 达单轮上限 {_CAP}（剩余下轮续）")
                            break
                    if deleted:
                        total_deleted += deleted
                        _note(f"{sid}({tbl},source={provider}) 裁 {deleted} 行（<{group_cutoff} 最长保留期）")
            except Exception as _tbl_e:
                conn.rollback()
                _note(f"表 {tbl} 异常跳过：{str(_tbl_e)[:120]}")
        # 落 sync_log（status=pruned；删除量注记进 error 字段——语义独立于 rows_saved）
        conn.execute(
            "INSERT INTO sync_log (sync_id, mode, start_date, end_date, rows_pulled, rows_saved, "
            "duration_ms, status, error, ts) VALUES (%s,%s,NULL,NULL,0,0,%s,%s,%s,now())",
            ("bar_retention_sweep", "sweep", 0, "pruned",
             "; ".join(_log_lines)[:500] or "无可裁项"))
        conn.commit()
    # 批183：大批删除后索引不自动缩——只记日志（删除量已进 sync_log note），季度人工
    # 评审时核对；不告警（低频索引本就 0 扫描，告警=噪音；D18 §2.6）。
    if total_deleted >= 100_000:
        logger.info("bar_retention_sweep: 本轮删除 %d 行，相关索引可能膨胀（季度评审核对）",
                    total_deleted)
    return {"status": "pruned", "deleted": total_deleted, "notes": _log_lines[:20]}


@app.task(name="src.scheduler.tasks.backup_db",
          bind=True, soft_time_limit=1800, time_limit=2100)   # 批 159/批 110：软限=killpg+清残件唯一窗（余量 300s）
def backup_db(self):
    """PG 定时备份（批 159 收编 celery，原 cron backup-db.sh 退役）。

    四道防线（方案 v2 §2.1，双盲审 A/B 处置）：
    1. 双 rc 校验：Popen 显式双进程（pg_dump.stdout→gzip.stdin），两个 returncode 都查——
       单 shell 管道 rc=末命令，pg_dump 中途死会被 gzip rc=0 掩成成功（cron 版靠 pipefail，A/B 同撞 P0）。
    2. 残件防线：写 $FILE.tmp，双 rc 全 0 才 os.replace 转正；retention 只认正式名；
       失败/软限路径 killpg（start_new_session 进程组）+rm partial；入口先清历史孤儿 tmp。
    3. 流式写盘：gzip stdout 直写文件句柄，禁 capture_output（原始 ~10G 会顶爆 cgroup
       MemoryMax=1600M 连杀整池——A-P1）。
    4. 空间预检：目标盘可用 < max(2×上份 dump 大小, 1G) ⇒ abort+critical 告警（B-P1）。

    保留：KEEP_COUNT=3 份（2026-10-31 用户裁定），文件名时间戳降序删旧（首轮把存量 ~6 份裁到 3）。
    失败告警：notify("critical","system",code="backup.failed")——PG 停时 dispatch 外推不依赖被备份库。
    """
    import os
    import signal as _signal
    import subprocess as _sp
    from datetime import datetime as _dtm
    from pathlib import Path as _Path

    from celery.exceptions import SoftTimeLimitExceeded   # 步4盲审 P0：except 引用而未导入=NameError 陷阱（防线2失败路径全死码）
    from src.alert_notify.notify import notify
    import time as _time   # 水位自检与孤儿 tmp 护栏共用（步4盲审）

    BACKUP_DIR = _Path(os.environ.get("QUANT_BACKUP_DIR", "/home/quant/backups"))   # env 注入=测试面
    DB_NAME, DB_USER = "quant", "quant"
    KEEP_COUNT = 3
    _GLOB = f"{DB_NAME}_*.sql.gz"

    def _fail(msg: str, partial: _Path | None = None) -> dict:
        if partial is not None:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
        notify("critical", "system", "数据库备份失败",
               f"{msg}（partial 已清理）", code="backup.failed")
        logger.error("backup_db: %s", msg)
        return {"status": "failed", "error": msg}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    # 步4盲审 A/B 同源（expires 静默丢弃观测面）：自检水位——上份成功备份 mtime>26h 即告警。
    # 覆盖两类静默：beat 消息过期未拾起 / 队列被长任务占满挤掉。本轮成功则自然重置水位。
    try:
        _done = sorted(BACKUP_DIR.glob(_GLOB))
        if _done and _time.time() - _done[-1].stat().st_mtime > 26 * 3600:
            notify("warn", "system", "数据库备份水位异常",
                   f"最新成功备份 {_done[-1].name} 已超 26h（可能被队列占用/过期静默丢弃）",
                   code="backup.stale")
    except Exception:
        pass

    # 防线 2 前半：入口清历史孤儿 tmp（hard-kill 遗留）。步4盲审 P1：mtime>4200s（2×hard limit）
    # 护栏——双跑窗口内并发实例的活 tmp（正在写）不可能超过 hard 2100s，不误删。
    for orphan in BACKUP_DIR.glob(f"{DB_NAME}_*.tmp"):
        try:
            if _time.time() - orphan.stat().st_mtime < 4200:
                continue   # 可能是并发活实例的 tmp——跳过
            orphan.unlink()
            logger.warning("backup_db: 清孤儿 tmp %s", orphan)
        except OSError:
            pass

    # 防线 4：空间预检（os.statvfs 纯 Python——无子进程依赖，比 df 解析稳）
    prev = sorted(BACKUP_DIR.glob(_GLOB), reverse=True)
    need = max((prev[0].stat().st_size * 2 if prev else 0), 1 << 30)
    try:
        _sv = os.statvfs(BACKUP_DIR)
        avail = _sv.f_bavail * _sv.f_frsize
    except OSError:
        avail = 1 << 40   # statvfs 失败放行（fail-open：备份价值高于误拦）
    if avail < need:
        return _fail(f"空间预检不过：可用 {avail >> 30}G < 需 {need >> 30}G")

    ts = _dtm.now().strftime("%Y%m%d_%H%M%S")
    final_path = BACKUP_DIR / f"{DB_NAME}_{ts}.sql.gz"
    tmp_path = BACKUP_DIR / f"{DB_NAME}_{ts}.tmp"

    # 防线 1+3：双 Popen 流式管道。步4盲审 P1：read/wait 段并入 try——软限可在任意边界抛
    # （管道挂死时 stderr.read 阻塞恰是最可能撞软限处），统一走 finally 清理路。
    gz_fh = None
    dump_p = gz_p = None
    try:
        gz_fh = open(tmp_path, "wb")   # 步4盲审 B-P1：open 一并入 try（权限类失败也走 _fail 告警）
        dump_p = _sp.Popen(["pg_dump", "-U", DB_USER, DB_NAME],
                           stdout=_sp.PIPE, stderr=_sp.PIPE, start_new_session=True)
        gz_p = _sp.Popen(["gzip"], stdin=dump_p.stdout, stdout=gz_fh,
                         stderr=_sp.PIPE, start_new_session=True)
        dump_p.stdout.close()   # 让 gzip 收到 EOF
        dump_err = dump_p.stderr.read().decode(errors="replace")
        gz_err = gz_p.stderr.read().decode(errors="replace")
        dump_rc = dump_p.wait()
        gz_rc = gz_p.wait()

        if dump_rc != 0 or gz_rc != 0:   # 防线 1：双 rc 任一非 0 即失败
            return _fail(f"rc dump={dump_rc} gzip={gz_rc}：{dump_err[:200] or gz_err[:200]}",
                         partial=tmp_path)
        os.replace(tmp_path, final_path)   # 防线 2：原子转正
    except SoftTimeLimitExceeded:
        return _fail("软时限触发", partial=tmp_path)
    except Exception as e:
        return _fail(f"备份异常: {type(e).__name__}:{e}", partial=tmp_path)
    finally:
        # 步4盲审 P0+P1：统一清理路——软限/异常时杀进程组（防孤儿续写）+关句柄。
        # 正常路径进程已退，killpg 对已死组是 no-op。
        if gz_fh is not None:
            gz_fh.close()
        for p in (gz_p, dump_p):
            if p is not None and p.poll() is None:
                try:
                    os.killpg(os.getpgid(p.pid), _signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass

    try:
        size = final_path.stat().st_size   # 步4盲审 B-P2：stat 失败不掩成功（文件已转正）
    except OSError:
        size = -1
    removed = []
    for old in sorted(BACKUP_DIR.glob(_GLOB), reverse=True)[KEEP_COUNT:]:
        try:
            old.unlink()   # 步4盲审 P2：retention 失败不推翻备份成功（半删态下轮幂等收敛）
            removed.append(old.name)
        except OSError as _oe:
            logger.warning("backup_db: 旧份删除失败 %s: %s", old.name, _oe)
    logger.info("backup_db: 完成 %s (%d bytes)，保留 %d 份，清理 %s",
                final_path.name, size, KEEP_COUNT, removed or "无")
    return {"status": "success", "file": final_path.name, "size": size,
            "kept": KEEP_COUNT, "removed": removed}


def _cache_rows(factor: str, trade_date, pairs) -> list[tuple]:
    """批176：因子缓存行（category, ts_code, vt_symbol, factor, trade_date, value）。

    `pairs` = [(vt_symbol, value)]，来自 bar_1d（已是 vt）。ts_code 为过渡期双写（旧读者 + 旧主键
    仍引用），contract 批删列后只剩 vt。纯函数便于单测（不碰 DB）。
    """
    from ..data_platform.schema import to_ts_code
    return [("stock", to_ts_code(sym), sym, factor, trade_date, val) for sym, val in pairs]


@app.task(name="src.scheduler.tasks.screen_factor_compute",
          soft_time_limit=1800, time_limit=2100)
def screen_factor_compute():
    """批 164a：标的筛选预计算因子——盘后调度（15:05 后 T-1 日全量算）。

    幂等（任务文件 v2 验收）：目标 trade_date 已有该 factor 行则跳过（不重算）。
    期 1 因子：momentum_20 = close / mean(close,20) - 1（A股 stock 品类；bar_1d 域）。
    miss 语义：筛选端点只读缓存——miss 行不阻塞筛选（该因子条件跳过+提示）。
    """
    from ..data_platform.db import get_conn
    FACTORS = [("momentum_5", 5, "mom"), ("momentum_20", 20, "mom"),
               ("momentum_60", 60, "mom"), ("momentum_120", 120, "mom"),
               ("momentum_250", 250, "mom"), ("price_vs_ma250", 250, "dev")]
    results = {}
    with get_conn() as conn:
        # 日界按上海时区（bar_1d.ts 存 UTC，上海零点=前一日 16:00 UTC——评审 P1 偏一天）
        cur = conn.execute(
            "SELECT COALESCE(max((ts AT TIME ZONE 'Asia/Shanghai')::date), '1970-01-01') "
            "FROM bar_1d WHERE freq='1D'")
        t1 = cur.fetchone()[0]
        # 当日标的数（幂等判据用——残缺缓存可自愈，评审 P1：count>0 会把半截数据永久标 skipped）
        cur = conn.execute(
            "SELECT count(DISTINCT symbol) FROM bar_1d WHERE freq='1D' "
            "AND (ts AT TIME ZONE 'Asia/Shanghai')::date = %s", (t1,))
        expect_n = cur.fetchone()[0] or 0
        for factor, win_n, kind in FACTORS:
            cur = conn.execute(
                "SELECT count(*) FROM screen_factor_cache WHERE factor=%s AND trade_date=%s", (factor, t1))
            have_n = cur.fetchone()[0]
            if expect_n and have_n >= int(expect_n * 0.9):   # ≥90% 视为完整；残缺则重算
                results[factor] = "skipped"
                continue
            if have_n:
                conn.execute("DELETE FROM screen_factor_cache WHERE factor=%s AND trade_date=%s",
                             (factor, t1))
            dev_expr = "(last_close / NULLIF(ma, 0) - 1) * 100" if kind == "dev" else \
                      "last_close / NULLIF(ma, 0) - 1"
            # 复权：close*adj_factor / 最新 adj_factor（除权日不产生假动量——评审 P1）
            cur = conn.execute("""
                WITH last_day AS (
                    SELECT symbol, close, COALESCE(adj_factor, 1) AS af, ts FROM bar_1d
                    WHERE freq='1D' AND (ts AT TIME ZONE 'Asia/Shanghai')::date = %s
                ), win AS (
                    SELECT ld.symbol, ld.close * ld.af AS last_close, ld.af,
                           (SELECT avg(t.ac) FROM (
                               SELECT b.close * COALESCE(b.adj_factor, 1) AS ac FROM bar_1d b
                               WHERE b.symbol = ld.symbol AND b.freq='1D' AND b.ts <= ld.ts
                               ORDER BY b.ts DESC LIMIT """ + str(win_n) + """
                            ) t) AS ma
                    FROM last_day ld
                )
                SELECT symbol,
                       """ + dev_expr + """
                FROM win WHERE ma IS NOT NULL AND last_close > 0
            """, (t1,))
            # 批176：缓存键落 vt（bar_1d.symbol 即 vt）；ts_code 双写供过渡期旧读者（contract 后删）
            rows = _cache_rows(factor, t1, cur.fetchall())
            if rows:
                cur.executemany(
                    "INSERT INTO screen_factor_cache "
                    "(category, ts_code, vt_symbol, factor, trade_date, value) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", rows)
            results[factor] = len(rows)
        conn.commit()
        cur = conn.execute("DELETE FROM screen_factor_cache WHERE trade_date < CURRENT_DATE - 90")
        gc_n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    logger.info("screen_factor_compute@%s: %s (gc=%s)", t1, results, gc_n)
    return {"status": "success", "trade_date": str(t1), "factors": results, "gc": gc_n}


@app.task(name="src.scheduler.tasks.data_pollution_scan",
          bind=True, soft_time_limit=300, time_limit=360)
def data_pollution_scan(self):
    """批 171j（DEF-14 检测半）：bar_1D 复权因子污染日扫（beat 16:50——16:30 波次后）。

    品类口径（v3 规格 §0，A 根因实锤）：stock NULL=真污染（attach 静默降级间歇形态
    ——11-03 实测 8/5565 vs 邻日 2500+）；fund/cb NULL=预期（因子在 fund_adj 接口/
    转债无因子语义）；binance 源 100% NULL=预期。检测只对 stock 递变告警。

    **递变阈值**（B-P1-2）：info 起步恒记计数；warn 仅当 stock NULL 较前日**递增**
    （Valkey 前日键）——attach 正常日无新增 NULL 不响；递增=attach 降级新信号。
    递减/持平不告（慢扫修数正常下降）。

    SM join 盲区（A-P2-2）：LEFT JOIN+unknown 单独计数（近 3 日实测 3 行无 SM 匹配）。
    日切片锚 AT TIME ZONE 'Asia/Shanghai'（A-P2-3，171d-C 纪律）。
    """
    from datetime import date, timedelta

    from src.data_sync.sync_lock import SyncLock

    today = date.today()
    lo = today - timedelta(days=3)
    with SyncLock("scan:pollution") as plock:
        if not plock.acquired:
            return {"status": "skipped", "reason": "上次扫描仍在运行"}
        try:
            with get_conn() as conn:
                rows = conn.execute("""
                    SELECT COALESCE(sm.category, 'unknown') AS cat,
                           count(*) FILTER (WHERE b.adj_factor IS NULL) AS nulls,
                           count(*) AS total
                    FROM bar_1d b
                    LEFT JOIN security_master sm ON sm.vt_symbol = b.symbol
                    WHERE b.source = 'tushare'
                      AND (b.ts AT TIME ZONE 'Asia/Shanghai')::date >= %s
                    GROUP BY 1
                """, (lo,)).fetchall()
        except Exception as e:
            logger.warning("污染检测 SQL 失败: %s", e)
            return {"status": "error", "error": str(e)[:100]}

    counts = {r[0]: (r[1], r[2]) for r in rows}
    stock_null = counts.get("stock", (0, 0))[0]
    fund_null = counts.get("listed_fund", (0, 0))[0]
    cb_null = counts.get("convertible", (0, 0))[0]
    unknown_null = counts.get("unknown", (0, 0))[0]

    # 递变判定：前日键存 stock_null——递增才 warn（写入治本上线前 attach 降级日是
    # 间歇信号非常态；恒告会与告警噪音治理方向冲突）
    warned = False
    prev = None
    try:
        r = business_redis(socket_timeout=3, decode_responses=True)
        prev_raw = r.get("scan:pollution:prev_stock_null")
        prev = int(prev_raw) if prev_raw else None
        r.set("scan:pollution:prev_stock_null", stock_null, ex=7 * 86400)
    except Exception as e:
        logger.warning("污染检测前日键读写失败（递变判定退化为仅记录）: %s", e)

    if prev is not None and stock_null > prev:
        warned = True
        from src.alert_notify import notify
        notify("warn", "data", "复权因子污染扩大",
               f"stock NULL 因子 {prev} → {stock_null}（近 3 日窗，attach 可能静默降级——"
               f"查 journal 当日 adj_factor 接口形态；慢扫可修数：POST /api/sync/adj-factor-backfill）",
               code="data.pollution")
    elif stock_null > 0:
        logger.info("污染检测：stock_null=%d（前日=%s，未递增不告警）", stock_null, prev)

    return {"status": "ok", "stock_null": stock_null, "fund_null": fund_null,
            "cb_null": cb_null, "unknown_null": unknown_null,
            "prev_stock_null": prev, "warned": warned}


@app.task(name="src.scheduler.tasks.strategy_schedule_scan", bind=True, max_retries=0)
def strategy_schedule_scan(self):
    """批203：扫描 strategy_schedule 的 cron 声明，命中时写 sched:event:{tid}。

    Celery beat 只提供每分钟扫描节奏；精确 cron 匹配由 croniter 在任务内做
    （tz 来自配置行）。worker 的 schedule-poll 钩子 GETDEL 消费并在主循环执行回调。
    """
    from datetime import datetime, timedelta
    from croniter import croniter
    from src.data_platform.db import get_conn
    from src.quant_common.redis_client import business_redis
    fired = []
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id, strategy_id, tid, cron, tz, callback, last_fire "
                "FROM strategy_schedule WHERE enabled=true").fetchall()
    except Exception as e:  # noqa: BLE001
        logger.warning("strategy_schedule_scan 读配置失败: %s", e)
        return {"fired": [], "error": str(e)}
    for sid, strategy_id, tid, cron_expr, tz_name, callback, last_fire in rows:
        if not tid or not cron_expr:
            continue
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo(tz_name or "Asia/Shanghai"))
            # croniter.get_prev 返回严格早于 base 的点：以 now 为 base 取上一触发点，
            # 命中窗口 = now - prev < 扫描间隔（2 分钟容错）。
            itr = croniter(cron_expr, now)
            prev = itr.get_prev(datetime)
            if 0 <= (now - prev).total_seconds() < 120:
                if last_fire is not None:
                    _lf = last_fire.astimezone(prev.tzinfo) if last_fire.tzinfo else last_fire.replace(tzinfo=prev.tzinfo)
                    if abs((prev - _lf).total_seconds()) < 1:   # 精确去重（同一触发点）
                        continue
                r = business_redis(socket_timeout=2, socket_connect_timeout=2)
                r.set(f"sched:event:{tid}", json.dumps({
                    "id": sid, "strategy_id": strategy_id, "tid": tid,
                    "callback": callback, "cron": cron_expr, "ts": prev.isoformat(),
                }), ex=600)
                with get_conn() as conn:
                    conn.execute("UPDATE strategy_schedule SET last_fire=%s WHERE id=%s",
                                 (prev, sid)); conn.commit()
                fired.append(tid)
        except Exception as e:  # noqa: BLE001
            logger.warning("strategy_schedule_scan 行 %s 跳过: %s", sid, e)
    return {"fired": fired, "n": len(fired)}


# --- floor 改小触发的历史回补（方案 §4.3；用户裁定：改小即回补、按真实缺口、复用整批引擎）---
# 不做"影响评估+用户确认"——改小 floor 本身就是"我要这段数据"的授权。
# 真源由 engine.daily_batch 逐日 upsert 决定（已有值覆盖成相同值、缺的补上），
# 段边界由 max_span_days(366) 夹断，下一段由 engine 的 next_from 驱动，限频走 rate_limit_context。
def _floor_reconcile_sids() -> list[str]:
    """受 floor 影响且支持 backfill 的 sid（freq 映射非 None + supports_backfill，单源动态读）。"""
    from src.data_platform.integrity_freq_map import SYNC_ID_TO_FREQ
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM sync_config WHERE enabled AND supports_backfill ORDER BY id").fetchall()
    sids = [r[0] for r in rows if SYNC_ID_TO_FREQ.get(r[0])]
    return sids


@app.task(name="src.scheduler.tasks.floor_reconcile_step",
          bind=True, soft_time_limit=3600, time_limit=4200)
def floor_reconcile_step(self, sid: str, from_ymd: str, sid_index: int = 0,
                         origin_floor: str | None = None, skip_sids: str = ""):
    """一段（≤max_span_days）**按真实缺口**回补；完成后排下一段/下一个 sid——**全链串行**。

    真实缺口 = 真源日历(trade_cal) − 本地已有日期(`_local_dates`)，**不按 old~new 时间差**
    （用户裁定：改大再改小范围不确定）。只补缺失段，已有数据的日子白拉直接省掉。
    """
    from src.data_sync.engine import (sync, _local_dates, _trade_dates_in_range)
    from datetime import date
    sids = _floor_reconcile_sids()
    if not sids or sid not in sids:
        return {"status": "skipped", "reason": "无受 floor 影响的同步项"}
    today = date.today().strftime("%Y%m%d")
    # 真源现算缺失段（零 API；重活在 Celery 后台，不进 HTTP）
    from src.data_sync.engine import _PER_SYMBOL_META
    table = _PER_SYMBOL_META.get(sid, (None, "bar_1D"))[1]
    expected = _trade_dates_in_range(from_ymd, today) or []
    have = _local_dates(table, "to_char(ts AT TIME ZONE 'Asia/Shanghai', 'YYYYMMDD')") or set()
    missing = sorted(d for d in expected if d not in have and d >= from_ymd)
    if not missing:
        return _floor_next_sid(sids, sid, sid_index, origin_floor, today, floor_reconcile_step,
                               prior={"status": "no_gap", "sid": sid})
    # 第一段缺口（本轮只补一段，段大小由 max_span_days 在 sync 内再夹）
    seg_start, seg_end = missing[0], missing[0]
    for d in missing[1:]:
        from datetime import datetime, timedelta
        if (datetime.strptime(d, "%Y%m%d") - datetime.strptime(seg_end, "%Y%m%d")).days > 5:
            break  # 连续段边界（>5自然日断档视为新段；节假日最多连休5天）
        seg_end = d
    try:
        result = sync(sid, backfill_from=seg_start, backfill_until=seg_end)
    except Exception as e:  # noqa: BLE001 — 单段失败留痕，不阻断后续 sid
        logger.exception("floor 回补 %s 段 %s~%s 失败", sid, seg_start, seg_end)
        return {"status": "error", "sid": sid, "error": f"{type(e).__name__}: {str(e)[:120]}"}
    if result.get("status") == "error":
        return {"status": "error", "sid": sid, "error": result.get("error")}
    if result.get("status") == "skipped":
        # 撞锁/禁用等 skip ⇒ 重排本段（不丢链）；最多重试 20 次防死循环
        retries = int(skip_sids or 0) + 1
        if retries <= 20:
            floor_reconcile_step.delay(sid, from_ymd, sid_index, origin_floor, str(retries))
            return {"status": "retry", "sid": sid, "attempt": retries,
                    "reason": result.get("reason")}
        return {"status": "error", "sid": sid, "error": "连续 skip 20 次，放弃"}
    # 本段完成 ⇒ 下一段（同 sid，从 seg_end+1 续）；剩余 missing 为空 ⇒ 下一个 sid
    next_from = (datetime.strptime(seg_end, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
    remain = [d for d in missing if d > seg_end]
    if remain:
        floor_reconcile_step.delay(sid, seg_start, sid_index, origin_floor, skip_sids)
        return {"status": "continued", "sid": sid, "next_from": next_from,
                "remaining_segments_days": len(remain)}
    return _floor_next_sid(sids, sid, sid_index, origin_floor, today, floor_reconcile_step,
                           prior={"status": "done", "sid": sid,
                                  "pulled": result.get("rows_pulled", 0),
                                  "saved": result.get("rows_saved", 0)})


def _floor_next_sid(sids, sid, sid_index, origin_floor, today, task, prior):
    """当前 sid 无剩余段 ⇒ 排下一个 sid（串行，全链一个任务跑完再排下个）。"""
    next_i = sid_index + 1
    if next_i < len(sids):
        origin = origin_floor or today
        task.delay(sids[next_i], origin, next_i, origin)
        return {**prior, "next_sid": sids[next_i]}
    return prior


@app.task(name="src.scheduler.tasks.floor_reconcile_discard", bind=True)
def floor_reconcile_discard(self, new_floor_iso: str):
    """floor 改大：地板前的 open 缺口行转 policy_discard 终态（避免永远显示假缺口）。"""
    from src.data_sync.engine import mark_floor_discard
    n = mark_floor_discard(new_floor_iso)
    return {"status": "success", "discarded": n}


@app.task(name="src.scheduler.tasks.repair_sync_task", bind=True,
          soft_time_limit=7800, time_limit=8400)
def repair_sync_task(self, sid: str, action: str, scope: str, target: dict,
                     origin: str, gen: int, *, confirm_token: str | None = None):
    """统一同步/回补执行任务（V2 §4 M2）——唯一执行面。

    V2 breaking 契约：入参 action∈{sync,backfill,rebuild,auto-repair}×scope。
    auto-repair（V2-7 解耦）：不读快照、不做策略判断——symbols_for_sid(sid,freq) 取
    全标的，逐个 sync_symbol(auto) 实时判缺回补；无 awaiting_input/confirm_token。
    进度写 sync:job:{job_id}（单一源）；checkpoint 绑 job_id+gen（代次围栏）；
    终态单调（can_transition）；协作式取消在标的边界检查。
    """
    import json
    from src.data_sync.engine import sync, sync_all, sync_symbol, backfill_symbol
    from src.data_sync.sync_lock import SyncLock
    from src.data_platform.integrity_freq_map import freq_of
    from src.data_platform.integrity import sync_floor
    from src.task_manager import complete_task, create_task, update_heartbeat
    from src.data_platform.job_lifecycle import (
        RUNNING, CANCELLED, checkpoint_key_v2, fence_ok, can_transition,
        live_lock_key, job_key, latest_key, now_iso)

    task_id = self.request.id
    if origin == "manual":
        create_task(task_id, f"同步 {sid}", "sync", "manual", "system",
                    {"sid": sid, "action": action, "scope": scope, "gen": gen})
    r = business_redis(socket_timeout=2, socket_connect_timeout=2)
    key = f"sync:job:{task_id}"
    ck_key = checkpoint_key_v2(task_id, gen)   # V2：绑 job_id+代次（老 sid 键不再续跑）

    def _progress(**fields):
        # redis hset 拒 None 值（DataError）。所有调用点统一在此过滤 None 字段——
        # 根治"dict.get(k,default) 在键存在但值 None 时返回 None"的污染（supply 类
        # sync() 的 expected_days/actual_days=None 实测触发，批 V2-6 后）。
        fields = {k: v for k, v in fields.items() if v is not None}
        # 终态单调：已落终态（含 cancel 写的 cancelled）不得被后续进度覆盖。
        cur = r.hget(key, "status")
        cur = cur.decode() if isinstance(cur, bytes) else cur
        new = fields.get("status")
        if cur and new and not can_transition(cur, new):
            return
        r.hset(key, mapping={**fields, "ts": _dt_now_iso()})
        r.expire(key, 9000)
        update_heartbeat(task_id, {"step": fields.get("done", 0),
                                   "total": fields.get("total", 0)})

    def _dt_now_iso():
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()

    def _cancelled():
        v = r.hget(key, "cancel_requested")
        return bool(v and int(v) == 1)

    class _Cancelled(Exception):
        pass

    def _check_cancel():
        if _cancelled():
            raise _Cancelled()

    with SyncLock(f"job:{task_id}") as _live:  # 作业存活探针 key=sync:lock:job:{job_id}
        # with 保证退出释放（异常/提前 return 都释放），供进度与重入判活
        # 排队期间已被取消 → 直接落终态 cancelled，不转 running、不做任何工作
        if _cancelled():
            _progress(status=CANCELLED, sid=sid, note="排队中取消", reason="排队中取消")
            complete_task(task_id, "cancelled", "排队中取消")
            return {"status": CANCELLED, "reason": "排队中取消"}
        # 进度初值：worker 真正领取后才转 running（M0 入队只写 queued）
        _progress(status=RUNNING, sid=sid, action=action, scope=scope,
                  checkpoint_generation=gen, done=0, total=0, pct=0, current="",
                  strategy="", reason="")   # 不写 cancel_requested——避免覆盖提交后提前 cancel 的 1

        # checkpoint 续跑：本 job_id+gen 键，且仅同 scope/target 才续（代次围栏）。
        # ck 里存 gen，旧代次（重投递/worker 重启后的旧 gen）直接丢弃。
        ck = r.hgetall(ck_key)
        resume_from = None
        if ck:
            ck_gen = ck.get(b"gen", ck.get("gen", 0))
            ck_gen = int(ck_gen.decode() if isinstance(ck_gen, bytes) else ck_gen or 0)
            if fence_ok(gen, ck_gen):
                ck_scope = ck.get(b"scope", ck.get("scope", ""))
                ck_scope = ck_scope.decode() if isinstance(ck_scope, bytes) else ck_scope
                ck_target = ck.get(b"target", ck.get("target", ""))
                ck_target = ck_target.decode() if isinstance(ck_target, bytes) else ck_target
                if ck_scope == scope and ck_target == json.dumps(target, sort_keys=True, ensure_ascii=False):
                    last = ck.get(b"last_done", ck.get("last_done", ""))
                    resume_from = last.decode() if isinstance(last, bytes) else last

        if action == "auto-repair":
            # V2-7 解耦：回补不读快照、不做策略判断——对目标数据集全部标的逐个回补。
            # V2-10：逐标的直接 backfill_symbol 全区间（1 次 API/标的；地板夹断+幂等覆盖）。
            # 独立 for 循环、绕过 strategy dispatch（审 A P1：strategy 已无来源，
            # 若只换 symbols 源仍走 dispatch 必误入 else 批量、根本不逐标的）。
            freq = freq_of(sid)
            if not freq:
                # 能力门后端兜底：非完整性数据集不纳入缺口计算，直接 success。
                _progress(status="success", reason="该类别不纳入完整性缺口计算",
                          done=0, total=0, pct=100)
                complete_task(task_id, "completed")
                return {"status": "success", "reason": "skip freq"}
            from src.data_platform.integrity_snapshot import symbols_for_sid
            symbols = symbols_for_sid(sid, freq)   # SM 全标的（替代 plan.affected_symbols）
            done = 0
            total = len(symbols)
            rows_pulled_total = 0   # 逐标的累计——终态进度如实回显（P3：旧代码终态写0清零）
            rows_saved_total = 0
            _today = date.today().strftime("%Y%m%d")
            skip_until = resume_from if (resume_from and resume_from in symbols) else None
            try:
                for sym in symbols:
                    if skip_until and sym != skip_until:
                        continue
                    if skip_until and sym == skip_until:
                        skip_until = None  # 从断点标的开始补
                    if _cancelled():
                        _progress(status=CANCELLED, note="用户取消", done=done, total=total,
                                  pct=round(done / total * 100, 1) if total else 0)
                        complete_task(task_id, "cancelled", "用户取消")
                        return {"status": CANCELLED, "reason": "用户取消"}
                    # 全量回补：逐标的直接 backfill 全区间（1 次 API/标的）——不再走
                    # sync_symbol(auto) 逐缺口段路径（老基金上百段缺口 × API → 全量
                    # 跑不完且会 stuck；_find_gaps 还会带出地板前缺口）。backfill_symbol
                    # 内 _window_floors 夹断 start 到地板、save_bars_overwrite 幂等覆盖。
                    res = backfill_symbol(sid, sym, "19900101", _today)
                    done += 1
                    rows_pulled_total += res.get("pulled", 0) or 0
                    rows_saved_total += res.get("saved", 0) or 0
                    _progress(status="running", done=done, total=total, current=sym,
                              pct=round(done / total * 100, 1) if total else 0,
                              rows_pulled=res.get("pulled", 0), rows_saved=res.get("saved", 0))
                    r.hset(ck_key, mapping={"job_id": task_id, "gen": gen, "last_done": sym,
                                            "scope": scope,
                                            "target": json.dumps(target, sort_keys=True, ensure_ascii=False),
                                            "ts": _dt_now_iso()})
                    r.expire(ck_key, 9000)
                r.delete(ck_key)   # 成功终态删 ck（代次续跑仅用于同 job 重投递）
                # V2-8：回补成功后刷新该 sid 快照。单独 try/except、绝不 re-raise——
                # 外层 3134 的 except 会把 re-raise 翻成 failed，违背「失败不阻断回补」。
                # 锁留调用方（层1 禁 import 层3 SyncLock）；抢不到=用户并发扫描→跳过本次刷新。
                try:
                    with SyncLock(f"integrity:scan:{freq}:{sid}") as _snap_lock:
                        if _snap_lock.acquired:
                            from src.data_platform.integrity_snapshot import compute_and_store_snapshot
                            snap = compute_and_store_snapshot(freq, sid)
                            if snap.get("status") != "success":
                                logger.warning("回补后快照刷新返回非成功: %s", snap)
                                _progress(note=f"快照刷新未成功：{snap.get('status')}")
                        else:
                            logger.info("回补后快照刷新跳过：扫描锁被占用")
                except Exception as e:  # noqa: BLE001 — 刷新失败只留痕，绝不阻断回补成功
                    logger.warning("回补后快照刷新失败（不阻断回补）: %s", e)
                    _progress(note="快照刷新失败（不阻断回补）")
                final = {"status": "success", "done": done, "total": total,
                         "rows_pulled": rows_pulled_total, "rows_saved": rows_saved_total}
                _progress(status=final["status"], done=done, total=total, pct=100,
                          rows_pulled=rows_pulled_total, rows_saved=rows_saved_total)
                complete_task(task_id, "completed")
                return final
            except Exception as e:  # noqa: BLE001
                logger.exception("repair_sync_task auto-repair %s 失败", sid)
                _progress(status="error", error=f"{type(e).__name__}: {str(e)[:120]}")
                complete_task(task_id, "failed", str(e)[:200])
                raise

        # 以下 backfill/rebuild/sync 沿用原 dispatch（auto-repair 已在上方提前 return）
        strategy = None
        plan_from = None
        plan_reason = ""
        plan_note = ""
        if action == "rebuild":
            strategy = "全量"
        elif action == "backfill":
            strategy = "按日批量" if scope == "dataset" else "逐标的"
        else:  # sync
            strategy = "逐标的" if scope == "symbol" else "增量"
        _progress(strategy=strategy)  # 显式分支策略也要落进度

        try:
            # 逐标的清单来源：scope=symbol=target.symbol（auto-repair 已在上方独立循环处理）
            symbols = []
            if scope == "symbol":
                symbols = [target.get("symbol")]
            if strategy == "逐标的" or scope == "symbol":
                # 逐标的：互斥由 sync_symbol/backfill_symbol 内部的 symbol:{sid}:{code} 锁承担；
                # 不加外层 SyncLock(sid)——否则同 sid 多标的被串行化（双盲审 A-P1/I2）。
                done = 0
                total = len(symbols)
                rows_pulled_total = 0   # 逐标的累计——终态如实回显（与 auto-repair 分支同口径）
                rows_saved_total = 0
                skip_until = resume_from if (resume_from and resume_from in symbols) else None
                win = target.get("window") or {}
                for sym in symbols:
                    if skip_until and sym != skip_until:
                        continue
                    if skip_until and sym == skip_until:
                        skip_until = None  # 从断点标的开始补
                    if _cancelled():
                        _progress(status=CANCELLED, note="用户取消", done=done, total=total,
                                  pct=round(done / total * 100, 1) if total else 0)
                        complete_task(task_id, "cancelled", "用户取消")
                        return {"status": CANCELLED, "reason": "用户取消"}
                    # 单标的按窗口回补：sync_symbol(auto) 会忽略窗口，必须走 backfill_symbol。
                    if (action == "backfill" or (scope == "symbol" and win.get("from"))):
                        res = backfill_symbol(sid, sym, str(win.get("from") or plan_from or ""),
                                              str(win.get("to") or ""))
                    else:
                        res = sync_symbol(sid, sym, mode="auto")
                    done += 1
                    rows_pulled_total += res.get("pulled", 0) or 0
                    rows_saved_total += res.get("saved", 0) or 0
                    _progress(status="running", done=done, total=total, current=sym,
                              pct=round(done / total * 100, 1) if total else 0,
                              rows_pulled=rows_pulled_total, rows_saved=rows_saved_total)
                    r.hset(ck_key, mapping={"job_id": task_id, "gen": gen, "last_done": sym,
                                            "scope": scope, "target": json.dumps(target, sort_keys=True, ensure_ascii=False),
                                            "ts": _dt_now_iso()})
                    r.expire(ck_key, 9000)
                # 成功终态：删 ck（代次续跑仅用于同 job 重投递，不跨新任务）。
                r.delete(ck_key)
                final = {"status": "success", "done": done, "total": total,
                         "rows_pulled": rows_pulled_total, "rows_saved": rows_saved_total}
            elif strategy == "全量":
                _check_cancel()  # 全量启动前检查取消
                with SyncLock(sid) as lock:
                    if not lock.acquired:
                        _progress(status="skipped", reason="sid 锁被占用")
                        return {"status": "skipped", "reason": "锁被占用"}
                    result = sync_all(sid)
                final = {"status": result.get("status", "success"), **result}
            else:
                # 按日批量 / 增量：sync() 自持 sid 锁。
                # 约束判定不在 M2 重复——engine.sync() 的 _handler 逐标的走 _window_floors
                # 四源地板真源（含 policy_discard 登记），M0 submit 另过 check_retention 快反馈。
                # 双真源（M2 enforce_window + engine _window_floors）曾导致判定不一致，已收敛。
                frm = (target.get("window") or {}).get("from") if action == "backfill" else plan_from
                def _bulk_progress(i, t, c):
                    _check_cancel()  # 逐日协作取消
                    _progress(status="running", done=i, total=t, current=c,
                              pct=round(i / t * 100, 1) if t else 0)
                result = sync(sid, backfill_from=frm, progress_cb=_bulk_progress)
                final = {"status": result.get("status", "success"), **result}
            # 终态进度（字段全集兼容 notifyResult）
            # 注：supply 类 sync() 返回 expected_days/actual_days=None——由 _progress 内部统一过滤 None
            _progress(status=final["status"], done=final.get("done", final.get("total", 0)),
                      total=final.get("total", 0), pct=100,
                      strategy=strategy or "", reason=plan_reason or final.get("reason", ""),
                      note=plan_note or final.get("note", ""),
                      rows_pulled=final.get("rows_pulled", 0), rows_saved=final.get("rows_saved", 0),
                      expected_days=final.get("expected_days", 0), actual_days=final.get("actual_days", 0),
                      failed_dates_count=final.get("failed_dates_count", 0),
                      next_from=final.get("next_from", ""),
                      clamped=json.dumps(final["clamped"], ensure_ascii=False) if final.get("clamped") else "")
            complete_task(task_id, "completed" if final["status"] in ("success", "") else "failed")
            return final
        except _Cancelled:
            _progress(status=CANCELLED, note="用户取消")
            complete_task(task_id, "cancelled", "用户取消")
            return {"status": CANCELLED, "reason": "用户取消"}
        except Exception as e:  # noqa: BLE001
            logger.exception("repair_sync_task %s 失败", sid)
            _progress(status="error", error=f"{type(e).__name__}: {str(e)[:120]}")
            complete_task(task_id, "failed", str(e)[:200])
            raise

