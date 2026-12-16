"""系统维护相关端点：健康检查 / 探针 / 系统配置 / 通知 / 邮件 / 条款 / 帮助。"""

import json
import logging
import os

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Request

from src.data_platform.db import get_conn
from src.email_service import queue_email, try_row

from ..auth import audit_log, require_perm
from ..errors import ApiError
from ..terms import get_terms_items
from src.quant_common.redis_client import business_redis


logger = logging.getLogger("web_api")


# 批36b-α：int/float 配置键值域注册表（单源——写侧查表/GET 下发/消费侧钳位同源引用；
# 33b perm_resource 注册表同模式协同约定）。(lo, hi, lo_open, percent)；hi=None 无上界。
# 批45 第四元 percent=True：0~1 比例键——前端显示层 ×100 百分比化（存储仍 0~1 不动）。
# xtp 两键 lo 取负：≤0=禁用（永久连接）是铁律语义，不得锁死（盲审 B-P1-4）。
SYSTEM_CONFIG_BOUNDS: dict[str, tuple] = {
    "alert_disk_warn": (0, 1, True, True), "alert_disk_crit": (0, 1, True, True),
    "alert_mem_warn": (0, 1, True, True), "alert_mem_crit": (0, 1, True, True),
    "alert_swap_warn": (0, 1, True, True),
    "alert_cpu_warn": (0, 1, True, True), "alert_cpu_crit": (0, 1, True, True),   # 批78 CPU 卡阈值（缺省 0.7/0.9 随迁移 0112 seed）
    "log_retention_days": (0, 36500, False, False), "audit_retention_days": (0, 36500, False, False),   # 0=不清理（批28-7 语义）
    "sync_max_span_days": (1, None, False, False),   # 批 171d-A：单轮跨度下界 1（0/负=语义错误）；上界不钳（2026-11-06 裁定：用户旋钮无门禁）
    # 批204 统一规划 §10.2：修复策略阈值（写侧约束，消费侧 lazy_repair.read_threshold 回落同款）
    "repair_sparse_max_symbols": (1, 100000, False, False),
    "repair_cluster_min_ratio": (0, 1, False, True),   # 0~1 比例键
    "repair_api_budget": (1, 100000, False, False),
    "repair_cost_weight_rows": (0, 100, False, False),
    "celery_concurrency": (1, 16, False, False),
    "collect_period_disk": (30, 86400, False, False),
    "collect_period_mem": (10, 86400, False, False), "collect_period_swap": (10, 86400, False, False),
    "collect_period_cpu": (30, 86400, False, False),   # 批78
    "xtp_session_lead_min": (-1440, 1440, False, False), "xtp_session_lag_min": (-1440, 1440, False, False),
    "user_bot_quota": (1, 100, False, False), "platform_bot_quota": (1, 100, False, False),   # 批26 裁定量程（0083 键型归位后生效）
    "smtp_max_attempts": (1, 10, False, False),   # 批47：每通道尝试配额（总尝试=配额——用户裁定 A）
    "llm_cooldown_min": (1, 1440, False, False), "llm_fail_threshold": (1, 100, False, False),
    "llm_retry_wait_s": (0, 300, False, False),   # 批50：LLM 容灾三参数（冷却/阈值/重试间隔——system_config 新真源）
    # 批 171s 件五：急停重试编排（close_policy.* 已于 172c P2b 迁至 trading_account.params）
    "close_all_retry_interval_s": (1, None, False, False),
    "close_all_retry_max": (1, None, False, False),
    "close_all_deadline_s": (1, None, False, False),
    "no_quote_empty_max": (1, None, False, False),
    "drain_timeout_s": (1, None, False, False),
}

router = APIRouter(tags=["system"])

# ——— 操作指导书（链条打磨批次 4：Web 内置帮助）———

_GUIDE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "..", "docs", "manual")  # server/docs/manual（随 rsync 部署；根 docs/ 不上传）
_GUIDES = {"index": "索引.md", "factors": "01-因子.md", "strategy": "02-策略.md",
           "backtest": "03-回测.md", "live": "04-实盘.md",
           "programming": "06-因子与策略编程手册.md"}


@router.get("/api/help/{topic}")
def get_help_api(topic: str,
                 payload: dict = Depends(require_perm("read"))):
    """操作指导书内容（markdown 原文，前端渲染）。topic: index/factors/strategy/backtest/live。"""
    fname = _GUIDES.get(topic)
    if not fname:
        raise ApiError(404, "HELP_NOT_FOUND", f"未知帮助主题: {topic}")
    path = os.path.join(_GUIDE_DIR, fname)
    try:
        with open(path, encoding="utf-8") as f:
            return {"topic": topic, "content": f.read()}
    except FileNotFoundError:
        return {"topic": topic, "content": "# 帮助内容未找到\n\n指导书文件缺失，请检查部署。", "missing": True}


