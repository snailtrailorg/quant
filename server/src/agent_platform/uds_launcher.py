"""M08 可信域 UDS 启动原语（D35 P0-1）。

stdlib 自绑 UDS（显式 chown/chmod，避开 uvicorn --uds 强制 0666）、fd 继承交接
（--fd，禁 --uds）与 accept 侧统一 peer 绑定 wrapper。三函数失败抛 M01 异常并留痕。
"""
from __future__ import annotations

import grp
import json
import logging
import os
import socket
import sys
from typing import Callable

from src.quant_common import errors
from src.quant_common.errors import ApiErrorBase
from src.agent_platform import peer_auth

_logger = logging.getLogger("agent_platform.uds_launcher")


def bind_uds(path: str, group: str, mode: int = 0o660) -> int:
    """在 path 绑定 UDS，属组设为 group、权限设为 mode，listen 并返回 fd。

    必须由可信域 launcher 进程（User=quant + Group=quant-agent）调用。
    """
    try:
        gid = grp.getgrnam(group).gr_gid
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if os.path.exists(path):
                os.unlink(path)
            srv.bind(path)
            os.chown(path, -1, gid)
            os.chmod(path, mode)
            srv.listen(16)
        except Exception:
            srv.close()
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        return srv.detach()
    except Exception as e:
        _logger.error("bind_uds failed: path=%s group=%s err=%s", path, group, e)
        raise ApiErrorBase(500, "UDS_BIND_FAILED", f"UDS 绑定失败: {path}") from e


def handoff_fd(fd: int, argv: list[str]) -> None:
    """以继承方式把已绑定 socket fd 交给子进程：清 CLOEXEC，argv 必含 --fd <fd> 且禁 --uds。"""
    try:
        if not isinstance(fd, int) or fd < 0:
            raise ValueError(f"fd 非法: {fd!r}")
        args = list(argv)
        if not args or not args[0]:
            raise ValueError("argv 为空")
        if any(a == "--uds" or a.startswith("--uds=") for a in args):
            raise ValueError("禁 --uds / --uds=（会强制 0666）")
        fd_pos = [i for i, a in enumerate(args) if a == "--fd"]
        if len(fd_pos) != 1:
            raise ValueError("--fd 必须且只能出现一次")
        idx = fd_pos[0]
        if idx + 1 >= len(args) or args[idx + 1] != str(fd):
            raise ValueError("--fd 参数与交接 fd 不一致")
        os.set_inheritable(fd, True)
        os.execv(args[0], args)
    except ApiErrorBase:
        raise
    except Exception as e:
        _logger.error("handoff_fd failed: fd=%s err=%s", fd, e)
        raise ApiErrorBase(500, "UDS_HANDOFF_FAILED", "UDS fd 交接失败") from e


def uds_json_call(path: str, body: dict, *, timeout: float = 5.0) -> dict:
    """可信域 UDS 客户端单行 JSON 调用（纯 stdlib JSON 载荷，禁传 dataclass/set/UserAuthContext）。"""
    if not isinstance(path, str) or not path or not isinstance(body, dict):
        raise ApiErrorBase(503, "FAIL_CLOSED", "UDS 调用入参非法")
    try:
        payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(path)
            conn.sendall(payload)
            chunks = []
            total = 0
            while True:
                part = conn.recv(65536)
                if not part:
                    break
                chunks.append(part)
                total += len(part)
                if b"\n" in part or total > (1 << 20):
                    break
        resp = json.loads(b"".join(chunks).split(b"\n", 1)[0].decode("utf-8"))
        if not isinstance(resp, dict):
            raise ValueError("UDS 响应非 dict")
        return resp
    except ApiErrorBase:
        raise
    except Exception as e:
        _logger.error("UDS 调用不可用（fail-closed）: path=%s err=%s", path, e)
        raise ApiErrorBase(503, "FAIL_CLOSED", "UDS 服务不可用") from e


def uds_read_line(conn_fd: int, *, max_bytes: int = 1 << 20) -> dict:
    """UDS 服务端单行 JSON 读取并解析；非法/超限抛 M01 503 FAIL_CLOSED。"""
    data = b""
    with socket.socket(fileno=os.dup(conn_fd)) as conn:
        while b"\n" not in data and len(data) <= max_bytes:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
    line = data.split(b"\n", 1)[0]
    try:
        body = json.loads(line.decode("utf-8")) if line else {}
    except Exception as e:
        raise ApiErrorBase(503, "FAIL_CLOSED", "UDS 请求体非法") from e
    if not isinstance(body, dict):
        raise ApiErrorBase(503, "FAIL_CLOSED", "UDS 请求体非 dict")
    return body


