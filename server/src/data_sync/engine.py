"""数据同步引擎 -- 通用增量/全量同步，按 sync_config.id 调度。

支持8种数据类型：astock_daily / astock_basic / astock_list /
cb_daily / cb_basic / listed_fund_daily / listed_fund_list / trade_cal

回补：sync(sync_id, backfill_from=YYYYMMDD) 回补历史缺口，不推进 last_sync_date 游标。
完整性：按日拉取的同步用 trade_cal 校验预期交易日 vs 实际成功日，缺口暴露在 sync_log。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, timedelta
from typing import Callable

import pandas as pd
import psycopg
from dotenv import load_dotenv

from src.data_platform.db import get_conn, get_conn_for_heavy_read
from src.data_platform.security_master import normalize_board, sm_inception
from src.data_platform.jsonb import jsonb

load_dotenv()

logger = logging.getLogger("data_sync")


# 统一规划 §3.1/§10.1：data_sync 启动时把 lazy read-repair 回调注册进层1端口
# （分层反转——db 读路径只调 registry，零上层 import）。延迟 import 避免模块级循环。
def _register_repair_hooks() -> None:
    try:
        from src.data_platform.repair_registry import register
        from src.data_sync.lazy_repair import on_bars_read, on_floor_changed
        register(on_bars_read=on_bars_read, on_floor_changed=on_floor_changed)
    except Exception as e:  # noqa: BLE001 — 注册失败不影响同步主功能
        logger.warning("lazy read-repair 注册失败: %s: %s", type(e).__name__, str(e)[:120])


_register_repair_hooks()

# 批 110·D：软时限异常的**窄捕获**用（per-symbol `except` 不吞它——见 `_reconcile_symbols`）。
# celery 缺席（纯数据层单测环境）⇒ `None` ⇒ 该分支恒不通（等价于「环境无软时限」）。
try:                                        # pragma: no cover - 环境相关
    from celery.exceptions import SoftTimeLimitExceeded as _CelerySoftTimeLimit
except Exception:                           # pragma: no cover - 环境相关
    _CelerySoftTimeLimit = None

_sync_log_table_created = False


def _provider_of(cfg: dict) -> str:
    """sync_config 行的 provider（批 83b 真路由唯一入口；缺省 tushare，与 0067 列默认一致）。"""
    return str((cfg or {}).get("provider") or "tushare")


def _get_pro(provider: str = "tushare"):
    """读 provider 对应数据源客户端（DB 优先，.env fallback；批 83b 从死钉 tushare 改读 provider）。

    非 bar 同步项（静态清单/日历/三档）的拉取函数在 tushare_adapter 内，按 P1-4 裁定
    **provider 恒 tushare**；此处读 provider 是让（a）限速/用量归属随配置走、
    （b）配置指向"半成品集成"时响亮失败而非静默按 tushare 拉数（防串源）。

    两种错误分域处理（批 83b 裁定，与 `_get_rate_ds`/`_get_kline_adapter` 三处口径一致）：
    - provider 已注册 adapter 但未注册 DataSource（半成品集成）→ `get_data_source` 抛
      `ProviderConfigError`，**直接穿透**（不吞、不回落——回落=把数据与用量记到 tushare 头上）。
    - provider 完全未知且未配库行（多为配置笔误）→ 维持盲审 A-P2/B-P2 fail-soft：
      告警 + 回落 tushare（"配置错 provider 不应打断同步"）。
    """
    from src.data_platform.data_source import FALLBACK_PROVIDER, fallback_data_source, get_data_source
    ds = get_data_source(provider)
    if ds is None:
        if provider != FALLBACK_PROVIDER:   # 兜底源自身无 DB 行=.env 合法路径，不该告警
            logger.warning("provider=%s 未注册 DataSource 且无 DB 配置行，回落兜底源 %s"
                           "（A-P2/B-P2 fail-soft）——存在串源风险，请核对 sync_config.provider",
                           provider, FALLBACK_PROVIDER)
        ds = fallback_data_source()
    ds.record_usage(provider=ds.provider, api_name="get_pro")
    return ds.get_client()


def _apply_exit_config(adapter):
    """批 102a：把该 adapter 的**出口配置**（代理 DSN / 端点覆盖）注入——**构造 adapter 时一次**。

    - 解析真源＝`data_platform/proxy.py`（`proxy_binding` + `proxy_config` 两表，迁移 0135）；
    - **禁进程级缓存**：每次构造都重新解析（写进程缓存会在测试打桩 DB 后污染后续用例）；
    - **只对 `supports_exit_config=True` 的 adapter 触库**：SDK 型（tushare/聚宽官方客户端不
      暴露 per-call 代理）不解析 ⇒ 既不让「无效配置」悄悄存在（写入侧已拒），
      也让 `test_engine_provider` 这类手搓 cfg 的单测**零 DB 耦合**；
    - **解析失败回落直连 + 响亮告警**（口径同本文件 `_routing_pilot_on`：配置表读不到＝
      回退现状路径）。出口代理是**增强**不是前置——一个可选配置的存储异常不该把同步任务
      整体打挂。**代价（明账）**：表缺/DB 抖动期代理不生效且直连可通时，表象与「正常直连」
      同形 ⇒ 靠本条 WARNING（journal 可查）+ `POST /api/proxies/{name}/probe` 实测兜底。
    """
    if not getattr(adapter, "supports_exit_config", False):
        return adapter
    from src.data_platform import proxy as proxy_store
    try:
        adapter.configure_exit(proxy=proxy_store.resolve_proxy(adapter.provider),
                               endpoint=proxy_store.resolve_endpoint(adapter.provider))
    except Exception as e:
        logger.warning("provider=%s 出口配置解析失败，本次回落直连（代理不生效）: %s: %s",
                       adapter.provider, type(e).__name__, e)
    return adapter


def _get_kline_adapter(cfg: dict):
    """K 线数据源 adapter（按 sync_config.provider 路由，24 号多数据源架构）。

    静态/日历/三档仍走 _get_pro（Tushare 专属）；K 线走 adapter（可插拔）。
    未知 provider 回退 tushare + 告警（盲审 A-P2/B-P2：配置错 provider 不应打断同步）。
    批 57 M2 试点（盲审 A/B 修后收窄）：system_config 键 routing_kline_pilot=on 时
    **仅日线数据面同步**（sync_id 以 _daily 结尾）走 resolve(supply) 选源；分钟/基准/复权
    因子路径保持原 cfg（kind 波及面+归一面混搭两因——A P1 b/c）。试点回退=键置 off；
    resolve 全程 try 包裹（表缺/DB 抖动回退 cfg provider——回退语义自洽）。
    已知占位：symbols=("600000.XSHG",) 单标的近似（exchanges 限定行不可判——正式化取真实标的集）。
    """
    from src.data_platform.adapters.base import get_adapter
    provider = cfg.get("provider") or "tushare"
    if _routing_pilot_on() and str(cfg.get("id", "")).endswith("_daily"):
        try:
            from src.data_platform import routing
            from src.quant_common.contract import DataRequest
            chain = routing.resolve(DataRequest(
                kind="bar_daily", symbols=("600000.XSHG",), temporality="historical",
                consumer_tag="sync", mode="supply"))
            for c in chain.candidates:             # supply 链无 local_pg（28 §7.1）——首选外部源
                if not c.is_local:
                    provider = c.adapter
                    break
            logger.info("M2 试点路由：%s supply 链首选 provider=%s（epoch=%s）",
                        cfg.get("id"), provider, chain.epoch)
        except Exception as e:
            logger.warning("M2 试点路由失败，回退 cfg provider=%s: %s", provider, e)
    try:
        return get_adapter(provider)
    except ValueError:
        logger.warning("未注册的数据源 provider=%s，回退 tushare", provider)
        return get_adapter("tushare")


def _get_supply_adapter(cfg: dict):
    """供给面 adapter（批 100：按 `sync_config.provider` 选，未知回退 tushare + 告警）。

    tier1/全量重建等「非 bar 族」写入面同步项经此拿 adapter，再 `adapter.fetch_supply(kind, sub_kind, ...)`
    ——原 9 个 `importlib.import_module("…tushare_adapter")` 硬编码即在此收编。独立入口便于测试替身。
    """
    from src.data_platform.adapters.base import get_adapter
    provider = _provider_of(cfg)
    try:
        adapter = get_adapter(provider)
    except ValueError:
        logger.warning("未注册的数据源 provider=%s，回退 tushare", provider)
        adapter = get_adapter("tushare")
    return _apply_exit_config(adapter)


def _routing_pilot_on() -> bool:
    """试点开关（system_config 键；读失败=off——回退现状路径）。"""
    try:
        with get_conn() as conn:
            cur = conn.execute("SELECT value FROM system_config WHERE key='routing_kline_pilot'")
            r = cur.fetchone()
            return bool(r) and str(r[0]).lower() in ("on", "1", "true")
    except Exception:
        return False


# 批 72：_sync_kind_whitelist() 已退役删除（bar 族 6 键一步切 _sync_via_kind，灰度机制退役；
# system_config.sync_kind_routing 键失效——保留行仅供 revert 后旧代码语义自洽，
# 失效声明见模块契约 data_sync.md）


def _preserve_normalization() -> bool:
    """批 58b：迁移期特征开关（29 §六）。system_config 键 preserve_current_normalization。

    True（默认，键不存在）=竞价条保留现行原样落库（58 收编期行为等价）；
    False（键=off/0/false）=启用归一义务①竞价条并入首根（58b 数据变更）。读失败=True。
    """
    try:
        with get_conn() as conn:
            cur = conn.execute("SELECT value FROM system_config WHERE key='preserve_current_normalization'")
            r = cur.fetchone()
            return not (bool(r) and str(r[0]).lower() in ("off", "0", "false"))
    except Exception:
        return True


def _get_rate_ds(provider: str):
    """按 provider 选限速/熔断 DataSource（批 83b：get_data_source 抛穿透，不再静默换源）。

    盲审 A-P1-3：rate_limit_context 的 ds 原硬编码 tushare，切 provider 后限速/熔断串源——
    新源仍按 Tushare 间隔限速、熔断器 key=tushare。改为按 provider 选。

    `get_data_source` 的「半成品集成」→ `ProviderConfigError` **直接穿透**（本函数不捕获）；
    「provider 完全未知」→ None → 告警 + 回落兜底源（A-P2/B-P2 fail-soft，口径同 `_get_pro`）。
    兜底源自身无 DB 行 = 合法 .env fallback，不告警。
    """
    from src.data_platform.data_source import FALLBACK_PROVIDER, fallback_data_source, get_data_source
    ds = get_data_source(provider)
    if ds is None:
        if provider != FALLBACK_PROVIDER:
            logger.warning("provider=%s 无 DataSource 实例（未注册且无 DB 配置行），"
                           "限速/熔断/用量回落兜底源 %s（A-P2/B-P2 fail-soft）——存在串源风险",
                           provider, FALLBACK_PROVIDER)
        return fallback_data_source()
    return ds


def _log(sync_id: str, mode: str, start: str, end: str, pulled: int, saved: int,
         duration_ms: int, status: str, error: str = "",
         failed_dates: list[str] | None = None, expected_days: int | None = None,
         actual_days: int | None = None):
    with get_conn() as conn:
        # 校验 sync_log 表存在
        global _sync_log_table_created
        if not _sync_log_table_created:
            conn.execute("SELECT 1 FROM sync_log LIMIT 1")
            _sync_log_table_created = True
        conn.execute(
            "INSERT INTO sync_log (sync_id, mode, start_date, end_date, rows_pulled, rows_saved, "
            "duration_ms, status, error, failed_dates, expected_days, actual_days) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (sync_id, mode, start, end, pulled, saved, duration_ms, status, error,
             ",".join(failed_dates) if failed_dates else "", expected_days, actual_days))
        conn.commit()


def _mark_running(sync_id: str, running: bool):
    status = "running" if running else "idle"
    with get_conn() as conn:
        # 批 144：running 置位同刷 last_sync_ts——僵尸判定（tasks.py 调度轮）按 ts 龄 >7200s
        # 判死进程；置位不刷 ts 则 async 长任务（binance 晨档 1069s）跨调度轮必被误判
        # 「僵尸 running 已复位」（prod 10-22/10-23 连续两晨实证）。False 分支不刷：终态由
        # _update_sync_state 随后覆盖（G-S2 顺序，测试锁死）。
        if running:
            conn.execute("UPDATE sync_config SET last_status=%s, last_sync_ts=now() WHERE id=%s",
                         (status, sync_id))
        else:
            conn.execute("UPDATE sync_config SET last_status=%s WHERE id=%s", (status, sync_id))
        conn.commit()


def _get_config(sync_id: str) -> dict:
    with get_conn() as conn:
        cur = conn.execute("SELECT id, name, tushare_api, pg_table, sync_mode, schedule, enabled, last_sync_date, last_sync_ts, last_status, provider, retention, retention_days, max_span_days FROM sync_config WHERE id=%s", (sync_id,))
        row = cur.fetchone()
        if not row:
            return {}
        return {"id": row[0], "name": row[1], "api": row[2], "pg_table": row[3],
                "mode": row[4], "schedule": row[5],
                "enabled": row[6], "last_sync_date": row[7],
                "last_sync_ts": row[8], "last_status": row[9], "provider": row[10],
                # 批 108·步 3（裁定 H）：`retention` ＝ 保留策略下界（date | None）。一列三义的
                # `start_floor` 已拆 ⇒ 本键是「窗口下界三地板」之一（设计 §5.1）；**引擎真读**
                # （`_window_floors`），不是装饰列。
                # 批 129：data_type 列已随 0158 contract DROP（批 127 Z4 起零消费）。
                "retention": row[11],
                # 批 158：滚动保留窗（天）——NULL=否决票（共写档任一 NULL ⇒ 该表整体不裁）。
                "retention_days": row[12],
                # 批 171d-A：单轮最大跨度（任务列 → 全局键 → 366 三级回落；坏值=366+warning——
                # 0 是手滑不是「无限制」）。挂 cfg 每轮一次，禁 handler 体内直查 system_config。
                "_max_span_days": _span_of(row[13] if len(row) > 13 else None),
                # 批 171d-B：全局地板（第四源，date|None 已解析——坏值 fail-open None+告警
                # 在 _floor_default 内完成，禁透传原始串进 known dict）。
                "_floor_default": _floor_default()}


def _span_of(task_val) -> int:
    """跨度三级回落：任务列（正整数）→ system_config.sync_max_span_days（正整数）→ 366。
    坏值/0/负数 ⇒ 回落 366 + logger.warning（171 留痕纪律）。键行迁移后恒有值，
    staging/prod 窗口期/手删行时兜底 366。**恒返 int**（三级必落值）。"""
    if isinstance(task_val, int) and task_val >= 1:
        return task_val
    if task_val is not None:
        logger.warning("max_span_days 任务级值非法（%r）⇒ 回落全局", task_val)
    try:
        with get_conn() as conn:
            r = conn.execute(
                "SELECT value FROM system_config WHERE key='sync_max_span_days'").fetchone()
        if r and str(r[0]).isdigit() and int(r[0]) >= 1:
            return int(r[0])
        if r:
            logger.warning("sync_max_span_days 全局值非法（%r）⇒ 回落 366", r[0])
    except Exception as e:
        logger.warning("sync_max_span_days 读取失败 ⇒ 回落 366: %s", e)
    return 366


def _floor_default() -> date | None:
    """批 171d-B：全局地板（第四源）——恒读 system_config.sync_floor_default，
    解析为 date|None 后返回（**禁透传原始串**——known dict 的 _ymd 遇坏值会炸，
    坏值在此 fail-open 为 None+告警，171 留痕纪律）。无键行（未迁移/手删）⇒ None
    ⇒ 第四源缺席（零漂移，与 171d-A 前行为逐字同）。"""
    try:
        with get_conn() as conn:
            r = conn.execute(
                "SELECT value FROM system_config WHERE key='sync_floor_default'").fetchone()
        if not r:
            return None
        return _ymd(str(r[0]).strip())
    except ValueError:
        logger.warning("sync_floor_default 值非法（%r）⇒ 忽略（fail-open 宁多报）", r[0] if r else None)
        return None
    except Exception as e:
        logger.warning("sync_floor_default 读取失败 ⇒ 忽略: %s", e)
        return None


def _update_sync_state(sync_id: str, last_date: str | None, count: int, status: str = "idle"):
    """写终态（G-审 2026-08-18：status 支持 idle/partial/failed；调用方必须在本函数之后
    不再调 _mark_running(False)——后者会无条件覆盖回 'idle'）。

    last_date=None（配置游标本就为空）时写 NULL=不变，仅刷新 last_sync_ts——异常路径
    （P1-B 2026-10-03）用它表达「游标不动、只退避」。

    批 171d-C：**哑写**——派生收口在 sync() 单源判定链内完成（A-P0-2 读侧裁定），
    本函数不做第二次 min（判定单源纪律：禁两套收口逻辑）。
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE sync_config SET last_sync_date=%s, last_sync_ts=now(), last_sync_count=%s, last_status=%s WHERE id=%s",
            (last_date, count, status, sync_id))
        conn.commit()


def _alert_sync_failure(sync_id: str, status: str, failed_dates: list) -> None:
    """同步失败主动告警（G 建议 2026-08-18：F2 断 11 天才被发现的真因是无人盯 sync_log）。
    warn 级站内铃铛（notify 同标题 1min 去重），失败持续多轮靠 last_status=partial/failed 可见。"""
    try:
        from src.alert_notify.notify import notify
        notify("warn", "data", f"数据同步 {status}: {sync_id}",
               f"失败 {len(failed_dates)} 项：{'; '.join(failed_dates[:5])}"
               f"{'...' if len(failed_dates) > 5 else ''}。游标已按语义处理，缺口将自动重试；"
               f"持续失败请查 sync_log 详情。", code="sync.status")
    except Exception as e:
        logger.warning("同步失败告警发送失败（不阻塞同步流程）: %s", e)


def _expected_trading_days(start: str, end: str) -> int:
    """从 trade_cal 算区间内 SSE 交易日数。查不到回退工作日数。"""
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT count(*) FROM trade_cal WHERE exchange='SSE' AND is_open=1 "
                "AND cal_date >= %s AND cal_date <= %s", (start, end))
            cnt = cur.fetchone()[0] or 0
            if cnt > 0:
                return cnt
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    return len(pd.date_range(start=start, end=end, freq="B"))


def _data_ready_end_date(lag_trade_days: int = 0) -> str:
    """增量窗口上界（YYYYMMDD）＝最近一个「数据已可用」的交易日。

    批 92 根因修复：原 `sync()` 一律以 `date.today()` 作窗口上界，而按 trade_date 的增量
    数据**当日盘中/次日 T+1 前均不可得** ⇒ 逐日循环的前沿日必然空拉；又因下游无条件把
    游标推到 end_date，**该前沿日永不复访 ⇒ 静默永久缺失**。确定性受害样本＝
    `margin_detail`（cron 09:00、T+1 数据，当日必空 ⇒ 全表恒空）。

    - lag_trade_days=0：今日若为交易日则取今日，否则取上一交易日。
    - lag_trade_days=1：**严格早于今日**的上一交易日（T+1 数据用，如 margin_detail）。
    - trade_cal 不可用/缺表 → 回退 `today - lag 自然日`（fail-open，绝不抛）。
    """
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT to_char(cal_date, 'YYYYMMDD') FROM trade_cal "
                "WHERE exchange='SSE' AND is_open=1 AND cal_date <= %s "
                "ORDER BY cal_date DESC LIMIT %s",
                (date.today(), lag_trade_days + 1))
            rows = cur.fetchall()
            if len(rows) > lag_trade_days:
                return rows[lag_trade_days][0]
    except Exception as e:   # noqa: BLE001 —— fail-open：日历缺失不得阻断同步
        logger.warning("交易日历读取失败（回退自然日上界）: %s", e)
    return (date.today() - timedelta(days=lag_trade_days)).strftime("%Y%m%d")


def _trade_dates_in_range(start_ts: str, end_ts: str) -> list[str] | None:
    """[start_ts, end_ts] 内的交易日（trade_cal is_open=1，SSE）。

    批 97：tier1 逐日循环的"不空跑"依据——freq="B" 只排周末，法定节假日全在空调用。
    返回 None ＝ 日历未覆盖该区间（fresh 库/深度不足/异常），调用方 fail-open 回
    freq="B"（宁多打、不漏拉）。覆盖度守卫：日历首行距区间起点 >3 天视为未覆盖
    （如库里只有 2026 一年而回补从 2010 起——只回补 2026 段会静默漏掉 2010-2025）。
    """
    try:
        from src.data_platform.db import get_conn as _gc
        d0 = f"{start_ts[:4]}-{start_ts[4:6]}-{start_ts[6:8]}"
        d1 = f"{end_ts[:4]}-{end_ts[4:6]}-{end_ts[6:8]}"
        with _gc() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT cal_date, is_open FROM trade_cal "
                    "WHERE exchange='SSE' AND cal_date BETWEEN %s AND %s "
                    "ORDER BY cal_date", (d0, d1))
                rows = cur.fetchall()
        if not rows:
            return None
        if (rows[0][0] - date(int(start_ts[:4]), int(start_ts[4:6]), int(start_ts[6:8]))).days > 3:
            logger.warning("trade_cal 覆盖度不足（首行 %s 晚于区间起点 %s），回退 freq=B",
                           rows[0][0], d0)
            return None
        # 批 171h（DEF-16）：**末端守卫**——末行距区间终点 >3 天 ⇒ 日历被截断（如年末
        # 未预排/表尾早于 end）⇒ 返回部分区间会静默漏末端段（期望集偏小=假 closed）。
        # 与首端同语义 fail-open（None ⇒ 回 freq=B / uncertain）。3 天容差=周末/长假
        # 聚集（末行距 end=3 合法：周五末行对下周一 end）。跨年窗撞未预排日历=保守回退
        # （宁多打不漏拉，预期行为非缺陷——dev 日历预排到 2026-12-31 实证零常态误报）。
        if (date(int(end_ts[:4]), int(end_ts[4:6]), int(end_ts[6:8])) - rows[-1][0]).days > 3:
            logger.warning("trade_cal 末端覆盖不足（末行 %s 早于区间终点 %s 超 3 天），回退 freq=B",
                           rows[-1][0], d1)
            return None
        return [r[0].strftime("%Y%m%d") for r in rows if r[1]]
    except Exception as e:
        logger.warning("交易日历区间读取失败（回退 freq=B）: %s", e)
        return None


# --- 同步调度入口 ---

def sync(sync_id: str, backfill_from: str | None = None,
         progress_cb: Callable | None = None,
         backfill_until: str | None = None) -> dict:
    """执行同步任务。

    Args:
        sync_id: 同步配置 ID
        backfill_from: 回补起始日期 YYYYMMDD。有值时回补历史，不推进 last_sync_date 游标。
        backfill_until: 回补终点 YYYYMMDD（可选）——限定只补 [from, until]，用于 floor 改小
            按真实缺口段精确回补；None=到 today（零漂移，既有行为不变）。

    Returns: {status, rows_pulled, rows_saved, duration_ms, failed_dates, expected_days, actual_days}
    """
    cfg = _get_config(sync_id)
    if not cfg:
        return {"status": "error", "error": f"未知同步配置: {sync_id}"}
    if not cfg["enabled"]:
        return {"status": "skipped", "reason": "同步已禁用"}

    # 防重用心跳锁（进程被杀后 TTL 自然过期，不再卡死；last_status 只作展示，不作防重依据）
    from .sync_lock import SyncLock
    lock = SyncLock(sync_id)
    with lock:
        if not lock.acquired:
            return {"status": "skipped", "reason": "上次同步仍在运行"}

        _mark_running(sync_id, True)
        t0 = time.time()
        end_date = date.today().strftime("%Y%m%d")
        if backfill_until and backfill_from:
            # 精确段回补：终点取 min(传入终点, today)；段起点>终点则空操作
            end_date = min(end_date, str(backfill_until)[:10].replace("-", ""))
            if end_date < str(backfill_from)[:10].replace("-", ""):
                _mark_running(sync_id, False)
                return {"status": "skipped", "reason": "回补段起点晚于终点",
                        "rows_pulled": 0, "rows_saved": 0}

        try:
            handler = _sync_via_kind if sync_id in _VIA_KIND_IDS else _HANDLERS.get(sync_id)
            if not handler:
                # H-S1：路由表外 id（DB 行不受代码控制，真实可达）——原代码会以 0/0 假 success
                # 推进游标且触发 r 未定义 NameError（双记日志）。显式 error 返回，不动游标。
                duration_ms = int((time.time() - t0) * 1000)
                _log(sync_id, cfg["mode"], "", end_date, 0, 0, duration_ms,
                     "error", f"无 handler 路由: {sync_id}")
                _mark_running(sync_id, False)
                return {"status": "error", "error": f"无 handler 路由: {sync_id}",
                        "duration_ms": duration_ms}
            r = handler(cfg, end_date, backfill_from, progress_cb=progress_cb)
            pulled = r.get("pulled", 0)
            saved = r.get("saved", 0)
            start_date = r.get("start", end_date)
            failed_dates = r.get("failed_dates", [])
            expected_days = r.get("expected_days")
            actual_days = r.get("actual_days")
            # 终态词：handler 可显式声明 log_status（批 83b——池内族收编后要保留原独立实现的
            # 'timeout'/'skipped' 两个词：时间盒中断既非失败也非健康心跳、撞锁轮次同理，
            # 15-服务监控的 tier2 心跳只认 done/success）。未声明=通用口径。
            status = r.get("log_status") or ("partial" if failed_dates else "success")
            duration_ms = int((time.time() - t0) * 1000)
            # 批 171a·D1 原文已删（171 收官件）：cap 收口消费链退役——12 族改派生收口
            # （批 171d-C），_cap 恒 None（stray cursor_cap 键 ignore 守卫保留）。
            # 批 171d-C（A-P0-1/P1-3）：D1 cap 消费侧守卫——派生族 stray cursor_cap 键
            # （未来 handler 回填/测试注入）恒忽略 ⇒ 消费链可证死码。
            _cap = r.get("cursor_cap")
            if sync_id in _DERIVED_CURSOR_IDS:
                _cap = None
            _raw = _adv = None
            _effective = False
            _derived_mx = None
            if not backfill_from:
                if "last_success_date" in r:
                    if failed_dates and r["last_success_date"] is None:
                        pass                    # 全失败 fallback：不收口（G-S1/H-S2 语义）
                    else:
                        # 批 171d-A 步4 双审 P0（A/B 同撞）：keyed 零失败分支原直用
                        # end_date(=today)——增量首跑截断轮会把游标推过夹点，(eff, today]
                        # 永久静默空洞。改：截断轮 handler 出具 cursor_upto=effective_end，
                        # 此处尊重之（无键轮零漂移）。
                        _raw = (r["last_success_date"] if failed_dates
                                else (r.get("cursor_upto") or end_date))
                else:
                    _raw = r.get("cursor_upto") or end_date
                if _raw is not None and _cap is not None:
                    _adv = _cap if _cap < _raw else _raw
                    _adv = max(_adv, cfg["last_sync_date"] or "")    # clamp 不倒退
                    _effective = _adv != _raw                        # 规格语义：推进值≠原值
                elif _raw is not None:
                    _adv = _raw              # _cap=None：原推进值原样（逐字现状）
                # 批 171d-C（D31 §3，A-P0-2 读侧单源裁定）：**派生收口**——推进值再与
                # 本地数据末日 min 一层（只紧不松；None=空域/查询失败/非派生族 ⇒ 不收口）。
                # 实际压低 ⇒ warning 留痕两值 + sync_log note `derived_clamp:<mx>`（171
                # 收官件补——审计面与 cursor_capped 先例对齐，批 108「封顶不得静默」一脉）。
                # 异常路径（except :598 写回旧值）不经过本链 ⇒ 「游标不动」承诺保留
                # （恒收范围＝成功/partial 两态）。
                if _raw is not None and sync_id in _DERIVED_CURSOR_IDS:
                    _mx = _local_max(sync_id)
                    if _mx is not None and _mx < _adv:
                        logger.warning(
                            "派生收口（%s）：推进值 %s > 本地数据末日 %s ⇒ 收口（数据末为准，"
                            "缺口主张在 sync_gap/显式回补）", sync_id, _adv, _mx)
                        _adv = _mx
                        _effective = True
                        _derived_mx = _mx
            _cap_note = f"cursor_capped:{_cap}" if _effective and _cap is not None else (
                f"derived_clamp:{_derived_mx}" if _derived_mx else "")
            # 批 171d-A：截断短语入 note（_cap_note 同点拼装——判定单源，note 只组一次）。
            _clamp_note = ""
            if r.get("clamped"):
                _clamp_note = f" clamped=span@{r['clamped'].get('span_end') or end_date}"
                if r.get("next_from"):
                    _clamp_note += f" next={r['next_from']}"
            _handler_note = f" | {r['note']}" if r.get("note") else ""
            _log(sync_id, cfg["mode"], start_date, end_date, pulled, saved, duration_ms,
                 status, _cap_note + _clamp_note + _handler_note,
                 failed_dates, expected_days, actual_days)
            # 批 108·步 3（设计 §5.3「封顶不得静默」）：`policy_discard`（主动不保留）/
            # `unreachable`（源不可达）**不是缺口** ⇒ 只记日志、不进 failed_dates（不误告警）。
            # 批 109：由「只记日志」升级为**落表终态**（幂等，读-改-写；`sync_gap` 的终态出口）。
            _excl = r.get("excluded") or []
            if _excl:
                logger.warning("%s：排除段登记 %d 条 [%s]（主动不保留/源不可达，非缺口）",
                               sync_id, len(_excl),
                               ", ".join(sorted({f"{e.get('kind')}:{e.get('from')}..{e.get('to')}"
                                                 for e in _excl})))
                try:
                    _upsert_sync_gap([
                        (sync_id, e.get("symbol", ""), e["from"], e["to"], e["kind"],
                         e.get("reason")) for e in _excl
                        if e.get("kind") in _SYNC_GAP_EXCLUDED_STATES])
                except Exception as _e:
                    logger.warning("%s：排除段落表失败（不阻塞同步）: %s", sync_id, _e)
            # 批 109（输出闭环）：per-date 对账**本轮新 open** 的段 ⇒ 聚合告警（整轮 1 条、样本 5 段）。
            # ⚠️ 只响**新 open**（`new_segments`），**不是**「本轮仍缺全部段」（`segments`）——后者会让
            # 长期存量缺口每轮重响 ⇒ 告警疲劳、真缺口可见性被稀释；纪律与 per-symbol（`stat['new']`）
            # 同源（方案 v3 产出 3「告警聚合限响：每轮 1 条、只响新 open」）。
            _new = ((r.get("reconcile") or {}).get("new_segments")) or []
            if _new:
                _alert_sync_gaps(sync_id, [f"{a}~{b}" for a, b in _new])
            # ——— 游标推进（F2 根因收尾 2026-08-18，G 审修订 + H 修）———
            # 三态只作用于**返回 last_success_date 键**的 handler（_sync_by_trade_date 系：
            # astock_daily/listed_fund_daily/astock_basic）。其余（分钟线=per-symbol 失败粒度、cb_daily、
            # list/trade_cal）维持无条件推进——分钟线若被卷入三态，200 积分下全市场失败会
            # 冻游标 → beat 每 30min 重试风暴。
            # 全失败仍刷 last_sync_ts（G-S3：调度器以旧 ts 算 next_run 会连发重试）。
            if not backfill_from:
                # 批 171a·D1：收口值/生效判定由上方**单一判定源**给出（_raw/_adv/_effective），
                # 此处只组 _advance——禁再写第二套 min/clamp 逻辑（步4 双盲审 P1 判定分叉教训）。
                # 终态词通则（规格 §2.A）：收口实际改值且原词 idle ⇒ partial；partial/failed 保持。
                if "last_success_date" in r:
                    if failed_dates and r["last_success_date"] is None:
                        # 全失败：游标不动（旧值），标 failed——下轮增量自动重试整个窗口。
                        # H-S2：last_sync_date 为 NULL（新配置首同步即全失败）时 fallback 用
                        # 窗口起点**前一日**——写起点本身会让下轮 start=起点+1 永久跳过起点日
                        _fallback = cfg["last_sync_date"] or (
                            date.fromisoformat(
                                f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:8]}"
                            ) - timedelta(days=1)).strftime("%Y%m%d")
                        _advance = (_fallback, 0, "failed")
                    elif failed_dates:
                        # 部分失败：推到**连续成功末日**（G-Q1a：最大成功日会永久跳过中间失败日；
                        # 后段已入库日下轮重拉由 upsert 幂等兜底）
                        _advance = (_adv if _effective else _raw, saved, "partial")
                    else:
                        _advance = (_adv if _effective else _raw, saved,
                                    "partial" if _effective else "idle")
                else:
                    # 批 92：无 last_success_date 键的 handler（tier1 按日族）改从返回体取
                    # 「游标上界」——它可能窄于 end_date（如 margin_detail 的 T+1 数据可用日
                    # ＝上一交易日）。缺省仍 end_date ⇒ 未声明者零行为变化。
                    # 批 104：终态词**如实反映失败**（词失真=状态+告警标题双坏，一处真源）。
                    #   ⚠ 游标推进语义**不变**（无键族无条件推进——G-S1 防重试风暴）。只改词。
                    _term = ("idle" if not failed_dates
                             else ("partial" if saved else "failed"))
                    _advance = (_adv if _effective else _raw, saved,
                                "partial" if (_effective and _term == "idle") else _term)
            else:
                _advance = None   # 回补不推进游标（现状）
            _mark_running(sync_id, False)   # G-S2：先清 running（置 idle），终态随后覆盖——
            #   若顺序颠倒，partial/failed 会被本行无条件覆盖回 idle（测试锁死此顺序）
            if _advance is not None:
                _update_sync_state(sync_id, *_advance)
            if failed_dates:
                # H 口径统一：告警用终态（failed/partial，与 sync_config.last_status 一致）。
                # 批 104：`_advance[2]` 不再对「无 last_success_date 族」恒给 'idle'
                #   （上方 :406 起如实给 idle/partial/failed）⇒ 告警标题与正文不再自相矛盾。
                _alert_sync_failure(sync_id, _advance[2] if _advance else status, failed_dates)
            # 批 171d-A：透传跳①（三跳白名单之首）——clamped/next_from 从 handler 进返回体。
            _pass = {}
            for _k in ("clamped", "next_from", "note"):
                if r.get(_k) is not None:
                    _pass[_k] = r[_k]
            return {"status": status, "rows_pulled": pulled, "rows_saved": saved,
                    "duration_ms": duration_ms, "failed_dates": failed_dates,
                    "expected_days": expected_days, "actual_days": actual_days,
                    "backfill": bool(backfill_from), **_pass}

        except Exception as e:
            # P1-B 修复（2026-10-03 数据同步验证）：**异常型失败同样推进 last_sync_ts**。
            # G-S3（上方 :285）只覆盖「handler 正常返回 + failed_dates」路径，漏了「handler
            # 抛异常」路径——原实现仅 _mark_running(False)，last_sync_ts 停旧值 ⇒ 调度器
            # base 恒旧（tasks.py:792）⇒ croniter.get_next 恒返回已过去的到点 ⇒ 每 300s
            # 重触发一次，永不停止（重试风暴）。
            # 实证：concept_sync 上游 Error 1054 后 last_sync_ts 停在 2026-09-25，本地
            # sync_log 积 1876 条、生产每 5 分钟一轮（24h 238 轮）。
            # 语义与「返回型全失败」对齐：**游标不动**（写回旧值，绝不写 NULL——写 NULL 会
            # 清掉游标让下轮全量重拉）、status=failed、last_sync_ts 刷新（退避的关键）。
            # 回补模式沿用「不碰游标/ts」现状（与上方 _advance=None 同源语义）。
            duration_ms = int((time.time() - t0) * 1000)
            _log(sync_id, cfg["mode"], "", end_date, 0, 0, duration_ms, "error", str(e)[:200])
            _mark_running(sync_id, False)   # G-S2：先清 running，终态随后覆盖
            if not backfill_from:
                _update_sync_state(sync_id, cfg["last_sync_date"], 0, "failed")
            # 异常型失败此前零告警（P1-A 被埋 1873 条无人知的直接原因）——补主动告警，
            # 与返回型失败同 wait 级（notify 同标题 1min 去重，不刷屏）。
            _alert_sync_failure(sync_id, "failed", [str(e)[:100]])
            return {"status": "error", "error": str(e)[:200], "duration_ms": duration_ms}


# --- 通用按日批量拉取（去静默吞异常 + 完整性校验） ---

def _api_name_of(cfg: dict) -> str:
    """cfg["api"]（如 'pro.daily'）→ 接口名（'daily'，与 rate_limits 键词汇表对齐）。"""
    return str(cfg.get("api", "")).rsplit(".", 1)[-1] or "daily"