@router.get("/api/runbook")
def runbook_api(payload: dict = Depends(require_perm("strategy_control"))):
    """通知 runbook 映射（W3 单源：站内 chip/处置行消费）。暂仅中文（多语言债）。"""
    from src.alert_notify.runbook import RUNBOOK
    return {"items": RUNBOOK}


@router.get("/api/_probe")
def api_probe(request: Request):
    """部署管道冒烟探针（W2，P1-2 2026-09-01）：只读六检查聚合——进程活≠功能对
    （backtest 500 类运行时错误 healthz/readyz 拦不住）。免账号免密钥：管道 localhost
    直连（无代理头）；外封=nginx /readyz 同待遇 allowlist（装位前内卫兜底）。

    计数判据：ok=查询成功，计数仅回显，**0=ok**（staging 空库首跑不误红——回滚好版本
    是最大风险，盲审 A-P1）。内卫：X-Real-IP 非私网/畸形头 → 403 fail-closed。
    """
    import ipaddress
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        try:
            if not ipaddress.ip_address(real_ip).is_private:
                raise ApiError(403, "PROBE_FORBIDDEN", "探针仅内网/本机")
        except ValueError:
            raise ApiError(403, "PROBE_FORBIDDEN", "探针仅内网/本机")   # 畸形头 fail-closed

    checks: dict = {}

    def _chk(name, fn):
        try:
            checks[name] = f"ok:{fn()}"
        except Exception as e:
            checks[name] = f"fail: {str(e)[:60]}"

    def _db():
        with get_conn() as conn:
            conn.execute("SELECT 1")
        return "reachable"

    def _count(sql):
        def _q():
            with get_conn() as conn:
                return conn.execute(sql).fetchone()[0]
        return _q

    def _valkey():

        r = business_redis(socket_timeout=2)
        r.ping()
        return "pong"

    def _hub_hb():
        # 批 66b（D26 §4.3#3 语义裁定）：在场集健康+空集地板——SCAN per-account 心跳键
        # （pattern 尾冒号隔离——glob 不吞垂死裸键）全部新鲜且在场集非空才 ok；
        # 空集=vacuous 真空洞（发布后全没起来最可能场景）必须 not ready。
        # 期望集比对归 SA4 周期对账/hbcheck 发布探针（职责分离，防坏行拖死发布判定）。
        import time
        from src.strategy_framework.runtime.pulse import HEARTBEAT_TTL_S

        r = business_redis(socket_timeout=2,
                           decode_responses=True)   # 彩排实锤：不 decode 则 scan_iter 返 bytes，rsplit(":") 炸 TypeError
        keys = [k for k in r.scan_iter(match="iface:hb:md:*", count=100)
                if k.startswith("iface:hb:md:") and k.rsplit(":", 1)[-1]]
        if not keys:
            raise RuntimeError("hub 心跳在场集空（无 per-account 键——hub 未起或键切换未达）")
        stale = []
        for k in keys:
            ttl = r.ttl(k)
            if ttl is None or ttl <= 0:
                stale.append(f"{k}(ttl={ttl})")
                continue
            ts = r.hget(k, "ts")
            try:
                age = time.time() - float(ts) if ts else None
            except (TypeError, ValueError):
                age = None
            if age is None or age > HEARTBEAT_TTL_S:
                stale.append(f"{k}(ts_age={age})")
        if stale:
            raise RuntimeError(f"hub 心跳不新鲜: {'; '.join(stale[:3])}")
        return f"in_set={len(keys)} fresh"

    def _factors():
        from src.strategy_framework.factor import list_factors
        return len(list_factors())

    _chk("db", _db)
    _chk("factors", _factors)
    _chk("strategy_config", _count("SELECT count(*) FROM strategy_config"))
    _chk("notifications", _count("SELECT count(*) FROM notifications"))
    _chk("valkey", _valkey)
    _chk("hub_hb", _hub_hb)
    ok = all(v.startswith("ok") for v in checks.values())
    return {"ok": ok, "checks": checks}


@router.get("/healthz")
@router.get("/health")   # 兼容旧路径
def healthz():
    """liveness：进程活着即 ok（不查依赖）。nginx/Zabbix 外部探活用。"""
    return {"status": "ok", "version": "0.1.0"}


@router.get("/readyz")
def readyz():
    """readiness：依赖可达才 200（PG + Valkey），不可达 503。部署闸门/流量入口用。
    依赖探测复用 health_monitor.collect（盲审 D：与 /metrics 同一口径，不另养第二套探测）。"""
    from src.health_monitor.collector import collect
    snap = collect()
    checks = {dep: ("ok" if ok else f"fail: {str(snap['deps'].get(f'{dep}_err', ''))[:60]}")
              for dep, ok in snap.get("deps", {}).items() if isinstance(ok, bool)}
    ok = all(v == "ok" for v in checks.values()) if checks else False
    if not ok:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content={"status": "unavailable", "checks": checks})
    return {"status": "ok", "checks": checks}


