"""Web 后端 · 认证(JWT) + RBAC + 审计日志。

单系统多用户，四角色共享数据，仅权限分层。非多租户。
Trader（交易：启停策略/熔断/下单）与 Analyst（研究：策略/回测/数据同步）隔离防误操作。
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Literal

import bcrypt
import jwt
import psycopg
from dotenv import load_dotenv
from fastapi import Header, HTTPException, Query, WebSocket
from starlette.websockets import WebSocketDisconnect

from src.data_platform.db import get_conn

load_dotenv()

_logger = logging.getLogger("quant")

Role = Literal["viewer", "analyst", "trader", "admin"]
# JWT_SECRET 优先级：SECRET_KEY 派生 > JWT_SECRET 环境变量 > 默认值
_secret_key = os.environ.get("SECRET_KEY", "")
if _secret_key:
    from src.quant_common.crypto import _derive_key
    JWT_SECRET = _derive_key(_secret_key, b"jwt")
else:
    # 保留公开常量而非进程内随机密钥：JWT 用随机密钥会导致重启后全部 token 失效、用户被强制重登；
    # 故保留常量，由下方 SD1（默认密钥 + 实盘开关 → 拒绝启动）兜底。与 crypto.py 的随机化策略不同
    # 是刻意的（加密凭证孤儿化可接受，登录态全量失效不可接受）。
    JWT_SECRET = os.environ.get("JWT_SECRET", "quant-dev-secret-change-me")
if _secret_key:
    pass  # 根密钥派生，无告警
elif JWT_SECRET == "quant-dev-secret-change-me":
    # SD1（F-32）：默认密钥+实盘开关=可伪造任意角色 token（含解密凭证链），组合必须拒绝启动
    try:
        from src.data_platform.settings import is_live_trading_enabled
        _live = is_live_trading_enabled()
    except Exception:
        _live = False
    if _live:
        raise RuntimeError("生产配置错误：ENABLE_LIVE_TRADING=true 时禁止默认 JWT_SECRET，请在 .env 设置独立密钥")
    _logger.warning("JWT_SECRET 使用默认值，生产环境请通过环境变量设置独立密钥")
JWT_ALGO = "HS256"
JWT_TTL_HOURS = 24

# ——— 权限矩阵（4 级：Admin/Trader/Analyst/Viewer）——

# D35 P0-0：严格模式——权限真源=permission 表（60s 缓存热加载），读失败 fail-closed 503；
# 身份/角色/权限唯一解析入口 = permissions_for_user_id(sub)。
# 批11C：权限解析下沉 data_platform/perms.py（IM 身份链同源）；此处 re-export 兼容全部既有引用
from src.quant_common.errors import ApiErrorBase
from src.data_platform.perms import (  # noqa: F401
    _MARKET_OP_KEYS,
    ADMIN_ROLE_FLOOR,
    LOCKED_PERM_KEYS,
    PERMISSIONS,
    UserAuthContext,
    invalidate_perm_cache,
    load_effective_permissions,
    load_nav_map,
    load_role_permissions,
    market_op_allowed,
    permissions_for_user_id,
)
from .errors import ApiError


def require_role(*allowed: Role):
    """FastAPI 依赖：检查 JWT 角色是否在允许列表中。"""
    def checker(authorization: str = Header(...)):
        token = re.sub(r'^Bearer\s+', '', authorization, flags=re.IGNORECASE)
        payload = verify_jwt(token)
        # W4（盲审 B-P1）：require_role 同步改 DB role——降级后存量 token 不再 24h 越权
        role = payload.get("db_role") or payload.get("role", "viewer")
        if role not in allowed:
            raise HTTPException(403, f"角色 {role} 无权限，需 {allowed}")
        return payload
    return checker


def require_authenticated(authorization: str = Header(...)):
    """FastAPI 依赖：已认证+账号有效即可，**不查权限**（批11B 双盲审 P0-1 修）。

    身份与权限分层：身份类端点（me/logout/profile/avatar/deactivate/change-password）
    对自定义组（零权限起步）用户必须可用——原 require_role(四元组) 会让这类用户
    登录即 403 半砖死（连登出/改密都不可）。verify_jwt 已 fail-closed 校验账号
    存在/启用/未删（SD1）+登出黑名单（A4），此处仅作依赖别名；各端点自身的安全
    （旧密码验证/guard_self_deactivate/自助注销脱敏）保留不变。功能端点走 require_perm。
    """
    token = re.sub(r'^Bearer\s+', '', authorization, flags=re.IGNORECASE)
    return verify_jwt(token)


def require_perm(perm: str):
    """FastAPI 依赖：检查 JWT 角色是否有指定权限。
    批33b：checker 挂 _perm_key 属性（perm_registry.scan_perm_bindings 经
    Dependant.call 提取——绑定注册表全自动零手工，173 处调用点零改动）。"""
    def checker(authorization: str = Header(...)):
        token = re.sub(r'^Bearer\s+', '', authorization, flags=re.IGNORECASE)
        payload = verify_jwt(token)
        ctx = payload.get("_auth_ctx") or permissions_for_user_id(payload.get("sub", ""))
        if perm not in ctx.perms:
            raise ApiError(403, "PERM_DENIED", f"角色 {ctx.role} 无 {perm} 权限")
        return payload
    checker._perm_key = perm   # 批33b：绑定扫描提取点
    return checker


def require_perm_ws(perm: str):
    """D35 P0-4 M26：WebSocket 单键依赖，取 query token 经同一 verify_jwt→M03 权限校验。

    认证/权限失败在 ws.accept() 前以 1008 关闭并 journald 留痕，挂 _perm_key 过
    `perm_registry.scan_perm_bindings` 与 `test_route_auth_gate.py`；不在路由内另立判定。
    """
    async def checker(ws: WebSocket, token: str | None = Query(None)):
        try:
            payload = verify_jwt(token or "")
            ctx = payload.get("_auth_ctx") or permissions_for_user_id(payload.get("sub", ""))
            if perm not in ctx.perms:
                raise HTTPException(403, f"角色 {ctx.role} 无 {perm} 权限")
            return payload
        except Exception as e:
            _logger.warning("WS auth denied path=%s perm=%s err=%s", ws.url.path, perm, e)
            await ws.close(code=1008, reason="authentication or permission denied")
            raise WebSocketDisconnect(code=1008) from e
    checker._perm_key = perm
    return checker


def require_perm_any(*perms: str, bind_key: str | list[str] | None = None):
    """FastAPI 依赖：角色持有 **任一** 给定键即放行（批 86-B 新建）。

    **为什么需要它**：实盘任务/纸上任务的写端点**共用同一组路径与函数**
    （`/api/live-task` 系列被 6 个前端页面引用，改路径会大面积炸），
    但两者的权限门**必须不同**（paper 任务须 `paper_trade`、live 任务须 `live_control`）。
    而 `require_perm` 是**单键、声明期固定**的——拿不到任务 mode。

    ⇒ 本依赖只做**第一道粗筛**（「够资格进门」），真正按 mode 分档的判定在**函数体内**
    用 `assert_task_perm()` 做（见下）。两道叠加 = 窄的那道说了算。

    `bind_key`：给绑定扫描（`perm_registry.scan_perm_bindings`）看的键。
    可传 str 或 list（本依赖**可以**对应多个键——见 `_perm_key` 说明）。
    """
    def checker(authorization: str = Header(...)):
        token = re.sub(r'^Bearer\s+', '', authorization, flags=re.IGNORECASE)
        payload = verify_jwt(token)
        ctx = payload.get("_auth_ctx") or permissions_for_user_id(payload.get("sub", ""))
        if not any(p in ctx.perms for p in perms):
            raise ApiError(403, "PERM_DENIED",
                           f"角色 {ctx.role} 无 {'/'.join(perms)} 任一权限")
        return payload
    # 批33b：绑定扫描提取点。
    # 批 86-B：**可为 list**——本依赖语义上同时牵涉多个键（如「够资格操作任务」=
    # paper_trade ∪ live_control），只记一个会让 `GET /permissions` 的绑定视图漏报
    # 另一半（管理员看不出这些端点也吃 live_control）。scan 侧已按 str|list 兼容处理。
    checker._perm_key = bind_key if bind_key is not None else (perms[0] if len(perms) == 1 else list(perms))
    return checker


# 批 86-B：任务 mode → 所需写权限键 的映射（唯一真源；改这里即改全站写门档位）。
# paper 任务的写动作须 `paper_trade`；live 任务的写动作须 `live_control`。
# 语义依据：`flow/任务/批86B-命名裁决.md` §7.2——paper 是**非执行面**，故用独立键，
# 且该键给 analyst（「造策略的人可以做前测」），而 live 写门只给 trader/admin。
TASK_MODE_PERM: dict[str, str] = {"paper": "paper_trade", "live": "live_control"}


def assert_task_perm(payload: dict, tid: int, *, action: str = "操作") -> str:
    """按**任务 mode** 二次判定写权限（批 86-B）——`require_perm_any` 之后的第二道门。

    用法（写端点函数体开头）：

        assert_task_perm(payload, tid, action="启动")

    **为什么必须二次判定**：`require_perm_any("paper_trade", "live_control")` 只保证
    「有其中**一个**键」。analyst 有 `paper_trade` ⇒ 能过粗筛 ⇒ 若不再判定，
    analyst 就能**对实盘任务**执行启动/停止/删除——正是治理原则要禁止的越界。
    本函数用任务的 mode 决定**该任务需要哪个键**，缺则 403。

    返回该任务所需的键名（调用方可复用，避免二次查库）。
    """
    from src.data_platform.db import get_conn
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT mode FROM live_task WHERE id=%s", (tid,)).fetchone()
    except Exception as e:
        _logger.error("live_task 读取失败（fail-closed，503 FAIL_CLOSED）: %s", e)
        raise ApiError(503, "FAIL_CLOSED", f"任务状态读取失败：{e}") from e
    if row is None:
        raise ApiError(404, "TASK_NOT_FOUND", f"任务 {tid} 不存在")
    mode = (row[0] or "live")
    need = TASK_MODE_PERM.get(mode)
    if need is None:
        # unknown mode：fail-closed 按最严（live_control）处理，宁拒勿放。
        need = "live_control"
    ctx = payload.get("_auth_ctx") or permissions_for_user_id(payload.get("sub", ""))
    if need not in ctx.perms:
        raise ApiError(403, "PERM_DENIED",
                       f"{action}该任务（mode={mode}）需要 {need} 权限，角色 {ctx.role} 无")
    return need


# ——— JWT ———
def create_jwt(user_id: str, username: str, role: Role) -> str:
    import uuid
    payload = {
        "sub": user_id,
        "username": username,
        "role": role,
        "exp": datetime.utcnow() + timedelta(hours=JWT_TTL_HOURS),
        "iat": datetime.utcnow(),
        "jti": uuid.uuid4().hex,  # 登出黑名单用（logout 置 Valkey jwt:bl:{jti}）
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def verify_jwt(token: str) -> dict:
    """验签后统一经 permissions_for_user_id 解析身份/角色/权限，覆盖 JWT 声明。"""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except jwt.ExpiredSignatureError:
        raise ApiError(401, "ACCOUNT_UNAVAILABLE", "token 过期")
    except jwt.InvalidTokenError:
        raise ApiError(401, "ACCOUNT_UNAVAILABLE", "token 无效")
    # 登出黑名单（A4）：旧 token 无 jti 跳过；Valkey 不可达 fail-closed 401 AUTH_UNAVAILABLE
    jti = payload.get("jti")
    if jti:
        try:
            from src.web_api.redis_pool import redis_client
            if redis_client().exists(f"jwt:bl:{jti}"):
                raise ApiError(401, "ACCOUNT_UNAVAILABLE", "token 已登出")
        except ApiError:
            raise
        except Exception as e:
            _logger.warning("登出黑名单检查失败（Valkey 不可达，fail-closed 拒绝）: %s", e)
            raise ApiError(401, "AUTH_UNAVAILABLE", "认证服务暂不可用，请稍后重试")
    # SD1 + D35 P0-0：唯一身份/角色/权限解析器；users 读失败 401 AUTH_UNAVAILABLE，
    # permission 表读失败 503 FAIL_CLOSED（权限判定不可用）。
    try:
        ctx = permissions_for_user_id(payload.get("sub", ""))
    except ApiErrorBase as e:
        if e.status_code == 401:
            raise ApiError(401, e.code, e.detail) from e
        raise
    payload["username"] = ctx.username   # 覆盖 JWT 声明，杜绝双真源
    payload["db_role"] = ctx.role
    payload["_auth_ctx"] = ctx
    return payload


def revoke_jwt(token: str) -> bool:
    """把 token 的 jti 加入黑名单（TTL=剩余寿命）。登出即失效。"""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except jwt.InvalidTokenError:
        return False
    jti = payload.get("jti")
    if not jti:
        return False  # 旧 token 无 jti（自然过期兜底）
    from datetime import datetime as _dt

    from src.web_api.redis_pool import redis_client
    remaining = payload["exp"] - int(_dt.utcnow().timestamp())
    if remaining > 0:
        try:
            redis_client().set(f"jwt:bl:{jti}", "1", ex=remaining)
        except Exception as e:
            # F-59（2026-09-03）：Valkey 不可达时降级——登出仍成功（客户端丢弃 token），
            # 黑名单未记录则 token 靠自然过期兜底，不阻塞登出流程。
            _logger.warning("登出黑名单写入失败（Valkey 不可达，token 靠自然过期）: %s", e)
            return False
    return True


# ——— 用户管理（PG） ———

def init_users_table():
    """初始化用户表 + 审计表（表已在 migration 0001 创建，保留接口兼容，不再 DDL）。"""
    return


def hash_password(password: str) -> str:
    """bcrypt 哈希（生产级，带 salt）。"""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def validate_password(password: str) -> None:
    """密码复杂度校验：≥8 位，需含字母和数字。不达标抛 ApiError（细分错误码，前端 err.<CODE> 本地化）。

    上限 72 字节：bcrypt 5.x 对 >72 字节抛 ValueError→500（2026-08-20 双盲审计实测复现，P0-9）。
    """
    from .errors import ApiError
    if not password or len(password) < 8:
        raise ApiError(400, "PASSWORD_TOO_SHORT", "密码至少 8 位")
    if len(password.encode()) > 72:
        raise ApiError(400, "PASSWORD_TOO_LONG", "密码至多 72 字节（bcrypt 限制）")
    if not re.search(r"[A-Za-z]", password):
        raise ApiError(400, "PASSWORD_NO_LETTER", "密码需包含字母")
    if not re.search(r"[0-9]", password):
        raise ApiError(400, "PASSWORD_NO_DIGIT", "密码需包含数字")


def guard_user_mutation(target_username: str, current_username: str) -> None:
    """账户变更保护（DELETE / PUT user 共用，单一不变量）：
    不能动自己 —— 管理页不得删/改角色/禁用"自己"那行（防自我锁定）。
    注：「末位 admin 保护」已移除（2026-08-15）：user_mgmt 仅 admin 持有 + 不能动自己
    ⇒ 最后一个 admin 永远不可能被他人变更（他人必是另一个 admin ⇒ 目标不是末位），原规则不可达。
    """  # noqa: D418
    from .errors import ApiError
    if target_username == current_username:
        raise ApiError(400, "SELF_MUTATION_FORBIDDEN", "不能修改或删除当前登录的账户")


def verify_password(password: str, stored: str) -> bool:
    """bcrypt 验证（兼容旧 sha256：非 bcrypt 哈希返回 False 触发重置）。"""
    if not stored:
        return False
    try:
        return bcrypt.checkpw(password.encode(), stored.encode())
    except (ValueError, TypeError):
        return False  # 旧 sha256 哈希无法验证，触发 ensure_default_admin 重置


def create_user(username: str, password: str, role: Role = "viewer") -> int:
    """创建用户（Admin）。"""
    init_users_table()
    with get_conn() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (%s,%s,%s) RETURNING id",
                (username, hash_password(password), role),
            )
            conn.commit()
            return cur.fetchone()[0]
        except psycopg.errors.UniqueViolation:
            conn.rollback()
            raise ValueError(f"用户 {username} 已存在")


def authenticate(account: str, password: str) -> dict | None:
    """验证用户（支持 用户名 或 邮箱 登录：含 @ 按 email 查），返回 {id, username, role} 或 None。
    密码正确但账户被禁 → 抛 ApiError(ACCOUNT_DISABLED)（登录端点区分提示，不再误报密码错误）。
    已注销（deleted_at）视同不存在。"""
    init_users_table()
    field = "email" if "@" in account else "username"
    with get_conn() as conn:
        cur = conn.execute(
            f"SELECT id, username, password_hash, role, enabled FROM users "
            f"WHERE {field}=%s AND deleted_at IS NULL",
            (account,),
        )
        row = cur.fetchone()
    if not row:
        return None
    if not verify_password(password, row[2]):
        return None
    if not row[4]:
        from .errors import ApiError
        raise ApiError(403, "ACCOUNT_DISABLED", "账号已被禁用，请联系管理员")
    return {"id": row[0], "username": row[1], "role": row[3]}


def soft_delete_user(user_id: int) -> None:
    """软删除/注销（批次D，admin 删除与自助注销共用）：
    deleted_at 置时间 + email/昵称脱敏置空 + username 加后缀释放占用 + 头像文件清理由调用方做。"""
    import secrets as _secrets
    with get_conn() as conn:
        cur = conn.execute("SELECT username FROM users WHERE id=%s AND deleted_at IS NULL", (user_id,))
        row = cur.fetchone()
        if not row:
            return
        new_name = f"{row[0]}_deleted_{_secrets.token_hex(3)}"
        conn.execute(
            "UPDATE users SET deleted_at=now(), email=NULL, nickname=NULL, "
            "avatar_url=NULL, username=%s WHERE id=%s", (new_name, user_id))
        conn.commit()


def guard_self_deactivate(user_id: int) -> None:
    """自助注销保护（批次D）：唯一启用的 admin 不可注销自己。
    注：管理页删除路径无此约束（guard_user_mutation 注释——不可达）；自助注销是用户直接对自己
    的终局操作，末位 admin 场景在此路径真实可达，须设防。"""
    from .errors import ApiError
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT role FROM users WHERE id=%s AND deleted_at IS NULL AND enabled=true", (user_id,))
        row = cur.fetchone()
        if row and row[0] == "admin":
            cur2 = conn.execute(
                "SELECT count(*) FROM users WHERE role='admin' AND enabled=true AND deleted_at IS NULL")
            if cur2.fetchone()[0] <= 1:
                raise ApiError(400, "LAST_ADMIN_PROTECTED", "最后一个管理员不可注销自己")


# 2026-08-19 模块归位：audit_log 下沉 data_platform/audit（feishu_bot 曾因此反向 import 顶层）；
# 此 re-export 保本模块旧调用方零改动
from src.data_platform.audit import audit_log  # noqa: F401


def _default_admin_password() -> str:
    """SD1（F-46）：实盘模式下初始/重置密码随机生成（防"恢复备份→admin/admin123 自动复活"）。"""
    try:
        from src.data_platform.settings import is_live_trading_enabled
        if is_live_trading_enabled():
            import secrets as _sec
            pwd = _sec.token_urlsafe(12)
            _logger.critical("生产模式：admin 初始密码已随机生成（仅本次打印，请立即登录修改）: %s", pwd)
            return pwd
    except Exception:  # 失败不阻断（fail-open 降级）  # noqa: S110
        pass
    return "admin123"


def ensure_default_admin():
    """确保有默认 admin 账号（首次启动）+ 旧 sha256 密码重置为 bcrypt。"""
    init_users_table()
    with get_conn() as conn:
        cur = conn.execute("SELECT password_hash FROM users WHERE username='admin'")
        row = cur.fetchone()
        if not row:
            create_user("admin", _default_admin_password(), "admin")
            return True
        # 旧 sha256 密码（非 $2b$ 开头）重置为 bcrypt
        if not row[0].startswith("$2b$"):
            conn.execute("UPDATE users SET password_hash=%s WHERE username='admin'",
                         (hash_password(_default_admin_password()),))
            conn.commit()
            return True
        return False


# ——— 邀请制用户管理（邀请/开通/改密码/找回）———

def create_token(email: str, token_type: str, user_id: int | None = None, hours: int = 72) -> str:
    """生成 token 存 user_tokens（默认 3 天，password_reset 1 小时）。"""
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(hours=hours)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO user_tokens (user_id, email, token, type, expires_at) VALUES (%s,%s,%s,%s,%s)",
            (user_id, email, token, token_type, expires))
        conn.commit()
    return token


def verify_token(token: str, token_type: str) -> dict | None:
    """校验 token（未用过 + 未撤销 + 未过期）。"""
    with get_conn() as conn:
        cur = conn.execute(
            "SELECT id, user_id, email, expires_at, used, revoked FROM user_tokens WHERE token=%s AND type=%s",
            (token, token_type))
        row = cur.fetchone()
    if not row or row[4] or row[5]:  # used / revoked
        return None
    if row[3] < datetime.now(timezone.utc):  # expired（DB 列 timestamptz aware，用 aware UTC 比较）
        return None
    return {"id": row[0], "user_id": row[1], "email": row[2]}


def _mark_token_used(token_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE user_tokens SET used=true WHERE id=%s", (token_id,))
        conn.commit()


def invite_user(email: str) -> str | None:
    """admin 邀请：检查 email 未注册，生成 invite token（3 天）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT id FROM users WHERE email=%s", (email,))
        if cur.fetchone():
            return None  # 已注册
    return create_token(email, "invite", hours=72)