def _sync_by_trade_date(pro_api_fn: Callable, save_fn: Callable,
                        start: str, end: str, sleep_s: float | None = None,
                        progress_cb: Callable | None = None,
                        api_name: str = "daily", provider: str = "tushare") -> dict:
    """按交易日逐日批量拉取 + 写入。

    单日失败不中断整体，记入 failed_dates（含失败原因），不再静默 continue。
    用 trade_cal 校验预期交易日 vs 实际成功日。

    限速（限流治理吸收 2026-08-27）：循环间 sleep 收编 rate_limit_context——间隔从
    DataSource 三级取；sleep_s 显式传入则覆盖间隔（兼容旧调用，测试传 0 关闭等待），
    None=走配置。api_name=接口名（_api_name_of）决定用哪档。

    Returns: {pulled, saved, failed_dates, expected_days, actual_days}
    """
    from src.data_platform.rate_limit import rate_limit_context
    ds = _get_rate_ds(provider)   # 按 provider 选限速/熔断 DataSource（24 号，不串源）
    # 批 99（闭合待办 98）：逐日循环接交易日历——freq="B" 只排周末，法定节假日全在空调用
    # （astock_basic 本函数是唯一调用方，回补 1990 起实测 603 次）。日历未覆盖区间则 fail-open
    # 回 freq="B"（宁多打、不漏拉，同批 97 口径）。交易日 ⊆ 工作日 ⇒ 收窄只会少拉节假日。
    _trade_days = _trade_dates_in_range(start, end)
    if _trade_days is not None:
        date_range = _trade_days
    else:
        date_range = [d.strftime("%Y%m%d")
                      for d in pd.date_range(start=start, end=end, freq="B")]
    total = len(date_range)
    total_pulled = 0
    total_saved = 0
    failed_dates: list[str] = []
    # F2 根因（G 审）：连续成功末日——第一个失败日之前的最后成功日；空 df 记成功（G-S4：
    # 节假日 freq="B" 会拉到空数据，若记失败游标永久卡死在节前）
    last_success_date: str | None = None
    broken = False

    for i, d in enumerate(date_range, 1):
        # 批 99：date_range 可能是交易日字符串列表（接日历路径）或 Timestamp（fail-open 路径）
        trade_date = d if isinstance(d, str) else d.strftime("%Y%m%d")
        try:
            with rate_limit_context(ds, api_name, min_interval=sleep_s):
                df = pro_api_fn(trade_date=trade_date)
            if df is not None and not df.empty:
                if "trade_date" not in df.columns:
                    # 防御：异常响应缺关键列，给明确报错（避免下游 KeyError 隐晦）
                    failed_dates.append(f"{trade_date}:响应缺trade_date列,cols={list(df.columns)[:4]}")
                    broken = True
                    if progress_cb:
                        progress_cb(i, total, trade_date)
                    continue
                saved = save_fn(df)
                total_pulled += len(df)
                total_saved += saved
        except Exception as e:
            # 不再静默 continue：记失败日期 + 类型 + 原因，整体继续
            failed_dates.append(f"{trade_date}:{type(e).__name__}:{str(e)[:40]}")
            broken = True
        else:
            # 成功（含空 df）：仅在尚未出现失败时推进连续末日（broken 后不再追——重拉由幂等兜底）
            if not broken:
                last_success_date = trade_date
        if progress_cb:
            progress_cb(i, total, trade_date)

    expected_days = _expected_trading_days(start, end)
    return {
        "pulled": total_pulled,
        "saved": total_saved,
        "failed_dates": failed_dates,
        "expected_days": expected_days,
        "actual_days": len(date_range) - len(failed_dates),
        "last_success_date": last_success_date,   # None=全失败；三态仅 sync() 对含此键者生效
        # 批 171d-A 步4 P0：keyed 零失败分支的游标上界——调用侧夹取的 effective_end 经
        # end 参数传入即本值；sync() :445 零失败改消费此键（无截断轮恒 == end 零漂移）。
        "cursor_upto": end,
    }


# --- 具体同步逻辑 ---

# ─── 批 107：7 个字面量供给项（bespoke handler——保留各自写入/SM 侧效应） ───
# 与 `_TIER1_BATCH`/`_TIER1_FULL`（走通用工厂）并列：本表只声明**归置键**（真源
# `sync_kind_config`），供 ① 对账门逐项校验（漂移即红）② `fetch_supply` 调用点集中。
# 拉取经 `_get_supply_adapter(cfg).fetch_supply(kind, sub_kind, …)` ⇒ `sync_config.provider` 生效。
# 列形状真源＝`sync_kind_config`（`base.py::fetch_supply` 立法）；本表不声明列。
_LITERAL_SUPPLY: dict[str, tuple[str, str | None, str]] = {
    "astock_basic":      ("fundamental_daily", None,          "daily_basic"),
    "astock_list":       ("static_list",       "stock",       "asset_static_info"),
    "static_symbols":    ("static_list",       "symbols",     "static_symbols"),
    "cb_basic":          ("static_list",       "convertible", "cb_basic_info"),
    "convertible_terms": ("static_list",       "terms",       "convertible_terms"),
    "listed_fund_list":          ("static_list",       "listed_fund", "listed_fund_basic"),
    "trade_cal":         ("trade_cal",         None,          "trade_cal"),
}


def _sync_astock_basic(cfg: dict, end_date: str, backfill_from: str | None = None,
                       progress_cb: Callable | None = None) -> dict:
    """A股基本面指标同步（按日期批量拉取，一次全市场）。"""
    from src.data_platform.adapters.tushare_adapter import save_daily_basic   # save 面（批 107 不动）
    kind, sub, _tbl = _LITERAL_SUPPLY["astock_basic"]
    adapter = _get_supply_adapter(cfg)      # 批 107：拉取经 adapter（provider 生效）
    # 批 108·步 3：下界＝三方地板（per-date 族 ⇒ 家族级 `max(retention, source_earliest)`）。
    # 本项是 `retention='1990-12-19'`（迁移 0139 逐行归义）**唯一的引擎消费点**——不接则该 seed
    # 是死值（死构件）。行为零漂移：无游标时 `max(today−7d, 1990-12-19)`＝today−7d，有游标时
    # `max(cursor+1, ·)`＝cursor+1。
    _floor, _excl = _family_start(adapter, kind, cfg)
    _floor_s = _floor.strftime("%Y%m%d")
    _floor_clamped = bool(backfill_from and _floor_s > backfill_from)   # 批 171d-B：旗标
    if backfill_from:
        start = max(backfill_from, _floor_s)
    else:
        last = cfg.get("last_sync_date") or (date.today() - timedelta(days=7)).strftime("%Y%m%d")
        start = max((pd.Timestamp(last) + timedelta(days=1)).strftime("%Y%m%d"), _floor_s)
        if start > end_date:
            # 批 171g（DEF-04 词修）：空窗＝已追平（游标≥today），非成功作业——
            # `log_status='skipped'`（正常等待态，crypto/jq 先例同词）。
            return {"pulled": 0, "saved": 0, "start": start, "failed_dates": [],
                    "expected_days": 0, "actual_days": 0, "log_status": "skipped"}
    # 批 171d-A：单轮最大跨度（回补轮）；_sync_by_trade_date 是 keyed（last_success_date）
    # 数据驱动游标——夹后 end_date 传入即天然安全。
    start, _eff_end, _trunc = _clamp_span(start, end_date, cfg.get("_max_span_days"))
    if _trunc:
        end_date = _eff_end

    r = _sync_by_trade_date(lambda trade_date: adapter.fetch_supply(kind, sub, trade_date=trade_date),
                            lambda df: save_daily_basic(df), start, end_date,
                            api_name=_api_name_of(cfg), progress_cb=progress_cb,
                            provider=_provider_of(cfg))
    r["start"] = start
    if backfill_from and (_floor_clamped or _trunc):
        # 修 floor 改动场景 NameError：本函数变量是 `_floor_s`（`_sync_via_kind` 那是 floor_s）
        r["clamped"] = {"floor": _floor_s if _floor_clamped else None,
                        "span": _trunc, "span_end": end_date}
        r["next_from"] = _next_from(end_date,
                                    [f.split(":")[0] for f in (r.get("failed_dates") or [])
                                     if len(f) >= 8 and f[:8].isdigit()] or None,
                                    r.get("last_success_date"))
    return r


def _ts_to_vt_prefix(ts_code: str) -> str:
    """ts_code→vt_symbol 前缀+交易所（与 0092 迁移同映射——真源 schema.to_vt_symbol）。"""
    from src.data_platform.schema import to_vt_symbol
    try:
        return to_vt_symbol(ts_code)
    except Exception as e:
        logger.warning("to_vt_symbol 转换失败（回退原码——将落不匹配词表的脏 exchange）: %r %s", ts_code, e)
        return ts_code


# 批 108·步 2：`security_master.session_id` 的显式取值（真源＝`market_hours.session_id` 主键，
# 迁移 0092 种子 `astock_main`/`crypto_247`）。该列 `NOT NULL DEFAULT 'astock_main'`——
# **必须显式传**：否则 crypto 行会静默落进 A 股 session（`SMClient.upsert_rows` 已加
# 「13 列且 session_id 非空」校验兜底，漏传即响亮 ValueError）。
SM_SESSION_ASTOCK = "astock_main"
SM_SESSION_CRYPTO = "crypto_247"


def _sm_upsert(rows) -> None:
    """批 56a·M1 填充链：security_master upsert（fail-soft——SM 失败不打断数据同步）。

    rows 为惰性 iterable（生成器在函数体内才求值）——行构造的脏值异常
    （float/rsplit 等）同样落在 try 内，不会穿透打断主同步（盲审 A/B）。
    """
    try:
        rows = list(rows)
        if not rows:
            return
        from src.data_platform.security_master import SMClient
        SMClient().upsert_rows(rows)
    except Exception as e:
        logger.warning("security_master 填充失败（同步主流程不受影响）: %s", e, exc_info=True)


def _sm_upsert_state(rows) -> None:
    """批 56a·M1 填充链：security_state 时变行 upsert（fail-soft+惰性求值同 _sm_upsert）。"""
    try:
        rows = list(rows)
        if not rows:
            return
        from src.data_platform.security_master import SMClient
        SMClient().upsert_state(rows)
    except Exception as e:
        logger.warning("security_state 填充失败（同步主流程不受影响）: %s", e, exc_info=True)


def _sync_astock_list(cfg: dict, end_date: str, backfill_from: str | None = None,
                      progress_cb: Callable | None = None) -> dict:
    """A股股票列表全量同步。"""
    kind, sub, _tbl = _LITERAL_SUPPLY["astock_list"]
    prov = _provider_of(cfg)      # 批 83b：provider 真路由（原死钉 tushare）
    adapter = _get_supply_adapter(cfg)   # 批 107：拉取经 adapter（原 `_get_pro` 直连 `stock_basic` 已移除）
    # 批 67：裸调收编（不传 min_interval=档值两级取保 DB 覆写）
    from src.data_platform.rate_limit import rate_limit_context
    _ds = _get_rate_ds(prov)      # 批 83b：原两处重复解析同一 provider，收成一次
    with rate_limit_context(_ds, "stock_basic"):
        df = adapter.fetch_supply(kind, sub)   # DB 优化：网络拉取在事务外（2026-08-21 盘点）
        _ds.record_usage(api_calls=1, api_name="stock_basic", provider=_ds.provider)
    rows = [(r.get("ts_code"), r.get("name"), r.get("industry"), r.get("market"),
             r.get("list_status") or "L", str(r.get("list_date", "")), str(r.get("delist_date", "")))
            for r in df.to_dict("records")]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO asset_static_info (ts_code, name, industry, market, list_status, list_date, delist_date)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (ts_code) DO UPDATE SET name=EXCLUDED.name, industry=EXCLUDED.industry,
                    list_status=EXCLUDED.list_status
            """, rows)
        conn.commit()
    # 品类值随行携带（盲审 A：server_default 按品类错——转债应 T+0/乘数 10）；
    # (vt.rsplit+[""])[1]=无后缀安全提取（脏 ts_code 落 try 内 fail-soft）
    _sm_upsert(((vt := _ts_to_vt_prefix(r[0])), "astock",
                (vt.rsplit(".", 1) + [""])[1], "stock", normalize_board(r[3]), r[1], r[2],
                100, 0.01, "T+1", r[5], r[6], SM_SESSION_ASTOCK)
               for r in rows if r[0])

    # V2-6：退市股补登记（方案二）——拉 list_status='D'，只写 SM、不写 asset_static_info。
    # 不写 asset_static_info 是硬约束（审稿 P0）：_list_static_ts_codes 无过滤 fallback 会拿它
    # DELETE bar_1D 历史数据 + 搜索/详情把退市股当在市股。只补本地有 bar 的交集（当前 5 只），
    # 避免 347 只无 bar 标的进 symbols_for_sid 使面板膨胀。D 行后写，delist_date 不被 L 空值抹除。
    try:
        with rate_limit_context(_ds, "stock_basic"):
            df_d = adapter.fetch_supply(kind, sub, list_status="D",
                                        fields="ts_code,name,industry,market,delist_date")  # 显式要delist_date（默认fields无此列）
            _ds.record_usage(api_calls=1, api_name="stock_basic", provider=_ds.provider)
        d_rows = [(r.get("ts_code"), r.get("name"), r.get("industry"), r.get("market"),
                   str(r.get("delist_date", "")))
                  for r in df_d.to_dict("records") if r.get("ts_code")]
        # ts_code(.SZ/.SH/.BJ) → vt_symbol(.XSHE/.XSHG/.BJSE) → 与 bar_1D.symbol 取交集
        d_vts = [_ts_to_vt_prefix(r[0]) for r in d_rows]
        with get_conn() as conn:
            has_bar = {x[0] for x in conn.execute(
                "SELECT DISTINCT symbol FROM bar_1D WHERE symbol=ANY(%s)", (d_vts,)).fetchall()}
        # 批量收集后一次 _sm_upsert（零 N+1 连接）——只补本地有 bar 的交集
        d_sm_rows = [(vt := _ts_to_vt_prefix(r[0]), "astock",
                      (vt.rsplit(".", 1) + [""])[1], "stock", normalize_board(r[3]),
                      r[1], r[2], 100, 0.01, "T+1", None, r[4], SM_SESSION_ASTOCK)
                     for r in d_rows if _ts_to_vt_prefix(r[0]) in has_bar]
        _sm_upsert(d_sm_rows)   # D 行后写：delist_date 不被 L 空值抹除
        logger.info("A股列表同步：退市股补登记 %d 只（本地有 bar 交集）", len(d_sm_rows))
    except Exception as e:
        # fail-soft：退市补登记失败不打断主同步（与 _sm_upsert 纪律一致），但留日志
        logger.warning("退市股补登记失败（不影响在市同步）: %s", e, exc_info=True)

    return {"pulled": len(df), "saved": len(df), "start": end_date,
            "failed_dates": [], "expected_days": None, "actual_days": None}


def _sync_cb_basic(cfg: dict, end_date: str, backfill_from: str | None = None,
                   progress_cb: Callable | None = None) -> dict:
    """可转债基本信息全量同步。"""
    kind, sub, _tbl = _LITERAL_SUPPLY["cb_basic"]
    adapter = _get_supply_adapter(cfg)   # 批 107：拉取经 adapter
    from src.data_platform.rate_limit import rate_limit_context
    with rate_limit_context(_get_rate_ds(_provider_of(cfg)), "cb_basic"):   # 批 64b 裸调收编（档 0.3s）
        df = adapter.fetch_supply(kind, sub)   # DB 优化：拉取在事务外
    rows = [(r.get("ts_code"), r.get("bond_short_name"), r.get("stk_code"), r.get("stk_short_name"),
             str(r.get("maturity", "")), r.get("par"), r.get("issue_price"), r.get("conv_price"),
             str(r.get("conv_start_date", "")), str(r.get("conv_end_date", "")),
             str(r.get("maturity_date", "")), r.get("coupon_rate"), r.get("rate_clause"),
             str(r.get("list_date", "")), str(r.get("delist_date", "")))
            for r in df.to_dict("records")]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO cb_basic_info (ts_code, bond_short_name, stk_code, stk_short_name,
                    maturity, par, issue_price, conv_price, conv_start_date, conv_end_date,
                    maturity_date, coupon_rate, rate_clause, list_date, delist_date)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (ts_code) DO UPDATE SET bond_short_name=EXCLUDED.bond_short_name,
                    conv_price=EXCLUDED.conv_price, maturity_date=EXCLUDED.maturity_date,
                    rate_clause=EXCLUDED.rate_clause
            """, rows)
        conn.commit()
    # 批 108 步 4 盲审必修-1：cb 行元组是 **15 元**（`rate_clause` 在 `r[12]`）⇒
    # `list_date/delist_date` 是 `r[13]/r[14]`，原写 `r[12]/r[13]` 把 `rate_clause` 当
    # `list_date`（`_null_date` 过滤非日期串 → NULL）、把 `list_date` 当 `delist_date`
    # （**上市即退市**）。见 `盲审批108代码-同判综合.md` 必修-1。
    _sm_upsert(((vt := _ts_to_vt_prefix(r[0])), "astock",
                (vt.rsplit(".", 1) + [""])[1], "convertible", None, r[1], None,
                10, 0.001, "T+0", r[13], r[14], SM_SESSION_ASTOCK)
               for r in rows if r[0])
    def _norm_date(s, fallback="") -> str:
        """YYYYMMDD→YYYY-MM-DD；脏值（空串/'None'/NaN）回落 fallback（发行日 list_date）再兜 2010-01-01。"""
        def _ok(v):
            return v if isinstance(v, str) and v.isdigit() and len(v) == 8 else None
        s, fb = _ok((s or "").strip() if isinstance(s, str) else ""), _ok(
            (fallback or "").strip() if isinstance(fallback, str) else "")
        v = s or fb
        return f"{v[:4]}-{v[4:6]}-{v[6:8]}" if v else "2010-01-01"
    # NaN 过滤（盲审 B：NaN 进 json.dumps 产非法 JSON 毒化整批）
    # 批 108 步 4 盲审必修-1（同族）：fallback 按 docstring 是「发行日 list_date」＝`r[13]`，
    # 原写 `r[12]`＝`rate_clause` ⇒ 文档承诺的回落**永不生效**、静默退 `2010-01-01`。
    _sm_upsert_state(((vt := _ts_to_vt_prefix(r[0])), _norm_date(r[8], r[13]),
                       "conv_price", {"conv_price": float(r[7])})
                      for r in rows if r[0] and r[7] is not None and not pd.isna(r[7]))
    return {"pulled": len(df), "saved": len(df), "start": end_date,
            "failed_dates": [], "expected_days": None, "actual_days": None}


def _sync_etf_list(cfg: dict, end_date: str, backfill_from: str | None = None,
                   progress_cb: Callable | None = None) -> dict:
    """场内基金列表全量同步（批 127 正名——含 ETF+LOF+封基全集）。"""
    kind, sub, _tbl = _LITERAL_SUPPLY["listed_fund_list"]
    adapter = _get_supply_adapter(cfg)   # 批 107：拉取经 adapter
    from src.data_platform.rate_limit import rate_limit_context
    with rate_limit_context(_get_rate_ds(_provider_of(cfg)), "fund_basic"):   # 批 64b 裸调收编（档 0.3s）
        df = adapter.fetch_supply(kind, sub)   # DB 优化：拉取在事务外
    rows = [(r.get("ts_code"), r.get("name"), r.get("management"),
             r.get("fund_type"), r.get("invest_type"), str(r.get("list_date", "")))
            for r in df.to_dict("records")]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO listed_fund_basic (ts_code, name, management, fund_type, invest_type, list_date)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT (ts_code) DO UPDATE SET name=EXCLUDED.name, management=EXCLUDED.management
            """, rows)
        conn.commit()
    _sm_upsert(((vt := _ts_to_vt_prefix(r[0])), "astock",
                (vt.rsplit(".", 1) + [""])[1], "listed_fund", None, r[1], None,
                100, 0.001, "T+1", r[5], None, SM_SESSION_ASTOCK)
               for r in rows if r[0])   # 批 127 Step2：写入 category 切正名键（存量 0152 归一）
    return {"pulled": len(df), "saved": len(df), "start": end_date,
            "failed_dates": [], "expected_days": None, "actual_days": None}


def _sync_trade_cal(cfg: dict, end_date: str, backfill_from: str | None = None,
                    progress_cb: Callable | None = None) -> dict:
    """交易日历同步。批 97：backfill_from 起**逐年**拉到当年（每年 1 次调用）——
    原实现无视 backfill_from 只拉当年，导致 trade_cal 恒 365 行、tier1 交易日
    循环与 _data_ready_end_date 在深回补区间无日历可用（fail-open 空跑）。

    批 107：拉取改经 `adapter.fetch_supply("trade_cal", None, year=y)`（**纯读**），
    写入（`init_trade_calendar` + INSERT）从旧 `pull_trade_cal` 搬入本 handler。
    """
    from src.data_platform.db import init_trade_calendar
    from src.data_platform.rate_limit import rate_limit_context  # 批 67：裸调收编（顺手）
    kind, sub, _tbl = _LITERAL_SUPPLY["trade_cal"]
    year_now = date.today().year
    year0 = int(backfill_from[:4]) if backfill_from else year_now
    # 批 171d-A：year 循环站点特判——截年（`floor 年+跨度年`），年粒度过拉幂等无害。
    _span = cfg.get("_max_span_days")
    if backfill_from and _span:
        _y_max = _ymd(f"{year0}0101") + timedelta(days=_span - 1)
        year_now = min(year_now, _y_max.year)
        _trunc_cal = _y_max.year < date.today().year
    else:
        _trunc_cal = False
    prov = _provider_of(cfg)      # 批 83b：provider 真路由（原死钉 tushare）
    adapter = _get_supply_adapter(cfg)   # 批 107
    _ds = _get_rate_ds(prov)
    pulled = 0
    for y in range(year0, year_now + 1):
        with rate_limit_context(_ds, "trade_cal"):
            df = adapter.fetch_supply(kind, sub, year=y)
            _ds.record_usage(api_calls=1, api_name="trade_cal", provider=_ds.provider)
        if df is None or df.empty:
            continue
        rows = [(r["exchange"], r["cal_date"], int(r["is_open"]), r.get("pretrade_date"))
                for r in df.to_dict("records")]
        init_trade_calendar(y)      # 表已在 0001 建，保留接口兼容（当前为 no-op）
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO trade_cal (exchange, cal_date, is_open, pretrade_date) "
                    "VALUES (%s,%s,%s,%s) ON CONFLICT (exchange, cal_date) DO NOTHING",
                    rows,
                )
            conn.commit()
        pulled += len(rows)
    r_cal = {"pulled": pulled, "saved": pulled, "start": end_date,
             "failed_dates": [], "expected_days": None, "actual_days": None}
    # 批 171d-A：截断反馈（year 循环族——next_from 取截年后首日；无失败日粒度）。
    if _trunc_cal:
        r_cal["clamped"] = {"floor": None, "span": True}
        r_cal["next_from"] = f"{year_now + 1}0101"
    return r_cal


# ─── 批 83b：原独立 beat 收编为 sync_config 驱动的 handler ───
# 立法（任务书 83b 点 3）：tier1 九键自 0045 起已是"配置驱动"，真硬编码的只剩这四条 beat；
# 收编=tasks.py 的独立 @app.task 逻辑搬进 engine，beat 条目从 app.py 退役，改由
# sync_config 行 + data_sync_scheduler（300s 扫描 cron）统一调度——与 tier1 同等待遇。
# 收编后一律经 sync()：拿到防重 SyncLock、sync_log 留痕、失败告警、游标三态，不再各写一套。

def _sync_static_list(cfg: dict, end_date: str, backfill_from: str | None = None,
                      progress_cb: Callable | None = None) -> dict:
    """静态标的清单同步（F-DATA-004）——原 `tasks.static_list_sync` 收编（批 83b）。

    拉 `pro.stock_basic`（在市）→ upsert `static_symbols`（退市标记由 delisted 列保留，
    本路径只写在市行）。原实现语义照搬：网络拉取在事务外 + executemany 一次提交
    （2026-08-21 盘点重灾 #1：原为"开事务→事务内网络拉取 5400 行→逐行 upsert"）。
    """
    kind, sub, _tbl = _LITERAL_SUPPLY["static_symbols"]
    prov = _provider_of(cfg)
    from src.data_platform.rate_limit import rate_limit_context
    _ds = _get_rate_ds(prov)
    pulled = 0
    try:
        adapter = _get_supply_adapter(cfg)   # 批 107：拉取经 adapter（原 `_get_pro` 直连已移除）
        with rate_limit_context(_ds, "stock_basic"):
            df = adapter.fetch_supply(kind, sub, fields="ts_code,name,industry")
            _ds.record_usage(api_calls=1, api_name="stock_basic", provider=_ds.provider)
    except Exception as e:
        return {"pulled": 0, "saved": 0, "start": end_date,
                "failed_dates": [f"pull:{type(e).__name__}:{str(e)[:60]}"],
                "expected_days": 1, "actual_days": 0}
    if df is None or df.empty:
        return {"pulled": 0, "saved": 0, "start": end_date,
                "failed_dates": [], "expected_days": 0, "actual_days": 0}
    pulled = len(df)
    rows = [(r["ts_code"], r.get("name", "") or "", r.get("industry", "") or "")
            for r in df.to_dict("records")]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO static_symbols (ts_code,name,industry,list_status,delisted) "
                "VALUES (%s,%s,%s,'L',false) "
                "ON CONFLICT (ts_code) DO UPDATE SET name=EXCLUDED.name,"
                "industry=EXCLUDED.industry,list_status='L',delisted=false,updated_at=now()",
                rows)
        conn.commit()
    return {"pulled": pulled, "saved": len(rows), "start": end_date,
            "failed_dates": [], "expected_days": 1, "actual_days": 1}


def _sync_convertible_terms(cfg: dict, end_date: str, backfill_from: str | None = None,
                            progress_cb: Callable | None = None) -> dict:
    """可转债条款数据同步（D3）——原 `tasks.convertible_terms_sync` 收编（批 83b）。

    拉活跃可转债清单 → 逐只 `pull_cb_basic` → upsert `convertible_terms`。
    **保留原语义**：只取前 50 只（原代码 `bonds[:50]`——条款接口慢，单轮限量，
    靠每日重复覆盖）；逐只失败只记 failed 不中断整轮。
    """
    from src.data_platform.rate_limit import rate_limit_context
    kind, sub, _tbl = _LITERAL_SUPPLY["convertible_terms"]
    prov = _provider_of(cfg)
    adapter = _get_supply_adapter(cfg)   # 批 107：拉取经 adapter（原直连 pull_convertible_bonds/pull_cb_basic）
    _ds = _get_rate_ds(prov)
    try:
        with rate_limit_context(_ds, "cb_basic"):
            df_bonds = adapter.fetch_supply(kind, sub)      # 全量清单（纯读 df，取 ts_code）
            _ds.record_usage(api_calls=1, api_name="cb_basic", provider=_ds.provider)
        bonds = df_bonds["ts_code"].tolist() if df_bonds is not None and not df_bonds.empty else []
    except Exception as e:
        return {"pulled": 0, "saved": 0, "start": end_date,
                "failed_dates": [f"pull_list:{type(e).__name__}:{str(e)[:60]}"],
                "expected_days": 1, "actual_days": 0}
    # 轮转覆盖（修"每天固定前50、其余永不更新"）：按上次同步日距起点天数取偏移，环形选50只，
    # ~24 天轮完全部清单。清单顺序若变不影响最终覆盖，只影响某一轮的组合。
    offset = 0
    _last = cfg.get("last_sync_date")
    if _last and bonds:
        try:
            offset = (date.fromisoformat(str(_last)) - date(2020, 1, 1)).days % len(bonds)
        except (ValueError, TypeError):
            offset = 0
    _batch_n = min(50, len(bonds or []))
    selected = [bonds[(offset + i) % len(bonds)] for i in range(_batch_n)] if bonds else []

    failed: list[str] = []
    saved = 0
    for ts_code in selected:
        try:
            with rate_limit_context(_ds, "cb_basic"):
                df1 = adapter.fetch_supply(kind, sub, ts_code=ts_code)   # 单只条款（纯读 df）
                _ds.record_usage(api_calls=1, api_name="cb_basic", provider=_ds.provider)
            terms = df1.iloc[0].to_dict() if df1 is not None and not df1.empty else {}
            if terms:
                with get_conn() as conn:
                    conn.execute("SELECT 1 FROM convertible_terms LIMIT 1")
                    conn.execute(
                        "INSERT INTO convertible_terms (ts_code, terms, updated_at) "
                        "VALUES (%s,%s,now()) "
                        "ON CONFLICT (ts_code) DO UPDATE SET terms=EXCLUDED.terms, updated_at=now()",
                        (ts_code, jsonb(terms)))
                    conn.commit()
                saved += 1
        except Exception as e:
            failed.append(f"{ts_code}:{type(e).__name__}")
            logger.warning("_sync_convertible_terms 处理 %s 失败: %s", ts_code, e)
            continue
    return {"pulled": len(bonds or []), "saved": saved, "start": end_date,
            "failed_dates": failed, "expected_days": 1,
            "actual_days": 1 if not failed else 0,
            "note": f"清单{len(bonds or [])}只，本轮条款覆盖 {offset}~{offset + _batch_n - 1}（轮转）"}


def _make_pool_handler(full: bool):
    """池内深度数据 handler 工厂（批 83b 收编 last 两条 beat）。

    full=False=5 分钟增量轮（`pool_data`）；full=True=周日全量校准
    （`pool_data_full_calibrate`，无视游标窗口，游标照常推进）。两条同源不同参，
    故用工厂同 `_make_tier1_handler`/`_make_full_rebuild_handler` 先例，不写 if 分派。

    返回值适配 sync() 的 handler 契约：标的数→rows_pulled（原口径：sync_log.rows_pulled
    存标的数，`routes/sync.py` progress 端点按此展示）；逐标的错误→failed_dates（触发
    partial 终态 + 失败告警）；`log_status` 透传原实现的状态词（timeout/skipped——
    见 sync() 内的口径说明）。
    """
    def _handler(cfg: dict, end_date: str, backfill_from: str | None = None,
                 progress_cb: Callable | None = None) -> dict:
        from .pool_data import _ROUND_LOG_STATUS, run_pool_sync
        r = run_pool_sync(cfg, full=full)
        return {"pulled": r.get("symbols", 0), "saved": r.get("saved", 0),
                "start": end_date, "failed_dates": list(r.get("errors") or []),
                "expected_days": None, "actual_days": None,
                # idle（无池标的）=正常等待态，不伪装 success 0/0（修 40 轮空转假象）
                "log_status": (_ROUND_LOG_STATUS.get(r.get("status"))
                               or ("skipped" if r.get("status") == "idle" else None)),
                "note": r.get("reason") or ""}
    return _handler


_MINUTE_FREQ = {"astock_minute": "1min", "astock_minute_5min": "5min"}


def _save_bars(rows: list[tuple]) -> int:
    """写入 bar_1D 表。批 71：旧 validate_bar_quality 坏调用（传 rows 恒 AttributeError 被吞，
    自引入 0 次成功）已删——质量校验上移至持 Tushare 原生 df 的调用侧（_log_bar_quality）。"""
    if not rows:
        return 0
    from src.data_platform.db import save_bars_overwrite
    return save_bars_overwrite("1D", rows)


def _quality_snapshot(df, label: str) -> dict | None:
    """跑一次质量校验（fail-soft：异常只 warning、返回 None，绝不阻入库）。

    批 134：`_log_bar_quality`（per-symbol，逐 issue）与 `sync_all`（全量，只累计）
    共用本函数——避免两处各写一遍 try/except 与 import。
    """
    try:
        from src.data_platform.adapters.tushare_adapter import validate_bar_quality
        return validate_bar_quality(df)
    except Exception as e:
        logger.warning("[quality] %s 校验器异常（不阻入库）: %s", label, e)
        return None


def _log_bar_quality(df, label: str) -> None:
    """per-symbol 质量校验（fail-soft；issues 一行一条——量小，观察期查询口径不变）。

    批 134：校验语义已改（删断点/跳空，见 `validate_bar_quality` docstring）；**全量重建路径
    不走本函数**——它只在 `sync_all` 里累计成一条摘要（见 `quality.summarize`）。
    """
    q = _quality_snapshot(df, label)
    if not q:
        return
    for issue in q.get("issues") or []:
        logger.warning("[quality] %s %s", label, issue)


# 批 72 v2 #6：质量校验 label 词表映射（沿用批 71——观察期查询零改动）。
# per-symbol 三调用方只传 kind 词形（astock/etf/cb，源自 _PER_SYMBOL_META）——sub_kind
# 词形（stock/convertible）到不了本 map（base.py fetch 面 label 内联不经此 map）。
_QUALITY_LABEL_OF = {"astock": "bar_daily", "listed_fund": "listed_fund_daily", "cb": "cb_daily"}


def backfill_adj_factor(start_date: str | None = None, end_date: str | None = None,
                        progress_cb: Callable | None = None) -> dict:
    """回填 bar_1D 的 adj_factor（A/B-F1：历史全 NULL）。

    按交易日拉全市场因子 → 批量 UPDATE（只填 NULL 行，不覆盖非空）。
    E/F 盲审修订（2026-08-18）：
    - **只扫股票行**（F-S1：adj_factor 接口实测只含沪深京股票，场内基金因子在 fund_adj、转债无——
      不限定则回填永不收敛且每次全量空转 ~4h）
    - **范围谓词**（F-F1：`ts::date=%s` 用不上索引实测 3.68s/日，`ts>=d AND ts<d+1` 0.20s/日，18x）
    - updated 用 cursor.rowcount 真实受影响行数（F-S3：提交行数虚报含 0 命中）
    - **降级容错**（积分未到账）：首个交易日因子接口返回 None 即返回 degraded 状态，
      不抛异常——积分到账后重新触发即可。
    """
    from datetime import date as _date
    from datetime import timedelta as _td

    from src.data_platform.data_source import TushareDataSource, get_data_source
    from src.data_platform.rate_limit import rate_limit_context
    from src.data_platform.schema import to_vt_symbol
    # 批 83b：显式 tushare 例外（P2）。adj_factor 是 Tushare 独有接口（pull_adj_factor），
    # 本函数也无 cfg 可读 provider（手动/定时回补入口，非 sync_config 驱动）。此处
    # `get_data_source("tushare") or TushareDataSource()` 是 tushare 自身"DB 无行→.env"
    # 的合法回退，**不是**串源（provider 就是 tushare）。与 index_daily 的例外同理。
    ds = get_data_source("tushare") or TushareDataSource()
    adapter = _get_kline_adapter({})   # 复权因子默认 tushare

    with get_conn() as conn:
        sql = ("SELECT DISTINCT (ts AT TIME ZONE 'Asia/Shanghai')::date FROM bar_1d WHERE adj_factor IS NULL "
               # 只扫股票行：asset_static_info 是 A 股静态表（场内基金/转债不在其中）
               "AND symbol IN (SELECT DISTINCT REPLACE(REPLACE(REPLACE(ts_code,'.SH','.XSHG'),"
               "'.SZ','.XSHE'),'.BJ','.BJSE') FROM asset_static_info)")
        params: list = []
        if start_date:
            sql += " AND (ts AT TIME ZONE 'Asia/Shanghai')::date >= %s"
            params.append(start_date)
        if end_date:
            sql += " AND (ts AT TIME ZONE 'Asia/Shanghai')::date <= %s"
            params.append(end_date)
        cur = conn.execute(sql + " ORDER BY 1", params)
        dates = [r[0] for r in cur.fetchall()]
    if not dates:
        return {"status": "success", "days": 0, "updated": 0, "reason": "无 NULL 因子行（股票范围）"}

    updated = 0
    done = 0
    for d in dates:
        d = _date.fromisoformat(str(d)) if isinstance(d, str) else d
        next_d = d + _td(days=1)
        td = d.strftime("%Y%m%d")
        # 限速（限流治理吸收）：原 sleep(0.3) → 三级可调（默认档同为 0.3s）
        with rate_limit_context(ds, "adj_factor"):
            fdf = adapter.pull_adj_factor(trade_date=td)
        if fdf is None:
            return {"status": "degraded", "days": len(dates), "processed": done, "updated": updated,
                    "reason": "复权因子接口不可用（积分未到账？）——已处理 %d/%d 日，到账后重新触发续填" % (done, len(dates))}
        if not fdf.empty:
            rows = [(float(f), to_vt_symbol(tc), d, next_d)
                    for tc, f in zip(fdf["ts_code"], fdf["adj_factor"]) if pd.notna(f)]
            if rows:
                with get_conn() as conn:
                    with conn.cursor() as cur:   # 池化连接无 executemany，走 cursor（同 db.py 模式）
                        cur.executemany(
                            "UPDATE bar_1d SET adj_factor=%s WHERE symbol=%s "
                            "AND ts >= %s AND ts < %s AND adj_factor IS NULL",
                            rows)
                    conn.commit()
                    rc = cur.rowcount
                    updated += rc if isinstance(rc, int) and rc > 0 else 0   # F-S3：真实受影响行数（驱动 -1/异常防御）
        done += 1
        if progress_cb:
            progress_cb(done, len(dates), td)
    return {"status": "success", "days": len(dates), "processed": done, "updated": updated}


# ═══ 批 101：加密（币安 USDT-M 永续）日线 · 批 102b：OKX 永续日线 ═══
# 两所共用同一条 crypto bar 链（本工厂 + `_crypto_end`/`_crypto_base_start`），差异只在 adapter（源侧）与
# 配置行（sync_id / 表 / 调度）。与 A 股族的**三处结构性差异**（写在代码边上，避免下一个人
# 按 A 股心智改它）：
# 1) **形态**＝按标的 × 时间窗（crypto 无「全市场单日」概念）⇒ 不走 `_sync_via_kind` 逐日批路径；
# 2) **日历**＝连续轴（无 trade_cal）⇒ 不用 `_trade_dates_in_range` / `freq="B"`；
# 3) **限速**＝批量站/公共 API 无 weight 模型（币安＝静态文件 CDN；OKX＝IP 级窗口，由 adapter
#    自持）⇒ **刻意不套 `rate_limit_context`**：`_get_rate_ds(<provider>)` 无 DB 行会回落
#    tushare 兜底源并告警「串源风险」（把加密下载计进 tushare 的熔断器是错的）。

# ═══════════ 批 108·步 3：窗口下界三地板（设计 §5.1 / 裁定 B·H）═══════════

# ⚠️ 裁定 B（「任务列为准 + kind 默认作默认值来源」）在本批的**落地形态**：kind 默认由
# **迁移 0139 的 seed（任务列）** 承担（`index_daily` / `astock_basic` 的绝对起点），
# 代码侧**不设** kind 默认表。理由（架构）：kind 级默认若取**相对**值（如「前推 7 天」），
# 它就是设计 §5.1 点名要消灭的**假首跑地板**——「用一个假值同时冒充 inception 与 retention」
# 换了个名字回来，且会**静默**把窗口压成滚动区间（甚至压空 ⇒ `start > end` 无声 no-op）；
# 而 minute 族的 kind 级**绝对**起点**不存在自然值**（要「从哪一分钟起负责」是**策略**，
# 只能逐任务声明）。⇒ 未声明 `retention` 就是**「从源头全要」**这个可读的语义。
# 连带（**启用前必读**）：`astock_minute` / `astock_minute_5min` 现为 `enabled=false` 且游标
# 为 NULL ⇒ 开用前**必须**先显式填 `retention`（否则首跑＝2010 起的全部分钟）。

# 三地板全空时的**有界**兜底（配响亮告警——不静默退化成全史）。
_WINDOW_FALLBACK_DAYS = 30


def _ymd(s) -> date:
    """`'YYYY-MM-DD'` / `'YYYYMMDD'` / `date` → `date`。"""
    if isinstance(s, date):
        return s
    t = str(s).strip().replace("-", "").replace("/", "")
    return date(int(t[:4]), int(t[4:6]), int(t[6:8]))


def _sparse_cursor_end(end_date: str, failed_dates: list) -> str:
    """批 171d-D 稀疏成功闸：failed 空 ⇒ end_date；非空 ⇒ min(日期形失败)-1（落非交易日
    无害——自然日语义，各族起点按自然日 +1 推进）。非日期粒度失败串过滤后为空 ⇒ 保持
    end_date（重拉语义）。"""
    _days = sorted(f.split(":")[0] for f in (failed_dates or [])
                   if len(f) >= 8 and f[:8].isdigit())
    if not _days:
        return end_date
    return (_ymd(_days[0]) - timedelta(days=1)).strftime("%Y%m%d")


# ── 批 171d-C：稠密族游标派生化（D31 §3——写侧 min(收口, max(local)) 结构收口）──
# 派生族清单＝12 族：原 _CAP_EMIT_IDS 9 族（tier1 稠密 5 + via_kind/jq 4）＋ bar 6 族的
# 无 keyed/cursor 成员 3（171d-A 已补 cursor_upto 键）。**加密 8 族暂缓**（连续轴、无日历
# 语义——维持现状游标）。守门＝tests/test_batch171a_cursor_cap.py 双断言 + test_batch171d_c.py。
_DERIVED_CURSOR_IDS: frozenset[str] = frozenset({
    "astock_daily", "listed_fund_daily", "cb_daily", "astock_daily_jq",
    "stk_limit_sync", "moneyflow_sync", "margin_detail_sync", "st_list_sync", "cyq_perf_sync",
    "index_daily", "astock_minute", "astock_minute_5min",
})
# 派生查询声明：sid -> (表, SQL——单行单列返回 YYYYMMDD 串或 None)。
# bar 族（bar_1d/1min/5min）＝族谓词（SM category 域）+ ORDER BY ts DESC LIMIT 1（idx_*_ts
# 索引，dev 实测 45ms/9ms/4ms；max() 聚合形态 1.4s Parallel Seq Scan 不可用）；tier1 ＝
# max(trade_date)（text 8 位数字典序＝日期序，小表 7-40ms）；bar_index ＝ LIMIT 1（无谓词）。
_DERIVED_MAX_SQL: dict[str, tuple[str, str]] = {
    "astock_daily": ("bar_1d",
                     "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_1d "
                     "WHERE symbol IN (SELECT vt_symbol FROM security_master "
                     "WHERE category='stock') ORDER BY ts DESC LIMIT 1"),
    "astock_daily_jq": ("bar_1d",  # 同 stock 域（jq×tushare 多写者：max=并集末日，P2-1 声明）
                        "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_1d "
                        "WHERE symbol IN (SELECT vt_symbol FROM security_master "
                        "WHERE category='stock') ORDER BY ts DESC LIMIT 1"),
    "listed_fund_daily": ("bar_1d",
                          "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_1d "
                          "WHERE symbol IN (SELECT vt_symbol FROM security_master "
                          "WHERE category='listed_fund') ORDER BY ts DESC LIMIT 1"),
    "cb_daily": ("bar_1d",
                 "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_1d "
                 "WHERE symbol IN (SELECT vt_symbol FROM security_master "
                 "WHERE category='convertible') ORDER BY ts DESC LIMIT 1"),
    "index_daily": ("bar_index",
                    # 批 171d-C 步4 A-P0：连接池 pin TimeZone=UTC（db.py 批 56b），bar_index.ts
                    # 为上海零点（=前日 16:00 UTC）——裸 to_char(ts) 恒渲染早一天 ⇒ 游标每轮
                    # 被压低一天（dev 实证：utc=20261105 / sh=20261106）。必须 AT TIME ZONE
                    # 'Asia/Shanghai' 与其余 6 条 bar SQL 对齐。
                    "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_index "
                    "ORDER BY ts DESC LIMIT 1"),
    "astock_minute": ("bar_1min",
                      "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_1min "
                      "WHERE symbol IN (SELECT vt_symbol FROM security_master "
                      "WHERE category='stock') ORDER BY ts DESC LIMIT 1"),
    "astock_minute_5min": ("bar_5min",
                           "SELECT to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') FROM bar_5min "
                           "WHERE symbol IN (SELECT vt_symbol FROM security_master "
                           "WHERE category='stock') ORDER BY ts DESC LIMIT 1"),
    "stk_limit_sync": ("stk_limit", "SELECT max(trade_date) FROM stk_limit"),
    "moneyflow_sync": ("moneyflow", "SELECT max(trade_date) FROM moneyflow"),
    "margin_detail_sync": ("margin_detail", "SELECT max(trade_date) FROM margin_detail"),
    "st_list_sync": ("st_list", "SELECT max(trade_date) FROM st_list"),
    "cyq_perf_sync": ("cyq_perf", "SELECT max(trade_date) FROM cyq_perf"),
}


def _local_max(sync_id: str) -> str | None:
    """派生族本地数据末日（YYYYMMDD | None）——写侧收口的**唯一**读取口（D31 §3）。

    三 None 语义（批 C 三护栏，A/B 审合并裁定）：
    - **空域 None**（查询成功但域 0 行——max() 聚合返 NULL，如 bar_5min 现状）⇒ 返 None
      ⇒ 调用方**不收口**（防 None 传染游标写 NULL 全窗循环；未同步族正常态**不告警**——
      A-P1-1：告警会在启用前每轮误响）；
    - **查询失败/超时**（statement_timeout=5000 护栏）⇒ 返 None + warning ⇒ fail-open 原值
      （171 留痕纪律——禁静默）；
    - 非 `_DERIVED_CURSOR_IDS` 族 ⇒ None（不查——禁用族零成本不变式：派生读点只在
      sync() 终态链，enabled=f 不进 sync() 体内 ⇒ 不跑查询）。
    """
    spec = _DERIVED_MAX_SQL.get(sync_id)
    if spec is None:
        return None
    _tbl, sql = spec
    try:
        with get_conn() as conn:
            conn.execute("SET LOCAL statement_timeout=5000")
            r = conn.execute(sql).fetchone()
        return (str(r[0]) if r and r[0] else None)
    except Exception as e:
        logger.warning("派生收口本地 max 读取失败（%s/%s）⇒ 本轮不收口: %s", sync_id, _tbl, e)
        return None


# ── 批 171d-A：单轮最大跨度（D31 §5 裁定 5）──


def _clamp_span(start: str, end: str, max_days: int | None) -> tuple[str, str, bool]:
    """`(start, effective_end, truncated)`——`effective_end = min(end, start+max_days-1)`（含两端）。

    `max_days is None ⇒ 不夹取`（0/负数**不进本函数**——防线在 `_get_config` 回落链：
    非正整数/不可解析 ⇒ 回落 366+warning，0 是手滑不是「无限制」，D31 裁定 5 防的正是它）。
    日期算术一律经 `_ymd`+timedelta（禁新写 str 解析——防第三套日期算式）。"""
    if max_days is None:
        return start, end, False
    d_end = _ymd(end)
    eff = min(d_end, _ymd(start) + timedelta(days=max_days - 1))
    return start, eff.strftime("%Y%m%d"), eff < d_end


def _next_from(effective_end: str, failed_dates: list | None,
               last_success_date: str | None = None) -> str:
    """截断轮续跑起点——**单一判定源**（禁各站点自写推法，批 171 判定单源纪律）：
    keyed 族有 `last_success_date` ⇒ 取之；否则有失败日 ⇒ `min(failed)`（==连续成功末日+1，
    重拉首个失败日——upsert 幂等）；无失败 ⇒ `effective_end+1`。入参 failed 须已过
    **日期形态闸**（8 位纯数字——minute/index 的 "sym:err" 粒度在调用侧过滤）。"""
    if last_success_date:
        return last_success_date
    if failed_dates:
        return min(failed_dates)
    return (_ymd(effective_end) + timedelta(days=1)).strftime("%Y%m%d")


# 哨兵：区分「未传 inception」与「显式传 None（未知）」（`_window_floors` 的批量预取口）。
_UNSET = object()


def _window_floors(adapter, kind: str, cfg: dict, *, sym: str | None = None,
                   inception: object = _UNSET,
                   ) -> tuple[date | None, list[dict]]:
    """**三方地板取 max**：`max(inception, retention, source_earliest)`（设计 §5.1）。

    返回 `(地板日 | None, 排除段登记)`；`None` ⇒ 三源皆未声明（调用方须给有界缺省 + 告警）。

    - **inception**（生命周期主档）：仅 per-symbol 族有，取 **`sm_inception(sym)`**（SM 单一真源，
      裁定 G①／批 110 收编——原读 `adapter.symbol_inception` 活体，该活体只有 OKX 有实现，
      使 binance/tushare/joinquant 恒 `None`、窗口下界静默退化）；`None` ＝ **显式「未知」**
      （裁定 F，禁用源可达性冒充）。`sym=None` ⇒ 家族级（per-date 族本就没有逐个标的的
      生命周期 ⇒ 该族只能靠 `retention` ＋ 源界，设计 §九.7）。
      ⚠️ **`sym` 的形态＝`vt_symbol`**（含交易所后缀，如 `BTCUSDT.BINANCE`）——SM 按该键精确查
      （模糊匹配＝第二真源）。crypto 拉取路径的 `list_symbols()` 返回**源侧形态**，调用方须先
      `_vt_of_source()` 转换。
    - **retention**（策略）：`sync_config.retention`（任务级，裁定 B）；未声明 ⇒ kind 默认。
    - **source_earliest**（源属性）：`adapter.available_range(kind)[0]`（批 108·步 1 硬契约）——
      **未实现即响亮抛** `NotImplementedError`（禁以 today/(None,None) 冒充）。

    `inception` kwarg 显式传入时**不再查 SM**（`_UNSET` ⇒ 内部查 `sm_inception(sym)`）——
    `_reconcile_symbols` 用 `_sm_universe` **批量预取**的 `list_date` 传入，**消除 per-symbol 的
    N+1**（读取规模契约：成本由 scope 数决定，不由标的数决定）。

    排除段登记（设计 §5.3「**封顶不得静默**」，只在该段非空时登记）：
    - `unreachable` ＝ `[inception, source_earliest)`：**存在**但批量源不可达（源界绑定）；
    - `policy_discard` ＝ `[lo_known, floor)`：`lo_known`=已知下界 max(inception, source_earliest)，
      `floor`=四源 max（inception/日期型retention/source_earliest/全局floor）——这段我们**主动不保留**（带理由）。
      ⚠️ 判据用**已知下界**而非仅 inception——否则 inception 未知的源（裁定 F）在 retention
      截窗时永不登记（步骤 4 盲审必修-2）；胜出地板可能是日期型 retention 或全局 floor，
      reason 注明来源。
    ⚠️ 本批只**登记 + 日志**（进 handler 返回体 `excluded`）；落表 `sync_gap` ＝ 批 109。
    """
    if inception is _UNSET:
        inception = sm_inception(sym) if sym is not None else None
    src_lo, _src_hi = adapter.available_range(kind)      # fail-loud 硬契约（批 108·步 1）
    ret = cfg.get("retention")
    ret_s = ret.strftime("%Y-%m-%d") if ret else None

    known = {k: _ymd(v) for k, v in (("inception", inception), ("retention", ret_s),
                                     ("source_earliest", src_lo),
                                     # 批 171d-B：第四源全局地板（max 语义——深史任务的
                                     # 浅 retention 也被顶住；NULL 任务时第四源独担）。
                                     ("floor_default", cfg.get("_floor_default"))) if v}
    floor = max(known.values()) if known else None

    excl: list[dict] = []
    # 批 109：登记项带 `symbol`（`''`＝家族级，per-symbol 调用给出标的）——落表
    # `sync_gap` 时它是 scope 键的一部分（UNIQUE＝sync_id+symbol+gap_start）。
    _sym = sym or ""
    if inception and src_lo and _ymd(src_lo) > _ymd(inception):
        excl.append({"kind": "unreachable", "symbol": _sym,
                     "from": str(inception), "to": str(src_lo),
                     "reason": f"{getattr(adapter, 'provider', '?')} 源可达下界（实测）"})
    # 批 108 步 4 盲审必修-2：`policy_discard` 判据＝「已知下界」而非仅 `inception`。
    # `retention` 抬升下界时，`[已知下界, retention)` 段是**我们主动不保留**（§5.3「封顶不得静默」）。
    # 只用 `inception` 会让**inception 未知的源**（裁定 F：Binance 落 NULL）在 `retention`
    # 截窗时**永不登记**（静默封顶）——实例 `binance_perp_hourly`（retention 2026-09-29
    # vs source 2019-12-31、inception NULL ⇒ 静默弃约 7 年）。
    _lower = [_ymd(v) for v in (inception, src_lo) if v]
    lo_known = max(_lower) if _lower else None
    # 批 171d-B：policy_discard 单源改判据——「胜出地板 > 已知下界 ⇒ 一段 [lo_known, floor)」
    # （原 ret_s 单臂闸在 NULL retention 族永不登记——全局键生效后漏账；单段防双臂重叠
    # 撞 UNIQUE）。reason 注明胜出源；每轮每族 1 条幂等落表（如实预告，非首轮一次）。
    if floor is not None and lo_known is not None and floor > lo_known:
        _src = ("任务 retention" if ret_s and floor == _ymd(ret_s) else
                "全局地板 sync_floor_default")
        excl.append({"kind": "policy_discard", "symbol": _sym,
                     "from": lo_known.isoformat(), "to": floor.isoformat(),
                     "reason": f"{_src} 晚于已知下界（上币日/源界）⇒ 该段为主动不保留（非不存在）"})
    return floor, excl


def _family_start(adapter, kind: str, cfg: dict, fallback_days: int = _WINDOW_FALLBACK_DAYS,
                  ) -> tuple[date, list[dict]]:
    """**家族级**下界 ＝ `max(retention, source_earliest)`（per-date 族；不含 per-symbol inception）。

    三源皆未声明 ⇒ 回退 `fallback_days` 天**并响亮告警**（有界兜底，不静默全史）。
    """
    floor, excl = _window_floors(adapter, kind, cfg, sym=None)
    if floor is None:
        floor = date.today() - timedelta(days=fallback_days)
        logger.warning("窗口下界三源皆未声明（kind=%s sync=%s）⇒ 有界回退 %d 天；"
                       "请补 sync_config.retention 或 adapter.available_range",
                       kind, cfg.get("id"), fallback_days)
    return floor, excl


def _crypto_end(end_date: str, adapter, kind: str) -> date:
    """crypto 窗口上界（含）＝ `min(end_date, today(UTC) − publish_lag(kind))`（设计 §5.1 第四边界）。

    `data.binance.vision` 实测：UTC 当日文件 404、前一日 200 ⇒ 上界须扣发布滞后，否则每轮都把
    「尚未落盘的今天」记成失败日，游标永不动。滞后本身是**源属性**（`adapter.publish_lag`），
    原先只是常量散文里的隐含值——批 108·步 3 搬到接入层（设计 §六「并入 publish_lag」）。

    ⚠️ **上界「扣滞后」≠「已发布」**（批 101b 复核）：实测 UTC 02:46 时 D-1 在全部 interval 上
    仍 404 ⇒ 窗口末日通常仍在**批量站未发布区**。这不是本函数的错（上界必须 ≥ 昨日才不漏），
    而是**游标侧契约**：见 handler「游标＝实际取到数据的最后一日」那段。

    **日界（批 102b）**：「UTC 锚定」是两所**必须一致**的口径——币安日线本就是 UTC 日界；
    OKX 的 `bar=1D` 是 **UTC+8** 日界，故 `OkxAdapter` 一律 `bar=1Dutc` 对齐。
    **两源日界不同裸混一张 `bar_1d` 是静默错位**，一致性是前提而非风格。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    return min(_ymd(end_date),
               _dt.now(_tz.utc).date() - _td(days=int(adapter.publish_lag(kind))))


