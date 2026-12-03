"""调度层 —— Celery + beat 定时任务。

时区 Asia/Shanghai；A 股任务带 is_trading_day 跳过非交易日。
启动: celery -A src.scheduler.app worker -B --loglevel=info
  （并发度从 system_config.celery_concurrency 读，不再用 -c 硬编码；运行时 Web 可动态调）
"""

from __future__ import annotations

import os

from celery import Celery
from celery.schedules import crontab
from dotenv import load_dotenv

from src.quant_common.config import valkey_url

load_dotenv()

# D32 部署分片（批192e）：启动期 fail-fast——模块顶层（Celery app 构建前、fork 前一次）
# 读 deploy_markets；配置错 → SystemExit(78)。三 celery unit 加 RestartPreventExitStatus=78
# 保证 Failed 不 crashloop。worker/beat/risk 各自 import src.scheduler.app 时校验。
# env 闸 QUANT_ENFORCE_DEPLOY_MARKETS 由 systemd unit 置 1（真服务启动才强制）；
# 测试/工具 import 不触发（防 import 即 78 炸测试收集期）。
from src.quant_common.deploy_config import ensure_deploy_markets as _ensure_deploy_markets
if os.environ.get("QUANT_ENFORCE_DEPLOY_MARKETS", "") not in ("", "0", "false"):
    _ensure_deploy_markets()

VALKEY_URL = valkey_url()
# SE1（F-35）：celery 独立 db（.env 的 CELERY_BROKER_URL/CELERY_RESULT_BACKEND 此前从未被读，
# broker/backend 直连 VALKEY_URL=db0 与业务键（熔断/JWT 黑名单/锁/去重）混装——一次故障全带走
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL") or VALKEY_URL
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND") or CELERY_BROKER_URL


def _load_celery_concurrency() -> int:
    """从 system_config 表读 celery_concurrency（DB 优先，fallback 环境变量/默认 2）。

    worker 启动时调用一次；运行时由 Web API 动态 pool_grow/shrink 调整。
    """
    try:
        from src.data_platform.db import get_conn
        with get_conn() as conn:
            cur = conn.execute("SELECT value FROM system_config WHERE key='celery_concurrency'")
            r = cur.fetchone()
            if r:
                return int(r[0])
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass  # 表未建或 DB 不可达，用 fallback
    return int(os.environ.get("CELERY_CONCURRENCY", "2"))


app = Celery(
    "quant",
    broker=CELERY_BROKER_URL,
    backend=CELERY_RESULT_BACKEND,
    include=["src.scheduler.tasks", "src.scheduler.alert_tasks"],   # 批12A：feishu onboarding 去 celery 化摘除
)

# 批25：system_log 落库——celery 侧装配（盲审 A-P0 三连击根治：hijack_root_logger 摘 root → setup_logging 挂回；
# prefork 线程不跨 fork → worker_process_init 每子进程自起；billiard os._exit 绕 atexit → worker_shutdown 自冲刷）
from celery.signals import setup_logging as _cel_setup_logging  # noqa: E402  # 延迟/位置语义 import（load_dotenv 后等）
from celery.signals import worker_process_init, worker_process_shutdown, worker_shutdown


@_cel_setup_logging.connect
def _on_celery_setup_logging(**_kw):
    import logging

    from src.data_platform.log_sink import install_worker
    install_worker(os.environ.get("QUANT_LOG_SOURCE") or "celery")
    return logging.getLogger()   # 返回 root：celery 不再自装（hijack 防线）