def uds_write_line(conn_fd: int, body: dict) -> None:
    """UDS 服务端单行 JSON 响应写出。"""
    with socket.socket(fileno=os.dup(conn_fd)) as conn:
        conn.sendall(json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")


# === M17 纯 stdlib UDS 端口（唯一线协议声明；系统 python3.12 可直载，零业务依赖） ===

_MODEL_OPS = frozenset({
    errors.MODEL_RPC_CHAT, errors.MODEL_RPC_CHAT_STREAM,
    errors.MODEL_RPC_RELOAD_CONFIG, errors.MODEL_RPC_TEST_MODEL,
})
_TOOL_OPS = frozenset({errors.RPC_TOOLS_LIST, errors.RPC_TOOLS_CALL})


def _error_envelope(status: int, data: dict) -> dict:
    """把下游 HTTP/JSON 或 MCP SDK HTTP200 JSON-RPC 错误投影为 M01 UDS 错误信封。"""
    if isinstance(data, dict) and "status_code" in data and "code" in data and "detail" in data:
        return data
    rpc_err = data.get("error") if isinstance(data, dict) else None
    if isinstance(rpc_err, dict):
        # MCP SDK 拒绝走 HTTP200 + JSON-RPC error，不得当 result 透传
        detail = str(rpc_err.get("message") or rpc_err.get("data") or "工具面 JSON-RPC 拒绝")
        return errors.uds_error_envelope(errors.ApiErrorBase(403, "TOOL_DENIED", detail))
    result = data.get("result") if isinstance(data, dict) else None
    if isinstance(result, dict) and result.get("isError") is True:
        # MCP SDK call_tool 拒绝吞异常转 HTTP200 result.isError=true，不得当工具结果放行
        content = result.get("content")
        text = (str(content[0].get("text", "")) if isinstance(content, list) and content
                and isinstance(content[0], dict) else "工具面拒绝")
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("code"):
                text = str(parsed.get("detail") or text)
        except (TypeError, ValueError):
            pass
        return errors.uds_error_envelope(errors.ApiErrorBase(403, "TOOL_DENIED", text))
    code = str(data.get("code") or "FAIL_CLOSED")
    detail = str(data.get("detail") or "下游服务拒绝")
    return errors.uds_error_envelope(errors.ApiErrorBase(status, code, detail))


class UdsModelPort:
    """注入 M17 的 M13 模型面端口（仅不透明凭证与 stdlib JSON 报文）。"""

    def __init__(self, path: str = peer_auth.SOCKET_PATHS["llm_proxy"], *, timeout: float = 35.0):
        self.path = path
        self.timeout = timeout

    def __call__(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("rpc_method") not in _MODEL_OPS:
            raise errors.ApiErrorBase(403, "TOOL_DENIED", "模型面方法非法")
        resp = uds_json_call(self.path, {
            "op": payload["rpc_method"],
            "credential": payload.get("credential", ""),
            "params": payload.get("params") or {},
        }, timeout=self.timeout)
        if resp.get("ok") is True:
            return resp.get("result") or {}
        decoded = errors.rebuild_from_uds_error(resp)
        if isinstance(decoded, errors.ApiErrorBase):
            return errors.uds_error_envelope(decoded)
        return resp


class UdsToolPort:
    """注入 M17 的 M16 工具面端口（HTTP/1.1 + MCP Streamable-HTTP JSON-RPC 2.0 over UDS）。"""

    def __init__(self, path: str = peer_auth.SOCKET_PATHS["mcp_gateway"], *, timeout: float = 5.0):
        self.path = path
        self.timeout = timeout

    def __call__(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("rpc_method") not in _TOOL_OPS:
            raise errors.ApiErrorBase(403, "TOOL_DENIED", "工具面方法非法")
        rpc_body = {
            "jsonrpc": "2.0", "id": 1, "method": payload["rpc_method"],
            "params": payload.get("params") or {},
        }
        raw = json.dumps(rpc_body, ensure_ascii=False).encode("utf-8")
        head = (f"POST /mcp HTTP/1.1\r\nHost: localhost:8001\r\nContent-Type: application/json\r\n"
                f"Accept: application/json, text/event-stream\r\n"
                f"Content-Length: {len(raw)}\r\n"
                f"X-Quant-Credential: {payload.get('credential', '')}\r\n"
                f"X-Quant-Tools-Digest: {payload.get('digest', '')}\r\nConnection: close\r\n\r\n").encode("latin-1")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(self.timeout)
                conn.connect(self.path)
                conn.sendall(head + raw)
                chunks = []
                while True:
                    part = conn.recv(65536)
                    if not part:
                        break
                    chunks.append(part)
            response = b"".join(chunks)
            status_line, _, resp_body = response.partition(b"\r\n\r\n")
            status = int(status_line.split(b" ")[1])
            data = json.loads(resp_body.split(b"\n", 1)[0].decode("utf-8")) if resp_body.strip() else {}
            sdk_denied = (isinstance(data.get("result"), dict)
                          and data["result"].get("isError") is True)
            if status >= 400 or "reason" in data or isinstance(data.get("error"), dict) or sdk_denied:
                return _error_envelope(status, data)
            return data.get("result", data)
        except errors.ApiErrorBase:
            raise
        except Exception as e:
            _logger.error("M16 UdsToolPort fail-closed: %s", e)
            raise errors.ApiErrorBase(503, "FAIL_CLOSED", "工具面服务不可用") from e


def accept_with_peer(sock_fd: int, handler: Callable[[peer_auth.PeerContext, int], None]) -> None:
    """accept 侧统一 wrapper：单次转调 M07 bind_peer，不另产 PeerContext；handler 由调用方注入。

    单连接处理失败记录留痕后继续循环；监听 socket 失效/关闭时退出。
    """
    try:
        srv = socket.socket(fileno=os.dup(sock_fd))
    except Exception as e:
        _logger.error("accept_with_peer start failed: fd=%s err=%s", sock_fd, e)
        raise ApiErrorBase(500, "UDS_ACCEPT_FAILED", "UDS accept 启动失败") from e
    try:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError as e:
                _logger.error("accept_with_peer accept failed: %s", e)
                raise ApiErrorBase(500, "UDS_ACCEPT_FAILED", "UDS accept 失败") from e
            try:
                peer = peer_auth.bind_peer(conn.fileno())
                handler(peer, conn.fileno())
            except Exception:
                _logger.exception("peer connection handler failed")
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
    finally:
        try:
            srv.close()
        except OSError:
            pass


# === P0-4 可信 launcher 四实例组合根 ===

SERVICES: dict[str, tuple[str, str]] = {
    "token_broker": ("token_broker", peer_auth.SOCKET_NAMES["token_broker"]),
    "session": ("session_service", peer_auth.SOCKET_NAMES["session"]),
    "llm_proxy": ("llm_proxy", peer_auth.SOCKET_NAMES["llm_proxy"]),
    "mcp_gateway": ("mcp_gateway", peer_auth.SOCKET_NAMES["mcp_gateway"]),
}


def main(service: str, root: str = "/data/websites/snailtrail.cc/quant") -> None:
    """可信 launcher 入口：systemd `%i` → M07 规范键绑 UDS，经 `--fd` exec 进可信组合根。"""
    key = service.replace("-", "_")
    if key not in SERVICES or key not in peer_auth.SOCKET_PATHS:
        raise ApiErrorBase(500, "UDS_BIND_FAILED", f"未知 launcher 实例: {service}")
    _mod, target = SERVICES[key]
    fd = bind_uds(peer_auth.SOCKET_PATHS[key], "quant-agent", 0o660)
    argv = [
        f"{root}/bin/run-current",
        f"{root}/server/scripts/agent_service_entry.py",
        service, "--fd", str(fd), "--target", target, "--method", "POST",
    ]
    handoff_fd(fd, argv)


def main_from_argv(serve_fn: Callable) -> None:
    """--fd 交接后的服务端入口：解析 fd/target/method 并进入 accept 循环。"""
    args = sys.argv[1:]
    def _get(flag: str) -> str:
        i = args.index(flag)
        return args[i + 1]
    fd = int(_get("--fd"))
    serve_fn(fd, target=_get("--target"), method=_get("--method"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "")
