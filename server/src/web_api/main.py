"""Web 后端 · FastAPI 应用（引导+路由注册）。

启动: uvicorn src.web_api.main:app --reload --port 8000
端点实现全部在 routes/ 各 APIRouter 分组，本文件只做组装；Pydantic 模型在 models.py。
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

load_dotenv()

# D32 部署分片（批192e）：启动期 fail-fast——模块顶层（app 构建前、lifespan 之外）读
# deploy_markets；配置错 → SystemExit(78) → unit RestartPreventExitStatus=78 干净 Failed。
# 不放 lifespan 内：starlette/uvicorn 捕获 lifespan 的 BaseException → 退出码 0，吞掉 78。
# env 闸 QUANT_ENFORCE_DEPLOY_MARKETS 由 systemd unit 置 1：只在真服务启动时强制；
# 测试/工具 import 本模块不触发（否则 import 即 78 会让测试收集期全炸）。
from src.quant_common.deploy_config import ensure_deploy_markets as _ensure_deploy_markets
if os.environ.get("QUANT_ENFORCE_DEPLOY_MARKETS", "") not in ("", "0", "false"):
    _ensure_deploy_markets()
    # D35 P0-4（批256）：组合根按 M28 用途注入 M09 token 签发/宽限验签窗口，
    # 供 M27 在 web_api 进程同进程签发 UserRequestToken（QUANT_AGENT_KEY_DIR 由
    # quant-web-api@.service 注入）；与 deploy_markets 同在模块顶层 fail-fast，绝不静默降级。
    from src.quant_common.agent_dto import SigningKey as _SigningKey
    from src.agent_platform import key_supply as _key_supply, token_broker as _token_broker
    _kid, _key = _key_supply.active_signing_key("token")
    _token_broker.configure(signing_key=_SigningKey(_kid, _key),
                            verify_keys=_key_supply.load_signing_keys("token"))

logger = logging.getLogger("web_api")

from .auth import ensure_default_admin, init_users_table
from src.quant_common.errors import ApiErrorBase, api_error_response
from .errors import ApiError  # noqa: F401（层4 兼容既有 raise 点，由 ApiErrorBase 处理器覆盖）

# 安全（2026-10-11 安全评估 #1）：生产关闭交互文档与 OpenAPI schema——
# 两者公网匿名可达（/docs /openapi.json 200）会把全部端点/参数/模型结构递给侦察者。
# 环境开关保留：非生产（本机 dev/staging 调试）可 SHOW_DOCS=1 开回。
_show_docs = os.environ.get("SHOW_DOCS", "") not in ("", "0", "false")


from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # 统一规划 §3.1/§4.3：入口层注册"修复后/floor 变更后清完整性缓存"回调（分层反转）
    try:
        from src.data_platform import integrity as _integ
        from src.data_platform.repair_registry import register as _reg
        def _clear_integrity_cache():
            _integ._FLOOR_CACHE = None

        _reg(on_repair_done=_clear_integrity_cache)
        # web 进程未 import engine ⇒ engine 顶层注册未执行；此处显式注册 lazy 检测/评估
        from src.data_sync.lazy_repair import on_bars_read as _obr, on_floor_changed as _ofc
        _reg(on_bars_read=_obr, on_floor_changed=_ofc)
    except Exception as e:
        logger.warning("完整性缓存失效钩子注册失败: %s", e)
    # 批33b：防漂移闸——绑定键集 ⊆ 注册表 api 键集（违例=新增 require_perm 键忘进注册表；
    # 落点在入口层 startup——verify_schema 在 data_platform 禁 import 上层，盲审 A-P1-2）
    try:
        from src.data_platform.perm_registry import check_binding_drift
        for _v in check_binding_drift():
            logger.warning("权限绑定漂移（键未注册）: %s", _v)
    except Exception as e:
        logger.warning("perm binding drift 检查失败: %s", e)
    # 批18：SSE 跨进程桥线程（仅 web-api 进程；Valkey 不可达时桥内退避重连，不阻 startup）
    from src.quant_common.sse_bridge import ensure_bridge
    ensure_bridge()
    # 批12A（A-P1-2）：清非终态扫码会话——发布重启杀 daemon 线程的死会话若不扫，
    # existing_ticket 会把死人还给前端"恢复"（白扫+频控困局加重版）
    try:
        from src.feishu_bot.tasks import sweep_stale_sessions
        n = sweep_stale_sessions()
        if n:
            logger.warning("startup 清扫死扫码会话 %d 个", n)
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    init_users_table()
    # #48：启动时列级校验（纯函数 -> 入口层路由告警；失败不阻断启动）
    try:
        from src.data_platform.db import verify_schema
        from src.health_monitor.monitor import report_schema_findings
        report_schema_findings(verify_schema())
    except Exception as e:
        logger.warning("startup: schema 校验异常（不阻断）: %s", e)
    if ensure_default_admin():
        logger.info("已创建默认 admin（admin/admin123，请改密码）")   # 批27-8：print→logger
    # 加载自定义因子（因子平台化）
    try:
        from src.strategy_framework.factor import load_factors_from_db
        loaded = load_factors_from_db()
        if loaded:
            logger.info("加载自定义因子: %s", ", ".join(loaded))   # 批27-8：print→logger（log_sink 恒可观测）
    except Exception as e:
        logger.warning("startup: 加载自定义因子失败（表可能未创建）: %s", e)
    from src.strategy_framework.factor import verify_factor_templates
    verify_factor_templates(strict=True)   # 模板缺失/双真源并存：启动 fail-fast
    yield
    if (_s := _log_sink()) is not None:
        _s.close()   # 批25：缓冲日志冲刷（幂等，atexit 兜底）
    # 批18：先停桥再关总线（盲审A-P2-4——桥停后 bus.close 哨兵才不会被桥回填的迟到事件跟在后面）
    try:
        from src.quant_common.sse_bridge import _bridge
        _bridge.stop()
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    # 批14（B-P0-1）：停机关总线——SSE 生成器收哨兵即退（配合 systemd --timeout-graceful-shutdown 5）
    from src.quant_common.eventbus import bus
    bus.close()


app = FastAPI(title="量化交易平台 API", version="0.1.0",
              lifespan=_lifespan,
              docs_url="/docs" if _show_docs else None,
              redoc_url="/redoc" if _show_docs else None,
              openapi_url="/openapi.json" if _show_docs else None)


@app.exception_handler(ApiErrorBase)
async def api_error_handler(request, exc: ApiErrorBase):
    """层0 唯一响应构造：MRO 同时覆盖 ApiErrorBase 与层4 ApiError。"""
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=exc.status_code, content=api_error_response(exc))


from src.feishu_bot.router import router as feishu_router

app.include_router(feishu_router)

# --- 头像静态服务（批次C）：挂 /api/static/avatars -- nginx 已代理 /api/，零额外配置同源可达 ---
# 2026-08-26 3b 修正：头像是运行时数据，位置=shared 层（AVATAR_DIR 环境变量可覆盖）。
# 原 <版本树>/static/avatars 两宗罪：工件化后落在 deploy 属主 releases/<id> 内——
# ① quant mkdir/写入 EACCES（3b-2 首发导入冒烟拦截）；② 与 3b-1 数据外置位不符且逐版丢失。
from pathlib import Path as _Path

from fastapi.staticfiles import StaticFiles as _StaticFiles

from .routes.events import router as events_router  # 批14 SSE（import 在 include 前——顺序无碍）

from src.data_platform.paths import STATIC_AVATARS   # 部署树派生（批 123：QUANT_DEPLOY_ROOT 单配置）
_AVATAR_DIR = _Path(os.environ.get("AVATAR_DIR", str(STATIC_AVATARS)))
try:
    _AVATAR_DIR.mkdir(parents=True, exist_ok=True)   # 服务器：shared 属 quant，服务/冒烟（均 quant）有权
except PermissionError:
    # 开发机回退：无 /data shared 层（权限拒）→ 代码树相对位，保持本地可跑
    _AVATAR_DIR = _Path(__file__).resolve().parents[2] / "static" / "avatars"
    _AVATAR_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/api/static", _StaticFiles(directory=str(_AVATAR_DIR.parent)), name="static")

# CORS（前端 Vue3 开发用）
# SD2（F-58）：CORS 白名单化。默认生产域名；本地 dev 走 vite 同源代理不受影响；
# 跨域开发场景用 CORS_ORIGINS 环境变量覆盖（逗号分隔）
_CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "https://quant.snailtrail.cc").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- 启动时初始化 ---

# 批25：system_log 统一落库（web-api 装配——不裸抢 SIGTERM，uvicorn 优雅退出→shutdown 钩子冲刷）
from src.data_platform.log_sink import install as _log_install
from src.data_platform.log_sink import sink as _log_sink

_log_install("web-api")



# --- 路由注册（端点实现全部在 routes/ 各 APIRouter，此处只 include） ---

from .routes.alerts import router as alerts_router  # /api/alerts/*（批7 告警订阅）
from .routes.auth_routes import router as auth_router  # /api/auth/* /api/user* /api/invites /api/log
from .routes.backtest import router as backtest_router  # /api/backtest* /api/pool* /api/broker-usage
from .routes.chat import router as chat_router  # /api/chat /ws/chat /ws/market /api/llm-models /api/llm-*
from .routes.im_bots import router as im_bots_router  # /api/im-bots/*
from .routes.mgmt import router as mgmt_router  # /api/datasource rate-limits /api/tasks /api/accounts permission /api/specs
from .routes.proxies import router as proxies_router  # 批 102a：/api/proxies/*（池 + 绑定 + 探连通）
from .routes.screen import router as screen_router  # 批 164b：/api/screen/*（presets CRUD+run+fields——标的筛选 v2）
from .routes.risk import router as risk_router  # /api/risk* /api/live-trading /api/reconcile /api/convertible
from .routes.routing import router as routing_router  # 批 57 M2：/api/routing/*（策略+dry-run+审计）
from .routes.security import router as security_router  # 批 120：/api/security/snapshot|history（须先于 stock——其 /api/security/{vt_symbol} 通配会吞两字面量）
from .routes.stock import router as stock_router  # /api/stock/* /api/kline /api/screen/*
from .routes.strategy import router as strategy_router  # /api/strategy* /api/factors* /api/live-task
from .routes.sync import router as sync_router  # /api/sync/* /api/data-source-usage
from .routes.system import router as system_router  # /healthz /readyz /metrics /api/help /api/system-config /api/smtp-providers 等
from .routes.quality import router as quality_router  # V2-5：仅审计血缘（SM对账已删）
from .routes.interfaces_api import router as interfaces_router  # 批189：md/td/ds 三实体
from .routes.trading import router as trading_router  # /api/position /api/pnl /api/orders /api/account /api/dashboard

app.include_router(system_router)
app.include_router(quality_router)   # V2-5：仅审计血缘
app.include_router(auth_router)
app.include_router(screen_router)   # 批 164b
app.include_router(strategy_router)
app.include_router(interfaces_router)   # 批189
app.include_router(trading_router)
app.include_router(sync_router)
app.include_router(security_router)   # 批 120：/api/security/snapshot|history——须先于 stock 注册（其 /api/security/{vt_symbol} 通配先挂即吞两字面量路由）
app.include_router(stock_router)
app.include_router(routing_router)
app.include_router(chat_router)
app.include_router(im_bots_router)
app.include_router(alerts_router)
app.include_router(events_router)   # 批14：SSE 推送端点
app.include_router(mgmt_router)
app.include_router(proxies_router)   # 批 102a：代理配置面
app.include_router(risk_router)
app.include_router(backtest_router)