# 批 157：盘中档分段预算（秒）——每段扫描完在段边界检查；预算尽则本任务收尾，
# 余段由下轮增量接力（游标=reached）。取 soft(3600) 的一半：段正常完成+终态收尾余量充足。
_SEGMENT_BUDGET = 1800.0


def _segment_window(start: date, end: date) -> list[tuple[date, date]]:
    """窗口切分为「整月段+残日段」（批 157）——月包优化保留（>90 天走 monthly ZIP 的
    adapter 路径在整月段上自然生效），残日段短小快扫。升序返回。

    例：2026-09-20 ~ 2026-10-28 ⇒ [(09-20, 09-30), (10-01, 10-28)]（首残日+尾残日，
    中间无整月则合一）。纯 2 天窗不切（调用方 (end-start).days>=2 已挡，本函数对
    任意窗给正确结果）。
    """
    if start > end:
        return []
    segs: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        # 本月剩余
        if (cur.year, cur.month) == (end.year, end.month):
            segs.append((cur, end))
            break
        nxt = (date(cur.year, cur.month, 28) + timedelta(days=5)).replace(day=1)
        segs.append((cur, min(nxt - timedelta(days=1), end)))
        cur = nxt
    return segs


def _crypto_base_start(cfg: dict, backfill_from: str | None, adapter, kind: str,
                       ) -> tuple[date, list[dict]]:
    """crypto **家族级**窗口下界：游标在 ⇒ 游标＋1；无游标 ⇒ 三方地板（设计 §5.1）。

    ⚠️ **本批（步 3）之前**无游标时给 `end − first_run_days + 1`（首跑 30/7/1 天）——那是
    **假首跑地板**（「用一个假值同时冒充 inception 与 retention」，设计 §5.1），已换掉：
    crypto 族游标**从未闭合**（`last_sync_date` 全 NULL）⇒ 首跑下界＝`max(retention, 源界)`，
    即 **F-1「首跑即全史」**（全史由 `retention` 声明裁短，不由假天数裁）。
    """
    fam, excl = _family_start(adapter, kind, cfg)
    if backfill_from:
        return max(_ymd(backfill_from), fam), excl      # 回补显式起点，仍受地板夹（源拿不到更早）
    last = cfg.get("last_sync_date")
    if last:
        return _ymd(last) + timedelta(days=1), excl
    return fam, excl


# sync_id → (kind, sub_kind, freq)
#   kind/sub_kind = `fetch_supply` 分派键（与 sync_kind_config 归置行**必须一致**，由
#     tests/test_batch101b_* 的真库对账钉守——代码是声明面，DB 行不是第二真源）
#   freq = 内部 K 线频率；**同时是 `bar_{freq.lower()}` 表名后缀**（db.save_bars 的
#     insert 模板即如此），故 pg_table 不需要在代码里再写一遍
#   ⚠️ 批 108·步 3：原第 4 元 `first_run_days`（假首跑地板）已删——首跑下界改由
#     `max(inception, retention, source_earliest)` 决定（见 `_crypto_base_start`）。
_BINANCE_BAR_SPECS: dict[str, tuple[str, str, str]] = {
    "binance_perp_daily": ("bar_daily", "perp", "1D"),
    "binance_perp_hourly": ("bar_minute", "perp", "1h"),
    "binance_perp_1min": ("bar_minute", "perp", "1min"),
    "binance_perp_15min": ("bar_minute", "perp", "15min"),
}

# 批 116：OKX 永续盘中三档（0134 范式功能验证档——manual 调度，cron 化＝用户显式决策）。
# freq 同时是 bar_{freq.lower()} 表名后缀（同上注释）；retention 下界在迁移 0159。
_OKX_BAR_SPECS: dict[str, tuple[str, str, str]] = {
    "okx_perp_hourly": ("bar_minute", "perp", "1h"),
    "okx_perp_1min": ("bar_minute", "perp", "1min"),
    "okx_perp_15min": ("bar_minute", "perp", "15min"),
}

# 「整个窗口都落在批量站未发布尾区」的容忍天数（见 handler 内 0 行判定）。
# ⚠️ 与 `publish_lag` 的**分工**：`publish_lag` 定**窗口上界**（源属性）；本常量只定
# 「0 行算**正常等待**还是**故障**」的**归类阈值**。上界搬走后本常量只剩归类职责，故保留。
_CRYPTO_TAIL_GRACE = 2

# 批 105：partial 冻结时游标回退的**下限**（相对窗口 end 的天数）——防 ratchet：
# 若某标的**永久**失败（下架/停牌态漏过滤），冻结语义会让重拉窗逐日增大；
# 卡在 `end-10d` 让单轮重拉有界（≈11 天 × 全标的），更老的洞靠人工 backfill（告警已响）。
_PARTIAL_FREEZE_MAX_DAYS = 10


def _sm_upsert_crypto(adapter, syms) -> None:
    """批 108·步 2：crypto 永续的**身份 + 生命周期**写入 `security_master`（裁定 A / G①）。

    行形状（13 列，见 `SMClient.upsert_rows`）：

    - `market='crypto'`、`exchange=adapter.venue`（`BINANCE`/`OKX`）、`category='perp'`
    - `session_id='crypto_247'`、`trade_phase='T+0'`（crypto 24/7 连续、当日可平）
    - `list_date = adapter.symbol_inception(sym)`——**真上币日**；不可得 ⇒ `None`
      （**显式「未知」**，裁定 F：禁用源可达性/首行数据冒充；对账按 `uncertain` 处理）
    - `vt_symbol = <源符号>.<venue>`（与 `to_bar_rows` 的落库形态同源，防 SM 与 bar 表两套键）

    **为什么在拉取前写**：元数据与拉取成败无关，且**对账需要期望集**——即使本轮全窗 0 行
    （OKX 7/485 那种「某标的整窗无数据」），SM 也须已有该标的，否则期望集为空 ⇒ **对账看不见它**。

    ⚠️ **元数据可得性（本批边界，挂账 G-4）**：`multiplier`（合约面值）/ `tick_size`（最小变动）
    在**批量站拿不到**（Binance `fapi` 被墙 ⇒ 无 `exchangeInfo`；OKX `instruments` 有
    `ctVal`/`tickSz` 但未接线）。⇒ 当前落**列默认值**（1 / 0.01），对 crypto **目前零消费者**
    （消费方是回测费用/限价对齐，均未接 crypto）故无实害；但**语义上是近似**，
    接 crypto 回测/交易前必须补真值。
    """
    venue = adapter.venue
    if not venue:
        # 单交易所源的 adapter 必须声明 venue——否则 vt_symbol 拼不出、SM 行全脏
        raise RuntimeError(f"{adapter.provider} adapter 未声明 venue（crypto SM 写入必需）")
    rows = []
    for sym in syms:
        s = str(sym)
        vt = s if s.upper().endswith("." + venue) else f"{s}.{venue}"
        rows.append((vt, "crypto", venue, "perp", None, None, None,
                     1, 0.01, "T+0", adapter.symbol_inception(sym), None, SM_SESSION_CRYPTO))
    _sm_upsert(rows)


def _make_crypto_bar_handler(sync_id: str, kind: str, sub_kind: str, freq: str,
                             *, label: str, enum_hint: str,
                             freeze_on_partial: bool = False):
    """工厂：crypto 永续 bar 族 handler（批 101 币安；批 102b 泛化到 provider 无关）。

    `label`＝日志/错误里的源名（`binance`/`okx`）；`enum_hint`＝符号枚举失败的可能原因
    （币安＝S3 list；OKX＝instruments 接口）。**只此两处 provider 差异**——其余逻辑
    （窗口、游标、失败可见性、回补 overwrite）两所完全同构，故一条实现，不复制两份。

    **窗口（批 108·步 3）**：上界＝`today(UTC) − publish_lag`；下界＝家族级
    `max(retention, source_earliest)`（`_crypto_base_start`），再 **per-symbol** 叠
    `max(., inception(sym))`（设计 §5.1「标的×日」；inception 未知 ⇒ 家族起点）。原「首跑给 N 天」
    的假地板已删——`retention` 才是「我们关心的最早时点」的表达口。

    **游标契约（批 101b 修正，勿回退）**：`cursor_upto` ＝ **实际取到数据的最后一日**，
    而不是窗口上界。原实现取窗口上界（`end_s`），与批量站的发布滞后叠加后**必然吃日成洞**：

      08:30 北京 = 00:30 UTC 跑 ⇒ `end = min(end_date, UTC 昨日)` = D-1；但实测 D-1 的文件
      此刻**还没发布**（2026-10-06 02:46 UTC 复核：10-05 在全部 interval 上仍 404）。
      于是该轮 D-1 取到 0 行，而游标仍被推到 D-1 ⇒ 下一轮 `start = D-1+1 = D`
      ⇒ **D-1 永不重试**（静默数据洞，且 sync_log 记 success）。

    取「实际取到数据的最后一日」后：D-1 未发布 ⇒ 游标停在 D-2 ⇒ 下一轮 `start = D-1`
    自动重试；一旦发布即补齐。稳态落后 1 天，**零洞**。

    **0 行不是必然故障**：窗口整段落进「未发布尾区」（`UTC今日 - start ≤ _CRYPTO_TAIL_GRACE`）
    时，0 行是**正常等待**——标 `log_status='skipped'` 而非 `failed`（否则每次调度都刷一条
    假告警，真故障会被淹没）。窗口更长却 0 行＝真异常，照旧进 `failed_dates`。

    **partial 冻结（批 105）**：二轮补拉后**仍有**失败标的 ⇒ `freeze_on_partial=True` 的
    同步（**日线档**）游标**退回窗口起点前一日**（下限 `end - _PARTIAL_FREEZE_MAX_DAYS`，
    防 ratchet），下一轮整窗重拉自动补缺。动机：102b 首跑 7/485 标的失败而游标照推 ⇒
    首跑 30 天窗**永久缺失**（下轮只补 1 天）。日线档 cron 日频，冻结最多一天一重试，
    无风暴；**分钟/小时档保持无条件推进**（G-S1：高频 beat × 冻结＝整窗重拉风暴，
    宁可窗口洞靠告警暴露）。backfill 不冻结（sync() 对回补本就不推游标）。
    """
    def _handler(cfg: dict, end_date: str, backfill_from: str | None = None,
                 progress_cb: Callable | None = None) -> dict:
        from datetime import datetime, timezone

        from src.data_platform.db import save_bars, save_bars_overwrite
        adapter = _get_supply_adapter(cfg)
        end = _crypto_end(end_date, adapter, kind)
        start, _fam_excl = _crypto_base_start(cfg, backfill_from, adapter, kind)
        # 批 171d-C（D31 §1 遗留项，B-P2-2/A-P2-3 三钉）：单轮最大跨度接入——span 按
        # **family 起点**算（`_crypto_base_start` 的 start，非 per-symbol `_start_of`——
        # 分段 :1595 起点同源）；接线位＝end/start 定型后、`start>end` 早退之前（date↔串
        # 进出镜像 jq :3041 形态）。截断只出 clamped.span；next_from=span_end+1（连续轴
        # 续跑点良定义，与其他七站点截断反馈对称——FE 续跑钮可用）。
        _s, _e, _trunc = _clamp_span(start.strftime("%Y%m%d"),
                                     end.strftime("%Y%m%d"), cfg.get("_max_span_days"))
        if _trunc:
            end = _ymd(_e)
        _span_end_s = end.strftime("%Y%m%d")
        start_s, end_s = start.strftime("%Y%m%d"), _span_end_s
        # 批 171d-C 出具（回补轮——FE 续跑钮）+ 171 收官件补（增量轮留痕 A-P2-7）：
        # 增量轮截断不出 next_from（游标=reached 数据驱动自愈，续跑钮错配反而有害），
        # 但须出 clamped.span 供 sync_log note「截断曾发生」可追溯（禁静默）。
        _clamped_extra: dict = {}
        if _trunc:
            if backfill_from:
                _clamped_extra = {"clamped": {"floor": None, "span": True, "span_end": _span_end_s},
                                  "next_from": (_ymd(_span_end_s) + timedelta(days=1)).strftime("%Y%m%d")}
            else:
                _clamped_extra = {"clamped": {"floor": None, "span": True, "span_end": _span_end_s}}
        if start > end:
            return {"pulled": 0, "saved": 0, "start": start_s, "failed_dates": [],
                    "expected_days": 0, "actual_days": 0, "cursor_upto": end_s,
                    **_clamped_extra}

        syms = adapter.list_symbols()
        if not syms:
            # 符号枚举失败必须**响亮**：静默返回 0 行会让 sync() 记 success 并推进游标
            # （＝把整段窗口的数据洞掩埋）。raise 走 sync() 的 except → error + 游标不动 + 告警。
            raise RuntimeError(f"{label} 符号枚举为空（{enum_hint}）")
        # 批 108·步 2（裁定 A）：标的身份/生命周期入 SM——**在拉取前**写，与拉取成败无关。
        # 元数据独立于数据；且**对账需要期望集**：某标的整窗 0 行时 SM 仍须有它（否则看不见）。
        # fail-soft（_sm_upsert 内部吞异常记 warning），不阻断主同步。
        _sm_upsert_crypto(adapter, syms)
        total = len(syms)
        pulled = saved = 0
        failed: dict[str, str] = {}   # sym → 首轮错误（dict 便于二轮补拉按标的清账）
        reached = ""      # 实际取到数据的最后一日（游标真值，见上方契约）
        # V2 写口径单源：全路径恒 overwrite（幂等 upsert，上游修正历史也能覆盖本地旧值）。
        # backfill_from 参数仅决定拉取范围/游标，不影响写口径。
        write = save_bars_overwrite
        # 排除段登记（§5.3）：per-symbol inception 才产出 → 按 (symbol, kind, from, to) 去重
        excl: dict[str, dict] = {
            f"{e.get('symbol', '')}|{e['kind']}|{e['from']}|{e['to']}": e for e in _fam_excl}

        def _start_of(sym: str) -> date:
            """per-symbol 下界 ＝ `max(家族起点, inception(sym))`（设计 §5.1「标的×日」）。

            inception 未知（裁定 F）⇒ 家族起点（**不**用源可达性冒充上币日）。
            顺带把该标的的 `policy_discard`/`unreachable` 段登记收上来。

            批 110：`_window_floors` 的 `sym` 语义＝ **`vt_symbol`**（SM 按该键精确查 inception；
            `sm_inception` 是裁定 G① 的唯一可读点）。此处 `sym` 是**源侧形态**（`list_symbols()`
            的返回），须先 `_vt_of_source` 转换——两者是不同键空间（`BTCUSDT` vs `BTCUSDT.BINANCE`）。
            """
            vt = _vt_of_source(sym, getattr(adapter, "venue", None))
            f, ex = _window_floors(adapter, kind, cfg, sym=vt)
            for e in ex:
                excl.setdefault(f"{e.get('symbol', '')}|{e['kind']}|{e['from']}|{e['to']}", e)
            return max(start, f) if f else start

        def _pull_one(sym: str, seg_end: date, seg_end_s: str) -> None:
            nonlocal pulled, saved, reached
            s0 = _start_of(sym)
            if s0 > seg_end:
                return        # 该标的下界晚于本段上界（如新上币）⇒ 本段无作业，非失败
            df = adapter.fetch_supply(kind, sub_kind, symbol=sym,
                                      start=s0.strftime("%Y%m%d"), end=seg_end_s, freq=freq)
            if df is not None and not df.empty:
                rows = adapter.to_bar_rows(df, freq)
                if rows:
                    pulled += len(rows)
                    saved += write(freq, rows)
                    day = max(r[2] for r in rows)      # r[2]=ts（UTC aware）
                    ds = day.strftime("%Y%m%d")
                    if ds > reached:
                        reached = ds

        # 批 157：区间分段——盘中档（freeze=False 族）长窗按「整月+残日」切段，段边界查预算
        # （_SEGMENT_BUDGET）；已扫段的游标=该段内实际取到数据的末日（reached 契约不变），
        # 增量下轮自动从新游标续——时限从此不构成威胁。freeze 档（日线）不切分段
        # （整窗零漂移——A 审 P0：冻结锚 end-N 与分段互噬）。
        segments: list[tuple[date, date]] = [(start, end)]
        if not freeze_on_partial and (end - start).days >= 2:
            segments = _segment_window(start, end)
        # 步4盲审（A-P1-3/B 同源）：backfill 模式**禁用段预算**——回补不推游标，预算静默截断会让
        # 多段回补永远从段 0 重扫（旧版超时是 loud error，截断比它更难察觉）。回补退回软时限兜底。
        _budget_on = len(segments) > 1 and not backfill_from
        seg_budget_left: float | None = _SEGMENT_BUDGET if _budget_on else None
        _seg_t0 = datetime.now(timezone.utc)
        # 步4盲审 P0（A/B 同撞）：已扫末段边界——预算中断后二轮补拉若用全窗 end，单个失败
        # 标的补拉成功即把 reached 推到 end ⇒ 游标越过未扫段=永久洞。补拉/游标全部钳到已扫段。
        _scanned_hi, _scanned_hi_s = end, end_s
        for _seg_idx, (_seg_lo, _seg_hi) in enumerate(segments):
            if seg_budget_left is not None and _seg_idx > 0 and seg_budget_left <= 0:
                break   # 本任务段预算尽：已扫段照走（reached/failed 已记账），余段下轮增量接力
            _seg_hi_s = _seg_hi.strftime("%Y%m%d")
            for i, sym in enumerate(syms, 1):
                try:
                    _pull_one(sym, _seg_hi, _seg_hi_s)
                except Exception as e:
                    # 批 157：软时限**直抛**（不吞）——crypto 拉取主循环此前会把它记成 per-symbol
                    # 失败继续下一标的，一路跑到 hard SIGKILL（10-30 两证：97.3%/95.6% 死于 hard
                    # 而非 soft）。窄捕获先于通用 except，形态照抄 :2494（_repull_symbol 先例）。
                    # 直抛走 sync() except：游标写回旧值（段内已 commit 数据不丢）。
                    if (_CelerySoftTimeLimit is not None
                            and isinstance(e, _CelerySoftTimeLimit)):
                        raise
                    failed[sym] = f"{type(e).__name__}:{str(e)[:40]}"
                if progress_cb and _seg_idx == 0:
                    # 批 157：progress 只发首段（多段重复枚举=进度倒跳；段级进度走 segments_done/total）
                    progress_cb(i, total, sym)
            _scanned_hi, _scanned_hi_s = _seg_hi, _seg_hi_s   # 段完整扫过（G-S1：failed 照推）
            if seg_budget_left is not None:
                seg_budget_left -= (datetime.now(timezone.utc) - _seg_t0).total_seconds()
                _seg_t0 = datetime.now(timezone.utc)

        # 批 105 二轮补拉：首轮失败标的**立即**各重试一次（不 sleep——瞬时抖动大多秒级自愈，
        # 而 sleep 会把全任务时长乘进去；adapter 内部已有 2/4/8s 退避兜着间隔）。成功即清账。
        if failed:
            for sym in list(failed):
                try:
                    _pull_one(sym, _scanned_hi, _scanned_hi_s)   # 盲审 P0：钳已扫段上界，防游标越窗
                    failed.pop(sym, None)
                except Exception as e:
                    if (_CelerySoftTimeLimit is not None
                            and isinstance(e, _CelerySoftTimeLimit)):
                        raise      # 批 157：软时限直抛（同首轮，二轮补拉也不吞）
                    failed[sym] = f"{type(e).__name__}:{str(e)[:40]}"

        # 游标契约（批 105 扩展，逐字见工厂 docstring「partial 冻结」段）：
        # 无残留失败 ⇒ 实际取到数据的最后一日（批 101b 契约不变）；
        # 有残留失败且 freeze_on_partial 且非 backfill ⇒ 冻结回窗口起点前一日（带 ratchet 下限）。
        if failed and freeze_on_partial and not backfill_from:
            freeze_floor = end - timedelta(days=_PARTIAL_FREEZE_MAX_DAYS)
            cursor = (max(start, freeze_floor) - timedelta(days=1)).strftime("%Y%m%d")
        else:
            cursor = reached or (start - timedelta(days=1)).strftime("%Y%m%d")
        log_status = None
        if pulled == 0 and not failed:
            if (datetime.now(timezone.utc).date() - start).days <= _CRYPTO_TAIL_GRACE:
                log_status = "skipped"    # 整窗未发布＝正常等待（上游 T+1 滞后），非故障
            else:
                # 「全窗口 0 行」但窗口足够长 ⇒ 异常态（上游不可达 / 路径变更）——勿静默成功
                failed["no_rows"] = "窗口内 0 行（上游不可达 / T+1 未落盘 / 窗口压空）"
        failed_list = [f"{sym}:{err}" for sym, err in sorted(failed.items())]
        logger.info("%s %s %s~%s：%d 标的，拉 %d 行，存 %d 行，失败 %d（游标 %s）",
                    label, sync_id, start_s, end_s, total, pulled, saved, len(failed_list), cursor)
        out = {"pulled": pulled, "saved": saved, "start": start_s,
               "failed_dates": failed_list, "expected_days": None,
               "actual_days": total - len(failed_list), "cursor_upto": cursor,
               **_clamped_extra}
        if log_status:
            out["log_status"] = log_status
        if excl:
            # §5.3：排除段**必须登记**（policy_discard＝主动不保留 / unreachable＝源不可达）——
            # 它们**不是缺口**，绝不进 failed_dates（否则误触发告警）。落表 sync_gap 属批 109。
            out["excluded"] = sorted(excl.values(), key=lambda e: (e["kind"], e["from"]))
            logger.warning("%s %s：排除段登记 %d 条 %s（非缺口；批 109 落 sync_gap）",
                           label, sync_id, len(out["excluded"]),
                           [(e["kind"], e["from"], e["to"]) for e in out["excluded"][:5]])
        return out

    _handler.__name__ = f"_sync_{sync_id}"
    return _handler