@router.get("/metrics")
def metrics():
    """Prometheus 文本格式（text/plain; version=0.0.4）——业界交换标准。

    Zabbix HTTP agent（Prometheus pattern 预处理）/ Prometheus / Grafana 通吃。
    Phase 2 Zabbix 落地时在 nginx 层限源（只许 NAS Zabbix/内网）。
    """
    from fastapi.responses import PlainTextResponse

    from src.health_monitor.collector import collect, render_prometheus
    return PlainTextResponse(render_prometheus(collect()), media_type="text/plain; version=0.0.4; charset=utf-8")


# --- 健康监控（arch-15 SM2：组件矩阵 + 事件流，admin）---

_METRICS_CACHE: dict = {}   # /api/system/metrics 60s 进程缓存（=最小采集周期）
_COMPONENTS_CACHE: dict = {}   # /api/health/components 30s 进程缓存（批126o：collect 实时
                               # 跑 systemctl show 子进程 ~1.4s——运行状态页两组件（服务/连接）
                               # 各打一次=同快照双采集；30s 内共享（30s 轮询周期内毫秒级
                               # systemctl 态变化无感知，快照语义无损）

@router.get("/api/health/components")
def health_components_api(payload: dict = Depends(require_perm("system_config"))):
    """组件实时矩阵：collector 快照（systemd unit / 依赖 / hub 心跳 / 任务心跳）。

    与 /metrics 同源同口径（collector.collect），本端点给 Web 健康页用（带鉴权）。
    """
    import time as _time
    now = _time.time()
    if now - _COMPONENTS_CACHE.get("ts", 0) < 30:
        return _COMPONENTS_CACHE["payload"]
    from src.health_monitor.collector import collect
    snap = collect()
    _COMPONENTS_CACHE["ts"] = now
    _COMPONENTS_CACHE["payload"] = snap
    return snap


@router.get("/api/health/events")
def health_events_api(limit: int = 100, payload: dict = Depends(require_perm("system_config"))):
    """health_event 事件流（触发/恢复沿历史，30 天保留期，倒序）。"""
    limit = max(1, min(limit, 500))
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT ts, rule_id, component, severity, detail FROM health_event "
            "ORDER BY ts DESC LIMIT %s", (limit,))
        rows = cur.fetchall()
    return {"events": [{"ts": (r[0].isoformat() if r[0] else ""), "rule": r[1], "component": r[2],
                        "severity": r[3], "detail": r[4] or ""} for r in rows]}


@router.get("/api/alerts/active")
def alerts_active_api(_u=Depends(require_perm("read"))):
    """系统告警·当前未消除（每 rule+component 最新非 recovery 行）。"""
    from src.data_platform.health_events import active_alerts
    return {"items": active_alerts()}


@router.get("/api/alerts/history")
def alerts_history_api(limit: int = 200, _u=Depends(require_perm("read"))):
    """系统告警·已消除历史（原始告警 + 恢复时间）。"""
    from src.data_platform.health_events import resolved_alerts
    return {"items": resolved_alerts(max(1, min(limit, 500)))}


@router.delete("/api/alerts/history")
def alerts_clear_api(payload: dict = Depends(require_perm("system_config"))):
    """清除已消除历史（未消除告警保留；操作留审计）。"""
    from src.data_platform.health_events import clear_resolved
    n = clear_resolved()
    audit_log(payload["username"], "alerts_history_clear", f"deleted={n}")
    return {"deleted": n}


