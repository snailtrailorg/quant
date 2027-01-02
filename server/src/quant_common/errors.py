"""层0 纯异常、UDS 错误信封与唯一错误响应构造（D35 P0-0 / P0-2）。

零 FastAPI / 业务依赖：ApiErrorBase 为纯 Exception；层4 ApiError 继承它并兼作 HTTPException。
唯一文本字段 = detail；api_error_response 为全站唯一错误响应体构造。
UDS 错误信封唯一序列化/重建原语：四谓词严格互斥，严格模式原码透传不降级；
reason 字面量真源归层1 M04，由组合根按用途注入 PEER_DENIED_REASON 符号。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TypedDict

_logger = logging.getLogger("quant_common.errors")

# 类③低信任 M17 peer 拒放信封专用不透明符号常量：
# 字面量真源归 M04，由组合根注入本符号；M01 不定义字面量、不导入 M04。
PEER_DENIED_REASON: str = ""

# 低信任域共用线字面量与环境变量名符号载体（M17 AST 白名单仅许 M01/M07 + stdlib）。
# 类③ reason 字面量真源归 M04，由可信组合根按 M04 静态注入 M17 systemd 环境。
PEER_DENIED_ENV_VAR: str = "QUANT_AGENT_PEER_DENIED_REASON"

# MCP JSON-RPC 2.0 工具面线方法名（M16 服务端与 M17 透传端口共读）
RPC_TOOLS_LIST: str = "tools/list"
RPC_TOOLS_CALL: str = "tools/call"

# M13 模型面 UDS 线方法常量
MODEL_RPC_CHAT: str = "proxy_chat"
MODEL_RPC_CHAT_STREAM: str = "proxy_chat_stream"
MODEL_RPC_RELOAD_CONFIG: str = "proxy_reload_config"
MODEL_RPC_TEST_MODEL: str = "proxy_test_model"

# 裸 reason 入参的补齐描述：固定纯 stdlib 文本，不含 reason / 错误码字面量。
_BARE_REASON_DETAIL = "UDS request denied by kernel peer gate"


class ApiErrorBase(Exception):
    """层0 纯业务异常：供层1/层2 抛出，层4 统一转 HTTP 响应。"""

    def __init__(self, status_code: int, code: str, message: str,
                 extra: dict | None = None, params: dict | None = None):
        Exception.__init__(self, message)  # 显式调用，禁 super()（子类 MRO 含 HTTPException）
        self.status_code = status_code
        self.code = code
        self.detail = message
        self.extra = extra
        self.params = params


@dataclass(frozen=True)
class UdsFailure:
    """普通拒绝值对象：恒不携带 status_code / code。reason 字面量取 M04。"""
    reason: str
    detail: str


class OrchestrationTurn(TypedDict):
    """低信任域与可信入口共读的纯 stdlib 形状声明（不含 M00 导入）。"""
    turn_id: str
    action: str
    rpc_method: str
    payload: dict
    credential: str | None
    digest: str | None


def api_error_response(exc: ApiErrorBase) -> dict:
    """唯一错误响应构造：只读 exc.detail，同时兼容 ApiErrorBase 与 ApiError。"""
    content = {"detail": exc.detail, "code": exc.code}
    if getattr(exc, "extra", None):
        content.update(exc.extra)
    if getattr(exc, "params", None):
        content["params"] = exc.params   # params 为保留键（extra 之后写）
    return content


def _fail_closed(message: str) -> ApiErrorBase:
    _logger.error("UDS 错误信封 fail-closed: %s", message)
    return ApiErrorBase(503, "FAIL_CLOSED", message)


def uds_error_envelope(exc_or_reason: ApiErrorBase | UdsFailure | str) -> dict:
    """构造纯 stdlib JSON 可序列化错误信封；禁 extra/params、禁混装。

    - ApiErrorBase → {status_code, code, detail}（严格模式原码直编，不降级）
    - UdsFailure   → {reason, detail}
    - bare str     → {reason, detail=固定纯 stdlib 描述}（M17 注入 PEER_DENIED_REASON 专用）
    """
    if isinstance(exc_or_reason, ApiErrorBase):
        if (not isinstance(exc_or_reason.status_code, int)
                or isinstance(exc_or_reason.status_code, bool)
                or not isinstance(exc_or_reason.code, str) or not exc_or_reason.code
                or not isinstance(exc_or_reason.detail, str) or not exc_or_reason.detail):
            raise _fail_closed("ApiErrorBase 信封字段非法")
        return {
            "status_code": int(exc_or_reason.status_code),
            "code": str(exc_or_reason.code),
            "detail": str(exc_or_reason.detail),
        }
    if isinstance(exc_or_reason, UdsFailure):
        if (not isinstance(exc_or_reason.reason, str) or not exc_or_reason.reason
                or not isinstance(exc_or_reason.detail, str) or not exc_or_reason.detail):
            raise _fail_closed("UdsFailure 信封字段非法")
        return {"reason": str(exc_or_reason.reason), "detail": str(exc_or_reason.detail)}
    if isinstance(exc_or_reason, str) and exc_or_reason:
        return {"reason": str(exc_or_reason), "detail": _BARE_REASON_DETAIL}
    raise _fail_closed("uds_error_envelope 入参非法")


def rebuild_from_uds_error(data: dict) -> UdsFailure | ApiErrorBase:
    """在可信域 UDS 解码边界重建；四谓词互斥，其余组合一律 fail-closed。

    判别式（按 (status_code, code, reason, detail) 存在性）：
      ① status_code ∧ code ∧ ¬reason ∧ detail → ApiErrorBase（原 status_code/code/detail）
      ② (status_code ⊕ code) ∨ (¬status_code ∧ ¬code ∧ ¬reason) → fail-closed
      ③ ¬status_code ∧ ¬code ∧ reason ∧ detail → UdsFailure
      ④ 其余（含 reason ∧ ¬detail 与 status_code ∧ code ∧ reason）→ fail-closed
    """
    if not isinstance(data, dict):
        raise _fail_closed("UDS 错误信封非 dict")
    if set(data) - {"status_code", "code", "reason", "detail"}:
        raise _fail_closed("UDS 错误信封含非法键")
    has_sc = data.get("status_code") is not None
    has_code = data.get("code") is not None
    has_reason = data.get("reason") is not None
    detail = data.get("detail")
    has_detail = isinstance(detail, str) and bool(detail)
    sc = data.get("status_code")
    code = data.get("code")
    reason = data.get("reason")

    if has_sc and has_code and not has_reason and has_detail:
        if (not isinstance(sc, int) or isinstance(sc, bool)
                or not isinstance(code, str) or not code):
            raise _fail_closed("严格模式信封字段类型非法")
        return ApiErrorBase(int(sc), str(code), str(detail))
    if (bool(has_sc) ^ bool(has_code)) or (not has_sc and not has_code and not has_reason):
        raise _fail_closed("UDS 错误信封半截字段")
    if not has_sc and not has_code and has_reason and has_detail:
        if not isinstance(reason, str) or not reason:
            raise _fail_closed("UdsFailure reason 类型非法")
        return UdsFailure(str(reason), str(detail))
    raise _fail_closed("UDS 错误信封字段混装或缺 detail")