_BINANCE_ENUM_HINT = "S3 list 不可达或返回异常"
_sync_binance_perp_daily = _make_crypto_bar_handler(
    "binance_perp_daily", *_BINANCE_BAR_SPECS["binance_perp_daily"],
    label="binance", enum_hint=_BINANCE_ENUM_HINT,
    freeze_on_partial=True)      # 批 105：日线档 partial 冻结（分钟/小时档不冻结＝G-S1）
_sync_binance_perp_hourly = _make_crypto_bar_handler(
    "binance_perp_hourly", *_BINANCE_BAR_SPECS["binance_perp_hourly"],
    label="binance", enum_hint=_BINANCE_ENUM_HINT)
_sync_binance_perp_1min = _make_crypto_bar_handler(
    "binance_perp_1min", *_BINANCE_BAR_SPECS["binance_perp_1min"],
    label="binance", enum_hint=_BINANCE_ENUM_HINT)
_sync_binance_perp_15min = _make_crypto_bar_handler(
    "binance_perp_15min", *_BINANCE_BAR_SPECS["binance_perp_15min"],
    label="binance", enum_hint=_BINANCE_ENUM_HINT)

# ── 批 102b：OKX 永续日线（同一条 crypto bar 链，仅 adapter 与 label 不同） ──
# 首跑 30 天与币安日线同档（「功能验证档」的量级；全史走 backfill_from，下界待 prod 实测后
# 才写进 sync_config.retention——**当前 NULL**，见迁移 0136/0139 的说明）。
_sync_okx_perp_daily = _make_crypto_bar_handler(
    "okx_perp_daily", "bar_daily", "perp", "1D",
    label="okx", enum_hint="instruments 接口不可达或返回异常（含代理出口未配/不通）",
    freeze_on_partial=True)      # 批 105：日线档 partial 冻结（102b 首跑 7/485 缺窗的直接教训）


# ── 批 116：OKX 永续盘中三档（同链工厂；freeze_on_partial 不带——分钟/小时档 G-S1 惯例，
#    partial 由日线档下轮兜底；调度压力见任务文件：1min 一轮≈12min 经代理限频） ──
_sync_okx_perp_hourly = _make_crypto_bar_handler(
    "okx_perp_hourly", "bar_minute", "perp", "1h", label="okx",
    enum_hint="instruments 接口不可达或返回异常（含代理出口未配/不通）")
_sync_okx_perp_1min = _make_crypto_bar_handler(
    "okx_perp_1min", "bar_minute", "perp", "1min", label="okx",
    enum_hint="instruments 接口不可达或返回异常（含代理出口未配/不通）")
_sync_okx_perp_15min = _make_crypto_bar_handler(
    "okx_perp_15min", "bar_minute", "perp", "15min", label="okx",
    enum_hint="instruments 接口不可达或返回异常（含代理出口未配/不通）")


# ═══════════════════════════════════════════════════════════════════════════════
# 批 109：分族对账 ＋ **输出闭环**（设计 §7.1 分族治法 / §7.2 输出闭环 / §5.3 / §5.4）
#
# 母设计双盲审① P1：**对账若只产报告、无消费者＝等于没做**。本节的每个输出都指名消费者：
#   - per-date（主路径）：同步收尾做**日期级差集** → **内联重拉** → 仍缺 ⇒ 落 `sync_gap('open')`
#     ＋ 聚合告警（消费者＝`sync()` 的日志/告警）；
#   - per-symbol（旁路）：标的级差集 → 落表 ＋ 告警 ＋ **限频重拉**（beat 周日 03:33）；
#   - `excluded`（批 108 只记日志的 `policy_discard`/`unreachable`）：升级为**落表终态**。
#
# 🔴 **`sync_gap` 是派生视图，不是第二真源**（设计 §7.2 明写）：真源＝数据表本身 ＋ 生命周期
#   主档（SM）＋ 窗口边界规则。⇒ **禁止**任何窗口/期望集计算读 `sync_gap`——禁读闸＝
#   `tests/test_batch109_sync_gap.py::TestNoBackflowGate`（同文件内含**跨模块符号泄漏**扫）。
# ═══════════════════════════════════════════════════════════════════════════════

# 五态（与迁移 0140 的 CHECK 同源）。`open` ＝ 已检出未补齐的**合法持续态**；终态四态 ＝
# **不再重拉**的出口（`closed` 补齐 / `unreachable` 源不可达 / `policy_discard` 主动不保留 /
# `uncertain` 期望集不可信）。「存量缺口」指标 ＝ `state='open'` 行数（§7.2）。
SYNC_GAP_STATES: tuple[str, ...] = ("open", "closed", "unreachable", "policy_discard", "uncertain")
# 非终态＝视图式同步「集合差」的作用域：`open` 待补 ＋ `uncertain` **可恢复**（复审 R1：
# 覆盖恢复后必须能翻正，否则 fresh 库首跑全 uncertain 后成历史永久盲区）
_SYNC_GAP_LIVE_STATES: tuple[str, ...] = ("open", "uncertain")
# 两类语义**互不覆盖**（撞同一锚 ⇒ 只告警不改写：「不得静默」）——缺口主张 vs 排除段登记
_SYNC_GAP_CLAIM_STATES: tuple[str, ...] = ("open", "uncertain")
_SYNC_GAP_EXCLUDED_STATES: tuple[str, ...] = ("unreachable", "policy_discard")

# 快照 age 阈值（自然日）：SM 列表快照超此 age ⇒ 期望集不完整 ⇒ `uncertain(reason='stale_source')`
# （设计 §5.4 第一行；§九.1「依赖倒置」的闭合口——inception 是派生数据，快照过期即系统性漏报）。
_SNAPSHOT_STALE_DAYS = 7

# 批 171a·D1 → 171d-C → 171 收官件：**cursor_cap 全链退役**——12 族游标走派生收口
# （sync() 读侧单源 min `_local_max`），出具/痊愈 DEL/逃逸闸代码已删。本常量**恒空保留**
# 两用：①`_sparse_cursor_end` docstring 历史语义锚；②防未来 D1 复活的反向守门断言
# （test_batch171a d1 钉 `== frozenset()`——若有人回填白名单即红）。Valkey 旧键
# `sync:cap_freeze:*` 7d TTL 自然过期，无清理动作。
_CAP_EMIT_IDS: frozenset[str] = frozenset()
# per-symbol 限频重拉：`open` 行 pull_count < 此值 **且** 距 `last_seen` ≥ 1 天 ⇒ 按缺口区间重拉
_GAP_REPULL_MAX = 3
_GAP_REPULL_MIN_INTERVAL_DAYS = 1
# 聚合告警样本段数（整轮至多 1 条，只对**本轮新 open** 响铃——防首跑全史场景告警风暴）
_SYNC_GAP_ALERT_SAMPLE = 5

# per-symbol 对账范围（旁路低频）。**只纳「缺＝预期日无数据」可判定的时序族**（设计 §5.2）：
#   sync_id -> (kind, sub_kind, freq, table, 日期时区, SM category)
# ⚠️ `pool_data`（income/balancesheet/cashflow/股东族）**不纳**——其「缺」不是「预期日无数据」
#   （按公告日不定期到达、无逐日期望）⇒ 日期级差集对它**不适用**，强纳即产**假缺口**。
#   设计 §7.1 的枚举带了它，但 §5.2 的「缺的定义」在判据层级上更先——本批按 §5.2 收窄，
#   差异记入任务文件（Q6 待裁）。
_RECONCILE_SYMBOL_SCOPE: dict[str, tuple[str, str | None, str, str, str, str]] = {
    "binance_perp_daily": ("bar_daily", "perp", "1D", "bar_1d", "UTC", "perp"),
    "binance_perp_hourly": ("bar_minute", "perp", "1h", "bar_1h", "UTC", "perp"),
    "binance_perp_1min": ("bar_minute", "perp", "1min", "bar_1min", "UTC", "perp"),
    "binance_perp_15min": ("bar_minute", "perp", "15min", "bar_15min", "UTC", "perp"),
    "okx_perp_daily": ("bar_daily", "perp", "1D", "bar_1d", "UTC", "perp"),
    # 批 116：OKX 盘中三档（对账 scope——缺则 per-symbol 对账静默跳过）
    "okx_perp_hourly": ("bar_minute", "perp", "1h", "bar_1h", "UTC", "perp"),
    "okx_perp_1min": ("bar_minute", "perp", "1min", "bar_1min", "UTC", "perp"),
    "okx_perp_15min": ("bar_minute", "perp", "15min", "bar_15min", "UTC", "perp"),
    "astock_minute": ("bar_minute", None, "1min", "bar_1min", "Asia/Shanghai", "stock"),
    "astock_minute_5min": ("bar_minute", None, "5min", "bar_5min", "Asia/Shanghai", "stock"),
    # 批 171d-D（DEF-05）：A 股日线入 per-symbol 对账 scope——171b 停牌净化/delist 截断
    # 预置口由此激活；DEF-07 早闸（标的数>预算⇒跳族）在 SM 读后前置。
    "astock_daily": ("bar_daily", "stock", "1D", "bar_1d", "Asia/Shanghai", "stock"),
}


# ═══════════════════════════════════════════════════════════════════════════════
# 批 110：**对账判据地基**（母设计 §八.5 的门控判据从散文变可判定；方案 v3）
#
# 三条并列目标（缺一不算成功）：① 每轮落结构化摘要 ⇒ 判据**可自动判定**；② 成本由 **scope 数**
# 决定、不由数据量决定（真批量）；③ 「哪些 scope 的 inception 真值可读」是**显式声明**且被
# 互证闸与真实可及性**互证**。**本批不删冻结**（R0：判据四者皆缺时删＝摘安全网）。
# ═══════════════════════════════════════════════════════════════════════════════

# 判据「**连续 N 轮**同缺口」的 N（R3 定值）：周频 ⇒ 4 轮 ≈ 1 个自然月，覆盖 `publish_lag`
# 迟发布与周末/节假日两类边界。**落点＝代码常量**（母设计 §三「同类任务共享 ⇒ 代码按 kind 给默认」；
# §四 DB 承载物清单**不含**任何判据阈值）——但**必须进可观测摘要**（N7），否则判据不可复核。
_GAP_JUDGE_ROUNDS: int = 4

# 显式声明「inception 真值**结构性不可得**」的 scope（裁定 F）。当前＝4 个 binance perp scope
# （`fapi` 被墙 ⇒ `onboardDate` 不可得 ⇒ SM `list_date` 结构性 NULL，事实 6/9）。
# **互证闸**（`_reconcile_symbols`）在 SM 快照**新鲜**时比对「有 symbol 且 `list_date` 空」的
# **实测集**与该**声明集**：不等 ⇒ 声明失真（可能是「一条路径现已可及」或「快照抖动」）⇒ 告警。
# ⚠️ 只在新鲜时评估（stale ⇒ `unverified`，**不判**）——避免把「瞬时探不到」误判为结构性未知。
_RECONCILE_UNKNOWN_INCEPTION: frozenset[str] = frozenset({
    "binance_perp_daily", "binance_perp_hourly", "binance_perp_1min", "binance_perp_15min",
})

# 本轮该 scope 的**落表行数**上界（**按 kind/family 给**——daily 与 minute 量级差三四个数量级，
# 单值必致「minute 恒漏报」或「daily 无保护」）。**语义钉死＝落表行数**（**不**约束扫描量——扫描
# 量须先读才知，不可预算）。超阈 ⇒ **不落该 scope 的缺口主张** ＋ 告警 ＋ 摘要标 `budget_exceeded`。
# ⚠️ **显名取舍：用漏报换稳定**——该 scope 当轮缺口不报，以**告警**替代**静默**；且其判据
# **不许过门**（与覆盖率<1 同制）。astock_minute 族一旦启用，`bar_1min` 每标行数远大于日线
# ⇒「启用前先评估对账体量」是前置条件。
_GAP_ROW_BUDGET: dict[str, int] = {"bar_daily": 5_000, "bar_minute": 50_000}

# SM 覆盖率「**长期**」低（≥ 此连续轮数）⇒ 响亮告警（v3 V7）：防「一次刷新网络抖动写 `None`
# 且**未恢复**」使缺口被 §5.4 **永久静默抑制**（抑制本是安全网，失修即变盲区）。
_SM_COVER_STALE_ROUNDS: int = 2

# 轮次身份（严格单调）的 Valkey 键：`INCR` ⇒ 每轮入口无条件推进一次。
_ROUND_KEY = "reconcile:round"
# 覆盖率低轮次计数的 Valkey 键前缀（跨轮「连续」计数）。
_COVER_LOW_KEY = "reconcile:cover_low"


def _vt_of_source(sym: str, venue: str | None) -> str | None:
    """源侧符号 ＋ venue → `vt_symbol`（与 `_sm_upsert_crypto` **同源拼法**）；venue 缺失 ⇒ `None`。

    crypto 的 `list_symbols()` 返回**源侧形态**（binance `BTCUSDT`／okx `BTC-USDT-SWAP`），
    而 SM 主键是 `vt_symbol`（`*.BINANCE`／`*.OKX`）——两者是不同键空间，**必须显式转换**
    （`sm_inception` 按 vt_symbol 精确查，不做模糊匹配：模糊匹配＝第二真源）。
    """
    if not venue:
        return None
    s = str(sym)
    return s if s.upper().endswith("." + venue) else f"{s}.{venue}"


def _next_round_id() -> int | None:
    """本轮对账的**轮次身份**（严格单调）：Valkey `INCR reconcile:round`。不可用 ⇒ `None`。

    **为什么必须是「无条件推进的序号」而非墙钟**（v3 V1 核心）：
    ① 裸 Unix 秒在 beat **周频**下手动重跑**可达同秒** ⇒ 碰撞（双计/误判）；
    ② NTP 回拨可非单调；
    ③ DB `MAX(last_hit_round)+1` 派生在「该轮**所有** scope 均未写行」（全族跳过）时**不推进**
       ⇒ 断档被当连续（**假过门**）。
    Valkey 的**失效方向安全**：丢 ⇒ 计数回退 ⇒ `last_hit_round != round_id-1` ⇒ **复位** ⇒
    只推迟过门，不产生假过门。**不可用 ⇒ `None`** ⇒ 该轮**只观测不判定**（判据不过门）＋ 摘要标注。
    """
    try:
        from src.quant_common.redis_client import business_redis
        return int(business_redis(socket_timeout=5, socket_connect_timeout=5).incr(_ROUND_KEY))
    except Exception as e:
        logger.warning("对账轮次 id 不可得（Valkey）⇒ 本轮只观测不判定: %s", e)
        return None


def _bump_cover_low(sync_id: str, low: bool, round_id: int | None) -> int | None:
    """覆盖率低的**连续轮次**计数（Valkey，跨轮）。`low` ⇒ 累加；否则清零。不可用 ⇒ `None`。

    ⭐ **断档复位（批 110 步 4 盲审 P1-5，与 `hit_rounds` 同构）**：只有
    `last_cover_round == round_id-1`（上一**评估**轮就是上一轮）才累加，否则**归 1**。

    为什么不能只靠「不低时清零」（原实现）：该 scope **整轮未被评估**时（未配置/已禁用 ⇒
    `continue`；V6「SM 无该族 symbol」⇒ `continue`）本函数**根本不被调用** ⇒ 计数被**冻结**
    ⇒ 下次评估跨过未评估轮继续累加 ⇒ `streak >= _SM_COVER_STALE_ROUNDS` 被**跨过断档**满足
    ⇒ **假告警**。这正是 V1 立项的同一反例（「中间整轮跳过 ⇒ 断档被当连续」）在 V7 上的复发；
    状态标记必须连**维护语义（何时累加/何时复位）**一起写死——字段存在 ≠ 判据闭合。

    `round_id is None`（Valkey 不可用）⇒ 不维护、不告警（返回 `None`，失效方向＝少报）。
    """
    if round_id is None:
        return None
    try:
        from src.quant_common.redis_client import business_redis
        r = business_redis(socket_timeout=5, socket_connect_timeout=5, decode_responses=True)
        key = f"{_COVER_LOW_KEY}:{sync_id}"
        last_key = f"{_COVER_LOW_KEY}:{sync_id}:last_round"
        if not low:
            r.delete(key)
            r.delete(last_key)
            return 0
        prev = r.get(key)
        last = r.get(last_key)
        streak = (int(prev) + 1) if (prev is not None and last is not None
                                     and int(last) == round_id - 1) else 1
        r.set(key, streak)
        r.set(last_key, round_id)
        return streak
    except Exception as e:
        logger.warning("覆盖率低计数不可得（Valkey，%s）: %s", sync_id, e)
        return None


def _gap_judge(stats: dict, scope_rows: list[tuple], round_id: int | None,
               *, suppressed: bool = False) -> dict:
    """判据计算（**纯函数，无 IO**）：本轮**误报证据**（R2）＋ **连续命中分布**（R3）。

    返回 `{"hit_ge_n": int, "false_evidence": {...}, "by_anchor": [...]}`。

    `stats` ＝ 本轮该 scope 的聚合统计（`opened/reopened/closed/new/uncertain_*`）；
    `scope_rows` ＝ 本轮写完后该 scope 的行 `(symbol, gap_start, state, hit_rounds, last_hit_round)`。

    **R2「零误报」只覆盖可自动判定的两类**（**P-2 已删**——它会把主同步补齐后的**正常
    `closed`** 误判为误报）：
      - **P-1 同轮振荡**：同一锚本轮既 `opened` 又 `closed`（自相矛盾）；
      - **P-3 抑制失效**：`uncertain` 的本轮仍产出 `open`/`new`（代码不应到达）。
    ⚠️ **诚实边界（第四类判不了）**：「主张了不存在的缺口」且**行为自洽**的误报，本判据**看不见**
    ——须靠**金标准对照**（批 105 的 OKX 7 标的）在步 8 集成观察里核。本函数**不**假装能判它。

    **判定式**：`hit_rounds >= _GAP_JUDGE_ROUNDS`（**复位已自证连续**——`_sync_gap_sync` 维护时
    `last_hit_round == round_id-1` 才累加，否则归 1；故 `== 本轮` 冗余，仅作摘要断言）。

    ⭐ **门控合取（批 110 步 4 盲审 P1-1；落地方案 §产出B「`budget_exceeded` 的 scope 其判据
    不许过门（与覆盖率<1 同制）」）**：`suppressed=True` ⇒ **本轮不构成「命中」** ⇒ `hit_ge_n=0`
    且 `judged=False`。取值面＝**该轮本轮主张被抑制**：
      - `budget_exceeded`（`:2364` 把 `gaps_map` 全置 `None`）——此时行**保持 `open` 且
        `hit_rounds` 保留旧值**，故不显式归零就会「拿旧值过门」；
      - `sm_covered < sm_total`（部分标的 `inception` 结构性未知、被 §5.4 抑制）。
    （`round_id is None`（Valkey 不可用）与 `stale_source` 两路**已天然闭合**：前者由
    `round_id is not None` 条件，后者因全族转 `uncertain` ⇒ 无 `open` 行可数——不必入 `suppressed`。）

    ⚠️ **诚实边界（R2 的实测修正，批 110 步 4 盲审 C3/D1）**：`false_evidence` 两类（P-1/P-3）
    在 `_sync_gap_sync` 的**单分支结构**下**结构不可达**（同一 `(symbol, anchor)` 一轮内只走
    opened/closed/uncertain **之一**）⇒ 它们是**防御性哨兵**（防将来重构引入该缺陷），
    **不构成自动误报门**。「零误报」的实质核验在**第四类金标准对照**（步 8 集成观察）。
    """
    # 三集**必须同形态**（`(symbol, anchor)`）：`new` 是 `(sym, a, e)`、`closed_anchors`/
    # `uncertain_anchors` 是 `(sym, a)`。若 `opened` 取裸锚 `a`，则 `opened & closed` 与
    # `uncertain & opened` **恒为空集**（str vs tuple 永不相等）⇒ 两类误报检测器**静默失效**
    # （判据绿而实无保护）。批 110 自查由 `TestFalseEvidence` 抓出。
    opened = {(s, a) for s, a, _e in (stats.get("new") or [])}
    closed = set(stats.get("closed_anchors") or [])
    uncertain = set(stats.get("uncertain_anchors") or [])
    by_anchor = [{"symbol": r[0], "gap_start": r[1], "state": r[2],
                  "hit_rounds": r[3], "last_hit_round": r[4]} for r in scope_rows]
    blocked = round_id is None or suppressed
    hit_ge_n = 0 if blocked else sum(
        1 for r in scope_rows
        if r[2] == "open" and int(r[3] or 0) >= _GAP_JUDGE_ROUNDS)
    return {
        "hit_ge_n": hit_ge_n,
        "judged": not blocked,
        "suppressed": bool(suppressed),
        "false_evidence": {
            # P-1：同轮振荡（同锚既 opened 又 closed）
            "same_round_oscillation": sorted(opened & closed),
            # P-3：抑制失效（uncertain 的本轮仍产主张）
            "suppress_leak": sorted(uncertain & opened),
        },
        "by_anchor": by_anchor,
    }


def _gap_span(spans: list[str], sample: int = _SYNC_GAP_ALERT_SAMPLE) -> str:
    """告警/日志用短串：前 N 项 + 其余计数（整轮聚合，不逐条刷）。"""
    head = "; ".join(spans[:sample])
    return head + (f" …(+{len(spans) - sample})" if len(spans) > sample else "")


def _to_segments(missing: list[str], ordered_expected: list[str]) -> list[tuple[str, str]]:
    """缺日 → **连续段**（按**期望集顺序**合并：期望集相邻 ⇒ 同段，非交易日不切开）。

    与 `_find_gaps` 同构但**不沿用其语义**：`_find_gaps` 从「本地首日」起扫（对**整窗 0 行**的
    标的天然失明），对账必须从**窗口下界**起扫——整窗 0 行的标的正是要抓的对象。
    """
    if not missing:
        return []
    idx = {d: i for i, d in enumerate(ordered_expected)}
    pos = sorted(idx[d] for d in missing if d in idx)
    if not pos:
        return []
    segs: list[tuple[str, str]] = []
    s = p = pos[0]
    for cur in pos[1:]:
        if cur == p + 1:
            p = cur
            continue
        segs.append((ordered_expected[s], ordered_expected[p]))
        s = p = cur
    segs.append((ordered_expected[s], ordered_expected[p]))
    return segs


def _local_dates(table: str, date_expr: str, where: str = "",
                 params: tuple = ()) -> set[str] | None:
    """本地已有日期集合（**对账的唯一读取口**）。不可判 ⇒ `None`（fail-closed ⇒ uncertain）。

    `None` 的来源：表不存在（未建/未上产）、查询失败、连接异常。**不得**退化成空集——空集会被
    当成「一天都没有」⇒ 全窗口假缺口。对账侧 fail-closed，与拉取侧的 fail-open 相对（§5.4）。
    """
    sql = f"SELECT DISTINCT {date_expr} FROM {table}"
    if where:
        sql += f" WHERE {where}"
    try:
        with get_conn() as conn:
            cur = conn.execute(sql, params)
            return {r[0] for r in cur.fetchall() if r[0]}
    except Exception as e:
        logger.warning("对账本地日期读取失败（table=%s）⇒ 该 scope 转 uncertain: %s", table, e)
        return None


def _local_dates_map(table: str, date_expr: str, symbols: list[str],
                     since: str | None = None,
                     ) -> dict[str, set[str]] | None:
    """**scope 级一次**取本地日期集：`{symbol: {date}}`（**读取规模契约**：不逐标的往返）。

    与 `_local_dates(table, date_expr, "symbol=%s", (sym,))` **语义等价**（后者是单标的 SQL 版，
    仍是 per-date 族的口）——等价性由 `test_batch110_reconcile_scale.TestBatchEquivalence` 钉住：同一表同一表达式下，`_local_dates_map(...).get(sym, set())` 必须逐值等于单标的 `_local_dates`。

    批 171h（DEF-06）：`since`＝YYYYMMDD 下界（家族级地板——`_window_floors(sym=None)` 口径）。
    语义＝**超集投影**：返回结果仍包含窗内全部行（expected 逐日比对消费，集合超集零语义
    漂移——比 per-symbol inception 更松的下界只多读不改判定）。`None`=零漂移（不加条件，
    逐字现状——家族三源皆未声明时的兜底）。date_expr 复用 to_char YYYYMMDD（8 位定长
    字典序=日期序）。

    不可判 ⇒ `None`（fail-closed ⇒ **整个 scope** 转 `uncertain`）——与 `_local_dates` 同纪律：
    不得退化成「空集」（那会被当成「一天都没有」⇒ 全窗口假缺口）。
    """
    if not symbols:
        return {}
    sql = f"SELECT symbol, {date_expr} FROM {table} WHERE symbol = ANY(%s)"
    params: list = [list(symbols)]
    if since is not None:
        sql += f" AND {date_expr} >= %s"
        params.append(since)
    try:
        with get_conn() as conn:
            cur = conn.execute(sql, tuple(params))
            out: dict[str, set[str]] = {}
            for s, d in cur.fetchall():
                if d:
                    out.setdefault(s, set()).add(d)
            return out
    except Exception as e:
        logger.warning("对账本地日期批量读取失败（table=%s）⇒ 该 scope 转 uncertain: %s", table, e)
        return None


def _upsert_sync_gap(rows) -> dict:
    """写侧**唯一入口**（终态排除段 / 通用单行写）：读-改-写幂等，**不用 `ON CONFLICT` 盲合并**。

    `rows` ＝ 迭代 `(sync_id, symbol, gap_start, gap_end, state, reason)` 六元组。**语义由调用方
    给定**（本函数不做推断——单一职责：落表）。返回计数 `{inserted, reopened, updated, skipped}`。
    """
    stats = {"inserted": 0, "reopened": 0, "updated": 0, "skipped": 0}
    rows = list(rows or [])
    if not rows:
        return stats
    with get_conn() as conn:
        cur = conn.cursor()
        for sync_id, symbol, gap_start, gap_end, state, reason in rows:
            if state not in SYNC_GAP_STATES:
                raise ValueError(f"sync_gap 非法 state={state!r}（合法：{SYNC_GAP_STATES}）")
            stats[_gap_put(cur, sync_id, symbol or "", str(gap_start), str(gap_end),
                           state, reason)] += 1
        conn.commit()
    return stats


def mark_floor_discard(new_floor_iso: str) -> int:
    """floor 改大：把地板前(<new_floor)的 open 缺口行转 policy_discard 终态。

    守门：缺口层写侧符号仅限本文件；UPDATE 按 gap_start 锚点（迁移0140 不变量）。
    """
    from datetime import date as _d
    nf = _d.fromisoformat(new_floor_iso).strftime("%Y%m%d")
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE sync_gap SET state='policy_discard', reason='floor 改大：地板前主动不保留', "
            "closed_at=now() WHERE state='open' AND gap_start < %s", (nf,))
        n = cur.rowcount
        conn.commit()
    return n


def record_repair_gap(sync_id: str, symbol: str, strategy: str, reason: str,
                      profile: dict | None = None) -> None:
    """lazy read-repair 的缺口建议落库（公开包装，守门：缺口层符号仅限 engine）。

    写 `sync_gap` 的 open/uncertain 行 + suggested_strategy/profile（方案 §10.2，双审 P1）。
    """
    from datetime import date as _d
    state = "open" if strategy != "不补" else "uncertain"
    _upsert_sync_gap([(sync_id, symbol, _d.today(), _d.today(), state,
                       f"lazy画像建议:{strategy} 理由:{reason}")])
    # 附加列单独 UPDATE（不污染 _upsert_sync_gap 六元组契约）
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE sync_gap SET suggested_strategy=%s, profile=%s "
                "WHERE sync_id=%s AND symbol=%s AND gap_start=%s",
                (strategy, jsonb(profile or {}), sync_id, symbol, str(_d.today())))
            conn.commit()
    except Exception:  # noqa: BLE001 — 建议列写失败不影响主缺口行
        logger.warning("sync_gap 建议列写入失败（列未迁移？）: %s", sync_id)


def _gap_put(cur, sync_id: str, symbol: str, gap_start: str, gap_end: str,
             state: str, reason: str | None) -> str:
    """写一行（**读-改-写**）。返回 `inserted|reopened|updated|skipped`。

    - 无行 ⇒ INSERT；
    - 同态 ⇒ 只刷 `gap_end/last_seen`；
    - 异态**跨类**（缺口主张 ↔ 排除段登记）⇒ **只告警不改写**：两类语义撞同一锚说明至少一方
      的假设已破，静默覆盖会丢掉任一方的可见性（「不得静默」）；
    - 异态同类 ⇒ 改写；`closed` 再现 ⇒ **重开＝新缺口事件**（`pull_count=0`、`first_seen=now()`、
      `closed_at=NULL`）——真源是数据表，`sync_gap` **不承诺事件历史**。
    """
    cur.execute("SELECT state FROM sync_gap WHERE sync_id=%s AND symbol=%s AND gap_start=%s",
                (sync_id, symbol, gap_start))
    row = cur.fetchone()
    if row is None:
        cur.execute(
            "INSERT INTO sync_gap (sync_id, symbol, gap_start, gap_end, state, reason) "
            "VALUES (%s,%s,%s,%s,%s,%s)", (sync_id, symbol, gap_start, gap_end, state, reason))
        return "inserted"
    prev = row[0]
    if ((prev in _SYNC_GAP_CLAIM_STATES and state in _SYNC_GAP_EXCLUDED_STATES)
            or (prev in _SYNC_GAP_EXCLUDED_STATES and state in _SYNC_GAP_CLAIM_STATES)):
        logger.warning("sync_gap 锚冲突（%s/%s/%s）：既有 %s vs 本次 %s —— 不改写"
                       "（缺口主张与排除段登记互不覆盖）", sync_id, symbol, gap_start, prev, state)
        return "skipped"
    reopened = prev == "closed"
    cur.execute(
        "UPDATE sync_gap SET gap_end=%s, state=%s, reason=%s, last_seen=now(), closed_at=NULL, "
        "first_seen=CASE WHEN %s THEN now() ELSE first_seen END, "
        "pull_count=CASE WHEN %s THEN 0 ELSE pull_count END "
        "WHERE sync_id=%s AND symbol=%s AND gap_start=%s",
        (gap_end, state, reason, reopened, reopened, sync_id, symbol, gap_start))
    return "reopened" if reopened else "updated"


def _anchor(x) -> str:
    """缺口锚点/区间端点 → **唯一形态 `YYYY-MM-DD`**（对账边界归一）。

    对账层内部日期键在**算侧**统一是紧凑 `%Y%m%d`（`_trade_dates_in_range` / `to_char(...,'YYYYMMDD')`
    / `strftime("%Y%m%d")` 三处同源），而**读侧**从 `sync_gap DATE` 列读回 `date` 后经 `.isoformat()`
    带连字符 ⇒ 两者在同一集合里做差集**永不相等**，会把「既有行」误判为「新锚」（假 closed + 假
    open + 假告警）。故在 `_sync_gap_sync` 边界一律归一，使调用方用哪种写法都安全（per-date /
    per-symbol 两族与单测共用此口）。
    """
    return _ymd(x).isoformat()


def _sync_gap_scope_rows(sync_id: str, symbols: list[str]) -> dict[str, list[tuple]]:
    """**一次**读该 scope 的**全部** `sync_gap` 行（含终态）——视图式同步与重拉候选的共同读取口。

    返回 `{symbol: [(gap_start, gap_end, state, pull_count, last_seen, hit_rounds, last_hit_round)]}`
    （日期已 `_anchor` 归一）。

    **为什么读全部状态而非只读非终态**（批 110）：新起点判定要知道「该锚是否落在 `closed` 行上」
    （⇒ reopen 而非 INSERT）或「是否撞排除段登记」（`unreachable`/`policy_discard` ⇒ 只告警不改写）。
    只读非终态会把这两种情形误判为 INSERT ⇒ 撞 UNIQUE（`sync_gap_ident`）而**响亮炸**，或静默
    丢掉排除段可见性。
    """
    out: dict[str, list[tuple]] = {}
    if not symbols:
        return out
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT symbol, gap_start, gap_end, state, pull_count, last_seen, "
            "hit_rounds, last_hit_round FROM sync_gap "
            "WHERE sync_id=%s AND symbol = ANY(%s) ORDER BY symbol, gap_start",
            (sync_id, list(symbols)))
        for r in cur.fetchall():
            out.setdefault(r[0], []).append(
                (_anchor(r[1]), _anchor(r[2]), r[3], r[4], r[5], r[6], r[7]))
    return out


def _repullable_map(prev_map: dict[str, list[tuple]]) -> dict[str, list[tuple[str, str]]]:
    """从 scope 行**内存**筛限频重拉候选：`open` 且 `pull_count < _GAP_REPULL_MAX` 且
    `last_seen` 距 now ≥ `_GAP_REPULL_MIN_INTERVAL_DAYS` 天。

    与 `_list_repullable`（单标的 SQL 版）**语义等价**——批量路径不逐标的查库（读取规模契约）。
    `(now - last_seen).days >= 1` ⇔ SQL 的 `last_seen <= now() - interval '1 day'`（正 timedelta
    的 `.days` 是 floor ⇒ 两者严格等价）。
    """
    from datetime import datetime as _dtm, timezone as _tzz
    now = _dtm.now(_tzz.utc)
    out: dict[str, list[tuple[str, str]]] = {}
    for sym, rows in (prev_map or {}).items():
        cand = [(r[0], r[1]) for r in rows
                if r[2] == "open" and (r[3] or 0) < _GAP_REPULL_MAX
                and r[4] is not None and (now - r[4]).days >= _GAP_REPULL_MIN_INTERVAL_DAYS]
        if cand:
            out[sym] = cand
    return out