@worker_process_init.connect
def _on_worker_process_init(**_kw):
    # 批26-11 附带根修：fork 继承的池连接非 fork-safe（共享 backend session 的 prepared
    # statement 撞名 → log_sink 整批 drop，行为冒烟实证）——先丢弃继承连接再装 sink
    try:
        from src.data_platform.db import dispose_fork_inherited_connections
        dispose_fork_inherited_connections()
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass   # 极早期窗口（db 模块未就绪）静默——sink flush 时新连接自建即净
    from src.data_platform.log_sink import install_worker
    install_worker()   # fork 后每子进程重启 flush 线程（source 取 env，systemd 单元 Environment= 各自注入）
    # 批26-11（C6 根治）：自定义因子加载从模块 import 期挪进本信号——原位在 import 期 exec 用户
    # 因子代码，凡 import celery app 的进程（beat/worker 父进程）启动即被拉起重库且进程终身不卸
    # （批9 lazy 守门只盖我方模块，盖不住 exec 的用户代码）。挪 prefork 子进程后：beat 只调度
    # 零因子、worker 父进程干净、每子进程各自加载（定义期 def 毫秒级，max-tasks-per-child 回收
    # 重付可忽略）；任务头 lazy 重载（tasks.py R-S4）已是运行期兜底。try/except 必留——
    # 信号处理器抛异常会阻断 prefork 子进程启动。
    try:
        import logging

        from src.strategy_framework.factor import load_factors_from_db
        _loaded_f = load_factors_from_db()
        from src.strategy_framework.factor import verify_factor_templates
        for _issue in verify_factor_templates(strict=False):
            logging.getLogger(__name__).warning("因子模板守门: %s", _issue)
        if _loaded_f:
            # 行为冒烟实证：print 在子进程 init 时刻 stdout 重定向尚未接管（journal 盲区），
            # logger 走 log_sink→system_log 恒可观测（批26-11）
            logging.getLogger(__name__).info("加载自定义因子(worker 子进程): %s", ", ".join(_loaded_f))
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass   # 表未建/DB 未就绪的子进程早期窗口静默（任务头 R-S4 兜底）

@worker_shutdown.connect
def _on_worker_shutdown(**_kw):
    from src.data_platform.log_sink import sink
    if (_s := sink()) is not None:
        _s.close()   # 父进程冲刷（WorkController.stop 派发）


@worker_process_shutdown.connect
def _on_worker_process_shutdown(**_kw):
    # 盲审 A-P1-4：子进程经 billiard os._exit 退出（atexit 不跑），worker_shutdown 又只在父进程派发——
    # 本信号（子进程退出前）才是子进程尾窗冲刷点（email/im/sms 事件恰产生于 risk 子进程；max-tasks-per-child 回收同经此）
    from src.data_platform.log_sink import sink
    if (_s := sink()) is not None:
        _s.close()

# 批 7 告警三队列（显式全名映射——生产者 send_task 按名投递，此处兜路由）：
# alerts_* 由 quant-celery-risk@ 专属消费（-c 1，与主 worker data/analysis 长任务隔离，B2-P5）
app.conf.task_routes = {
    "alerts.send_im": {"queue": "alerts_im"},
    "alerts.send_email": {"queue": "alerts_email"},
    "alerts.send_sms": {"queue": "alerts_sms"},
}

# #48：列级校验挂 celery 父进程（import 期一次；prefork 子进程 fork 不重复执行）
try:
    from src.data_platform.db import verify_schema
    from src.health_monitor.monitor import report_schema_findings
    report_schema_findings(verify_schema())
except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
    pass   # broker/db 未就绪的极早期导入窗口静默（web/runner 入口会再报）