@router.get("/api/system/metrics")
def system_metrics_api(payload: dict = Depends(require_perm("system_config"))):
    """系统指标：资源当前值（最新 system_metric 行）+ 近 7d 时间序列（sparkline 用）。

    阈值与监控判定同源（system_config 配置驱动）；series 60s 进程缓存（=最小采集周期，
    内存 60s 一变，缓存不丢新鲜度且省重复查询）。
    批78：曲线项目带 used_avg（5 分钟矩形窗 FIR 落库值——前端曲线画 avg、大数字画最新真值）；
    cpu 无字节语义（resources.cpu 只有 pct；series.cpu 只回 cpu_used 非空行免疫 null 断点）。
    """
    import time as _time
    now = _time.time()
    if now - _METRICS_CACHE.get("ts", 0) < 60:
        return _METRICS_CACHE["payload"]
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT mem_total, mem_used, swap_total, swap_used, disk_total, disk_used, "
            "cpu_used, mem_used_avg, swap_used_avg, disk_used_avg, cpu_used_avg "
            "FROM system_metric ORDER BY ts DESC LIMIT 1")
        row = cur.fetchone()
        cur = conn.execute(
            "SELECT ts, mem_total, mem_used, swap_total, swap_used, disk_total, disk_used, "
            "cpu_used, mem_used_avg, swap_used_avg, disk_used_avg, cpu_used_avg "
            "FROM system_metric WHERE ts > now() - interval '7 days' ORDER BY ts")
        rows = cur.fetchall()

    def _res(t, u):
        return {"total": t, "used": u, "pct": round(u / t, 4) if t else 0.0}

    resources = {}
    if row:
        resources = {"mem": _res(row[0], row[1]), "swap": _res(row[2], row[3]),
                     "disk": _res(row[4], row[5])}
        if row[6] is not None:   # cpu_used（旧版本行=列存在但 NULL——真值缺失不造假 0）
            resources["cpu"] = {"pct": round(row[6], 4)}
    series = {"mem": [], "swap": [], "disk": [], "cpu": []}
    for r in rows:
        _ts = r[0].isoformat()   # 带时区 ISO（前端 time 轴直接解析）
        series["mem"].append({"ts": _ts, "used": r[2], "total": r[1], "used_avg": r[8]})
        series["swap"].append({"ts": _ts, "used": r[4], "total": r[3], "used_avg": r[9]})
        series["disk"].append({"ts": _ts, "used": r[6], "total": r[5], "used_avg": r[10]})
        if r[7] is not None:   # 批78：cpu 序列过滤 NULL 行（历史行/未采集 kind 不进序列）
            series["cpu"].append({"ts": _ts, "used": r[7], "used_avg": r[11]})
    from src.health_monitor.collector import alerts_thresholds
    payload = {"resources": resources, "thresholds": alerts_thresholds(), "series": series}
    _METRICS_CACHE.update({"ts": now, "payload": payload})
    return payload


@router.get("/api/system/alerts")
def system_alerts_api(payload: dict = Depends(require_perm("system_config"))):
    """活跃告警（Valkey 电平状态键 quant:hm:state:*，键值=severity）。

    Valkey 不可达时抛 503 而非返回空集——证据缺失≠无告警（盲审 A-P2），前端 catch 后
    角标维持上次值。
    """

    from src.health_monitor.monitor import _STATE_PREFIX as _pfx
    r = business_redis(decode_responses=True, socket_timeout=2)
    items = []
    for key in r.scan_iter(_pfx + "*", count=100):
        token = key[len(_pfx):]
        rule_id, _, component = token.partition(":")
        items.append({"rule_id": rule_id, "component": component,
                      "severity": r.get(key) or "warning"})
    return {"count": len(items), "items": items}


# --- 系统配置（system_config，admin 可改，部分项支持动态生效） ---

def _adjust_celery_concurrency(new_value: int) -> dict:
    """动态调整 Celery worker 并发度（via broker 发 pool_grow/shrink 控制命令）。

    Web API 进程通过 Celery app 连同一个 Valkey broker，control 命令经 broker 推到 worker。
    """
    try:
        from src.scheduler.app import app as celery_app
        insp = celery_app.control.inspect()
        stats = insp.stats() or {}
        if not stats:
            return {"applied": False, "reason": "无 worker 在线（DB 已更新，下次 worker 启动生效）"}
        results = {}
        for worker_name, info in stats.items():
            current = info.get("pool", {}).get("max-concurrency", 2)
            delta = new_value - current
            if delta > 0:
                celery_app.control.pool_grow(delta, destination=[worker_name])
                results[worker_name] = f"{current} -> {new_value} (grow {delta})"
            elif delta < 0:
                celery_app.control.pool_shrink(-delta, destination=[worker_name])
                results[worker_name] = f"{current} -> {new_value} (shrink {-delta})"
            else:
                results[worker_name] = f"{current} (无变化)"
        return {"applied": True, "workers": results}
    except Exception as e:
        return {"applied": False, "reason": f"动态调整失败（DB 已更新，下次 worker 启动生效）: {e}"}


# ——— 批47：SMTP 多通道（smtp_provider 表——批43 sms_provider 同模式；行序即 failover 顺序）———


def _smtp_provider_row(r) -> dict:
    """行形状（密钥不回显只回 password_set；与 sms _provider_row 同约定）。"""
    return {"id": r[0], "name": r[1], "vendor": r[2], "host": r[3], "port": r[4], "security": r[5],
            "username": r[6], "password_set": bool(r[7]), "from": r[8],
            "position": r[9], "enabled": r[10]}