def _sync_gap_sync(sync_id: str, *, symbols: list[str], win_map: dict[str, tuple[str, str]],
                   round_id: int | None = None,
                   gaps_map: dict[str, list[tuple[str, str]]] | None = None,
                   uncertain_map: dict[str, str] | None = None,
                   pulled_map: dict[str, list[str]] | None = None,
                   prev_map: dict[str, list[tuple]] | None = None,
                   window_guard: bool = False) -> dict:
    """**视图式全量重同步（scope 级）**：以**本轮现算**为唯一真源，与 scope 内行做**集合差**。

    **读取规模契约（批 110 · 产出 D）**：live 行**一次**读出（`prev_map` 可复用调用方已读的口，
    避免重复往返），随后全程**内存集合运算**，最后**逐锚批量语句**（`executemany`）落库
    ⇒ 往返次数＝**常数**，与**标的数无关**（陈述与验收均不含 O(标的数)）。

    **禁 `ON CONFLICT` 盲合并**（迁移 0140 纪律）：盲合并会把旧行的 `pull_count/last_seen/
    hit_rounds` 带进无关的新缺口 ⇒ 污染「连续 N 轮同缺口」判据。

    唯一算子（设计 §7.2；步 2 双盲审 P0-1 修正、复审 R2 措辞统一；批 110 加**命中维护**）：
    ① 非终态行锚 ∈ 本轮缺口起点集 ⇒ `UPDATE gap_end=本轮现算 / last_seen` ＋ **命中累加/复位**
       （**整值对齐**，**不是**「收缩旧值」——字面「收缩」会回潮 P0-1 的幽灵 open）；
    ② 锚 ∉ ⇒ 置 `closed`（**保留** `hit_rounds/last_hit_round` 供判据读史）——**这同时是
       uncertain 的恢复路径**（复审 R1）；
    ③ 本轮有起点而 scope 无该锚行 ⇒ 无行 INSERT ／ `closed` 行 ⇒ **重开＝新事件**
       （`hit_rounds=1`、`pull_count=0`、`first_seen=now()`、`closed_at=NULL`）／
       排除段登记（`unreachable`/`policy_discard`）⇒ **只告警不改写**（两类语义互不覆盖）。

    **命中维护语义（批 110 核心 · 断档复位）**：
      - 新开/reopen ⇒ `hit_rounds=1`、`last_hit_round=round_id`；
      - 本轮对齐 ⇒ `hit_rounds = hit_rounds+1 if last_hit_round == round_id-1 else 1`；
      - `closed` ⇒ **保留**（判据读史）。
      **为什么必须复位**：`hit_rounds>=N 且 last_hit_round==本轮` **只证「最近一次命中＝本轮」，
      不证「最近 N 轮连续」**。反例：轮 1–4 命中 → 轮 5 该 scope **整轮跳过**（行不动）→ 轮 6–7
      命中 ⇒ `hr=6` 判过门，**实际连续仅 2 轮**。复位（`== round_id-1` 才累加）把它归 1 ⇒ 正确不过门。

    `uncertain_map[sym]` 非空 ⇒ §5.4 **抑制一切缺口主张**：既有非终态行统一转 `uncertain`
    （保留各自区间＝「这段以前判为缺，现在无法判定」）；无行 ⇒ 落一条 scope 级 `uncertain`
    （区间＝`win_map[sym]`）。`gaps_map` 为 `None`、或某 sym **不在其中** ⇒ 该 sym 本轮**未现算**
    （响亮告警 ＋ 只刷 `last_seen`）；`gaps_map[sym] is None` ⇒ 显式「本轮无作业/不主张」（静默）。
    `round_id is None`（Valkey 不可用）⇒ **只观测不判定**（不更新命中列）。

    返回聚合统计：`{opened, reopened, updated, closed, uncertain, new:[(symbol,a,e)],
    closed_anchors:[(symbol,a)], uncertain_anchors:[(symbol,a)]}`。

    `window_guard`（批 171a · D2）：默认 `False`＝**逐字现状**。为 `True` 时按本轮窗口
    `win_map[sym]=(lo,hi)` **夹取既有行**——窗口外既有行**零写入**（不 closed / 不 touch /
    不转 uncertain / 不对齐 / 不 pull / 不因新锚而 INSERT 重开），窗口内语义逐字不变；
    `current` 新锚若落在窗口外**非终态**行的 `[gap_start, gap_end]` 内，也仅从
    INSERT/reopen 候选剔除。归属按锚（`gap_start`）、重叠按区间；`lo/hi` 空 ⇒ `ValueError`
    （不静默退化）。**仅 per-date 路径传 `True`**；per-symbol 的 stale 单日窗须写全族 live 行
    （§5.4 抑制门），恒走 `False`。
    `window_guard=True` 时 `prev_map` 须由 `_sync_gap_scope_rows` 产出（日期已 `_anchor`
    归一）；且仅单 symbol 路径传 True，故 `out_spans` 规模恒 ≤ 单标的既有行数、无需区间索引。
    """
    symbols = list(symbols or [])
    stats = {"opened": 0, "reopened": 0, "updated": 0, "closed": 0, "uncertain": 0,
             "new": [], "closed_anchors": [], "uncertain_anchors": []}
    if not symbols:
        return stats
    prev_map = prev_map if prev_map is not None else _sync_gap_scope_rows(sync_id, symbols)

    align: list[tuple] = []        # ① 对齐（含命中维护）
    align_nh: list[tuple] = []     # ① 对齐（round_id 不可用 ⇒ 不维护命中）
    clo: list[tuple] = []          # ② closed
    unc_u: list[tuple] = []        # uncertain（既有行转）
    unc_i: list[tuple] = []        # uncertain（无行 ⇒ 落 scope 级）
    ins: list[tuple] = []          # ③ INSERT
    reopen: list[tuple] = []       # ③ closed 再现 ⇒ 重开
    touch: list[tuple] = []        # 不主张 ⇒ 只刷 last_seen
    pull: list[tuple] = []         # 限频重拉尝试计数

    for sym in symbols:
        _w = win_map.get(sym) or ("", "")
        # 窗口端点**一律 `_anchor` 归一**（与既有行/现算集的键空间对齐）——否则 `unc_i` 的 INSERT
        # 会用紧凑 `20260927` 而既有行的 `gap_start` 读回是 `2026-09-27` ⇒ 锚不等 ⇒ 撞 UNIQUE
        # `sync_gap_ident`（这正是 `_anchor` docstring 说的「两者做差集永不相等」同族）。
        lo = _anchor(_w[0]) if _w[0] else ""
        hi = _anchor(_w[1]) if _w[1] else ""
        if window_guard and (not lo or not hi):
            raise ValueError(f"window_guard 需要非空窗口（{sync_id}/{sym}）")
        prev = prev_map.get(sym) or []
        by_anchor = {r[0]: r for r in prev}
        live = [r for r in prev if r[2] in _SYNC_GAP_LIVE_STATES]
        # 批 171a：窗口归属**按锚**。live_in ≡ 锚 ∈ [lo,hi]（故 R4 的 in_win(a) 恒真，
        # 不重复判）；False 时 live_in＝live 同一对象、live_out/out_spans 为空
        # ⇒ 下面每个分支与改动前逐字等价。
        live_in = [r for r in live if lo <= r[0] <= hi] if window_guard else live
        live_out = [r for r in live if not (lo <= r[0] <= hi)] if window_guard else []
        # R5 剔除集合：`live_out ⊆ live`，终态行排除实由上方 `live` 过滤保证；此处
        # 条件与设计 §2 R5 逐字对齐（防御性冗余，恒真），不得删以免 live 口径变更时漂移。
        out_spans = [(r[0], r[1]) for r in live_out
                     if r[2] in _SYNC_GAP_LIVE_STATES] if window_guard else []
        ureason = (uncertain_map or {}).get(sym)

        if ureason:
            if live:                       # 批 171a：判定保持**全量 live**（不得改 live_in，
                                           # 否则「有窗外 live 行、窗内无」会误判无行而插 scope 行）；
                                           # per-date 抑制分支在「仅窗外 live 行」时该轮零写入
                                           # （含倒置窗 lo>hi），属 §2 R1 / 验收 5 知情取舍
                for r in live_in:          # R1：仅窗内行转 uncertain
                    unc_u.append((ureason, sync_id, sym, r[0]))
                    stats["uncertain"] += 1
                    stats["uncertain_anchors"].append((sym, r[0]))
            else:
                # 无 live 行 ⇒ 该锚（`win_map` 的 `lo`）上可能已有**终态**行（`closed`/排除段）——
                # 必须**读-改-写**（`_gap_put` 语义），**不得**盲 INSERT（会撞 UNIQUE `sync_gap_ident`）。
                row = by_anchor.get(lo)
                if row is None:
                    unc_i.append((sync_id, sym, lo, hi, ureason))
                    stats["uncertain"] += 1
                    stats["uncertain_anchors"].append((sym, lo))
                elif row[2] in _SYNC_GAP_EXCLUDED_STATES:
                    logger.warning("sync_gap 锚冲突（%s/%s/%s）：既有 %s vs 本次 uncertain —— 不改写"
                                   "（缺口主张与排除段登记互不覆盖）", sync_id, sym, lo, row[2])
                else:
                    unc_u.append((ureason, sync_id, sym, lo))
                    stats["uncertain"] += 1
                    stats["uncertain_anchors"].append((sym, lo))
            continue

        if gaps_map is None or sym not in gaps_map:
            # 「本轮未现算」≠「本轮现算为空」：前者**不主张**（只刷 last_seen），后者才是「全补齐 ⇒
            # 逐行 closed」。把 None 当空集会**谎报 closed**（P0-1 同族）⇒ 响亮告警后原样返回。
            logger.warning("sync_gap 视图式同步收到未现算（⇒ 本轮不主张，%s/%s）", sync_id, sym)
            for r in live_in:              # R2：仅窗内行刷 last_seen
                touch.append((sync_id, sym, r[0]))
            continue
        gm = gaps_map[sym]
        if gm is None:
            # 显式「本轮无作业/不主张」（如 per-symbol 下界晚于窗口上界的新上币）⇒ 静默刷 last_seen
            for r in live_in:              # R2：仅窗内行刷 last_seen
                touch.append((sync_id, sym, r[0]))
            continue

        current = {_anchor(a): _anchor(e) for a, e in (gm or [])}
        live_anchors = {r[0] for r in live}  # 全量锚（含窗外）⇒ 窗外锚不会被当新锚
        for r in live_in:                    # R3/R4：窗外行零写入
            a = r[0]
            if a in current:
                if round_id is None:
                    align_nh.append((current[a], sync_id, sym, a))
                else:
                    align.append((current[a], round_id - 1, round_id, sync_id, sym, a))
                stats["updated"] += 1
            else:
                clo.append((sync_id, sym, a))
                stats["closed"] += 1
                stats["closed_anchors"].append((sym, a))
        for a in sorted(set(current) - live_anchors):
            if window_guard and any(g0 <= a <= g1 for g0, g1 in out_spans):
                continue                     # R5：新锚落在窗外非终态行区间内 ⇒ 剔除候选（零写入）
            row = by_anchor.get(a)
            hr = 1 if round_id is not None else 0
            if row is None:
                ins.append((sync_id, sym, a, current[a], hr, round_id or 0))
                stats["opened"] += 1
                stats["new"].append((sym, a, current[a]))
            elif row[2] == "closed":
                reopen.append((current[a], hr, round_id or 0, sync_id, sym, a))
                stats["reopened"] += 1
                stats["new"].append((sym, a, current[a]))
            else:
                # 排除段登记撞缺口主张 ⇒ **只告警不改写**（「不得静默」，两类语义互不覆盖）
                logger.warning("sync_gap 锚冲突（%s/%s/%s）：既有 %s vs 本次 open —— 不改写"
                               "（缺口主张与排除段登记互不覆盖）", sync_id, sym, a, row[2])
        for a in (pulled_map or {}).get(sym, []):
            an = _anchor(a)
            if window_guard and not (lo <= an <= hi):
                continue                     # R7：仅窗内锚计 pull
            pull.append((sync_id, sym, an))

    with get_conn() as conn:
        cur = conn.cursor()
        if align:
            cur.executemany(
                "UPDATE sync_gap SET gap_end=%s, state='open', reason=NULL, last_seen=now(), "
                "closed_at=NULL, "
                "hit_rounds=CASE WHEN last_hit_round=%s THEN hit_rounds+1 ELSE 1 END, "
                "last_hit_round=%s WHERE sync_id=%s AND symbol=%s AND gap_start=%s", align)
        if align_nh:
            cur.executemany(
                "UPDATE sync_gap SET gap_end=%s, state='open', reason=NULL, last_seen=now(), "
                "closed_at=NULL WHERE sync_id=%s AND symbol=%s AND gap_start=%s", align_nh)
        if clo:
            cur.executemany(
                "UPDATE sync_gap SET state='closed', closed_at=now(), last_seen=now() "
                "WHERE sync_id=%s AND symbol=%s AND gap_start=%s", clo)
        if unc_u:
            # `closed` 再现 ⇒ 按 `_gap_put` 语义**重开＝新事件**（`first_seen=now()`、`pull_count=0`）；
            # `open`/`uncertain` ⇒ 只翻态不动事件字段（CASE 读的是**旧行值**）。
            cur.executemany(
                "UPDATE sync_gap SET state='uncertain', reason=%s, last_seen=now(), closed_at=NULL, "
                "first_seen=CASE WHEN state='closed' THEN now() ELSE first_seen END, "
                "pull_count=CASE WHEN state='closed' THEN 0 ELSE pull_count END "
                "WHERE sync_id=%s AND symbol=%s AND gap_start=%s", unc_u)
        if unc_i:
            cur.executemany(
                "INSERT INTO sync_gap (sync_id, symbol, gap_start, gap_end, state, reason) "
                "VALUES (%s,%s,%s,%s,'uncertain',%s)", unc_i)
        if ins:
            cur.executemany(
                "INSERT INTO sync_gap (sync_id, symbol, gap_start, gap_end, state, reason, "
                "hit_rounds, last_hit_round) VALUES (%s,%s,%s,%s,'open',NULL,%s,%s)", ins)
        if reopen:
            cur.executemany(
                "UPDATE sync_gap SET gap_end=%s, state='open', reason=NULL, last_seen=now(), "
                "closed_at=NULL, first_seen=now(), pull_count=0, hit_rounds=%s, last_hit_round=%s "
                "WHERE sync_id=%s AND symbol=%s AND gap_start=%s", reopen)
        if touch:
            cur.executemany("UPDATE sync_gap SET last_seen=now() "
                            "WHERE sync_id=%s AND symbol=%s AND gap_start=%s", touch)
        if pull:
            cur.executemany("UPDATE sync_gap SET pull_count = pull_count + 1 "
                            "WHERE sync_id=%s AND symbol=%s AND gap_start=%s", pull)
        conn.commit()
    return stats


def _sync_gap_sync_one(sync_id: str, symbol: str, *, win_lo: str, win_hi: str,
                       gaps: list[tuple[str, str]] | None = None,
                       uncertain_reason: str | None = None,
                       pulled_anchors: list[str] | None = None) -> dict:
    """**单 symbol** 便捷入口（per-date 族／单测用）——薄包装 scope 级 `_sync_gap_sync`。

    `round_id=None`（per-date 对账不做「连续 N 轮」判据——该判据是 per-symbol 旁路的门控）；
    返回体把 `new` 归一成旧形态 `[(gap_start, gap_end)]`（per-date 调用方只关心段）。
    批 171a：唯一向 `_sync_gap_sync` 传 `window_guard=True` 的入口——per-date 窗口＝本轮
    同步窗口，窗外既有行不得被本轮误 closed（D2「不遗忘」）。per-symbol 两路不走此包装。
    """
    st = _sync_gap_sync(
        sync_id, symbols=[symbol], win_map={symbol: (win_lo, win_hi)}, round_id=None,
        gaps_map=None if gaps is None else {symbol: gaps},
        uncertain_map={symbol: uncertain_reason} if uncertain_reason else None,
        pulled_map={symbol: pulled_anchors} if pulled_anchors else None,
        window_guard=True)                 # 批 171a：per-date 族按本轮窗口夹取，窗外行零写入
    st["new"] = [(a, e) for _s, a, e in st["new"]]
    return st


def _alert_sync_gaps(label: str, spans: list[str]) -> None:
    """缺口**聚合**告警：整轮至多 1 条，只对**本轮新 open** 响铃（防首跑全史告警风暴）。

    新 code **`sync.gap`**（仓规：新 alert code → `alert_notify/runbook.py` RUNBOOK）。
    与 `_alert_sync_failure` 同范式：warn 级站内铃铛（notify 同标题 1min 去重），异常不阻断同步。
    """
    if not spans:
        return
    try:
        from src.alert_notify.notify import notify
        notify("warn", "data", f"数据缺口 {label}",
               f"本轮新增 {len(spans)} 段：{_gap_span(spans)}。"
               f"per-date 已内联重拉，仍缺者下轮/周日对账续补；长期 open ＝ 存量缺口。",
               code="sync.gap")
    except Exception as e:
        logger.warning("缺口告警发送失败（不阻塞同步流程）: %s", e)


def _alert_generic(code: str, title: str, body: str) -> None:
    """对账侧告警的**统一出口**（warn 级站内铃铛；异常不阻断对账）。

    与 `_alert_sync_gaps` 同范式——**新 alert code 必须进 `alert_notify/runbook.py`**（仓规）。
    """
    try:
        from src.alert_notify.notify import notify
        notify("warn", "data", title, body, code=code)
    except Exception as e:
        logger.warning("告警发送失败（code=%s，不阻断对账）: %s", code, e)


def _alert_sm_universe_missing(sync_id: str, category: str, venue: str | None) -> None:
    """**V6**：SM **无**该族 symbol ⇒ 快照不完整（scope 级，per-symbol 级结构上不可达）。

    `_sm_universe` 就是遍历源 ⇒ 「SM 无 symbol」只可能整族为空。原实现只 `logger.warning`
    （静默度不足：日志无人看即等于没做）。升级为 alert code `sync.universe_missing`。
    ⚠️ **不引入外部对照宇宙**（交易所 instruments 列表）来探测——对账是**本地审计动作**，
    读外部 API 违「连源才需 → 接入层」且与 §九.1 依赖倒置冲突。
    """
    _alert_generic(
        "sync.universe_missing", f"对账标的宇宙缺失 {sync_id}",
        f"`security_master` 中 category={category}"
        + (f"/exchange={venue}" if venue else "")
        + " **零行** ⇒ 该族期望集为空、对账静默失效（列表同步未跑/未写 SM？）。")


def _alert_local_unreadable(sync_id: str, table: str) -> None:
    """**P1-4（步 4 盲审）**：`_local_dates_map` 整 scope 不可读 ⇒ 全族转 `uncertain`。

    与 V6（`:2315`）/V7（`:2347`）**同级**（都是 scope 级可见性），却唯此一路**无告警** ⇒
    bar 表系统性不可读（表未建/权限/连接）时，真实大段缺失被压成 `uncertain` 且**只**在
    journal 摘要里留 `uncertain=N` —— 无人盯日志即盲区。
    ⚠️ 本函数**不**主张缺口（`uncertain` 是 §5.4 的正确语义），只把「为什么变成不确定」喊出来。
    """
    _alert_generic(
        "sync.local_unreadable", f"对账本地不可读 {sync_id}",
        f"`{table}` 本地日期集**整 scope 读取失败** ⇒ 该 scope 全族转 `uncertain`（**不是**「无缺口」）；"
        f"bar 表系统性不可读时真实缺失会被压成不确定。查表是否存在/权限/连接，明细见 journal 摘要。")


def _alert_inception_cover_low(sync_id: str, covered: int, total: int, streak: int,
                               declared: bool | None = None) -> None:
    """**V7 / V5**：inception 真值可及性异常。

    - 覆盖率**长期**低（连续 ≥ `_SM_COVER_STALE_ROUNDS` 轮）⇒ 缺口被 §5.4 **永久静默抑制**
      （一次刷新网络抖动写 `None` 且未恢复即触发）——抑制本是安全网，失修即变盲区；
    - `declared` 非 `None` ⇒ **互证闸**（V5）判定：`_RECONCILE_UNKNOWN_INCEPTION` 的**声明**
      与「SM 有 symbol 且 `list_date` 空」的**实测**不符（快照新鲜时评估）。
    """
    if declared is None:
        body = (f"`{sync_id}` 覆盖率 {covered}/{total} **连续 {streak} 轮**不足 ⇒ "
                f"该 scope 的缺口被 uncertain 抑制且**判据不许过门**；查刷新链是否持续探不到源。")
    else:
        body = (f"`{sync_id}` 互证闸不符：声明 `unknown_inception`={declared}，"
                f"实测「有 symbol 且 list_date 空」={covered < total}（{covered}/{total}）⇒ "
                f"`_RECONCILE_UNKNOWN_INCEPTION` 与真实可及性**漂移**，须复核声明。")
    _alert_generic("sync.inception_cover_low", f"inception 可及性异常 {sync_id}", body)


def _alert_reconcile_budget(sync_id: str, segs: int, budget: int, kind: str) -> None:
    """**产出 D**：本轮该 scope 的**落表行数**超上界 ⇒ **不落主张**（`_GAP_ROW_BUDGET`）。

    **显名取舍：用漏报换稳定**——该 scope 当轮缺口**不报**，以**告警**替代**静默**；其判据
    **不许过门**。超阈通常预示 `floor`/期望集算错或库被污染，人工介入优于放任落表。
    """
    _alert_generic(
        "sync.reconcile_budget", f"对账体量超阈 {sync_id}",
        f"本轮落表行数 {segs} > 上界 {budget}（kind={kind}）⇒ **不落主张**（当轮漏报，"
        f"以告警替代静默）；查窗口下界/期望集是否异常，必要时调 `_GAP_ROW_BUDGET`。")


def _reconcile_dates(sync_id: str, *, table: str, date_expr: str, expected: list[str] | None,
                     win_lo: str, win_hi: str, where: str = "", where_params: tuple = (),
                     repull_fn: Callable[[str], None] | None = None,
                     symbol: str = "", max_repull: int | None = None,
                     row_budget: int | None = None) -> dict:
    """per-date：**日期级差集 → 内联重拉 → 视图式落表**（设计 §7.1 主路径；同步收尾步骤，非独立任务）。

    `expected` ＝ 本轮窗口内的期望日，**唯一来源** `_trade_dates_in_range`（覆盖感知）。
    `None` ⇒ 日历未覆盖 ⇒ **不确定**（落 `uncertain`，**不主张缺口、不重拉**）——这是步 2 双盲审
    P0-2 的落点：拉取侧可 fail-open 回 `freq="B"`，**对账侧必须 fail-closed 到 uncertain**
    （否则把节假日当期望日 ⇒ **假缺口**）。
    """
    if expected is None:
        _sync_gap_sync_one(sync_id, symbol, win_lo=win_lo, win_hi=win_hi,
                       uncertain_reason="calendar_uncovered")
        return {"expected": 0, "missing": 0, "repulled": 0, "repull_failed": 0,
                "still_missing": [], "gap_dates": [], "segments": [], "new_segments": [], "gaps": {},
                "uncertain": "calendar_uncovered"}
    if not expected:
        return {"expected": 0, "missing": 0, "repulled": 0, "repull_failed": 0,
                "still_missing": [], "gap_dates": [], "segments": [], "new_segments": [], "gaps": {},
                "uncertain": None}

    local = _local_dates(table, date_expr, where, where_params)
    if local is None:
        _sync_gap_sync_one(sync_id, symbol, win_lo=win_lo, win_hi=win_hi,
                       uncertain_reason="local_unreadable")
        return {"expected": len(expected), "missing": 0, "repulled": 0, "repull_failed": 0,
                "still_missing": [], "gap_dates": [], "segments": [], "new_segments": [], "gaps": {},
                "uncertain": "local_unreadable"}

    missing = [d for d in expected if d not in local]
    budget_truncated = False   # 批 171d-D：早退路径安全（uncertain/empty 分支）
    repulled = failed = 0
    if missing and repull_fn is not None:
        cap = len(missing) if max_repull is None else max(0, min(len(missing), max_repull))
        # 批 171d-D：per-date **行数**预算闸（stop-after——末日超限允许：原子粒度=全市场单日
        # ~5566 行>预算 5000 时 stop-before 会零重拉死锁）。行数由 repull_fn 返回值归一后累计
        # （三形态在调用侧已归一 int；None→0 容忍仅防旧签名——禁 isinstance 静默守卫）。
        row_budget = row_budget if row_budget is not None else _GAP_ROW_BUDGET.get(
            "bar_daily", 5000)
        acc_rows = 0
        for d in missing[:cap]:
            if acc_rows >= row_budget:
                break
            try:
                _n = repull_fn(d)
                # 三形态归一（B-P0-2 实证：cb_daily/daily_batch repull_fn 返 tuple）——
                # tuple=(rows,saved) 取[0]；int 直用；None=0（jq 补返后不再达）。
                if isinstance(_n, tuple):
                    _n = _n[0]
                acc_rows += int(_n) if _n is not None else 0
                repulled += 1
                pulled_dates.append(d)
            except Exception as e:
                failed += 1
                logger.warning("对账内联重拉失败 %s %s: %s", sync_id, d, e)
        if acc_rows >= row_budget and repulled < len(missing):
            budget_truncated = True
            logger.warning("对账重拉行预算截断 %s：acc=%d ≥ %d，余 %d 日落 open（续跑下轮差集复访）",
                           sync_id, acc_rows, row_budget, len(missing) - repulled)
        elif cap < len(missing):
            logger.warning("对账内联重拉预算耗尽 %s：缺 %d 日、仅重拉 %d 日，余者落 open 下轮续补",
                           sync_id, len(missing), cap)
    still = missing
    if repulled:
        local2 = _local_dates(table, date_expr, where, where_params)
        if local2 is None:
            _sync_gap_sync_one(sync_id, symbol, win_lo=win_lo, win_hi=win_hi,
                           uncertain_reason="local_unreadable")
            return {"expected": len(expected), "missing": len(missing), "repulled": repulled,
                    "repull_failed": failed, "still_missing": [], "gap_dates": [], "segments": [],
                    "new_segments": [], "gaps": {}, "uncertain": "local_unreadable"}
        still = [d for d in missing if d not in local2]
    segs = _to_segments(still, expected)
    stats = _sync_gap_sync_one(sync_id, symbol, win_lo=win_lo, win_hi=win_hi, gaps=segs)
    return {"expected": len(expected), "missing": len(missing), "repulled": repulled,
            "repull_failed": failed, "still_missing": still, "gap_dates": still,
            "segments": segs, "new_segments": stats.get("new") or [], "gaps": stats,
            "uncertain": None,
            # 批 171d-D：行预算截断信号（handler 转 next_from 续跑——clamped 条件扩
            # or budget_truncated；下轮差集自动复访剩余日）。
            **({"budget_truncated": True} if budget_truncated else {})}