app.conf.update(
    timezone="Asia/Shanghai",
    enable_utc=True,
    task_serializer="json",
    accept_content=["json"],
    worker_concurrency=_load_celery_concurrency(),  # 从 system_config 读（运行时可动态调）
    task_track_started=True,
    task_soft_time_limit=300,  # 5 分钟超时
    beat_schedule={

        # 批203：策略 cron 声明扫描（每分钟，写 sched:event:{tid} 供 worker 消费）
        "strategy-schedule-scan": {
            "task": "src.scheduler.tasks.strategy_schedule_scan",
            "schedule": crontab(minute="*"),   # 每分钟扫描；croniter 精确命中由任务内判
            "options": {"queue": "data"},
        },
        "sm-reconcile": {
            "task": "src.scheduler.tasks.sm_reconcile_check",
            "schedule": crontab(day_of_week=1, hour=16, minute=5),   # 批 62c：周一 SM 对账（批 79 起 shadow 已删）
            "options": {"queue": "data"},
        },
        # 批 109：per-symbol 缺口对账（周日 03:33 低峰）。**对账非拉取**（无游标/provider 配置）
        # ⇒ 走 beat 独立条目，不进 sync_config（裁定 Q2；先例＝上面的 sm-reconcile）。
        # 结果落 sync_gap；per-date 族的对账在同步收尾内联跑，不经此处。
        "data-gap-reconcile": {
            "task": "src.scheduler.tasks.data_gap_reconcile",
            "schedule": crontab(day_of_week=0, hour=3, minute=33),
            "options": {"queue": "data"},
        },
        # 批 120：每日安全态势扫描（06:00 盘前低峰）。**非拉取不进 sync_config**（守批 109
        # 裁定，先例=data-gap-reconcile/sm-reconcile）——六分区采集+基线 diff+AI 摘要，
        # 任务侧 soft_time_limit=600 覆盖全局 300s。
        "dep-audit": {
            "task": "src.scheduler.tasks.dep_audit",   # 依赖判定（04:00 → 05:00 库 → 06:00 扫描，各留 1h）
            "schedule": crontab(hour=4, minute=0),
        },
        "grype-db-update": {
            "task": "src.scheduler.tasks.grype_db_update",   # 漏洞库单独更新（扫描不再隐式联网）
            "schedule": crontab(hour=5, minute=0),
            "options": {"queue": "data"},
        },
        "security-scan": {
            "task": "src.scheduler.tasks.security_scan",
            "schedule": crontab(hour=6, minute=0),
            "options": {"queue": "data"},
        },
        "astock-select-daily": {
            "task": "src.scheduler.tasks.astock_select_daily",
            "schedule": crontab(hour=16, minute=8),   # 批27-31：盘后锚（避 16:30 daily-report）
            "options": {"queue": "analysis"},
        },
        # 批 101：「data-increment-crypto」beat 条目**已退役**（原 `crontab(minute="*/15")` 唤醒
        # `data_increment_crypto`，而该 task 恒 `return {"status":"skipped","reason":"待币安/OKX
        # API 配置"}` ⇒ 每 15 分钟白耗唤醒的**死构件**，违反「不留死构件」纪律）。
        # 处置＝**真落地 + 收编**（同批 83b 四条 beat 范式）：改由 `sync_config` 行
        # `binance_perp_daily`（迁移 0132，schedule=`30 8 * * *` 北京 = 00:30 UTC，T+1 语义）
        # 经 `data_sync_scheduler` 调度 → `engine._sync_binance_perp_daily`。
        # 原来的 15min 周期在 T+1 批量语义下本就无意义；实时腿（fapi）待境外代理，批 102。
        "sync-scheduler": {
            "task": "src.scheduler.tasks.data_sync_scheduler",
            "schedule": 300.0,   # U-4: 300s 才对得上 cron 窗口（08:45 等分钟级 schedule）
            "options": {"queue": "data"},
        },
        "data-continuity": {
            "task": "src.scheduler.tasks.data_continuity_check",
            "schedule": crontab(minute=17),   # 批27-31：每小时 :17 错峰
            "options": {"queue": "data"},
        },
        "reconcile": {
            "task": "src.scheduler.tasks.reconcile_three_books",
            "schedule": crontab(minute=43),   # 批27-31：每小时 :43（与 continuity 错开）
            "options": {"queue": "risk"},
        },
        "drift-check": {
            "task": "src.scheduler.tasks.drift_check",
            "schedule": crontab(hour=15, minute=37),   # 批27-31：盘后窗内（依赖当日分析）
            "options": {"queue": "risk"},
        },
        "risk-sweep": {
            "task": "src.scheduler.tasks.risk_sweep",
            "schedule": 60.0,
            "options": {"queue": "risk"},
        },
        "halt-dispatch": {
            # 批187（v11）：熔断触发→执行解耦的高频派发（2s）；不放 risk_sweep 因它是 60s，
            # 紧急场景延迟不可接受。web 源 sync_dispatched 跳过，只在非 web 源派 cancel-all。
            "task": "src.scheduler.tasks.halt_dispatch",
            "schedule": 2.0,
            "options": {"queue": "risk"},
        },
        "email-outbox-sweep": {
            "task": "src.scheduler.tasks.email_outbox_sweep",
            "schedule": 60.0,
            "options": {"queue": "risk"},
        },
        "notifications-cleanup": {
            "task": "src.scheduler.tasks.notifications_cleanup",
            "schedule": crontab(hour=3, minute=13),   # 批27-31：低峰（备份实在 02:00 批159，04:00 系民俗误记）
            "options": {"queue": "risk"},
        },
        "logs-cleanup": {   # 批25：system_log>30d 清理
            "task": "src.scheduler.tasks.cleanup_logs",
            "schedule": crontab(hour=3, minute=23),   # 批27-31：低峰（避 04:07 校准；备份=02:00 批159）
            "options": {"queue": "risk"},
        },
        # 批 83b：convertible-terms-sync / static-list-sync 两条 beat 已收编为
        # sync_config 驱动（sync_id=convertible_terms / static_symbols，迁移 0118），
        # cron 串逐字对齐原 crontab；统一下沉 data_sync_scheduler 扫描调度，
        # 从而与 tier1 九键同等待遇（sync_log 留痕/防重锁/失败告警/页面可配）。
        "daily-report": {
            "task": "src.scheduler.tasks.daily_report",
            "schedule": crontab(hour=16, minute=30),
            "options": {"queue": "risk"},
        },
        # 批 164a：标的筛选预计算因子（动量族/年线乖离）——盘后 16:45（晚于 16:30 日报与 15:05 数据窗；
        # 任务内幂等+90 天 GC，soft 1800s 显式）。评测发现「只定义未调度」=功能空转，此处为唯一调度面。
        "screen-factor-compute": {
            "task": "src.scheduler.tasks.screen_factor_compute",
            "schedule": crontab(hour=16, minute=45),
            "options": {"queue": "data", "expires": 3600},
        },
        # 批 171j（DEF-14 检测半）：污染检测日扫——16:50（16:30 bar 日线波后一轮即抓当日
        # 新鲜 NULL）。品类口径：stock NULL=污染（递变告警）；fund/cb/binance=预期信息态。
        "data-pollution-scan": {
            "task": "src.scheduler.tasks.data_pollution_scan",
            "schedule": crontab(hour=16, minute=50),
            "options": {"queue": "data", "expires": 3600},
        },
        "broker-health-check": {
            "task": "src.scheduler.tasks.broker_health_check",
            "schedule": crontab(hour="*/6", minute=51),   # 批27-31：6h 周期+错峰分钟
            "options": {"queue": "risk"},
        },
        # 15-服务监控：30s 症状型判定（unit/依赖/心跳，沿检测去重），S6 修订配套
        # 批 83b：池内深度数据两条 beat（pool-data-sync 5min / pool-data-full-calibrate 周日
        # 04:07）已收编为 sync_config 驱动（sync_id=pool_data / pool_data_full_calibrate，
        # 迁移 0119），由 data_sync_scheduler 扫描调度并**异步派发**（池轮时间盒 280s 逼近
        # 该 beat 300s 软超时——异步执行机制见 tasks._SYNC_ASYNC_DISPATCH）。至此任务书 83b
        # 点 3「四条硬编码 beat 收编」四条全部落地（另两条见 0118）。
        # 腾讯分钟攒已退役（2026-09-23：自攒历史分钟线退役，将来买 Tushare stk_mins 正式数据）
        # 批 158：bar 表滚动保留清道夫——日轮 04:37 低峰（数据队列；任务内时限 3600/4200 显式）
        # 批 159：备份收编（原 cron 02:00 backup-db.sh 退役——管道外调度面清零）
        # expires=3600：停机恢复后旧消息丢弃（深夜补跑无价值）；beat 时区=本 conf 的 Asia/Shanghai
        # （配置值非 OS 时区，二者当前一致——上产前 timedatectl 核实，方案批159 §2.2）
        "db-backup": {
            "task": "src.scheduler.tasks.backup_db",
            "schedule": crontab(hour=2, minute=0),
            "options": {"queue": "data", "expires": 3600},
        },
        "bar-retention-sweep": {
            "task": "src.scheduler.tasks.bar_retention_sweep",
            "schedule": crontab(hour=4, minute=37),
            "options": {"queue": "data", "expires": 3600},
        },
        "health-monitor": {
            "task": "src.scheduler.tasks.health_monitor_check",
            "schedule": 30.0,
            # expires：worker 停机期间过期消息丢弃，防恢复后连环补跑（盲审 D 陷阱 7）
            "options": {"queue": "risk", "expires": 25},
        },
        # SA4：Failed 实盘单元 reconciler（CrashLoopBackOff 退避自动 reset-failed + start）
        "sa4-reconciler": {
            "task": "src.scheduler.tasks.sa4_reconciler",
            "schedule": 300.0,
            "options": {"queue": "risk", "expires": 290},
        },
    },
)