@router.get("/api/smtp-providers")
def smtp_providers_list(payload: dict = Depends(require_perm("user_mgmt"))):
    """列表（position ASC, id ASC——与 _providers() 候选排序同序）。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, name, vendor, host, port, security, username, password, from_addr, "
            "position, enabled FROM smtp_provider ORDER BY position, id")
        rows = cur.fetchall()
    return {"items": [_smtp_provider_row(r) for r in rows]}


@router.post("/api/smtp-providers")
def smtp_providers_create(body: dict = Body(...), payload: dict = Depends(require_perm("user_mgmt"))):
    """新建（position=MAX+1 追加末尾；username/host 必填——_providers 同口径；password 必填）。"""
    from src.quant_common.crypto import encrypt
    name = str(body.get("name", "")).strip()
    host = str(body.get("host", "")).strip()
    user = str(body.get("username", "")).strip()
    pwd = str(body.get("password", "") or "").strip()
    if not name:
        raise ApiError(400, "BAD_PARAM", "名称必填")
    if not host or not user or not pwd:
        raise ApiError(400, "BAD_PARAM", "服务器地址/用户名/密码 三项必填")
    security = str(body.get("security", "auto")).strip() or "auto"
    if security not in ("auto", "ssl", "starttls"):
        raise ApiError(400, "SMTP_SECURITY_INVALID", "加密方式需为 auto / ssl / starttls")
    try:
        port = int(str(body.get("port", 587)).strip() or 587)
        if not (1 <= port <= 65535):
            raise ValueError
    except (TypeError, ValueError):
        raise ApiError(400, "SMTP_PORT_INVALID", "端口需为 1-65535 数字")
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO smtp_provider (name, vendor, host, port, security, username, password, from_addr, "
            "position, enabled) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, "
            "COALESCE((SELECT MAX(position) FROM smtp_provider), -1) + 1, %s) RETURNING id",
            (name, str(body.get("vendor", "") or "").strip(), host, port, security, user, encrypt(pwd),
             str(body.get("from", "") or "").strip(), bool(body.get("enabled", True))))
        new_id = cur.fetchone()[0]
        conn.commit()
    audit_log(payload["username"], "smtp_provider_create", f"#{new_id} {name} {host}:{port}")
    return {"id": new_id}


@router.post("/api/smtp-providers/reorder")   # 路由前移防 {pid} int 遮蔽 422（批43 P0-3 教训）
def smtp_providers_reorder(body: dict = Body(...), payload: dict = Depends(require_perm("user_mgmt"))):
    """拖拽重排（批43 同款）：body={"ids":[3,1,2]} 全量有序数组→单事务按下标重编号 position=0..n-1。
    id 集合=现有全集校验（防并发丢行/幽灵 id）；幂等；并发=后写赢（低频管理操作）。"""
    ids = body.get("ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
        raise ApiError(400, "BAD_PARAM", "ids 须为整数数组")
    with get_conn() as conn:
        cur = conn.execute("SELECT id FROM smtp_provider")
        existing = {r[0] for r in cur.fetchall()}
        if set(ids) != existing or len(ids) != len(existing):
            raise ApiError(400, "BAD_PARAM", "ids 必须等于当前全部通道 id（全量序列——防并发丢行）")
        for pos, rid in enumerate(ids):
            conn.execute("UPDATE smtp_provider SET position=%s, updated_at=now() WHERE id=%s", (pos, rid))
        conn.commit()
    audit_log(payload["username"], "smtp_provider_reorder", detail=f"order={ids}")
    return {"ok": True}


@router.post("/api/smtp-providers/{pid}")
def smtp_providers_update(pid: int, body: dict = Body(...),
                          payload: dict = Depends(require_perm("user_mgmt"))):
    """编辑（批38 三段语义移植：缺键=不改/密码留空=不改/明文字段空即存空——所见即所得）。"""
    from src.quant_common.crypto import encrypt
    with get_conn() as conn:
        cur = conn.execute("SELECT id FROM smtp_provider WHERE id=%s", (pid,))
        if not cur.fetchone():
            raise ApiError(404, "PROVIDER_NOT_FOUND", f"邮件通道 {pid} 不存在")
        sets, vals = ["updated_at=now()"], []
        for k in ("name", "vendor", "host", "username", "from_addr"):
            if k in body:
                sets.append(f"{k}=%s")
                vals.append(str(body.get(k) or "").strip())
        if "port" in body:
            try:
                port = int(str(body.get("port", 587)).strip() or 587)
                if not (1 <= port <= 65535):
                    raise ValueError
            except (TypeError, ValueError):
                raise ApiError(400, "SMTP_PORT_INVALID", "端口需为 1-65535 数字")
            sets.append("port=%s")
            vals.append(port)
        if "security" in body:
            security = str(body.get("security", "auto")).strip() or "auto"
            if security not in ("auto", "ssl", "starttls"):
                raise ApiError(400, "SMTP_SECURITY_INVALID", "加密方式需为 auto / ssl / starttls")
            sets.append("security=%s")
            vals.append(security)
        pwd = str(body.get("password", "") or "").strip()
        if pwd:   # 密码留空=不改
            sets.append("password=%s")
            vals.append(encrypt(pwd))
        if "enabled" in body:
            sets.append("enabled=%s")
            vals.append(bool(body.get("enabled")))
        vals.append(pid)
        conn.execute(f"UPDATE smtp_provider SET {', '.join(sets)} WHERE id=%s", tuple(vals))
        conn.commit()
    audit_log(payload["username"], "smtp_provider_update", f"#{pid}")
    return {"ok": True}


@router.delete("/api/smtp-providers/{pid}")
def smtp_providers_delete(pid: int, payload: dict = Depends(require_perm("user_mgmt"))):
    """删除（批43 同裁定：无保护提示——不可用行留着无用；outbox 行 provider_id 悬空回落第一）。"""
    with get_conn() as conn:
        conn.execute("DELETE FROM smtp_provider WHERE id=%s", (pid,))
        conn.commit()
    audit_log(payload["username"], "smtp_provider_delete", f"#{pid}")
    return {"ok": True}


@router.post("/api/email/test")
async def email_test_api(body: dict = Body(...), request: Request = None,
                         background_tasks: BackgroundTasks = None,
                         payload: dict = Depends(require_perm("user_mgmt"))):
    """发送测试邮件（走发件箱，立即可在 Logs 页看结果；失败自动指数退避重试）。"""
    to = str(body.get("to", "")).strip()
    if not to or "@" not in to:
        raise ApiError(400, "EMAIL_INVALID", "请填有效收件邮箱")
    subject = "测试邮件 · 蜗牛量化交易"   # 批47 顺手修：站名遗留文案（原"人工智能开发学习平台"）
    html = ("<html><body style='font-family:sans-serif'><h3>测试邮件</h3>"
            "<p>这是一封配置验证邮件。收到即表示 SMTP 发信配置正确。</p></body></html>")
    outbox_id = queue_email(to, subject, html)
    background_tasks.add_task(try_row, outbox_id)
    audit_log(payload["username"], "email_test", to)
    return {"queued": True, "outbox_id": outbox_id}


@router.get("/api/system-config")
def list_system_config(payload: dict = Depends(require_perm("read"))):
    """列系统配置（viewer+ 只读）。password 型不回传明文，返回空值 + has_value 标记。
    alert_sms_* 凭证走专用端点 /api/alerts/sms-config（alerts_config=admin 专属），通用面隐藏。"""
    import re as _re
    def _block(k):
        return bool(_re.match(r"^alert_sms_", k))
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT key, value, value_type, description, updated_at, updated_by "
            "FROM system_config ORDER BY key")
        rows = cur.fetchall()
    items = []
    for r in rows:
        if _block(r[0]):
            continue
        value = r[1]
        if r[2] == "password":
            items.append({"key": r[0], "value": "", "has_value": bool(value),
                          "value_type": r[2], "description": r[3],
                          "updated_at": str(r[4]) if r[4] else None, "updated_by": r[5]})
        else:
            b = SYSTEM_CONFIG_BOUNDS.get(r[0]) if r[2] in ("int", "float") else None   # 批36b-α：值域随 GET 下发（前端控件动态绑定）；批45 加 percent
            items.append({"key": r[0], "value": value, "value_type": r[2], "description": r[3],
                          "bounds": {"lo": b[0], "hi": b[1], "lo_open": b[2], "percent": b[3]} if b else None,
                          "updated_at": str(r[4]) if r[4] else None, "updated_by": r[5]})
    return {"items": items}


@router.post("/api/system-config/{key}")
def update_system_config(key: str, body: dict = Body(...),
                          payload: dict = Depends(require_perm("system_config"))):
    """更新系统配置（仅 admin）。部分 key 支持动态生效（如 celery_concurrency）。
    password 型：留空=不修改（400 提示），非空=Fernet 加密存储。"""
    import re as _re
    if _re.match(r"^alert_sms_", key):
        raise ApiError(403, "FORBIDDEN", "短信凭证走 设置→告警→短信凭证（专用端点）")
    value = body.get("value")
    if value is None:
        raise ApiError(400, "CONFIG_VALUE_INVALID", "缺 value 字段")
    with get_conn() as conn:
        cur = conn.execute("SELECT value_type, value FROM system_config WHERE key=%s", (key,))
        row = cur.fetchone()
        if not row:
            raise ApiError(404, "CONFIG_KEY_NOT_FOUND", f"系统配置 {key} 不存在")
        value_type = row[0]
        _old_floor = str(row[1]).strip() if key == "sync_floor_default" else None
        # 类型校验 + 规范化
        if value_type == "int":
            try:
                value = str(int(value))
            except Exception:
                raise ApiError(400, "CONFIG_VALUE_INVALID", f"{key} 需 int 值")
        elif value_type == "float":
            try:
                value = str(float(value))
            except Exception:
                raise ApiError(400, "CONFIG_VALUE_INVALID", f"{key} 需 float 值")
        elif value_type == "date":
            # 批 171d-B：日期型键格式防呆（非门禁——用户旋钮可任意改值，仅拦手滑格式错）。
            import datetime as _dt
            try:
                value = _dt.date.fromisoformat(str(value).strip()).isoformat()
            except Exception:
                raise ApiError(400, "CONFIG_VALUE_INVALID",
                               f"{key} 需 YYYY-MM-DD 日期值: {str(value)[:40]!r}")
        # 批36b-α：数值键→(lo,hi) 查表注册表（批28-7 两键特例并入统一；未注册键=仅 cast 零范围
        # ——注册表是增强非强制全集）。NaN/Inf 一并拒（36a 同病）。
        from math import isfinite
        bounds = SYSTEM_CONFIG_BOUNDS.get(key)
        if bounds is not None and value_type in ("int", "float"):
            num = float(value)
            if not isfinite(num):
                raise ApiError(400, "CONFIG_VALUE_INVALID", f"{key} 需有限数字")
            lo, hi, lo_open = bounds[:3]   # 批45 四元（第四元 percent 仅显示元数据，不参与校验）
            if num < lo or (num == lo and lo_open):
                raise ApiError(400, "CONFIG_VALUE_INVALID",
                               f"{key} 需大于 {lo:g}" + ("（不含）" if lo_open else ""))
            if hi is not None and num > hi:
                raise ApiError(400, "CONFIG_VALUE_INVALID", f"{key} 不得大于 {hi:g}")
        # 阈值对交叉校验（warn < crit——写侧查对方现值；swap 单阈值无对）
        # 批39 A-P2-1 双边化：写 crit 侧也校验（原只拦 warn 侧——crit 调到 warn 之下静默落库=分级反转）
        _pairs = {"alert_disk_warn": "alert_disk_crit", "alert_mem_warn": "alert_mem_crit",
                  "alert_disk_crit": "alert_disk_warn", "alert_mem_crit": "alert_mem_warn",
                  "alert_cpu_warn": "alert_cpu_crit", "alert_cpu_crit": "alert_cpu_warn"}   # 批78
        _pair = _pairs.get(key)
        if _pair:
            _is_warn = key.endswith("_warn")
            cur2 = conn.execute("SELECT value FROM system_config WHERE key=%s", (_pair,)).fetchone()
            if cur2 and cur2[0]:
                _mine, _other = float(value), float(cur2[0])
                if _is_warn and _mine >= _other:
                    raise ApiError(400, "CONFIG_VALUE_INVALID",
                                   f"{key} 须小于 {_pair}（预警先于严重）")
                if not _is_warn and _mine <= _other:
                    raise ApiError(400, "CONFIG_VALUE_INVALID",
                                   f"{key} 须大于 {_pair}（严重后于预警）")
        elif value_type == "bool":
            value = "true" if value in (True, "true", "True", "1", 1) else "false"
        elif value_type == "json":
            try:
                value = json.dumps(value) if not isinstance(value, str) else value
            except Exception:  # noqa: S110
                pass  # 失败不阻断（fail-open 降级）
        elif value_type == "password":
            value = str(value).strip()
            if not value:
                raise ApiError(400, "CONFIG_PASSWORD_EMPTY", "password 型留空=不修改；如需更换请填新值")
            from src.quant_common.crypto import encrypt
            value = encrypt(value)
        conn.execute(
            "UPDATE system_config SET value=%s, updated_at=now(), updated_by=%s WHERE key=%s",
            (str(value), payload["username"], key))
        conn.commit()
    audit_log(payload["username"], "update_system_config", key, "(password)" if value_type == "password" else str(value))
    # 统一规划 §4.3：floor 变更触发影响评估（层1 端口，不改路由 SQL）；失败不阻断保存
    if _old_floor is not None:
        try:
            import datetime as _dt
            from src.data_platform.repair_registry import on_floor_changed
            from src.data_platform.repair_registry import on_repair_done
            on_floor_changed(_dt.date.fromisoformat(_old_floor), _dt.date.fromisoformat(str(value)))
            on_repair_done()  # 清完整性缓存（floor 变化 pct 要重算）
        except Exception:
            pass  # fail-open：评估失败不影响配置已保存
    # 172c：配置写后 bump 版本（规格/策略缓存 ≤2s 内全进程失效）；读写失败不阻断保存
    try:
        from src.data_platform.routing import bump_config_version
        bump_config_version()
    except Exception as _e:   # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning("cfg:version bump 失败（配置已保存）: %s", _e)

    # 动态生效：celery_concurrency 即时 pool_grow/shrink
    dynamic_result = None
    if key == "celery_concurrency":
        dynamic_result = _adjust_celery_concurrency(int(value))
    shown = "(password updated)" if value_type == "password" else value
    return {"key": key, "value": shown, "dynamic": dynamic_result}


@router.get("/api/system-config/{key}")
def get_system_config(key: str, payload: dict = Depends(require_perm("read"))):
    """取单个系统配置。alert_sms_* 走专用端点（alerts_config=admin 专属），通用面 403。"""
    import re as _re
    if _re.match(r"^alert_sms_", key):
        raise ApiError(403, "FORBIDDEN", "短信凭证走 设置→告警→短信凭证（专用端点）")
    with get_conn() as conn:
        cur = conn.execute("SELECT value, value_type, description FROM system_config WHERE key=%s", (key,))
        r = cur.fetchone()
    if not r:
        raise ApiError(404, "CONFIG_KEY_NOT_FOUND", f"系统配置 {key} 不存在")
    return {"key": key, "value": r[0], "value_type": r[1], "description": r[2]}


@router.get("/api/terms")
def terms_api():
    """平台使用条款（公开，注册页 + 开通邮件共用单一源）。
    返回 items: [{lang, name, body}] —— N 语言注册表驱动，前端遍历展示不感知具体语言。"""
    return {"items": get_terms_items()}


@router.get("/api/notifications")
def notifications_api(status: str = "active", limit: int = 50,
                      payload: dict = Depends(require_perm("read"))):
    """通知中心（站内铃铛/通知历史共用）。按当前角色过滤可见类别（email→admin 等）。"""
    from src.alert_notify import visible_categories
    cats = visible_categories(payload.get("role", "viewer"))
    if not cats:
        return {"items": [], "count": 0}
    cond = "" if status == "all" else "AND status=%s"
    params = [cats]
    if status != "all":
        params.append(status)
    params.append(max(1, min(limit, 200)))   # 批27-10：下限 1——负/零 limit 致 PG LIMIT 负=无上限
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, level, category, title, body, source_ref, status, created_at, acked_at, code, dispatch "
            f"FROM notifications WHERE category = ANY(%s) {cond} "
            "ORDER BY id DESC LIMIT %s", tuple(params))
        rows = cur.fetchall()
        cur2 = conn.execute(
            "SELECT count(*) FROM notifications WHERE category = ANY(%s) AND status='active'",
            (cats,))
        active_count = cur2.fetchone()[0]
    return {
        "items": [{
            "id": r[0], "level": r[1], "category": r[2], "title": r[3], "body": r[4],
            "source_ref": r[5], "status": r[6],
            "created_at": r[7].isoformat() if r[7] else "",
            "acked_at": r[8].isoformat() if r[8] else None,
            "code": r[9],   # web 长尾批：结构化标识（runbook 映射键，未打码为 None）
            # 批 7：投递结局审计（{ch: ok|queued|failed:<token>|skip:<token>}/{}=零外推/null=未跑完）
            "dispatch": r[10],
        } for r in rows],
        "count": active_count,
    }


@router.post("/api/notifications/ack-all")
def notifications_ack_all(payload: dict = Depends(require_perm("read"))):
    """全部确认：当前角色可见类别的 active → acked。"""
    from src.alert_notify import visible_categories
    cats = visible_categories(payload.get("role", "viewer"))
    if not cats:
        return {"acked": 0}
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE notifications SET status='acked', acked_by=%s, acked_at=now() "
            "WHERE category = ANY(%s) AND status='active'",
            (payload.get("username", ""), cats))
        conn.commit()
    audit_log(payload["username"], "notifications_ack_all", f"n={cur.rowcount}")
    return {"acked": cur.rowcount}


@router.post("/api/notifications/delete")
def notifications_delete(body: dict = Body(...),
                         payload: dict = Depends(require_perm("user_mgmt"))):
    """批量删通知（批23）：{ids:[..]} 选中删 / {all:true} 全清。
    可见类别作用域（对齐 ack-all，防越权删不可见类别）；all 仅 admin；删必留痕。"""
    all_mode = bool(body.get("all"))
    if all_mode and (payload.get("db_role") or payload.get("role")) != "admin":
        raise ApiError(403, "ADMIN_ONLY", "全部清除仅 admin 可用")
    ids = body.get("ids") or []
    if not all_mode:
        if not isinstance(ids, list) or not ids:
            raise ApiError(400, "IDS_EMPTY", "ids 不能为空")
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ApiError(400, "IDS_INVALID", "ids 须为整型数组")
        if len(ids) > 100:
            raise ApiError(400, "TOO_MANY", "单次最多删除 100 条")
    from src.alert_notify import visible_categories
    cats = visible_categories(payload.get("role", "viewer"))
    if not cats:
        return {"deleted": 0}
    with get_conn() as conn:
        if all_mode:
            cur = conn.execute(
                "DELETE FROM notifications WHERE category = ANY(%s)", (cats,))
        else:
            cur = conn.execute(
                "DELETE FROM notifications WHERE category = ANY(%s) AND id = ANY(%s)",
                (cats, ids))
        conn.commit()
    audit_log(payload["username"], "notifications_delete", f"n={cur.rowcount}")
    return {"deleted": cur.rowcount}