def _list_repullable(sync_id: str, symbol: str) -> list[tuple[str, str]]:
    """限频重拉候选：`open` 行 `pull_count < _GAP_REPULL_MAX` 且距 `last_seen` ≥ 1 天。"""
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT gap_start, gap_end FROM sync_gap WHERE sync_id=%s AND symbol=%s "
                "AND state='open' AND pull_count < %s "
                "AND last_seen <= now() - (%s * interval '1 day') ORDER BY gap_start",
                (sync_id, symbol, _GAP_REPULL_MAX, _GAP_REPULL_MIN_INTERVAL_DAYS))
            return [(r[0].isoformat(), r[1].isoformat()) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("限频重拉候选查询失败（%s/%s）: %s", sync_id, symbol, e)
        return []


def _repull_symbol(adapter, kind: str, sub_kind: str | None, freq: str,
                   vt_symbol: str, gap_start: str, gap_end: str) -> int:
    """按缺口区间重拉单标的（幂等 upsert）。返回写入行数（缺表/空帧 ⇒ 0）。

    **形态归一是 adapter 边界职责**：入参内部 vt 形态原样传给 `adapter.fetch_supply`，
    由 TushareAdapter.fetch_supply 入口调 to_source_symbol 归一（crypto 直通零漂移）。
    engine 零形态知识——历史教训：调用方剥后缀成裸码（批 137a）或 engine 手调归一
    （本次方案 A 前），都会造成漂移或职责分散。
    """
    from src.data_platform.db import save_bars_overwrite
    from src.data_platform.rate_limit import rate_limit_context
    with rate_limit_context(_get_rate_ds(adapter.provider), "daily"):
        df = adapter.fetch_supply(
            kind, sub_kind, symbol=vt_symbol, freq=freq,
            start=_ymd(gap_start).strftime("%Y%m%d"), end=_ymd(gap_end).strftime("%Y%m%d"))
    if df is None or df.empty:
        return 0
    rows = adapter.to_bar_rows(df, freq)
    return save_bars_overwrite(freq, rows) if rows else 0


def _sm_universe(category: str, venue: str | None = None) -> list[tuple[str, object, object]]:
    """per-symbol 对账的标的宇宙 —— **单一真源＝`security_master`**，
    返回 `[(vt_symbol, updated_at, list_date)]`。

    **禁按 symbol 前缀猜**（裁定 Q3，双同）：前缀法 `11/12/13` 实测**漏** `10`×13 只 + `14`×5 只
    共 18 只转债；`bar_1d` 里 stock/etf/convertible 同用 `.SHSE/.SZSE` 后缀 ⇒ 后缀也区分不了族。
    `venue` 非空（crypto）时按 `exchange` 收窄（`.BINANCE` / `.OKX` 共享 `bar_1d`）。

    `updated_at` 是**快照 age** 的度量（调用方据此判 `stale_source`，设计 §5.4）。

    **批 110**：一并取 `list_date`（inception 真值）——**不额外往返**，且供调用方
    ① 传 `_window_floors(inception=…)`（**消除 per-symbol N+1**）② 判「结构性未知」（`list_date` 空）
    ③ 算**覆盖率**（`sm_covered/sm_total`）。这是「一次读取满足多个消费者」的口。
    """
    sql = "SELECT vt_symbol, updated_at, list_date FROM security_master WHERE category=%s"
    params: tuple = (category,)
    if venue:
        sql += " AND exchange=%s"
        params = (category, venue)
    with get_conn() as conn:
        return list(conn.execute(sql, params).fetchall())


def _log_scope_summary(sync_id: str, stat: dict) -> None:
    """**产出 C**：每 scope 一行结构化摘要（唯一现成可观测通道＝`quant-journal`，事实 12）
    ⇒ 母设计 §八.5 的判据**可复核、可自动判定**（含 `round_id`/`N`/覆盖率/误报证据计数）。

    取数配方（RUNBOOK `sync.gap`）：
    `quant-journal -u quant-celery-worker@quant --since "1 week ago" | grep gap_reconcile`
    """
    logger.info(
        "gap_reconcile sync_id=%s round_id=%s symbols=%d uncertain=%d hit_ge_N=%d opened=%d "
        "closed=%d repulled=%d errors=%d false_=%d unknown_inception=%d sm_covered=%s/%s "
        "budget_exceeded=%d suppressed=%s stale=%d cover_low_streak=%s judged=%s N=%d",
        sync_id, stat.get("round_id"), stat.get("symbols", 0), stat.get("uncertain", 0),
        stat.get("hit_ge_n", 0), stat.get("new_open", 0), stat.get("closed", 0),
        stat.get("repulled", 0), stat.get("errors", 0), stat.get("false_", 0),
        stat.get("unknown_inception", 0), stat.get("sm_covered"), stat.get("sm_total"),
        stat.get("budget_exceeded", 0), int(bool(stat.get("suppressed"))),
        int(bool(stat.get("stale_source"))),
        stat.get("cover_low_streak"), stat.get("judged"), _GAP_JUDGE_ROUNDS)


def _reconcile_symbols() -> dict:
    """per-symbol 旁路对账（beat 周日 03:33）。**不进 `sync_config`**——对账无游标、非拉取任务
    （裁定 Q2；批 83b 的「收编进 sync_config」针对**拉取**任务，与本事无冲突）。

    批 110（**判据地基**）三条新增：
      ① **轮次身份**（`round_id`，Valkey 严格单调）＋ 行上 `hit_rounds/last_hit_round`
         ⇒「连续 N 轮同缺口」**可自动判定**（`_gap_judge`；含**断档复位**，见 `_sync_gap_sync`）；
      ② **inception 收编**（裁定 G①）⇒ 下界取口＝SM 单一真源 ＋ **覆盖率进摘要**
         ＋ **互证闸**（声明 vs 实测，**快照新鲜时**才评估）；
      ③ **读取规模契约**：按 scope **一次**取本地日期集（`_local_dates_map`）＋ **一次**取
         `sync_gap` 行（`_sync_gap_scope_rows`，重拉候选由它内存筛）⇒ 成本由 **scope 数**决定。

    每标的：下界＝`_window_floors(adapter, kind, cfg, sym=vt_symbol, inception=…)`（**复用批 108
    同一真源，不二算**，§5.3-1）；上界＝`end − publish_lag`。输出＝落表 ＋ 聚合告警 ＋ 限频重拉。

    §5.4 两道不确定门（**抑制一切缺口主张**）：`inception` 未知／SM 缺 `list_date`（裁定 F）
    ⇒ `inception_unknown`；SM 快照 age 超阈 ⇒ `stale_source`（§九.1 依赖倒置的闭合口）。
    ⚠️ per-symbol 重拉的 `except` **不吞 `SoftTimeLimitExceeded`**（批 110·D）：软时限直抛 ⇒
    **中止整轮**（**失去** per-symbol 隔离）；契约＝「整轮放弃、幂等、下轮续」。
    """
    out: dict[str, dict] = {}
    today_s = date.today().strftime("%Y%m%d")
    round_id = _next_round_id()      # **每轮入口无条件推进一次**（与 scope 是否写行无关）
    from datetime import datetime as _dtm, timezone as _tzz
    round_tot = {"scopes": 0, "symbols": 0, "uncertain": 0, "new_open": 0, "closed": 0,
                 "repulled": 0, "errors": 0, "hit_ge_n": 0, "false_": 0,
                 "unknown_inception": 0, "budget_exceeded": 0, "suppressed": 0}

    def _accumulate(s: dict) -> None:
        for k in ("symbols", "uncertain", "new_open", "closed", "repulled", "errors",
                  "hit_ge_n", "false_", "unknown_inception", "budget_exceeded", "suppressed"):
            round_tot[k] += s.get(k, 0)
        round_tot["scopes"] += 1

    for sync_id, spec in _RECONCILE_SYMBOL_SCOPE.items():
        kind, sub_kind, freq, table, tzname, category = spec
        cfg = _get_config(sync_id)
        if not cfg or not cfg.get("enabled"):
            out[sync_id] = {"skipped": "未配置/已禁用"}
            continue
        adapter = _get_supply_adapter(cfg)
        try:
            end_d = _crypto_end(today_s, adapter, kind)
        except Exception as e:
            out[sync_id] = {"error": f"窗口上界不可得: {type(e).__name__}: {e}"}
            continue
        end_s = end_d.strftime("%Y%m%d")
        venue = getattr(adapter, "venue", None)
        try:
            sm_rows = _sm_universe(category, venue)      # [(vt_symbol, updated_at, list_date)]
        except Exception as e:
            out[sync_id] = {"error": f"SM 读取失败: {type(e).__name__}: {e}"}
            continue
        if not sm_rows:
            # V6：「SM 无该族 symbol」＝**scope 级**快照不完整（per-symbol 级结构上不可达——遍历源
            # 就是 SM 本身）⇒ 由 warning 升级为 **alert code**，不静默跳过。
            logger.warning("per-symbol 对账：SM 无 %s%s 标的，跳过 %s（列表同步未跑？）",
                           category, f"/{venue}" if venue else "", sync_id)
            _alert_sm_universe_missing(sync_id, category, venue)
            out[sync_id] = {"skipped": "SM 无该族标的"}
            continue
        # 快照 age（§5.4 第一行）：SM 该族最新 `updated_at` 超阈 ⇒ 期望集不完整 ⇒ 全族 uncertain
        newest = max((r[1] for r in sm_rows if r[1]), default=None)
        stale = newest is None or (_dtm.now(_tzz.utc) - newest).days > _SNAPSHOT_STALE_DAYS
        symbols = [r[0] for r in sm_rows]
        sm_total = len(symbols)
        sm_covered = sum(1 for r in sm_rows if r[2])

        stat: dict = {"symbols": sm_total, "uncertain": 0, "new_open": 0, "closed": 0,
                      "repulled": 0, "errors": 0, "stale_source": stale,
                      "sm_covered": sm_covered, "sm_total": sm_total,
                      "unknown_inception": 0, "hit_ge_n": 0, "false_": 0,
                      "budget_exceeded": 0, "round_id": round_id,
                      "judged": round_id is not None, "suppressed": 0}

        # 批 171d-D（DEF-07 早闸）：标的数 > 行预算 ⇒ 期望集/local 读**之前**跳族——省
        # 5577×日历查询与 8.7s/2GB local map；仍产 journal 摘要（stat 即摘要源）+ 告警
        # 复用 sync.reconcile_budget。启用主张路径=调大 _GAP_ROW_BUDGET（净化窗已全史，见下）。
        _budget_early = _GAP_ROW_BUDGET.get(kind, _GAP_ROW_BUDGET["bar_daily"])
        # budget<=0＝测试哨兵/禁用（晚闸 :2848 语义保留）——早闸只在正预算下拦
        if _budget_early > 0 and sm_total > _budget_early:
            stat["budget_exceeded"] = 1
            logger.error("对账体量早闸 %s：标的 %d > 预算 %d（kind=%s）⇒ 本轮跳族（调预算启用）",
                         sync_id, sm_total, _budget_early, kind)
            _alert_reconcile_budget(sync_id, sm_total, _budget_early, kind)
            _log_scope_summary(sync_id, stat)   # 摘要行仍出（可观测性——scope 级日志口）
            out[sync_id] = {"skipped": "budget_early", "symbols": sm_total,
                            "budget": _budget_early}
            continue

        # —— 互证闸（V5）：比对键＝「SM **有** symbol 且 `list_date` **空**」；只在**新鲜时**评估 ——
        if not stale:
            measured_empty = sm_covered < sm_total
            declared = sync_id in _RECONCILE_UNKNOWN_INCEPTION
            if measured_empty != declared:
                logger.warning("互证闸不符 %s：声明 unknown_inception=%s，实测 list_date 空=%s",
                               sync_id, declared, measured_empty)
                _alert_inception_cover_low(sync_id, sm_covered, sm_total, 0, declared=declared)

        # —— 覆盖率长期低（V7）：连续低轮次计数（Valkey，跨轮），每 N 轮响一次（防每轮重响）——
        # ⭐ 传 `round_id` ⇒ 断档复位（P1-5）：该 scope 整轮未评估时本函数不被调用 ⇒ 靠
        # `last_cover_round != round_id-1` 在**下次评估**归 1，否则会跨过断档假告警。
        streak = _bump_cover_low(sync_id, sm_covered < sm_total, round_id)
        stat["cover_low_streak"] = streak
        if (sm_covered < sm_total and streak is not None
                and streak >= _SM_COVER_STALE_ROUNDS
                and (streak == _SM_COVER_STALE_ROUNDS or streak % _SM_COVER_STALE_ROUNDS == 0)):
            _alert_inception_cover_low(sync_id, sm_covered, sm_total, streak)

        news: list[str] = []
        if stale:
            _sync_gap_sync(sync_id, symbols=symbols,
                           win_map={s: (end_s, end_s) for s in symbols},
                           round_id=round_id,
                           uncertain_map={s: "stale_source" for s in symbols})
            stat["uncertain"] = sm_total
        else:
            # 批 171h（DEF-06）：家族级地板一次预读（retention+源界 max，无 inception——
            # :1373 sym=None 语义）作为 _local_dates_map 下界。stock 1990→2010、perp→近月。
            # None（三源皆未声明）⇒ since=None 零漂移兜底。
            _fam_floor, _ = _window_floors(adapter, kind, cfg, sym=None)
            _since = _fam_floor.strftime("%Y%m%d") if _fam_floor else None
            # 批 171d-D（盲审 A-P1-3）：scope 级一次查 [min floor, end] 全量日历、循环内
            # 按各 symbol floor 内存切片（多数标的共享前缀）——消 5577×逐标的日历查询 N+1。
            _cal_all = (_trade_dates_in_range(
                min((_ymd(r[2]) for r in sm_rows if r[2]), default=end_d).strftime("%Y%m%d"),
                end_s) if tzname != "UTC" else None)
            if _cal_all is not None:
                from bisect import bisect_left as _bl
            dexpr = f"to_char(ts AT TIME ZONE '{tzname}','YYYYMMDD')"
            # ① 一次取本地日期集（读侧批量）② 一次取 sync_gap 行（重拉候选内存筛，不逐标的查）
            local_map = _local_dates_map(table, dexpr, symbols, since=_since)
            if local_map is None:
                # P1-4（步 4 盲审）：`_local_dates_map` 返回 `None` ⇒ **整 scope** 不可读 ⇒
                # 下面逐标的落 `uncertain(local_unreadable)` ⇒ 真实大段缺失被**压成 uncertain**，
                # 而仅 journal 摘要里有 `uncertain=N`（无人盯日志＝盲区）。与 V6/V7 同级问题
                # （都是 scope 级可见性）⇒ 同制响亮告警。
                _alert_local_unreadable(sync_id, table)
            prev_map = _sync_gap_scope_rows(sync_id, symbols)
            # 批 171b：停牌净化+退市截断——scope 级两次批量（零 N+1，键 vt 形态口内归一）。
            # 仅 A 股类 scope 有意义（crypto 无停牌/退市概念——suspend_days_bulk 表空返 {}、
            # delist 全 NULL 天然 no-op；当前 per-symbol scope 全 crypto ⇒ 属未来预置，诚实声明）。
            # 停牌批量窗＝min(list_date)（**全史**）。批 171d-D v2（盲审 A-P1-4/B-P0-3）：
            # 400d 回看是分钟族浅地板时代假设——A 股 2248 只 floor=2014 下漏 28 万停牌股日
            # ⇒ 假缺口段恒撞预算闸；全史 38.9 万行内存 ~40MB 可控（dev 实测）。
            try:
                from src.data_platform.integrity import suspend_days_bulk as _sdb
                _ld_min = min((r[2] for r in sm_rows if r[2]), default=end_d)
                if isinstance(_ld_min, str):
                    _ld_min = _ymd(_ld_min)
                _susp_map = (_sdb(_ld_min, end_d, set(symbols))
                             if tzname != "UTC" else {})
            except Exception:
                _susp_map = {}
            _delist_map: dict[str, object] = {}
            if tzname != "UTC":
                try:
                    with get_conn() as _c:
                        if venue:
                            _delist_map = {r[0]: r[1] for r in _c.execute(
                                "SELECT vt_symbol, delist_date FROM security_master "
                                "WHERE category=%s AND exchange=%s AND delist_date IS NOT NULL",
                                (category, venue)).fetchall()}
                        else:
                            _delist_map = {r[0]: r[1] for r in _c.execute(
                                "SELECT vt_symbol, delist_date FROM security_master "
                                "WHERE category=%s AND delist_date IS NOT NULL",
                                (category,)).fetchall()}
                except Exception:
                    _delist_map = {}

            win_map: dict[str, tuple[str, str]] = {}
            uncertain_map: dict[str, str] = {}
            gaps_map: dict[str, list | None] = {}
            exp_map: dict[str, list[str]] = {}
            for vt_symbol, _upd, ld in sm_rows:
                # 下界＝三方地板（批 108 同一真源，不二算）；`inception` 由**批量预取**传入（消 N+1）
                floor, _excl = _window_floors(adapter, kind, cfg, sym=vt_symbol, inception=ld)
                win_map[vt_symbol] = ((floor or end_d).strftime("%Y%m%d"), end_s)
                if not ld:
                    # 裁定 F / §5.4：真上币日不可得（结构性未知）⇒ **不主张任何缺口**
                    uncertain_map[vt_symbol] = "inception_unknown"
                    stat["unknown_inception"] += 1
                    continue
                if floor is None or floor > end_d:
                    gaps_map[vt_symbol] = None   # 下界晚于窗口上界（新上币）⇒ 无作业、非缺口
                    continue
                if local_map is None:
                    uncertain_map[vt_symbol] = "local_unreadable"
                    continue
                lo_s = floor.strftime("%Y%m%d")
                win_map[vt_symbol] = (lo_s, end_s)
                if tzname == "UTC":
                    expected = [(floor + timedelta(days=i)).strftime("%Y%m%d")
                                for i in range((end_d - floor).days + 1)]
                else:
                    if _cal_all is not None:
                        expected = _cal_all[_bl(_cal_all, lo_s):]   # 内存切片（前缀共享）
                        if expected and expected[-1] > end_s:
                            expected = [d for d in expected if d <= end_s]
                    else:
                        expected = _trade_dates_in_range(lo_s, end_s)
                    if expected is None:
                        uncertain_map[vt_symbol] = "calendar_uncovered"
                        continue
                # 批 171b①：退市截断——delist 后不算期望（窗上界收口，per-symbol 咬合面）。
                _dl = _delist_map.get(vt_symbol)
                if _dl is not None and _dl < end_d:
                    _end_s = _dl.strftime("%Y%m%d")
                    if _dl <= floor:
                        gaps_map[vt_symbol] = None   # 上市即退/窗前已退 ⇒ 无作业、非缺口
                        continue
                    expected = [d for d in expected if d <= _end_s]
                    win_map[vt_symbol] = (lo_s, _end_s)
                # 批 171b②：停牌净化——全日停牌日不进缺口差集（紧凑串/DATE 口内已归一）。
                _sset = {d.strftime("%Y%m%d") for d in (_susp_map.get(vt_symbol) or [])}
                if _sset:
                    expected = [d for d in expected if d not in _sset]
                exp_map[vt_symbol] = expected
                local = local_map.get(vt_symbol, set())
                gaps_map[vt_symbol] = _to_segments([d for d in expected if d not in local], expected)

            # —— 体量上界（产出 D）：**先判预算再动作**（超阈 ⇒ 不重拉、不主张；告警替代静默）——
            total_segs = sum(len(v) for v in gaps_map.values() if v)
            budget = _GAP_ROW_BUDGET.get(kind, _GAP_ROW_BUDGET["bar_daily"])
            if total_segs > budget:
                stat["budget_exceeded"] = 1
                logger.error("对账体量超阈 %s：落表行数 %d > %d（kind=%s）⇒ 本轮不主张",
                             sync_id, total_segs, budget, kind)
                _alert_reconcile_budget(sync_id, total_segs, budget, kind)
                gaps_map = {s: None for s in gaps_map}      # 整 scope 静默不主张

            # —— 限频重拉（上轮遗留 open 行）→ 成功后由视图式同步自然闭合 ——
            repull_map = {} if stat["budget_exceeded"] else _repullable_map(prev_map)
            pulled_map: dict[str, list[str]] = {}
            for vt_symbol, cand in repull_map.items():
                # 批 137a：传 vt 原值，源格式归一在 _repull_symbol 内做（调用方不再碰形态）。
                src_sym = vt_symbol
                for g0, g1 in cand:
                    try:
                        _repull_symbol(adapter, kind, sub_kind, freq, src_sym, g0, g1)
                        stat["repulled"] += 1
                        pulled_map.setdefault(vt_symbol, []).append(g0)
                    except Exception as e:
                        if (_CelerySoftTimeLimit is not None
                                and isinstance(e, _CelerySoftTimeLimit)):
                            raise   # 软时限**直抛**（不吞）：中止整轮，下轮续（契约见 docstring）
                        stat["errors"] += 1
                        logger.warning("per-symbol 重拉失败 %s %s %s~%s: %s",
                                       sync_id, vt_symbol, g0, g1, e)
            if pulled_map:
                # 重拉后**一次**刷新（只对发生重拉的标的）⇒ 重算其段（不再逐标的查）
                # 批 171h：同 `_since` 下界（重拉段恒 ≥ 家族地板——上界刷新语义不变）
                refreshed = _local_dates_map(table, dexpr, list(pulled_map), since=_since)
                if refreshed is not None:
                    local_map.update(refreshed)
                    for vt_symbol in pulled_map:
                        exp = exp_map.get(vt_symbol)
                        if exp is None or gaps_map.get(vt_symbol) is None:
                            continue
                        local = local_map.get(vt_symbol, set())
                        gaps_map[vt_symbol] = _to_segments(
                            [d for d in exp if d not in local], exp)

            # —— ③ 落表（**一次**批量写；`prev_map` 复用 ⇒ 不再读）——
            st = _sync_gap_sync(sync_id, symbols=symbols, win_map=win_map, round_id=round_id,
                                gaps_map=gaps_map, uncertain_map=uncertain_map,
                                pulled_map=pulled_map, prev_map=prev_map)
            stat["new_open"] = st["opened"] + st["reopened"]
            stat["closed"] = st["closed"]
            stat["uncertain"] = st["uncertain"]

            # —— 判据（纯函数；读**写后**的行——仍是常数级往返）——
            # 行形态转换：`_sync_gap_scope_rows` 给 7 元组；`_gap_judge` 要
            # `(symbol, gap_start, state, hit_rounds, last_hit_round)`（见其 docstring）。
            rows_after = [(s, r[0], r[2], r[5], r[6])
                          for s, rs in _sync_gap_scope_rows(sync_id, symbols).items()
                          for r in rs]
            # 门控**合取**（P1-1；方案 §产出B「budget_exceeded 的 scope 判据不许过门
            # （与覆盖率<1 同制）」）：本轮主张被抑制 ⇒ 不构成「命中」⇒ 判据不过门。
            _sup = bool(stat["budget_exceeded"]) or sm_covered < sm_total
            judge = _gap_judge(st, rows_after, round_id, suppressed=_sup)
            stat["hit_ge_n"] = judge["hit_ge_n"]
            stat["judged"] = judge["judged"]
            stat["suppressed"] = judge["suppressed"]
            fe = judge["false_evidence"]
            stat["false_"] = len(fe["same_round_oscillation"]) + len(fe["suppress_leak"])
            news = [f"{sync_id}/{sym} {a}~{b}" for sym, a, b in st["new"]]

        out[sync_id] = stat
        _log_scope_summary(sync_id, stat)
        _accumulate(stat)
        if news:
            _alert_sync_gaps(sync_id, news)

    logger.info("gap_reconcile_done round_id=%s scopes=%d symbols=%d uncertain=%d hit_ge_N=%d "
                "opened=%d closed=%d repulled=%d errors=%d false_=%d unknown_inception=%d "
                "budget_exceeded=%d suppressed=%d N=%d",
                round_id, round_tot["scopes"], round_tot["symbols"], round_tot["uncertain"],
                round_tot["hit_ge_n"], round_tot["new_open"], round_tot["closed"],
                round_tot["repulled"], round_tot["errors"], round_tot["false_"],
                round_tot["unknown_inception"], round_tot["budget_exceeded"],
                round_tot["suppressed"], _GAP_JUDGE_ROUNDS)
    return out


# ── 批 103b：聚宽 A 股日线（窗口动态取 + 行预算 + 按交易日分片） ──

_JQ_ROW_RESERVE = 50_000   # 额度安全余量（100 万条留 5%，避免贴线触发上游拒绝）


def _sync_astock_daily_jq(cfg: dict, end_date: str, backfill_from: str | None = None,
                          progress_cb: Callable | None = None) -> dict:
    """聚宽 JQData A 股日线 → `bar_1d`（同键 upsert；**只互写 OHLCV**）。

    三条硬约束（2026-10-06 实测，见 `flow/任务/批103b-聚宽真接.md` §0）：

    1. **窗口动态取**：`get_account_info()` 的 `date_range_start/end` 是**绝对区间**
       （实测 2025-06-28~2026-07-05），非「今日−15月~今日−3月」滚动式 ⇒ **禁硬编码**
       （续期/到期会变）。
    2. **自夹 start**：jqdatasdk 的边界检查**只查 `end_date`、不查 `start_date`**
       （实测 `2020-01-01~2026-01-01` 放行返 1455 行）⇒ 不夹 start 就是**额度炸弹**
       （单次请求可静默拉回全史，并把 config 的 `retention` 变成谎言）。
    3. **行预算 + 交易日分片**：额度按**返回行数**计（100 万/日）⇒ 按交易日推进、累计近预算即止。
       `cursor_upto` = **已完成的最后交易日**（`sync()` 用它推游标 ＝ `last_sync_date`，
       下轮 `+1 天` 续传）——**永不跳日**；一天都没完成时退回 `start-1`，下轮重试该日。

    **复权因子不提供**（见 §0.4）：adapter 的 `to_bar_rows` 写 `None`，由既有
    `backfill_adj_factor`（tushare 独有通道）补齐——本 handler 不碰因子。

    **provider 级互斥**（试用账号连接数=1）：`SyncLock("provider:joinquant")`——per-sync_id
    锁不够（两个 joinquant 同步项同刻 auth 会撞连接）。
    """
    from src.data_platform.db import save_bars_overwrite
    from .sync_lock import SyncLock

    def _d(s: str) -> date:
        return date(int(str(s)[:4]), int(str(s)[4:6]), int(str(s)[6:8]))

    adapter = _get_kline_adapter(cfg)
    prev_cursor = str(cfg.get("last_sync_date") or "")

    # 先取窗口（auth 属元数据调用，不耗行额度）——凭证缺失在此**响亮**抛 ProviderConfigError
    win = adapter.account_window()
    end_d = min(_d(end_date), win["end"])
    if backfill_from:
        start_d = _d(backfill_from)
    else:
        start_d = (_d(prev_cursor) + timedelta(days=1)) if prev_cursor else win["start"]
    # 批 108·步 3：起点自夹（SDK 不查 start）＋ **家族级三方地板**。聚宽族无 per-symbol
    # 生命周期 ⇒ 只能靠 `retention`（＝任务列；本族未声明）＋ `available_range`（＝账号窗口，
    # 步 1 实现）——设计 §九.7「无 inception 族只能靠 retention（＋源下界）」。
    _floor, _excl = _family_start(adapter, "bar_daily", cfg)
    _floor_clamped = backfill_from is not None and _floor > _d(backfill_from)   # 批 171d-B
    start_d = max(start_d, win["start"], _floor)
    # 批 171d-A：单轮最大跨度（date 对象站点——_clamp_span 收 YYYYMMDD 串，进出各转一次；
    # 夹取点在 start_d/end_d 定型后）。jq 数据驱动游标（cursor=实际完成日）天然安全。
    _s, _e, _trunc = _clamp_span(start_d.strftime("%Y%m%d"), end_d.strftime("%Y%m%d"),
                                  cfg.get("_max_span_days"))
    if _trunc:
        end_d = _ymd(_e)
    start_s, end_s = start_d.strftime("%Y%m%d"), end_d.strftime("%Y%m%d")

    if start_d > end_d:
        # 窗口内已全部完成（或本次请求与窗口无交集）——不推进（cursor=窗口止，稳定不 churn）
        return {"pulled": 0, "saved": 0, "start": start_s, "failed_dates": [],
                "expected_days": 0, "actual_days": 0, "log_status": "skipped",
                "cursor_upto": end_s, "excluded": _excl}

    with SyncLock("provider:" + str(adapter.provider)) as plock:
        if not plock.acquired:
            # 连接数=1：另一个聚宽任务在跑。**不推进游标**（保守回退到本次起点前一日）
            return {"pulled": 0, "saved": 0, "start": start_s, "failed_dates": [],
                    "expected_days": None, "actual_days": 0, "log_status": "skipped",
                    "cursor_upto": (start_d - timedelta(days=1)).strftime("%Y%m%d"),
                    "excluded": _excl}

        budget = max(0, int(win["spare"]) - _JQ_ROW_RESERVE)
        if budget <= 0:
            # 当日额度已耗尽（同日内多轮/被别处占用）——不推进，次日续
            return {"pulled": 0, "saved": 0, "start": start_s, "failed_dates": [],
                    "expected_days": None, "actual_days": 0, "log_status": "skipped",
                    "cursor_upto": (start_d - timedelta(days=1)).strftime("%Y%m%d"),
                    "excluded": _excl}

        symbols = _list_static_ts_codes("astock")
        if not symbols:
            # 在册标的为空＝上游静态表未同步——响亮失败（静默 0 行会被记 success 并推游标）
            raise RuntimeError("聚宽日线：在册 A 股标的为空（asset_static_info / static_symbols 未同步？）")

        _trade_days = _trade_dates_in_range(start_s, end_s)
        if _trade_days is not None:
            dates = _trade_days
        else:   # 日历未覆盖 → fail-open 逐自然日（宁多打不漏拉；**对账侧不跟随**，见下）
            dates = [(start_d + timedelta(days=i)).strftime("%Y%m%d")
                     for i in range((end_d - start_d).days + 1)]

        def _repull_day(day: str) -> int:
            """单日重拉（对账内联重拉用）——与主循环同一条 adapter 路径，`overwrite` 同语义。

            批 171d-D：返行数（repull_fn 三形态归一——预算闸 acc 累计依赖）。"""
            df = adapter.pull_daily_batch(day, "astock", symbols=symbols)
            if df is not None and not df.empty:
                rows = adapter.to_bar_rows(df, "1D")
                if rows:
                    save_bars_overwrite("1D", rows)
                    return len(rows)
            return 0

        pulled = saved = 0
        failed: list[str] = []
        reached = ""
        skipped: list[str] = []
        for i, d in enumerate(dates, 1):
            if pulled >= budget:
                break
            try:
                df = adapter.pull_daily_batch(d, "astock", symbols=symbols)
                skipped.extend(getattr(adapter, "last_skipped", None) or [])
                if df is not None and not df.empty:
                    rows = adapter.to_bar_rows(df, "1D")
                    if rows:
                        pulled += len(rows)
                        saved += save_bars_overwrite("1D", rows)
                reached = d
            except Exception as e:
                failed.append(f"{d}:{type(e).__name__}:{str(e)[:60]}")
            if progress_cb:
                progress_cb(i, len(dates), d)

        cursor = reached or (start_d - timedelta(days=1)).strftime("%Y%m%d")
        if pulled == 0 and not failed:
            failed.append("no_rows:窗口内 0 行（上游不可达 / 窗口压空 / 非交易日）")
        # 批 109：日期级差集（只在**行额度余量**内重拉；余者落 open 下轮续补）
        _rec = _reconcile_dates(
            cfg["id"], table="bar_1d",
            date_expr="to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD')",
            where="symbol IN (SELECT vt_symbol FROM security_master WHERE category='stock')",
            expected=_trade_days, win_lo=start_s, win_hi=end_s,
            repull_fn=_repull_day, max_repull=max(0, budget - pulled))
        logger.info("astock_daily_jq %s~%s：%d 交易日，拉 %d 行，存 %d 行，失败 %d，"
                    "跳过 %d（非 XSHE/XSHG，如 %s）（额度余 %d/%d）",
                    start_s, end_s, len(dates), pulled, saved, len(failed),
                    len(set(skipped)), sorted(set(skipped))[:3], win["spare"], win["total"])
        r_jq = {"pulled": pulled, "saved": saved, "start": start_s,
                "failed_dates": failed, "expected_days": len(dates),
                "actual_days": len([d for d in dates if d <= cursor]) if cursor else 0,
                "cursor_upto": cursor,
                "excluded": _excl, "gap_dates": _rec["gap_dates"], "reconcile": _rec}
        # 批 171d-A 步4 P1-2：jq 站点出具（六站点唯一缺口——游标 reached 数据驱动安全，
        # 但 FE 回补截断零感知）。失败串日期形态闸同 via_kind（jq 失败串非日期前缀）。
        if backfill_from and (_floor_clamped or _trunc):
            r_jq["clamped"] = {"floor": _floor.strftime("%Y%m%d") if _floor_clamped else None,
                               "span": _trunc, "span_end": end_s}
            r_jq["next_from"] = _next_from(end_s,
                                           [f.split(":")[0] for f in failed
                                            if len(f) >= 8 and f[:8].isdigit()] or None)
        return r_jq


_HANDLERS = {
    "astock_basic": _sync_astock_basic,
    "astock_list": _sync_astock_list,
    "cb_basic": _sync_cb_basic,
    "listed_fund_list": _sync_etf_list,
    "trade_cal": _sync_trade_cal,
    # 批 83b：两条原独立 beat 收编（tasks.py 的 @app.task 逻辑迁入本表；
    # app.py beat 条目退役，改由 sync_config 行 + data_sync_scheduler 调度）。
    # sync_id 取**目标表名**（static_symbols / convertible_terms）——避免与
    # sync_kind_config 的 kind 词（static_list）混读。
    "static_symbols": _sync_static_list,
    "convertible_terms": _sync_convertible_terms,
    # 批 83b：池内深度数据两条 beat 收编（原独立 celery beat：5 分钟增量轮 + 周日全量校准）。
    # 拉取已下沉 adapter.fetch（POOL_TABLE_SPECS）；本处只挂编排 handler。
    "pool_data": _make_pool_handler(full=False),
    "pool_data_full_calibrate": _make_pool_handler(full=True),
    # 批 101：加密数据层第一步（原 beat `data-increment-crypto` 收编——原实现是
    # 「每 15min 被唤醒、永远 return skipped」的死构件，现真落地为币安永续 T+1 日线）
    "binance_perp_daily": _sync_binance_perp_daily,
    # 批 101b：同族三条（小时/1min/15min）——同一工厂产出，仅 (kind, freq, 首跑窗口) 不同；
    # 落表由 `bar_{freq.lower()}` 决定（bar_1h / bar_1min / bar_15min）
    "binance_perp_hourly": _sync_binance_perp_hourly,
    "binance_perp_1min": _sync_binance_perp_1min,
    "binance_perp_15min": _sync_binance_perp_15min,
    # 批 103b：聚宽 A 股历史切片（独立 sync_id——窗口无最近 3 个月，不占 astock_daily 切换位）
    "astock_daily_jq": _sync_astock_daily_jq,
    # 批 102b：OKX 永续日线（第 2 个 crypto 数据源——验证「多加密市场共存」；
    # 与 binance 同一条 `_make_crypto_bar_handler` 链，仅 adapter/label 不同）
    "okx_perp_daily": _sync_okx_perp_daily,
    # 批 116：OKX 盘中三档（manual 功能验证档）
    "okx_perp_hourly": _sync_okx_perp_hourly,
    "okx_perp_1min": _sync_okx_perp_1min,
    "okx_perp_15min": _sync_okx_perp_15min,
}

# 批 72（H12 一步切）：bar 族 6 键静态路由 _sync_via_kind——与 _HANDLERS 互斥=单源路由
# （防双注册钉=本文件 tier1 注册循环后的 assert，钉全量 14 键）
_VIA_KIND_IDS = frozenset({
    "astock_daily", "listed_fund_daily", "cb_daily", "index_daily",
    "astock_minute", "astock_minute_5min",
})


def _read_sync_kind(sync_id: str) -> dict:
    """读 sync_kind_config 归置行（kind/sub_kind/pg_table/rebuild/pk_cols/float_cols/text_cols/overlap_days/lag_trade_days）。

    pk_cols（批 83b 补）：池内族通用落库的 ON CONFLICT 主键来源——落库层不硬编码表名/主键。
    float_cols/text_cols（批 115·步 2 补）：tier1 列形状**单一真源**——`_make_tier1_handler`
    注册路径首调读本行取列（代码常量 `_TIER1_*_COLS` 已退役）。无行/表缺返回 {}。
    overlap_days/lag_trade_days（批 130·期二）：窗口参数**族层宿主**——tier1/pool 读点
    在 handler 调用期取值（批 107 立法：engine import 禁触库）。
    批 130：catch 扩 UndefinedColumn——未迁移库（staging 代码先于 schema）回落 {}，
    读点走代码缺省，禁炸。
    """
    try:
        with get_conn() as conn:
            cur = conn.execute(
                "SELECT kind, sub_kind, pg_table, rebuild, pk_cols, float_cols, text_cols, "
                "overlap_days, lag_trade_days "
                "FROM sync_kind_config WHERE sync_id=%s",
                (sync_id,))
            row = cur.fetchone()
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        return {}
    if not row:
        return {}
    return {"kind": row[0], "sub_kind": row[1], "pg_table": row[2], "rebuild": row[3],
            "pk_cols": list(row[4] or []),
            "float_cols": list(row[5] or []), "text_cols": list(row[6] or []),
            # 批 130·期二：窗口参数族层宿主（None=零消费行/未回填——读点走代码缺省）。
            # len 守卫：mock/旧库形（7 列）不炸，两键缺省 None
            **({"overlap_days": row[7], "lag_trade_days": row[8]} if len(row) > 8 else {})}


def _fetch_supply(adapter, *, kind: str, sub_kind: str | None, symbols: tuple[str, ...],
                  start: str, end: str, freq: str, preserve: bool = True):
    """构造 supply DataRequest → 直接 adapter.fetch（决策 4：不走 routing.resolve）。"""
    from datetime import datetime as _dt

    from src.quant_common.contract import DataRequest
    rng = (_dt.strptime(start, "%Y%m%d"), _dt.strptime(end, "%Y%m%d"))
    return adapter.fetch(DataRequest(
        kind=kind, symbols=symbols, temporality="historical", sub_kind=sub_kind,
        range_=rng, freq=freq, consumer_tag="sync", mode="supply",
        preserve_current_normalization=preserve))


def _sync_via_kind_daily_batch(adapter, *, sub: str, cfg: dict, start: str, end_date: str,
                               progress_cb: Callable | None = None,
                               _backfill_diff: bool = False) -> dict:
    """bar_daily+stock/etf 逐日批：镜像 _sync_by_trade_date 语义（fetch 替代 pro_api_fn+save_fn）。

    逐日 fetch(bar_daily, sub, range_=(day,day)) → _save_bars（DB 写在熔断上下文外，保持归因拆分）；
    failed_dates/last_success_date（连续成功末）/expected_days 与 _sync_by_trade_date 一致。
    返回含 last_success_date 键 → sync() 走三态游标。
    """
    from src.data_platform.rate_limit import rate_limit_context
    ds = _get_rate_ds(adapter.provider)
    api_name = _api_name_of(cfg)
    # 批 99：同 _sync_by_trade_date 接交易日历（bar 族日线回补也走本函数，原同为 freq="B"）
    _trade_days = _trade_dates_in_range(start, end_date)
    if _trade_days is not None:
        date_range = _trade_days
    else:
        date_range = [d.strftime("%Y%m%d")
                      for d in pd.date_range(start=start, end=end_date, freq="B")]
    # 批 171d-D（编码期修正）：daily_batch **不适用日级差集**——该族是「按日全市场批」，
    # 任一真实交易日 bar_1d 恒有 ~3500 行 ⇒ 日级「已有」恒真 ⇒ 差集过滤会漏掉单标的孔洞
    # （test_multi_source 实证：stub 标的无行但日级判据说已有）。保持整段盲拉（upsert 幂等）
    # ——差集化仅 tier1 快照 5 族（单表单写者）与 cb_daily（族谓词窗零缺失短路）。
    total = len(date_range)
    total_pulled = 0
    total_saved = 0
    failed_dates: list[str] = []
    last_success_date: str | None = None
    broken = False

    def _pull_day(day: str) -> tuple[int, int]:
        """单日拉取＋落库——**主循环与对账内联重拉共用同一实现**（防两套语义漂移）。"""
        with rate_limit_context(ds, api_name):
            frame = _fetch_supply(adapter, kind="bar_daily", sub_kind=sub,
                                  symbols=(), start=day, end=day, freq="1D")
        if not frame.rows:
            return 0, 0
        return len(frame.rows), _save_bars(list(frame.rows))

    for i, d in enumerate(date_range, 1):
        trade_date = d if isinstance(d, str) else d.strftime("%Y%m%d")
        try:
            _p, _s = _pull_day(trade_date)
            total_pulled += _p
            total_saved += _s
        except Exception as e:
            failed_dates.append(f"{trade_date}:{type(e).__name__}:{str(e)[:40]}")
            broken = True
        else:
            if not broken:
                last_success_date = trade_date
        if progress_cb:
            progress_cb(i, total, trade_date)

    # 批 109（设计 §7.1 主路径）：日期级差集 → 内联重拉 → 仍缺落 sync_gap ＋ 聚合告警。
    # 期望集**唯一来源**＝上面的 `_trade_days`（覆盖感知）；`None` ⇒ 对账侧 **fail-closed 到
    # uncertain**（拉取侧上面已 fail-open 回 `freq="B"`——两者刻意不同，见 `_reconcile_dates`）。
    # 「缺≠失败」：主循环把「上游返回空帧」记成成功，差集才能抓到这类**静默洞**。
    _rec = _reconcile_dates(
        cfg["id"], table="bar_1d",
        date_expr="to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD')",
        where="symbol IN (SELECT vt_symbol FROM security_master WHERE category=%s)",
        where_params=(sub,), expected=_trade_days, win_lo=start, win_hi=end_date,
        repull_fn=_pull_day)

    return {
        "pulled": total_pulled,
        "saved": total_saved,
        "failed_dates": failed_dates,
        "expected_days": _expected_trading_days(start, end_date),
        "actual_days": len(date_range) - len(failed_dates),
        "last_success_date": last_success_date,
        "start": start,
        "gap_dates": _rec["gap_dates"],
        "reconcile": _rec,
    }


def _sync_via_kind_cb_daily(adapter, *, sync_id: str, start: str, end_date: str,
                            progress_cb: Callable | None = None,
                            _backfill_diff: bool = False) -> dict:
    """bar_daily+convertible 区间（镜像已退役的 _sync_cb_daily——批 72 一步切）：单次 fetch → _save_bars；无 last_success_date。

    批 109：**主拉取是整段单 fetch**（不逐日）⇒ 缺日无「逐日循环」可依赖，对账的内联重拉走
    **单日区间** `_fetch_supply(kind='bar_daily', sub_kind='convertible', (day,day))`（任务文件产出 2
    明写）。转债宇宙取 SM `category='convertible'`（裁定 Q3：前缀法 `11/12/13` 实测漏 `10`×13+`14`×5）。
    """
    from src.data_platform.rate_limit import rate_limit_context

    def _pull_day(day: str) -> tuple[int, int]:
        with rate_limit_context(_get_rate_ds(adapter.provider), "cb_daily"):
            frame = _fetch_supply(adapter, kind="bar_daily", sub_kind="convertible",
                                  symbols=(), start=day, end=day, freq="1D")
        if not frame.rows:
            return 0, 0
        return len(frame.rows), _save_bars(list(frame.rows))

    # 批 171d-D：回补差集化（cb_daily 段式——零缺失短路；**父级回补上下文门控**同
    # daily_batch：直调默认 False 盲拉）。有缺失仍整段 fetch（upsert 幂等）。
    _local_have = (_local_dates(
        "bar_1d", "to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD')",
        where="symbol IN (SELECT vt_symbol FROM security_master WHERE category='convertible')")
        if _backfill_diff else None)
    _cb_expected = _trade_dates_in_range(start, end_date)
    if (_local_have is not None and _cb_expected is not None
            and all(d in _local_have for d in _cb_expected)):
        logger.info("回补差集(cb_daily)：窗 %d 日零缺失 ⇒ 跳过主 fetch", len(_cb_expected))
        pulled = saved = 0
        class _Empty:
            rows = []
        frame = _Empty()
    else:
        with rate_limit_context(_get_rate_ds(adapter.provider), "cb_daily"):
            frame = _fetch_supply(adapter, kind="bar_daily", sub_kind="convertible",
                                  symbols=(), start=start, end=end_date, freq="1D")
        pulled = len(frame.rows)
        saved = _save_bars(list(frame.rows)) if frame.rows else 0

    # 批 109：整段单 fetch 的族**尤其**需要日期级差集——空帧/部分缺都不进 failed_dates，
    # 只有差集能把「拉回了但某几天没有」暴露出来。
    _rec = _reconcile_dates(
        sync_id, table="bar_1d",
        date_expr="to_char(ts AT TIME ZONE 'Asia/Shanghai','YYYYMMDD')",
        where="symbol IN (SELECT vt_symbol FROM security_master WHERE category='convertible')",
        expected=_trade_dates_in_range(start, end_date), win_lo=start, win_hi=end_date,
        repull_fn=_pull_day)
    return {"pulled": pulled, "saved": saved, "start": start,
            "failed_dates": [], "expected_days": _rec["expected"],
            "actual_days": _rec["expected"] - len(_rec["gap_dates"]),
            "gap_dates": _rec["gap_dates"], "reconcile": _rec,
            # 批 171d-A：无 cursor_upto 键时 sync() 走 `or end_date` 兜底——但调用侧
            # _sync_via_kind 已把 end_date 夹为 effective_end，此处补键钉死游标不变式
            # （truncated ⇒ cursor_upto ≤ effective_end，任务文件 §2 行 6）。
            "cursor_upto": end_date}


def _sync_via_kind_index(adapter, *, start: str, end_date: str,
                         progress_cb: Callable | None = None) -> dict:
    """index_daily 区间（镜像已退役的 _sync_index_daily〔000300.SH〕——批 72 一步切）：单次 fetch → save_index_bars；无 last_success_date。"""
    from src.data_platform.db import save_index_bars
    from src.data_platform.rate_limit import rate_limit_context
    with rate_limit_context(_get_rate_ds(adapter.provider), "index_daily"):
        frame = _fetch_supply(adapter, kind="index_daily", sub_kind=None, symbols=("000300.SH",),
                              start=start, end=end_date, freq="1D")
    saved = save_index_bars(list(frame.rows)) if frame.rows else 0
    return {"pulled": len(frame.rows), "saved": saved, "start": start,
            "failed_dates": [] if frame.rows else ["index_daily:empty"],
            "expected_days": None, "actual_days": None,
            # 批 171d-A 步4 P0-2：无键时 sync() or-end_date 兜底=today——增量首跑截断
            # 越窗；补键钉游标于调用侧夹后的 end_date（无截断轮恒等原值，零漂移）。
            "cursor_upto": end_date}


def _sync_via_kind_minute(adapter, *, sync_id: str, start: str, end_date: str,
                          progress_cb: Callable | None = None) -> dict:
    """bar_minute per-symbol（镜像已退役的 _sync_astock_minute——批 72 一步切）：逐只 fetch（分段在 adapter 内）→ save_bars(freq)。

    DB 写在 rate_limit_context 外（归因拆分，同已退役 _sync_astock_minute）；无 last_success_date。
    """
    from src.data_platform.db import save_bars_overwrite
    from src.data_platform.rate_limit import rate_limit_context
    ds = _get_rate_ds(adapter.provider)
    freq = _MINUTE_FREQ.get(sync_id)
    if freq is None:
        return {"pulled": 0, "saved": 0, "start": end_date, "failed_dates": [],
                "expected_days": None, "actual_days": None}
    preserve = _preserve_normalization()   # 批 58b：竞价条并入开关（默认 True 保留现行，循环外读一次）
    ts_codes = _list_static_ts_codes("astock")
    total = len(ts_codes)
    total_pulled = 0
    total_saved = 0
    failed: list[str] = []
    for i, tc in enumerate(ts_codes, 1):
        try:
            with rate_limit_context(ds, "daily"):
                frame = _fetch_supply(adapter, kind="bar_minute", sub_kind=None, symbols=(tc,),
                                      start=start, end=end_date, freq=freq, preserve=preserve)
            if frame.rows:
                total_saved += save_bars_overwrite(freq, list(frame.rows))
                total_pulled += len(frame.rows)
        except Exception as ex:
            failed.append(f"{tc}:{type(ex).__name__}:{str(ex)[:40]}")
        if progress_cb:
            progress_cb(i, total, tc)
    return {"pulled": total_pulled, "saved": total_saved, "start": start,
            "failed_dates": failed, "expected_days": None,
            "actual_days": total - len(failed),
            # 批 171d-A 步4 P0-2：同 index_daily——补键钉游标（minute 无键同族）。
            "cursor_upto": end_date}


def _sync_via_kind(cfg: dict, end_date: str, backfill_from: str | None = None,
                   progress_cb: Callable | None = None) -> dict:
    """批 58·M3 通用引擎循环：读 sync_kind_config 归置行 → 按 (kind, sub_kind) 定粒度 → fetch → 落仓。

    签名与 _HANDLERS handler 同型（sync() 游标逻辑复用）。本步只收编 bar 族 6 sync_id（决策 4），
    非 bar 族 kind 抛 UnsupportedFeature 兜底（批 72：bar 族 6 键静态路由 _VIA_KIND_IDS）。
    """
    from src.data_platform.adapters.base import UnsupportedFeature
    sync_id = cfg["id"]
    row = _read_sync_kind(sync_id)
    if not row:
        # 必须 raise（不能 return error status）——sync() 不查 r.get("status")，返回 error 会被当
        # 成功并无条件推进游标跳过整个窗口（数据丢失）。raise 让 sync() 外层 except 收编→error+不动游标。
        raise RuntimeError(f"sync_kind_config 无归置行: {sync_id}（迁移 0094 未上产）")
    kind = row["kind"]
    sub = row["sub_kind"]
    # index_daily 走已退役 sync_benchmark_index 同款 adapter 选择（_get_kline_adapter({})——指数非 K 线
    # 数据面，绕开 M2 试点 resolve 选源，否则 routing_kline_pilot=on 时会误路由到缺能力源）
    adapter = _get_kline_adapter({} if kind == "index_daily" else cfg)

    # 批 108·步 3：下界＝三方地板取 max（`retention` 真读 ＋ 源界）——替换三处**假首跑地板**：
    # ① `index_daily` 的硬编码 `20050408`（现由 `retention=2005-04-08` 承载，值不变）
    # ② `default_days`（7 / 30）③ 无游标分支的「今日回推」。
    # ⚠️ 本族**无 inception**（per-date 拉取，无逐个标的生命周期）⇒ 只能靠 retention ＋ 源界（§九.7）。
    floor_s, _fam_excl = _family_start(adapter, kind, cfg)
    floor_s = floor_s.strftime("%Y%m%d")
    _floor_clamped = bool(backfill_from and floor_s > backfill_from)   # 批 171d-B：旗标（增量轮恒 False）
    if backfill_from:
        start = max(backfill_from, floor_s)          # 回补显式起点仍受地板夹（源拿不到更早）
    else:
        last = cfg.get("last_sync_date")
        start = ((pd.Timestamp(last) + timedelta(days=1)).strftime("%Y%m%d")
                 if last else floor_s)
        if start > end_date:
            # 批 171g（DEF-04 词修）：空窗＝已追平——skipped（171g 三处早退同批）。
            return {"pulled": 0, "saved": 0, "start": start, "failed_dates": [],
                    "expected_days": 0, "actual_days": 0, "log_status": "skipped",
                    "excluded": _fam_excl}
    # 批 171d-A：单轮最大跨度（D31 §5）——回补轮夹取；bar 6 族游标数据驱动（keyed
    # last_success_date / min(failed)），子 handler 返回体天然按夹后 end_date 计算。
    start, _eff_end, _trunc = _clamp_span(start, end_date, cfg.get("_max_span_days"))
    if _trunc:
        end_date = _eff_end

    if kind == "bar_daily" and sub in ("stock", "listed_fund"):
        r = _sync_via_kind_daily_batch(adapter, sub=sub, cfg=cfg, start=start,
                                       end_date=end_date, progress_cb=progress_cb,
                                       _backfill_diff=bool(backfill_from))
    elif kind == "bar_daily" and sub == "convertible":
        r = _sync_via_kind_cb_daily(adapter, sync_id=sync_id, start=start,
                                    end_date=end_date, progress_cb=progress_cb,
                                    _backfill_diff=bool(backfill_from))
    elif kind == "index_daily":
        r = _sync_via_kind_index(adapter, start=start, end_date=end_date, progress_cb=progress_cb)
    elif kind == "bar_minute":
        r = _sync_via_kind_minute(adapter, sync_id=sync_id, start=start, end_date=end_date,
                                  progress_cb=progress_cb)
    else:
        raise UnsupportedFeature(f"通用引擎未实现 kind={kind}, sub_kind={sub}（bar 族外后续切）")
    # 批 109（P1 接线面补全）：批 108 的 `excluded` 原先**只有 crypto 工厂产出**，per-date 族
    # 把 `_family_start` 的第二返回值丢了 ⇒ `policy_discard`/`unreachable` 静默。本处透传，
    # 由 `sync()` 落 `sync_gap` **终态**行（幂等）。
    if _fam_excl:
        r["excluded"] = _fam_excl
    # 批 171d-A：截断反馈（仅回补轮）——keyed 族 next_from 优先 last_success_date（单一助手）。
    # 失败串日期形态闸（步4 B-P1-1）：minute/index 的失败是 "sym:err"/"tag:err" 非日期前缀——
    # 过滤后落助手第三分支（eff+1），防 FE 续跑钮收到 "000001.SZ" 乱值。
    if backfill_from and (_floor_clamped or _trunc):
        r["clamped"] = {"floor": floor_s if _floor_clamped else None,
                        "span": _trunc, "span_end": end_date}
        r["next_from"] = _next_from(end_date,
                                    [f.split(":")[0] for f in (r.get("failed_dates") or [])
                                     if len(f) >= 8 and f[:8].isdigit()] or None,
                                    r.get("last_success_date"))
    return r


# ═══ 三档数据第一档：全局定时同步 handler（U 审 2026-08-19）═══
# 通用模式：pull(trade_date) → DataFrame → 逐行 upsert 到专用表
# soft_time_limit 由 celery task 侧覆盖（≥600s），此处只做数据层

# 批 92：窗口下界回看重叠（自然日）。上游某日数据迟发布（>T+1）时，游标已推进到可用日
# ⇒ 下一轮窗口不再含该日 ⇒ 永久漏。回看 K 天用 upsert 幂等重拉，把这类延迟兜进窗口。
_TIER1_OVERLAP_DAYS = 3

# 批 92：按 sync_id 声明的「数据可用延迟」（交易日数）——窗口上界＝today 回推 N 个交易日。
# 未声明者 lag=0（盘后当日可得）。T+1 表必须显式声明，否则前沿日恒空拉。
_TIER1_LAG_TRADING_DAYS: dict[str, int] = {"margin_detail_sync": 1}


def _make_tier1_handler(kind: str, sub_kind: str | None, table: str, pk_cols: list[str],
                        float_cols: list[str] | None = None, text_cols: list[str] | None = None,
                        lag_trade_days: int = 0, date_param: str = "trade_date",
                        sync_id: str | None = None, cols_from_sync_kind: bool = False,
                        transform: Callable[[object], object] | None = None,
                        reconcile: bool = True):
    """工厂：生成第一档按日批量同步 handler（批 100：拉取改走 `adapter.fetch_supply(kind, sub_kind)`）。

    批 171b 两新参（默认零漂移，经 `_TIER1_BATCH_EXTRA` kwargs 边车注入——元组仍四元组）：
        transform: 源 DataFrame→落库形状适配（布尔派生/列选取），调用点在 `_pull_day` 的
            `df.empty` 判空**之后**（空帧先短路）；泛化边界＝仅形状适配，禁业务逻辑。
        reconcile: False＝**跳过整个尾部块**（`_reconcile_dates` + 返回体两键
            reconcile/gap_dates 全无）——稀疏事件表（suspend_d）零行日＝正常态，日期级
            差集会产 symbol='' 假 open。

    Args:
        kind / sub_kind: 归置键（真源 `sync_kind_config`；批 100 前本工厂硬编码 `importlib` 直连
            tushare_adapter ⇒ `sync_config.provider` 对这些项失效。现由 provider 选 adapter。
        table: 目标表名（如 'stk_limit'）
        pk_cols: 主键列（用于 ON CONFLICT）
        float_cols: NUMERIC 列名列表
        text_cols: TEXT 列名列表
        lag_trade_days: 数据可用延迟（交易日数，批 92）——窗口上界＝today 回推 N 个交易日。
            0＝当日盘后可得（默认）；1＝T+1（如 margin_detail，09:00 拉昨日）。
        date_param: 源侧窗口参数名——`trade_date`（常规，默认）/ `ann_date`（公告日驱动，如 forecast）。
        sync_id: 注册处传入的同步项 id（批 109 日期级对账的 `sync_gap` scope 键）。缺省时回落
            `cfg['id']`（运行期配置恒有），再回落 `kind`（仅供直接构造 handler 的单元测试）。
        cols_from_sync_kind: 批 115·步 2——True 时 float_cols/text_cols **忽略入参**，首调读
            `sync_kind_config`（sync_id 键）取列：列形状单一真源收编 DB（代码常量已退役）。
            **延迟到 handler 首调**而非 import 期——engine import 不得触库（批 107 立法）。
            单元测试直接构造 handler（传显式列）不受影响（本旗缺省 False）。
    """
    from src.data_platform.adapters.tushare_adapter import _safe_float   # 值归一（非分派，源无关）

    def _resolve_cols() -> tuple[list[str], list[str]]:
        """批 115·步 2：注册路径列形状取自 sync_kind_config（单源）；显式传参路径原样返回。

        **每轮 handler 调用读一次**（非首调缓存）——配置变更（加列/改列）下轮生效无须重启；
        反证也据此钉：DB 行改错 ⇒ 下一轮 sync 即红。
        """
    def _resolve_cols(_kc_row: dict | None = None):
        """批 115·步 2：列形状单源读侧——`cols_from_sync_kind=True` 时读 `sync_kind_config` 行。

        **每轮 handler 调用读一次**（非首调缓存）——配置变更（加列/改列）下轮生效无须重启；
        反证也据此钉：DB 行改错 ⇒ 下一轮 sync 即红。
        批 130（盲审 B-P2-a）：`_kc_row` 由 handler 体内已读的同一行传入——同一 sync_id
        每轮一次 SELECT（原先双发）；None=兼容旧直调路径（自读）。
        """
        if not cols_from_sync_kind:
            return list(float_cols or []), list(text_cols or [])
        row = _kc_row if _kc_row is not None else _read_sync_kind(sync_id or "")
        if not row:
            # 归置行缺失=配置债——静默退空列会把全表写成仅主键行（丢数据面），必须响亮
            raise RuntimeError(
                f"sync_kind_config 无归置行: {sync_id}（列形状单源读不到，批 115 读侧切换）")
        return row["float_cols"], row["text_cols"]

    conflict = ", ".join(pk_cols)

    def _handler(cfg: dict, end_date: str, backfill_from: str | None = None,
                 progress_cb=None) -> dict:
        """通用第一档同步：按 trade_date 拉全市场 → upsert。"""
        from src.data_platform.db import get_conn as _gc
        from src.data_platform.rate_limit import rate_limit_context
        # 批 130·期二：窗口参数调用期读族层（批 107 立法——import 期禁触库；工厂注册值降为缺省兜底）。
        # 行缺/列缺（未迁移库）→ 保持注册值；真消费行意外 NULL 也保持（0 缺省）——告警留给回归钉而非运行时噪声。
        # 盲审 B-P2-a：同一行喂 _resolve_cols（每轮一次 SELECT，原先双发）。
        _kc = _read_sync_kind(sync_id) if sync_id else {}
        # 批 115·步 2：列形状每轮解析（注册路径=sync_kind_config 单源；SQL/值归一在解析后构造）
        float_cols, text_cols = _resolve_cols(_kc or None)
        all_cols = float_cols + text_cols
        updates = ", ".join(f"{c}=EXCLUDED.{c}" for c in all_cols if c not in pk_cols)
        prov = _provider_of(cfg)
        adapter = _get_supply_adapter(cfg)
        # 批 83b：限速/熔断/用量归属随 sync_config.provider 走（原死钉 get_data_source("tushare")）
        ds = _get_rate_ds(prov)
        _overlap = int(_kc["overlap_days"]) if _kc.get("overlap_days") is not None \
            else _TIER1_OVERLAP_DAYS
        _lag = int(_kc["lag_trade_days"]) if _kc.get("lag_trade_days") is not None \
            else lag_trade_days
        # 批 92：窗口上界＝数据可用日（不再无条件用 sync() 传入的 today）——T+1 表
        # （margin_detail，lag=1）上界＝上一交易日，逐日循环不再空拉尚不可得的当日。
        end_date = _data_ready_end_date(_lag)
        # 修 2026-08-19：backfill_from 直接用（含当日）；增量才 +1 天（last_sync_date 的次日），
        # 批 92 再回看 _TIER1_OVERLAP_DAYS 天兜上游迟发布（upsert 幂等，不重复计数）。
        # 批 108·步 3：无游标时的下界＝三方地板（替换 `today−3d` 的**假首跑地板**）。
        # `_TIER1_OVERLAP_DAYS` 保留：它是**主动重叠**（兜上游迟发布），归批 109 的日期级对账
        # 取代（设计 §六），与下界无关。
        _floor_s, _fam_excl = _family_start(adapter, kind, cfg)
        _floor_s = _floor_s.strftime("%Y%m%d")
        _floor_clamped = bool(backfill_from and _floor_s > backfill_from)   # 批 171d-B：旗标
        if backfill_from:
            start_ts = max(backfill_from, _floor_s)
        else:
            _last = cfg.get("last_sync_date")
            start_ts = ((pd.Timestamp(_last)
                         + timedelta(days=1 - _overlap)).strftime("%Y%m%d")
                        if _last else _floor_s)
        # 批 171d-A：单轮最大跨度（D31 §5）——回补轮夹取（增量轮尾巴窗 <<366 恒不触）。
        # 夹取点在 end_date 被 _data_ready_end_date 重赋值（:3398）之后——先夹后判空窗。
        start_ts, _eff_end, _trunc = _clamp_span(
            start_ts, end_date, cfg.get("_max_span_days"))
        if _trunc:
            end_date = _eff_end
        if start_ts > end_date:
            # 批 171g（DEF-04 词修）：空窗＝已追平——skipped（171g 三处早退同批）。
            return {"pulled": 0, "saved": 0, "start": start_ts, "cursor_upto": end_date,
                    "failed_dates": [], "expected_days": 0, "actual_days": 0,
                    "log_status": "skipped", "excluded": _fam_excl}

        # 批 97：逐日循环接交易日历（法定节假日不再空调用）——日历未覆盖区间时
        # fail-open 回 freq="B"（宁多打、不漏拉）。trade days ⊆ business days，
        # 收窄只会少拉节假日，对 ann_date 驱动的表（forecast）也无回归。
        _trade_days = _trade_dates_in_range(start_ts, end_date)
        if _trade_days is not None:
            date_range = _trade_days
        else:
            date_range = [d.strftime("%Y%m%d")
                          for d in pd.date_range(start=start_ts, end=end_date, freq="B")]
        # 批 171d-D：稠密白名单回补差集化——拉取循环前一次查窗内已有日，只拉缺失日
        # （稀疏族不罩：缺日≠不完整，重放=upsert 刷新；_local_dates None ⇒ fail-open 回
        # 整段盲拉+告警——禁 fail-closed 中止回补）。注：预读与收尾对账各查一次
        # （_local_dates 两读，~秒级/次）——复用未做，如需优化在 _reconcile_dates 加
        # 预读复用参（快核备注1 记账）。
        _win_n = len(date_range)   # 批 171d-D（A-P1-3）：全窗口径先捕（差集过滤前）
        _local_have: set[str] | None = None
        if backfill_from and (cfg.get("id") or sync_id or kind) in _DENSE_BACKFILL_IDS:
            _local_have = _local_dates(table, date_param)
            if _local_have is None:
                logger.warning("回补差集预读不可读（%s）⇒ fail-open 整段盲拉", table)
            else:
                _missing_days = [d for d in date_range if d not in _local_have]
                if not _missing_days:
                    logger.info("回补差集：窗 %d 日零缺失 ⇒ 跳过拉取直达对账", len(date_range))
                    date_range = []
                elif len(_missing_days) < len(date_range):
                    logger.info("回补差集：窗 %d 日缺 %d 日（%s..%s）",
                                len(date_range), len(_missing_days),
                                _missing_days[0], _missing_days[-1])
                    date_range = _missing_days
        # 修 2026-08-19：insert_cols 含 PK，placeholders 必须同长（原漏 PK 导致每日 INSERT 失败）
        insert_cols = pk_cols + [c for c in all_cols if c not in pk_cols]
        placeholders = ", ".join(["%s"] * len(insert_cols))
        cols_sql = ", ".join(insert_cols)
        upsert = (f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders}) "
                  f"ON CONFLICT ({conflict}) DO UPDATE SET {updates}" if updates else
                  f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders}) "
                  f"ON CONFLICT ({conflict}) DO NOTHING")

        def _pull_day(td: str) -> int:
            """单日拉取＋upsert——**主循环与对账内联重拉共用同一实现**。"""
            # forecast 按 ann_date 拉（公告日驱动），其余按 trade_date；
            # 限速（限流治理吸收）：原 0.3s 硬编码 → rate_limit_context 三级可调
            # 批 64b：档键从 "daily" 改 per-API（table==api 名，DEFAULT_RATE_LIMITS 各键 0.3s）
            with rate_limit_context(ds, table):
                # 批 100：拉取经 adapter（provider 生效）——日期参数由 date_param 声明
                df = adapter.fetch_supply(kind, sub_kind, **{date_param: td})
            if df is None or df.empty:
                return 0
            if transform is not None:
                # 批 171b：形状适配（布尔派生/列选取）——空判之后（transform 只见非空全列帧）
                df = transform(df)
            with _gc() as conn:
                with conn.cursor() as cur:
                    # DB 优化（2026-08-21 盘点）：逐行 execute（单日全市场 ~5000 次往返）
                    # → executemany 一次提交（psycopg3 pipeline，db.py save_bars 同款范式）
                    batch = []
                    for row in df.to_dict("records"):
                        vals = []
                        for c in insert_cols:
                            v = row.get(c)
                            if c in (float_cols or []):
                                vals.append(_safe_float(v) if v is not None else None)
                            else:
                                vals.append(str(v) if v is not None else None)
                        batch.append(tuple(vals))
                    cur.executemany(upsert, batch)
                conn.commit()
            # 批 117：st_list 落表后派生 security_state(st) 时变行（ST-only 单态名单——
            # 在档=is_st:true；不在档=非 ST（无行即默认态）。P0-2 教训：名单是单态的，
            # 权限层只消费正向事实（见 decisions.md 2026-10-10 架构律）。
            if table == "st_list":
                _derive_st_states_from_st_list(df)
            return len(df)

        total_pulled = total_saved = 0
        failed_dates = []
        for td in date_range:
            try:
                n = _pull_day(td)
                total_pulled += n
                total_saved += n
            except Exception as e:
                failed_dates.append(f"{td}:{type(e).__name__}:{str(e)[:40]}")
            if progress_cb:
                progress_cb(len(date_range), len(date_range), td)

        # 批 171d-A：截断反馈（仅回补轮出具——增量轮截断静默自动续，防 FE 续跑钮错配）。
        _clamped_extra = {}
        # 批 171d-B：两维正交——floor 夹起点（旗标）或 span 截终点，任一即出具。
        # （批 171d-D 行预算截断接线在**正常尾部出口**处——_rec 仅 reconcile 分支存在，
        # 此块位于早退 return 之前不可引用。）
        if backfill_from and (_floor_clamped or _trunc):
            _nf_days = [f.split(":")[0] for f in failed_dates
                        if len(f) >= 8 and f[:8].isdigit()]
            _clamped_extra = {
                "clamped": {"floor": _floor_s if _floor_clamped else None,
                            "span": _trunc, "span_end": end_date},
                "next_from": _next_from(end_date, _nf_days or None)}
        if not reconcile:
            # 批 171b：稀疏事件表（suspend_d）跳过整个尾部块——零行日=正常态，日期级差集
            # 会产 symbol='' 假 open；无 reconcile/gap_dates 两键。
            # 批 171d-A：本出口（suspend_d 回补族）同样带 clamped/next_from——跨轮续跑主场景。
            # 批 171d-D：稀疏成功闸——failed 非空游标停连续成功末日（首日失败回退≤overlap，
            # 幂等无害；D31 §3 全稀疏轨纪律）。
            return {"pulled": total_pulled, "saved": total_saved, "start": start_ts,
                    "cursor_upto": _sparse_cursor_end(end_date, failed_dates),
                    "failed_dates": failed_dates,
                    "expected_days": _win_n, "actual_days": len(date_range) - len(failed_dates),
                    "excluded": _fam_excl, **_clamped_extra}
        # 批 109（**§7.1 明写「TIER1 族当前 handler 自算窗口，收编时须一并纳入」**）：
        # 日期级差集。期望集与拉取循环**同一列表** `_trade_days`（覆盖感知）；`None` ⇒ uncertain。
        # 本地存在性比 `date_param` 对应的列（forecast 是 `ann_date`——拉取参数即落库列）。
        _rec = _reconcile_dates(
            sync_id or cfg.get("id") or kind, table=table, date_expr=date_param,
            expected=_trade_days, win_lo=start_ts, win_hi=end_date, repull_fn=_pull_day)
        _sid_key = sync_id or cfg.get("id") or kind
        # 批 171d-D：稀疏成功闸扩全轨——非白名单的 reconcile=True 族（forecast/
        # top_list/block_trade）同收紧。
        # 批 171d-C（B-P0-1/A-P0-1）：判据重指 `_DERIVED_CURSOR_IDS`（原 `_CAP_EMIT_IDS`
        # 清空后恒 False ⇒ tier1 稠密 5 族误落稀疏闸＝D1 借尸还魂）。派生族走 end_date
        # 推进+sync() 读侧派生 min 结构收口；API 级失败日变中窗缺口由 sync_gap 主张
        # （D31 裁定 3）。
        _sparse_end = (end_date if _sid_key in _DERIVED_CURSOR_IDS
                       else _sparse_cursor_end(end_date, failed_dates))
        # 批 171d-D（步4 A/B 同撞 P1）：行预算截断接线——_rec 在此已存在（reconcile 分支内）；
        # 截断 ⇒ 并入/改写 clamped 与 next_from（优先 still_missing 首日=剩余差集续拉点）。
        if backfill_from and _rec.get("budget_truncated"):
            _still = _rec.get("still_missing") or []
            _cl = dict((_clamped_extra or {}).get(
                "clamped", {"floor": None, "span": False, "span_end": end_date}))
            _clamped_extra = {"clamped": _cl,
                              "next_from": (_still[0] if _still else
                                            (_clamped_extra or {}).get(
                                                "next_from", end_date))}
        return {"pulled": total_pulled, "saved": total_saved, "start": start_ts,
                "cursor_upto": _sparse_end,
                "failed_dates": failed_dates,
                "expected_days": _win_n, "actual_days": len(date_range) - len(failed_dates),
                "excluded": _fam_excl, "gap_dates": _rec["gap_dates"], "reconcile": _rec,
                **_clamped_extra}

    return _handler