def register_user(token: str, username: str, password: str, nickname: str = "") -> dict | None:
    """自助开通：凭 invite token 建用户（默认 Viewer）。批11：nickname 选填；email_verified 列已删（裁定③）。"""
    t = verify_token(token, "invite")
    if not t:
        return None
    try:
        uid = create_user(username, password, "viewer")
    except ValueError:
        return None  # 用户名已存在
    with get_conn() as conn:
        conn.execute("UPDATE users SET email=%s, nickname=LEFT(COALESCE(NULLIF(%s,''), nickname), 20) WHERE id=%s",
                     (t["email"], nickname, uid))   # 昵称 20 上限对齐 profile_update（盲审 P2-4）
        conn.commit()
    _mark_token_used(t["id"])
    return {"id": uid, "username": username, "email": t["email"]}


def forgot_password(email: str) -> str | None:
    """找回密码：检查 email 存在，生成 reset token（1 小时）。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT id FROM users WHERE email=%s", (email,))
        row = cur.fetchone()
    if not row:
        return None
    return create_token(email, "password_reset", user_id=row[0], hours=1)


def reset_password(token: str, new_password: str) -> bool:
    """凭 reset token 重置密码。"""
    t = verify_token(token, "password_reset")
    if not t:
        return False
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=%s WHERE email=%s",
                     (hash_password(new_password), t["email"]))
        conn.commit()
    _mark_token_used(t["id"])
    return True


def change_password(user_id: int, old_password: str, new_password: str) -> bool:
    """改密码：需旧密码验证。"""
    with get_conn() as conn:
        cur = conn.execute("SELECT password_hash FROM users WHERE id=%s", (user_id,))
        row = cur.fetchone()
        if not row or row[0] is None:
            raise HTTPException(400, "用户密码未设置")
        if not verify_password(old_password, row[0]):
            return False
        conn.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                     (hash_password(new_password), user_id))
        conn.commit()
    return True
