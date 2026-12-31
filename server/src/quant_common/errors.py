"""层0 纯异常与唯一错误响应构造（D35 P0-0）。

零 FastAPI / 业务依赖：ApiErrorBase 为纯 Exception；层4 ApiError 继承它并兼作 HTTPException。
唯一文本字段 = detail；api_error_response 为全站唯一错误响应体构造。
"""
from __future__ import annotations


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


def api_error_response(exc: ApiErrorBase) -> dict:
    """唯一错误响应构造：只读 exc.detail，同时兼容 ApiErrorBase 与 ApiError。"""
    content = {"detail": exc.detail, "code": exc.code}
    if getattr(exc, "extra", None):
        content.update(exc.extra)
    if getattr(exc, "params", None):
        content["params"] = exc.params   # params 为保留键（extra 之后写）
    return content