def _make_full_rebuild_handler(kind: str, sub_kind: str | None, table: str, pk_cols: list[str],
                              date_param: str | None = None):
    """工厂：生成全量重建 handler（每周一跑，DELETE 全表后 INSERT）。

    批 100：拉取改走 `adapter.fetch_supply(kind, sub_kind)`（provider 生效）；`date_param=None`
    表示源接口无窗口参数（快照，如 namechange）——引擎对同族 kind 传统一形态，adapter 侧各取所需。

    批 56a·M1：重建后若表=namechange，追加派生 security_state(st) 时变行——
    ST 状态从曾用名推断（当前有效名含 ST→is_st=true，start_date=生效日，
    29 号 §四六源之一：st←namechange_sync，含 start_date 天然 PIT）。

    批 115·步 2：`text_cols` 参数退役——批 100 起 handler 体按 `df.columns` 全列 str 落库，
    本参数已无消费点（死参数）；列形状单源收编见 `_make_tier1_handler(cols_from_sync_kind)`。
    """
    def _handler(cfg: dict, end_date: str, backfill_from: str | None = None,
                 progress_cb=None) -> dict:
        from src.data_platform.db import get_conn as _gc
        from src.data_platform.rate_limit import rate_limit_context
        prov = _provider_of(cfg)
        adapter = _get_supply_adapter(cfg)
        _kw = {date_param: end_date} if date_param else {}
        with rate_limit_context(_get_rate_ds(prov), table):   # 批 64b 裸调收编（namechange/concept，档 0.3s）；批 83b provider 真路由；批 100 拉取经 adapter
            df = adapter.fetch_supply(kind, sub_kind, **_kw)
        if df is None or df.empty:
            return {"pulled": 0, "saved": 0, "start": "", "failed_dates": ["空数据"], "expected_days": 1, "actual_days": 0}
        # 批 146：上游返回内部重复行时全删全插撞 df 自身重复键（namechange 2026-10 实证
        # duplicate key (ts_code,name,start_date)）——写入前按主键去重。交集空跳过
        # （drop_duplicates(subset=[]) 的 falsy subset 会退化全列去重，非本意）。
        _pk = [c for c in (pk_cols or []) if c in df.columns]
        if _pk:
            df = df.drop_duplicates(subset=_pk, keep="last")
        cols = list(df.columns)
        placeholders = ", ".join(["%s"] * len(cols))
        cols_sql = ", ".join(cols)
        with _gc() as conn:
            # DB 优化（2026-08-21 盘点）：DELETE+逐行 INSERT 单事务（表随周增长持锁越长）
            # → executemany 一次提交（缩短 DELETE→INSERT 间的锁窗口）
            conn.execute(f"DELETE FROM {table}")
            with conn.cursor() as cur:
                batch = [tuple(str(row[c]) if row[c] is not None else None for c in cols)
                         for row in df.to_dict("records")]
                cur.executemany(f"INSERT INTO {table} ({cols_sql}) VALUES ({placeholders})", batch)
            conn.commit()
        if table == "namechange":
            _derive_st_states(df)
        return {"pulled": len(df), "saved": len(df), "start": "full",
                "failed_dates": [], "expected_days": 1, "actual_days": 1}

    return _handler


def _derive_st_states(df) -> None:
    """从 namechange 全表派生 ST 时变行（fail-soft）。

    规则：每只股票的每个曾用名区间一行；name 含 'ST'→is_st=true。
    脏值防御（盲审 B）：ts_code/name/start_date 为 NaN 等非字符串跳行；
    历史区间（end_date 非空）缺 start_date 跳行——防伪行以 today 为 effective_from
    遮蔽现行 ST 状态；现行名（end_date 空）缺 start 落 today（现行状态不丢）。
    ⚠️ 批 117 起 ST 判定真源=st_list 官方快照（perms 直读 st_list 表）；本派生保留为
    历史/降级参考（namechange 重建联动不删——任务书「namechange 派生保留为 fallback」）。
    """
    from datetime import date as _d
    try:
        rows = []
        today = _d.today().isoformat()
        for r in df.to_dict("records"):
            ts = r.get("ts_code")
            name = r.get("name")
            name = name if isinstance(name, str) else ""       # NaN 真值——isinstance 挡
            if not isinstance(ts, str) or not ts or not name:
                continue
            start = r.get("start_date")
            start = start.strip() if isinstance(start, str) else ""
            end = r.get("end_date")
            end = end.strip() if isinstance(end, str) else ""
            if start.isdigit() and len(start) == 8:
                eff = f"{start[:4]}-{start[4:6]}-{start[6:8]}"
            elif not end:
                eff = today
            else:
                continue
            rows.append((_ts_to_vt_prefix(ts), eff, "st",
                         {"name": name, "is_st": "ST" in name.upper()}))
        _sm_upsert_state(rows)
        logger.info("security_state(st) 派生 %d 行（namechange 重建）", len(rows))
    except Exception as e:
        logger.warning("security_state(st) 派生失败（不影响 namechange 同步）: %s", e, exc_info=True)


def _derive_st_states_from_st_list(df) -> None:
    """批 117：从 st_list 官方名单快照派生 security_state(st) 时变行（fail-soft）。

    与 namechange 派生的差异：官方名单是 **ST-only 单态快照**（P0-2 实证修正：
    当日全市场 ST 股 ~200 行，非 ST 不在档是正常态）——在档即 is_st=true，
    不在档=非 ST（无须写行——非 ST 是「无行」默认态）。effective_from=快照 trade_date
    （官方口径，非 today 兜底）。
    """
    try:
        rows = []
        for r in df.to_dict("records"):
            ts = r.get("ts_code")
            td = r.get("trade_date")
            name = r.get("name") if isinstance(r.get("name"), str) else ""
            if not isinstance(ts, str) or not ts:
                continue
            td = str(td) if td is not None else ""
            if len(td) == 8 and td.isdigit():
                eff = f"{td[:4]}-{td[4:6]}-{td[6:8]}"
            else:
                continue
            rows.append((_ts_to_vt_prefix(ts), eff, "st",
                         {"name": name, "is_st": True, "type_name": r.get("type_name")}))
        _sm_upsert_state(rows)
        logger.info("security_state(st) 派生 %d 行（st_list 官方名单）", len(rows))
    except Exception as e:
        logger.warning("security_state(st) 派生失败（不影响 st_list 同步）: %s", e, exc_info=True)


# 注册 tier1 handler（批 115·步 2：列形状单一真源=sync_kind_config，代码常量退役）。
# 按日批量的（7 个）。元组＝(kind, sub_kind, 目标表, 主键)。kind/sub_kind/pk_cols 真源＝
# sync_kind_config（批 100：test_batch100 与归置行对账，漂移即红）；date_param 声明源侧窗口
# 参数名。float/text_cols 由 handler 首调读本表归置行（cols_from_sync_kind=True）——import
# 期零触库（批 107 立法），注册处零列字面量（单源化）。
_TIER1_BATCH = {
    "stk_limit_sync":     ("stk_limit",      None,            "stk_limit",     ["trade_date","ts_code"]),
    "moneyflow_sync":     ("featured_daily", "moneyflow",     "moneyflow",     ["ts_code","trade_date"]),
    "margin_detail_sync": ("featured_daily", "margin_detail", "margin_detail", ["trade_date","ts_code"]),
    "top_list_sync":      ("featured_daily", "top_list",      "top_list",      ["trade_date","ts_code"]),
    "block_trade_sync":   ("featured_daily", "block_trade",   "block_trade",   ["ts_code","trade_date"]),
    "cyq_perf_sync":      ("featured_daily", "cyq_perf",      "cyq_perf",      ["ts_code","trade_date"]),
    "forecast_sync":      ("financial_stmt", "forecast",      "forecast",      ["ts_code","ann_date","end_date"]),
    # 批 117：ST 官方名单（按日全市场快照，范式照抄 stk_limit；ST 判定真源切此表）
    "st_list_sync":       ("featured_daily", "st_list",       "st_list",       ["trade_date","ts_code"]),
    # 批 171b：停牌日历（suspend=DataKind 既有词；稀疏事件表 ⇒ reconcile=False 经 EXTRA 边车）
    "suspend_d_sync":     ("suspend",         None,            "suspend_calendar", ["ts_code","trade_date"]),
}
# 批 171b：kwargs 边车（元组仍四元组——test_batch100/test_batch107 的 4 元组解包不破；
# 既有 8 键 get 返空 dict ⇒ 逐字零漂移）。transform＝suspend_timing→full_day 布尔派生+
# 列选取；reconcile=False＝跳过尾部对账块。
# 批 171d-D：回补差集化**稠密白名单**（每日快照族——有 per-date 期望判据；稀疏 4 族
# suspend_d/forecast/top_list/block_trade 保持整窗重放=upsert 刷新语义，D31 §4 v2.5）。
_DENSE_BACKFILL_IDS = frozenset({
    "stk_limit_sync", "moneyflow_sync", "margin_detail_sync",
    "cyq_perf_sync", "st_list_sync",
})

_TIER1_BATCH_EXTRA: dict[str, dict] = {
    "suspend_d_sync": {
        "transform": lambda df: df.assign(full_day=df["suspend_timing"].isna())[
            ["ts_code", "trade_date", "suspend_type", "full_day"]],
        "reconcile": False,
    },
}
for _sid, (_kind, _sub, _tbl, _pk) in _TIER1_BATCH.items():
    _HANDLERS[_sid] = _make_tier1_handler(
        _kind, _sub, _tbl, _pk,
        lag_trade_days=_TIER1_LAG_TRADING_DAYS.get(_sid, 0),
        date_param="ann_date" if _sid == "forecast_sync" else "trade_date",
        sync_id=_sid, cols_from_sync_kind=True,
        **_TIER1_BATCH_EXTRA.get(_sid, {}))

# 全量重建的（2 个）。元组＝(kind, sub_kind, 目标表, 主键, date_param)；date_param=None＝源无窗口（快照）
_TIER1_FULL = {
    "namechange_sync": ("static_list",    "namechange", "namechange", ["ts_code","name","start_date"], None),
    # 批 171m（concept_sync 诊断收口）：date_param 原误写 'trade_date'——concept 是**全量
    # 列表接口**（带 trade_date=今日 ⇒ 按日过滤后 0 行 ⇒ 每轮恒空数据恒 partial，11-01/02
    # 实证；批 146 修了列投影没修参数面）。改 None=快照语义（与 namechange 同型——
    # 3000 行全量重建，引擎幂等）。真调直证：无参 3000 行/带今日 0 行。
    "concept_sync":    ("industry_class", "concept",    "concept",    ["ts_code"],                       None),
}
for _sid, (_kind, _sub, _tbl, _pk, _dp) in _TIER1_FULL.items():
    _HANDLERS[_sid] = _make_full_rebuild_handler(
        _kind, _sub, _tbl, _pk, date_param=_dp)

# 防双注册钉（批 72）：位置=两个 tier1 注册循环之后——钉全量 14 键（字面量 5+工厂 9），
# 未来往 _TIER1_BATCH/_TIER1_FULL 回填 bar 族键也在本钉覆盖内（双盲 A P1-2 修正——
# 原位于注册循环前只钉 5 键字面量，工厂回填路径静默失效）；测试钉=test_sync_via_kind 导入后态断言
assert not (_VIA_KIND_IDS & set(_HANDLERS))


# ====================================================================
# per-symbol 同步 / 回补 / 删除（完整性驱动，非游标驱动）
# ====================================================================

# per-symbol 同步元数据：sync_id -> (freq, table, kind, bar_type)
#   freq:     K 线频率（bar 表 freq 列 + save_bars 表后缀）
#   table:    PG 表名（bar_1D / bar_1min / bar_5min）
#   kind:     标的来源（astock/etf/cb，对应静态信息表 + tushare api）
#   bar_type: daily（按交易日，pro.daily/fund_daily/cb_daily）/ minute（stk_mins per-symbol 拉取）
_PER_SYMBOL_META: dict[str, tuple[str, str, str, str]] = {
    "astock_daily":       ("1D",   "bar_1D",   "astock", "daily"),
    "listed_fund_daily":          ("1D",   "bar_1D",   "listed_fund", "daily"),
    "cb_daily":           ("1D",   "bar_1D",   "cb",     "daily"),
    "astock_minute":      ("1min", "bar_1min", "astock", "minute"),
    "astock_minute_5min": ("5min", "bar_5min", "astock", "minute"),
}
_PER_SYMBOL_SYNC_IDS = set(_PER_SYMBOL_META)

# 各 sync_id 对应的：tushare 拉取 API / 静态信息表 / ts_code 来源
# astock_daily -> pro.daily(ts_code=) / asset_static_info
# listed_fund_daily    -> pro.fund_daily(ts_code=) / listed_fund_basic
# cb_daily     -> pro.cb_daily(ts_code=) / cb_basic_info（注：cb_daily 按日期拉全量更高效，per-symbol 仍支持）
# astock_minute/_5min -> pro.stk_mins(ts_code=,freq=) / asset_static_info（per-symbol only，不支持按日全市场）

_TUSHARE_MIN_DATE = os.environ.get("SYNC_START_DATE", "20100101")  # 全量起点，.env 可配（默认 2010）


def _get_pro_api(sync_id: str):
    """返回 (adapter, kind, freq, bar_type)（24 号 adapter 化，替代原 pro/api_fn）。

    adapter 按 sync_config.provider 路由；kind/freq/bar_type 从 _PER_SYMBOL_META。
    不支持的 sync_id 返回 (adapter, None, None, None)。
    """
    adapter = _get_kline_adapter(_get_config(sync_id))
    meta = _PER_SYMBOL_META.get(sync_id)
    if meta is None:
        return adapter, None, None, None
    freq, _table, kind, bar_type = meta
    return adapter, kind, freq, bar_type


def _list_static_ts_codes(kind: str) -> list[str]:
    """从静态信息表取全部 ts_code（Tushare 格式）。

    盲审 B-P0：static_symbols 只写 A 股（股票，static_list_sync 仅 stock_basic 入库），
    对 kind=etf/cb 不能走快路径——会返回股票代码，delete_by_sync_item 删错标的（数据丢失）。
    astock 走 static_symbols 快路径（含退市标记），etf/cb 直查专用表。
    """
    if kind == "astock":
        # P3-14: 优先 static_symbols（含退市标记）
        try:
            with get_conn() as conn:
                cur = conn.execute("SELECT ts_code FROM static_symbols WHERE coalesce(delisted, false) = false ORDER BY ts_code")
                rows = cur.fetchall()
            if rows:
                return [r[0] for r in rows]
        except Exception as e:
            logger.warning("查询 static_symbols 失败: %s", e)
    table = {"astock": "asset_static_info", "listed_fund": "listed_fund_basic", "cb": "cb_basic_info"}[kind]
    with get_conn() as conn:
        cur = conn.execute(f"SELECT ts_code FROM {table} ORDER BY ts_code")
        return [r[0] for r in cur.fetchall()]


def _get_list_date(kind: str, ts_code: str) -> str:
    """查某标的**产生时间**（上市/上币日，YYYYMMDD）；不可得 ⇒ 回退 `_TUSHARE_MIN_DATE`。

    批 108·步 2（裁定 G①）：**真源改读 `security_master.list_date`**。原读
    `asset_static_info` / `listed_fund_basic` / `cb_basic_info` 三张**源表**——与 SM 构成
    **inception 双源**（两处都由同一 df fan-out 写 ⇒ 可漂移），且那三表是 **tushare 专属**
    形状（§九.6「换源即错」）。SM 是**跨市场**主档 ⇒ 唯一真源，crypto 与 astock 同形取用。

    `kind` 参数保留（5 个调用点同签名），但本实现**不再按 kind 选表**——SM 按 `vt_symbol` 查。
    回退值 `_TUSHARE_MIN_DATE` 仍为 **tushare 专属**（挂账 G-3：真换源时须换）。
    """
    vt = _ts_to_vt_prefix(ts_code)
    with get_conn() as conn:
        cur = conn.execute("SELECT list_date FROM security_master WHERE vt_symbol=%s", (vt,))
        row = cur.fetchone()
    ld = row[0] if row else None
    if not ld or str(ld).strip() in ("", "None", "nan"):
        return _TUSHARE_MIN_DATE
    # 形如 1990-12-19 / 19901219
    s = str(ld).strip().replace("-", "").replace("/", "")
    if len(s) != 8 or not s.isdigit():
        return _TUSHARE_MIN_DATE
    # 早于 2010 的从 2010 起（Tushare daily 最早）
    return s if s >= _TUSHARE_MIN_DATE else _TUSHARE_MIN_DATE


def _local_bar_range(vt_symbol: str, table: str = "bar_1D") -> tuple[str | None, str | None, int]:
    """查指定 bar 表该标的本地首末日 + 条数。表不存在返回空（新库容错）。"""
    try:
        with get_conn() as conn:
            cur = conn.execute(
                f"SELECT min(ts)::date, max(ts)::date, count(*) FROM {table} WHERE symbol=%s",
                (vt_symbol,))
            row = cur.fetchone()
    except psycopg.errors.UndefinedTable:
        return None, None, 0
    if not row or not row[0]:
        return None, None, 0
    return str(row[0]).replace("-", ""), str(row[1]).replace("-", ""), int(row[2])


def _local_trade_dates(vt_symbol: str, table: str = "bar_1D") -> list[str]:
    """查指定 bar 表该标的本地已有交易日列表（YYYYMMDD 升序，去重）。

    日线表每日一行；分钟线表每日多行，distinct date(ts) 去重。表不存在返回空。
    """
    try:
        with get_conn() as conn:
            cur = conn.execute(
                f"SELECT DISTINCT to_char(ts AT TIME ZONE 'Asia/Shanghai', 'YYYYMMDD') FROM {table} "
                f"WHERE symbol=%s ORDER BY 1",
                (vt_symbol,))
            return [r[0] for r in cur.fetchall()]
    except psycopg.errors.UndefinedTable:
        return []


def _expected_trade_dates(start: str, end: str) -> list[str]:
    """算区间内预期 A 股交易日（YYYYMMDD 升序）。

    优先 trade_cal（DB 多年）-> pro.trade_cal 按年拉补 -> 回退工作日。
    （原 api_fn 形参未使用，24 号 adapter 化时删除。）
    """
    # 1. trade_cal DB（逐年，可能不全）
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT to_char(cal_date, 'YYYYMMDD') FROM trade_cal "
            "WHERE exchange='SSE' AND is_open=1 AND cal_date >= %s AND cal_date <= %s ORDER BY cal_date",
            (start, end))
        dates = [r[0] for r in cur.fetchall()]
    if dates:
        return dates
    # 2. trade_cal DB 没覆盖该区间 -> pro.trade_cal 按年拉
    #    批 83b：此处**故意**仍钉 tushare（不做 provider 真路由）——交易日历是交易所的
    #    市场级共同事实、非某数据源私有数据，P1-4 已裁"非 bar 项 provider 恒 tushare"；
    #    且本函数是无 cfg 的完整性工具（_find_gaps 调用），无 provider 可读。
    try:
        pro = _get_pro()
        start_y = int(start[:4])
        end_y = int(end[:4])
        all_d = []
        from src.data_platform.rate_limit import rate_limit_context
        _ds = _get_rate_ds("tushare")
        for y in range(start_y, end_y + 1):
            with rate_limit_context(_ds, "trade_cal"):   # 批 67：裸调收编（按年循环逐次包）
                df = pro.trade_cal(exchange="SSE", start_date=f"{y}0101", end_date=f"{y}1231")
                _ds.record_usage(api_calls=1, api_name="trade_cal", provider="tushare")
            if df is not None and not df.empty:
                all_d.extend([str(d) for d in df[df["is_open"] == 1]["cal_date"].tolist()])
        if all_d:
            all_d.sort()
            return all_d
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    # 3. 回退：工作日（pandas freq=B）
    return [d.strftime("%Y%m%d") for d in pd.date_range(start=start, end=end, freq="B")]


def _find_gaps(kind: str, ts_code: str, first: str, last: str,
               table: str = "bar_1D") -> list[tuple[str, str]]:
    """找该标的缺口段——薄封装调层1 compute_gaps_bulk（算法单一真源，I1/I4）。

    签名不变（callers sync_symbol/lazy_repair 零改）。扫描区间 first~今天；
    expected_dates 用 _expected_trade_dates（日历真源），floor 不传（早期缺口
    由 sync_symbol 的 auto 语义单独处理，此处只找本地区间内缺失）。
    """
    from src.data_platform.schema import to_vt_symbol
    from src.data_platform.integrity_snapshot import compute_gaps_bulk, get_expected_dates
    vt = to_vt_symbol(ts_code)
    if first is None:
        return []
    today = date.today().strftime("%Y%m%d")
    # 日历真源：优先 get_expected_dates（trade_cal），失败回落 _expected_trade_dates
    expected = get_expected_dates() or _expected_trade_dates(first, today)
    # compute_gaps_bulk 的 first_last 用 (first, today)——尾部也扫；表由参数指定
    freq = {"bar_1D": "1D", "bar_1min": "1min", "bar_5min": "5min"}.get(table, "1D")
    gaps_map = compute_gaps_bulk(
        freq, {vt: (str(first)[:10].replace("-", ""), today)},
        expected_dates=expected, floor_date=None)
    return gaps_map.get(vt, [])


def _pull_daily_df(adapter, ts_code: str, start: str, end: str, kind: str = "astock") -> "pd.DataFrame | None":
    """日线拉取（只 API，异常透传）。返回 df；None/空/缺 trade_date 列返回对应值。

    归因拆分（2026-09-03）：与 _fetch_and_save 的差异——不吞 API 异常、不写库，
    供 sync_all 在 rate_limit_context 内只包数据源调用用（API 失败计熔断，DB 写在外）。
    """
    df = adapter.pull_daily(ts_code, start, end, kind=kind)
    if df is None or df.empty:
        return df
    if "trade_date" not in df.columns:
        return None
    return df


def _fetch_and_save(adapter, ts_code: str, start: str, end: str, save_fn,
                    kind: str = "astock") -> "pd.DataFrame | None":
    """拉取一段日期数据并入库（24 号 adapter 化）。返回 df（供调用方统计）。

    因子语义（盲审 A-P1-3/B-P1-2 修复）：per-symbol 多日路径**不传 adj_map**——因子用
    df 自身 adj_factor（pro_bar adj=None 时全 NULL），靠 backfill_adj_factor 回填正确因子。
    原 _adj_map_for_df（批 72 已随旧 handler 退役）取首日因子应用到多日全区间，是「首日因子污染多日」的错值源。
    """
    from src.data_platform.rate_limit import rate_limit_context, RateLimiterUnavailable
    try:
        with rate_limit_context(_get_rate_ds(adapter.provider), "daily"):
            df = adapter.pull_daily(ts_code, start, end, kind=kind)
    except RateLimiterUnavailable:
        raise   # V2-4b：fail-closed 异常不得被吞成 None（否则 uptodate 成功假象+无告警）——冒泡到 M2 顶层
    except Exception:
        return None
    if df is None or df.empty:
        return df
    if "trade_date" not in df.columns:
        return None
    _log_bar_quality(df, _QUALITY_LABEL_OF.get(kind, kind))   # 批 72：per-symbol 收编（v2 #3）
    rows = adapter.to_bar_rows(df, "1D", None)
    save_fn(rows)
    return df


def _wrap_result(df, used: str, cnt: int, start: str, end: str) -> dict:
    """封装 full/empty/error 结果。"""
    if df is None:
        return {"status": "empty", "pulled": 0, "saved": 0,
                "range": [start, end], "mode_used": used, "local_count_before": cnt}
    if df.empty:
        return {"status": "empty", "pulled": 0, "saved": 0,
                "range": [start, end], "mode_used": used, "local_count_before": cnt}
    actual_first = str(df["trade_date"].min())
    actual_last = str(df["trade_date"].max())
    return {"status": "success", "pulled": len(df), "saved": len(df),
            "range": [actual_first, actual_last], "mode_used": used,
            "local_count_before": cnt}


def _pull_minute(adapter, ts_code: str, freq: str, start: str, end: str) -> "pd.DataFrame | None":
    """分钟线分段拉取（只 API，不写库）。stk_mins per-symbol + 8000 条分段。

    每段单独调 pull_minute（按 09:00~15:00 交易时段），避免单次返回被截断丢数据。
    归因拆分（2026-09-03）：异常透传——数据源调用失败需被 rate_limit_context 计入熔断，
    故与 DB 写拆开（DB 写失败不应打穿数据源配额熔断）。
    """
    from src.data_platform.adapters.tushare_adapter import split_minute_range
    total_df: list[pd.DataFrame] = []
    for s, e in split_minute_range(start, end, freq):
        df = adapter.pull_minute(ts_code, freq, f"{s} 09:00:00", f"{e} 15:00:00")
        if df is None or df.empty:
            continue
        total_df.append(df)
    if not total_df:
        return None
    return pd.concat(total_df, ignore_index=True)


def _save_minute(adapter, df: pd.DataFrame, freq: str, overwrite: bool = False) -> int:
    """分钟线入库（只写库）。overwrite=True 覆盖写（回补），False 冲突跳过（增量/全量）。

    归因拆分（2026-09-03）：调用方把它放 rate_limit_context 外，DB 写失败计入 failed
    而非数据源熔断。
    """
    from src.data_platform.db import save_bars_overwrite
    # V2 写口径单源：恒 overwrite（overwrite 参数仅保留兼容调用签名，不再切 DO NOTHING）。
    rows = adapter.to_bar_rows(df, freq, None)
    return save_bars_overwrite(freq, rows)


def _fetch_minute_and_save(adapter, ts_code: str, freq: str, start: str, end: str,
                           overwrite: bool = False) -> "tuple[pd.DataFrame | None, int]":
    """拉取+入库（组合 _pull_minute + _save_minute，per-symbol 路径用）。

    返回 (concat_df, saved)。overwrite=True 覆盖写（回补），False 冲突跳过（增量/全量）。
    """
    from src.data_platform.rate_limit import rate_limit_context
    with rate_limit_context(_get_rate_ds(adapter.provider), "daily"):
        df = _pull_minute(adapter, ts_code, freq, start, end)
    if df is None or df.empty:
        return None, 0
    saved = _save_minute(adapter, df, freq, overwrite)
    return df, saved


def _wrap_minute_result(df, used: str, cnt: int, start: str, end: str) -> dict:
    """分钟线结果封装（pulled/saved 用 len(df)，与日线 _wrap_result 一致）。"""
    if df is None or df.empty:
        return {"status": "empty", "pulled": 0, "saved": 0,
                "range": [start, end], "mode_used": used, "local_count_before": cnt}
    actual_first = str(df["trade_time"].min())[:10].replace("-", "")
    actual_last = str(df["trade_time"].max())[:10].replace("-", "")
    return {"status": "success", "pulled": len(df), "saved": len(df),
            "range": [actual_first, actual_last], "mode_used": used,
            "local_count_before": cnt}


def sync_symbol(sync_id: str, ts_code: str, mode: str = "auto") -> dict:
    """单标的智能同步（完整性驱动）。

    mode='auto'：空 -> 从上市日起全量；有数据 -> 找缺口段逐段补。
    日线按 trade_cal 找缺失交易日；分钟线同样按交易日找缺口（再按 stk_mins 限制分小段拉）。
    返回 {status, pulled, saved, range:[首,末], mode_used}
    """
    from src.data_platform.schema import to_vt_symbol
    adapter, kind, freq, bar_type = _get_pro_api(sync_id)
    if kind is None:
        return {"status": "error", "error": f"不支持 per-symbol 同步: {sync_id}"}

    # 统一 per-symbol 锁（统一规划 §10.3）：与 lazy read-repair 共用同键，防竞态。
    # V2 写互斥单源：write_fence（key=symbol:{sid}:{code}，与 submit 重入守卫同键）。
    from .write_fence import write_fence, WriteFenceBusy
    try:
        with write_fence(sync_id, ts_code, enabled=True):
            return _sync_symbol_locked(sync_id, ts_code, mode, adapter, kind, freq, bar_type)
    except WriteFenceBusy:
        return {"status": "skipped", "reason": "该标的正在同步/回补"}


def _sync_symbol_locked(sync_id: str, ts_code: str, mode: str, adapter, kind, freq, bar_type) -> dict:
    """sync_symbol 持锁后的实际逻辑（拆函数以包 SyncLock 上下文）。"""
    from src.data_platform.schema import to_vt_symbol
    today = date.today().strftime("%Y%m%d")
    vt = to_vt_symbol(ts_code)
    table = _PER_SYMBOL_META[sync_id][1]
    first, last, cnt = _local_bar_range(vt, table)

    # 分钟线分支：stk_mins per-symbol + 8000 条分段
    if bar_type == "minute":
        if mode == "auto":
            if cnt == 0:
                start = _get_list_date(kind, ts_code)
                df, _saved = _fetch_minute_and_save(adapter, ts_code, freq, start, today)
                return _wrap_minute_result(df, "full", cnt, start, today)
            gaps = _find_gaps(kind, ts_code, first, last, table=table)
            total_pulled = 0
            gap_ranges = []
            for g_start, g_end in gaps:
                df, _s = _fetch_minute_and_save(adapter, ts_code, freq, g_start, g_end)
                if df is not None and not df.empty:
                    total_pulled += len(df)
                    gap_ranges.append([g_start, g_end])
            return {"status": "uptodate" if not gap_ranges else "success",
                    "pulled": total_pulled, "saved": total_pulled,
                    "range": [first, last], "mode_used": "incremental",
                    "gaps_filled": gap_ranges, "local_count_before": cnt}
        elif mode == "full":
            start = _get_list_date(kind, ts_code)
            df, _saved = _fetch_minute_and_save(adapter, ts_code, freq, start, today)
            return _wrap_minute_result(df, "full", cnt, start, today)
        return {"status": "error", "error": f"未知 mode: {mode}"}

    # 日线分支（原逻辑）
    if mode == "auto":
        if cnt == 0:
            # 空 -> 从上市日起全量
            start = _get_list_date(kind, ts_code)
            used = "full"
            df = _fetch_and_save(adapter, ts_code, start, today, _save_bars, kind=kind)
            return _wrap_result(df, used, cnt, start, today)
        else:
            # 有数据 -> 完整性扫描：找出上市日到今天所有缺口段，逐段补
            gaps = _find_gaps(kind, ts_code, first, last)
            logger.info("DIAG sync_symbol %s %s auto first=%s last=%s cnt=%s gaps=%s",
                        sync_id, ts_code, first, last, cnt, gaps[:5])
            total_pulled = 0
            total_saved = 0
            gap_ranges = []
            for g_start, g_end in gaps:
                df = _fetch_and_save(adapter, ts_code, g_start, g_end, _save_bars, kind=kind)
                logger.info("DIAG sync_symbol %s %s gap[%s,%s] pull=%s",
                            sync_id, ts_code, g_start, g_end, 0 if df is None else len(df))
                if df is not None and not df.empty:
                    total_pulled += len(df)
                    total_saved += len(df)
                    gap_ranges.append([g_start, g_end])
            used = "incremental"
            return {"status": "uptodate" if not gap_ranges else "success",
                    "pulled": total_pulled, "saved": total_saved,
                    "range": [first, last], "mode_used": used,
                    "gaps_filled": gap_ranges, "local_count_before": cnt}
    elif mode == "full":
        start = _get_list_date(kind, ts_code)
        used = "full"
        df = _fetch_and_save(adapter, ts_code, start, today, _save_bars, kind=kind)
        return _wrap_result(df, used, cnt, start, today)
    else:
        return {"status": "error", "error": f"未知 mode: {mode}"}


def backfill_symbol(sync_id: str, ts_code: str, start: str, end: str) -> dict:
    """单标的回补：用户指定范围重新下载，覆盖本地已有（DO UPDATE）。

    体现手动回补优先级高于增量：本地已有数据也用拉取的新值覆盖。

    入参可为内部 vt 形态或源格式——形态归一是 adapter 边界职责（tushare/joinquant
    `pull_*` 入口内部调 to_source_symbol 幂等归一），**engine 不碰形态**：调用方与编排层
    一律传内部形态，源格式只在 adapter 边界出现。
    """
    from src.data_platform.db import save_bars_overwrite
    adapter, kind, freq, bar_type = _get_pro_api(sync_id)
    if kind is None:
        return {"status": "error", "error": f"不支持 per-symbol 回补: {sync_id}"}

    # 统一 per-symbol 锁（与 sync_symbol/lazy 共用同键）
    from .write_fence import write_fence, WriteFenceBusy
    try:
        with write_fence(sync_id, ts_code, enabled=True):
            return _backfill_symbol_locked(sync_id, ts_code, start, end, adapter, kind, freq, bar_type)
    except WriteFenceBusy:
        return {"status": "skipped", "reason": "该标的正在同步/回补"}


def _backfill_symbol_locked(sync_id: str, ts_code: str, start: str, end: str,
                            adapter, kind, freq, bar_type) -> dict:
    """backfill_symbol 持锁后的实际逻辑。"""
    from src.data_platform.db import save_bars_overwrite
    # 分钟线分支：分段 stk_mins + 覆盖写
    if bar_type == "minute":
        df, _saved = _fetch_minute_and_save(adapter, ts_code, freq, start, end, overwrite=True)
        if df is None or df.empty:
            return {"status": "empty", "pulled": 0, "saved": 0, "range": [start, end]}
        actual_first = str(df["trade_time"].min())[:10].replace("-", "")
        actual_last = str(df["trade_time"].max())[:10].replace("-", "")
        return {"status": "success", "pulled": len(df), "saved": len(df),
                "range": [actual_first, actual_last], "overwritten": True}

    # 日线分支（原逻辑）
    from src.data_platform.rate_limit import rate_limit_context, RateLimiterUnavailable
    from src.data_platform.schema import to_vt_symbol
    # V2 约束全路径（P1-3）：backfill_symbol 此前直接用用户 start 拉取，绕过了
    # _window_floors 四源地板——落在 retention 裁剪段的 start 会复活已裁数据。
    # 此处夹断 start=max(用户起点, 四源地板)；inception 由 _window_floors 按 vt 查 SM。
    vt = to_vt_symbol(ts_code)
    _req_start = str(start)  # DIAG-回补诊断：记录用户请求的原始窗口
    try:
        cfg = _get_config(sync_id)
        floor, _excl = _window_floors(adapter, kind, cfg, sym=vt)
        if floor is not None and _ymd(start) < floor:
            # 落在策略裁剪段内的起点顶到四源地板（data_platform.enforce_window 等价语义，
            # 走 engine 自身 _window_floors 真源，避免两套判定）。
            start = floor.strftime("%Y%m%d")
        logger.info("DIAG backfill_symbol %s %s req=[%s,%s] floor=%s used_start=%s kind=%s",
                    sync_id, ts_code, _req_start, end, floor, start, kind)
    except Exception as de:
        logger.warning("DIAG backfill_symbol %s %s 地板读取失败: %s", sync_id, ts_code, de)
        pass   # 地板读取失败 fail-open（不阻断回补；M0 check_retention 已过第一道闸）
    try:
        with rate_limit_context(_get_rate_ds(adapter.provider), "daily"):
            df = adapter.pull_daily(ts_code, start, end, kind=kind)
        logger.info("DIAG backfill_symbol %s %s pull rows=%s cols=%s",
                    sync_id, ts_code, 0 if df is None else len(df),
                    list(df.columns)[:6] if df is not None and not df.empty else [])
    except RateLimiterUnavailable:
        raise   # V2-4b：fail-closed 异常不得被吞成 error dict（M2 计 done+1 报 success）——冒泡到顶层
    except Exception as e:
        return {"status": "error", "error": f"{type(e).__name__}: {str(e)[:120]}"}

    if df is None or df.empty:
        return {"status": "empty", "pulled": 0, "saved": 0, "range": [start, end]}

    if "trade_date" not in df.columns:
        return {"status": "error", "error": f"响应缺 trade_date 列: {list(df.columns)[:4]}"}

    _log_bar_quality(df, _QUALITY_LABEL_OF.get(kind, kind))   # 批 72：backfill 收编（v2 #3 第 5 处——overwrite 写路径全仓唯一残口消除）

    # F-F2：单标的回补也带因子——to_bar_rows 不传 adj_map 时全 NULL，叠加 overwrite 的
    # DO UPDATE 会把已回填的 adj_factor 清回 NULL（E/F 盲审实测的数据破坏路径）；
    # 拉不到因子（降级）时 COALESCE 兜底不清空（schema.py BAR_TABLE_INSERT_OVERWRITE）
    try:
        with rate_limit_context(_get_rate_ds(adapter.provider), "adj_factor"):
            fdf = adapter.pull_adj_factor(symbol=ts_code, start=start, end=end)
        adj_map = (dict(zip(fdf["ts_code"], fdf["adj_factor"]))
                   if fdf is not None and not fdf.empty else {})
    except Exception:
        adj_map = {}
    rows = adapter.to_bar_rows(df, "1D", adj_map)
    saved = save_bars_overwrite("1D", rows)  # 覆盖
    logger.info("DIAG backfill_symbol %s %s rows=%s saved=%s adj_map=%s first_ohlc=%s",
                sync_id, ts_code, len(rows), saved, len(adj_map),
                rows[0][3:7] if rows else None)
    actual_first = str(df["trade_date"].min())
    actual_last = str(df["trade_date"].max())
    return {"status": "success", "pulled": len(df), "saved": saved,
            "range": [actual_first, actual_last], "overwritten": True}


def delete_symbol(sync_id: str, ts_code: str) -> dict:
    """删除单标的本地数据。再次同步即完整重建。日线删 bar_1D，分钟线删 bar_1min/5min。"""
    from src.data_platform.schema import to_vt_symbol
    meta = _PER_SYMBOL_META.get(sync_id)
    if meta is None:
        return {"status": "error", "error": f"不支持 per-symbol 删除: {sync_id}"}
    # V2 写互斥单源：write_fence（key=symbol:{sid}:{code}，与同步/回补/lazy 同键）。
    from .write_fence import write_fence, WriteFenceBusy
    table = meta[1]
    vt = to_vt_symbol(ts_code)
    try:
        with write_fence(sync_id, ts_code, enabled=True):
            with get_conn() as conn:
                try:
                    cur = conn.execute(f'DELETE FROM {table} WHERE symbol=%s', (vt,))
                    deleted = cur.rowcount
                    conn.commit()
                except psycopg.errors.UndefinedTable:
                    deleted = 0
                    conn.commit()
    except WriteFenceBusy:
        return {"status": "skipped", "reason": "该标的正在同步/回补"}
    return {"status": "success", "deleted": deleted, "symbol": vt}


def _delete_supply_item(sync_id: str, conn=None) -> dict:
    """批 107：供给面项的「切换重建」删除——**清整表** + 重置游标。

    与 `delete_by_sync_item` 的 per-symbol 分支并列：供给面项（`_LITERAL_SUPPLY` 7 项）的表是
    **全量重建/快照**语义（无 `symbol` 列、无 per-symbol 维度），per-symbol 分支不适用；
    「切换 provider 重建」的正确语义＝清空该表后由 handler 全量重拉。

    背景（批 83b P1-4 裁定）：非 bar 项要对前端**放开切换**，前提是 `delete_by_sync_item` 支持它
    ——否则 `switch_provider_api` 会 rollback + 500（「界面允许切、后端 500」）。本分支即该前提
    （判据门 `test_provider_switch_scope`）。

    ⚠️ 表名取 `_LITERAL_SUPPLY[sync_id][2]`（代码内字面量，非用户输入 ⇒ f-string 无注入面）；
    该值与 `sync_config.pg_table` / `sync_kind_config.pg_table` 三处一致，由
    `test_batch107::test_pg_table_single_source` + `test_literal_keys_match_placement_rows` 钉住
    （`listed_fund_list` 原错配 `asset_static_info` 的清空会误删 A 股整表＝跨项数据丢失，已被修）。
    """
    entry = _LITERAL_SUPPLY.get(sync_id)
    if entry is None:
        return {"status": "error", "error": f"不支持删除: {sync_id}"}
    table = entry[2]

    def _body(c) -> int:
        try:
            cur = c.execute(f'DELETE FROM "{table}"')
            deleted = cur.rowcount
        except psycopg.errors.UndefinedTable:
            deleted = 0
        c.execute("UPDATE sync_config SET last_sync_date=NULL, last_sync_ts=NULL, "
                  "last_sync_count=0, last_status='idle' WHERE id=%s", (sync_id,))   # 重置游标
        return deleted

    if conn is not None:
        return {"status": "success", "deleted": _body(conn)}   # 调用方事务（不 commit）
    with get_conn() as c:
        deleted = _body(c)
        c.commit()
    return {"status": "success", "deleted": deleted}


def delete_by_sync_item(sync_id: str, conn=None) -> dict:
    """全量删该同步项的本地数据 + 重置游标（切换 provider 用，24 号 §2.3 切换重建原语）。

    删 bar 表里该 kind 的所有标的（批量 SQL），并重置 last_sync_date 游标——
    调用方随后 full 回填。静态表空（无法确定删什么）返回 error 防静默假删。
    批27-23：conn 可选传入——传入则事务归调用方（switch-provider 原子化：改 provider+删数据
    一次 commit，防"删成功改失败=数据已丢未切换"与倒置的"新配置+旧数据混合"两种中间态）。
    批 107：非 bar 供给面项走 `_delete_supply_item` 分支（清整表）——见其 docstring。
    """
    from src.data_platform.schema import to_vt_symbol
    meta = _PER_SYMBOL_META.get(sync_id)
    if meta is None:
        return _delete_supply_item(sync_id, conn)
    table = meta[1]
    kind = meta[2]
    ts_codes = _list_static_ts_codes(kind)
    if not ts_codes:
        return {"status": "error", "error": f"静态表 {kind} 为空，无法确定删除范围"}   # 盲审 A-P2：防静默假删
    vts = [to_vt_symbol(tc) for tc in ts_codes]

    def _body(c) -> int:
        try:
            cur = c.execute(f"DELETE FROM {table} WHERE symbol = ANY(%s)", (vts,))
            deleted = cur.rowcount
        except psycopg.errors.UndefinedTable:
            deleted = 0
        c.execute("UPDATE sync_config SET last_sync_date=NULL, last_sync_ts=NULL, "
                  "last_sync_count=0, last_status='idle' WHERE id=%s", (sync_id,))   # 重置游标
        return deleted

    if conn is not None:
        return {"status": "success", "deleted": _body(conn)}   # 调用方事务（不 commit）
    with get_conn() as c:
        deleted = _body(c)
        c.commit()
    return {"status": "success", "deleted": deleted}


def sync_all(sync_id: str, progress_cb: Callable | None = None) -> dict:
    """全市场全量同步（Celery 调用）。

    遍历该类型全部标的，逐只强制 full（从上市日起全历史）。归因拆分（2026-09-03）：
    熔断上下文只包 Tushare 拉取（_pull_daily_df/_pull_minute），DB 写（_save_bars/_save_minute）
    在上下文外——不再经 sync_symbol（其 _fetch_and_save 吞 API 异常致归因反转）。
    progress_cb(i, total, ts_code) 写进度。
    """
    adapter, kind, freq, bar_type = _get_pro_api(sync_id)
    if kind is None:
        return {"status": "error", "error": f"不支持全量同步: {sync_id}"}
    from src.data_platform.rate_limit import rate_limit_context
    ds = _get_rate_ds(adapter.provider)

    ts_codes = _list_static_ts_codes(kind)
    total = len(ts_codes)
    today = date.today().strftime("%Y%m%d")
    ok = 0
    failed: list[str] = []
    total_saved = 0
    # 批 134：质量计数**局部累加**（零全局态）——全量重建逐标的逐 issue warning 会挤爆 journald
    # （实测 16 万行/小时），改为结束时一条摘要。
    from src.data_platform.adapters import quality as _q
    q_counts = _q.empty_counts()
    q_symbols = 0
    q_with_issue = 0
    q_errors = 0
    q_top: list[tuple[str, int]] = []

    for i, tc in enumerate(ts_codes, 1):
        try:
            # 全量重建：强制 full（从上市日起全历史），不走 auto 完整性扫描
            # （auto 只补 first~last 缺口，不补上市日到 first 的早期缺口）；
            # 限速（限流治理吸收）：原 0.15s 硬编码 → rate_limit_context 三级可调（daily 档）
            # 归因拆分（2026-09-03）：熔断上下文只包 Tushare 拉取、DB 写在外。原
            # sync_symbol(mode="full") 把 _fetch_and_save（吞 API 异常）与 DB 写混进上下文：
            # API 失败被吞成 empty 假装成功、DB 写失败反而计熔断——归因完全反转，拆开根治。
            start = _get_list_date(kind, tc)
            if bar_type == "minute":
                with rate_limit_context(ds, "daily"):
                    df = _pull_minute(adapter, tc, freq, start, today)
                if df is not None and not df.empty:
                    total_saved += _save_minute(adapter, df, freq)
            else:
                with rate_limit_context(ds, "daily"):
                    df = _pull_daily_df(adapter, tc, start, today, kind=kind)
                if df is not None and not df.empty:
                    # 批 134：**只累计不逐条 warning**（本轮结束出 1 条摘要）
                    q = _quality_snapshot(df, _QUALITY_LABEL_OF.get(kind, kind))
                    if q is None:
                        q_errors += 1
                    else:
                        q_symbols += 1
                        _q.add_counts(q_counts, q.get("counts"))
                        n_bad = _q.issue_total(q.get("counts") or {})
                        if n_bad:
                            q_with_issue += 1
                            q_top.append((tc, n_bad))
                    total_saved += _save_bars(adapter.to_bar_rows(df, "1D", None))
            ok += 1
        except Exception as e:
            failed.append(f"{tc}:{type(e).__name__}:{str(e)[:40]}")
        if progress_cb:
            progress_cb(i, total, tc)

    if q_symbols or q_errors:
        logger.warning(_q.summarize(
            _QUALITY_LABEL_OF.get(kind, kind), q_counts, symbols=q_symbols,
            with_issue=q_with_issue, errors=q_errors,
            top=sorted(q_top, key=lambda x: -x[1])))

    return {"status": "partial" if failed else "success",
            "total": total, "ok": ok, "failed_count": len(failed),
            "saved": total_saved, "failed": failed[:20]}


def list_symbols(sync_id: str, q: str = "", page: int = 1, size: int = 9999) -> dict:
    """列出某类型全部标的 + 本地数据状态（批量聚合查 bar_1D，避免逐只查）。

    Returns: {items:[{ts_code,name,list_date,local_count,local_first,local_last}], total}
    """
    from src.data_platform.schema import to_vt_symbol
    _, kind, _freq, _bar_type = _get_pro_api(sync_id)
    if kind is None:
        return {"items": [], "total": 0}
    table = {"astock": "asset_static_info", "listed_fund": "listed_fund_basic", "cb": "cb_basic_info"}[kind]
    name_col = "bond_short_name" if kind == "cb" else "name"
    bar_table = _PER_SYMBOL_META[sync_id][1]

    q_escaped = q.replace('%', '\\%').replace('_', '\\_') if q else ""
    like = f"%{q_escaped}%" if q else "%"
    with get_conn() as conn:
        with conn.transaction():
            cur = conn.execute(
                f"SELECT ts_code, {name_col}, list_date FROM {table} "
                f"WHERE ts_code ILIKE %s OR {name_col} ILIKE %s "
                f"ORDER BY ts_code LIMIT %s OFFSET %s",
                (like, like, size, (page - 1) * size))
            rows = cur.fetchall()
            cur = conn.execute(
                f"SELECT count(*) FROM {table} WHERE ts_code ILIKE %s OR {name_col} ILIKE %s",
                (like, like))
            total = cur.fetchone()[0] or 0

    if not rows:
        return {"items": [], "total": total}

    # 批量聚合查 bar_1D 本地数据范围（一次 ANY 查询，非逐只）
    vts = {to_vt_symbol(r[0]): r[0] for r in rows}
    local: dict = {}
    count_error: str | None = None
    try:
        # 批 91：只读全表聚合放宽 statement_timeout（prod 10s 下该查询被 PG 取消，
        # 此前只吞 UndefinedTable ⇒ 超时异常逃逸成 500，整页不可用）。
        with get_conn_for_heavy_read() as conn:
            cur = conn.execute(
                f"SELECT symbol, count(*), min(ts), max(ts) FROM {bar_table} "
                "WHERE symbol = ANY(%s) GROUP BY symbol",
                (list(vts.keys()),))
            from src.data_platform.tz import as_shanghai
            for sym, cnt, mn, mx in cur.fetchall():
                # 批 56b 盲审 B：首末日=上海业务日（UTC 墙钟切片=早一天）
                local[sym] = (int(cnt),
                              as_shanghai(mn).strftime("%Y%m%d") if mn else None,
                              as_shanghai(mx).strftime("%Y%m%d") if mx else None)
    except psycopg.errors.UndefinedTable:
        pass
    except Exception as e:
        # 批 91：聚合失败不再逃逸成 500——降级为「清单可看、本地计数不可用」，并显著标出
        # （count_error 由前端提示，避免把「查不到」伪装成「本地 0 条」）。
        logger.warning("list_symbols(%s) 本地计数聚合失败（降级 local_count=0）: %s", sync_id, e)
        count_error = f"{type(e).__name__}: {str(e)[:160]}"

    items = []
    for ts_code, name, list_date in rows:
        vt = to_vt_symbol(ts_code)
        loc = local.get(vt)
        items.append({
            "ts_code": ts_code, "name": name,
            "list_date": str(list_date) if list_date else "",
            "local_count": loc[0] if loc else 0,
            "local_first": loc[1] if loc else None,
            "local_last": loc[2] if loc else None,
        })
    out = {"items": items, "total": total}
    if count_error:
        # 批 91：本地计数聚合降级标记（前端须显著提示，勿把「查不到」显示成「0 条」）
        out["count_error"] = count_error
    return out


