"""M17 低信任单步编排器（D35 P0-4，层2 低信任独立单元）。

AST 白名单：仅 M01 `quant_common.errors`、M07 `peer_auth` 与 Python 标准库。
只做单步流程门（{forward}）与不透明值透传；不验签、不判权、不解析令牌内容、
不签发或兑换凭证；peer 拒放仅引用 M01 `PEER_DENIED_REASON` 符号。
"""
from __future__ import annotations

import glob
import grp
import json
import logging
import os
import socket
from typing import Any, Callable

from src.quant_common import errors
from src.agent_platform import peer_auth

_logger = logging.getLogger("agent_platform.orchestrator")

# P0-4 最小单步状态集：仅 forward，不触发任何审批动作
_ALLOWED_ACTIONS = frozenset({"forward"})
_DROPIN_GLOB = "/etc/systemd/system/quant-agent-orchestrator.service.d/*.conf"
_MAX_LINE = 1 << 20


def bootstrap_from_env() -> str:
    """启动期唯一装配类③ reason：读 systemd 注入的环境变量并写入 M01 符号；缺/空 fail-fast。"""
    env_var = errors.PEER_DENIED_ENV_VAR
    value = os.environ.get(env_var, "")
    if not isinstance(value, str) or not value:
        _logger.error("M17 fail-fast: 缺 %s 环境变量注入", env_var)
        raise RuntimeError(f"M17 缺 {env_var} 注入")
    errors.PEER_DENIED_REASON = value
    if glob.glob(_DROPIN_GLOB):
        _logger.error("M17 fail-fast: 检测到 drop-in 覆盖 %s", _DROPIN_GLOB)
        raise RuntimeError("M17 drop-in 禁止")
    return value


def run(turn: errors.OrchestrationTurn, ports: dict[str, Callable[[dict], dict]], *, peer: Any) -> dict:
    """单步门与透传：仅允许 {forward}，其余一律以 M01 拒放信封 fail-closed 返回。"""
    if not isinstance(turn, dict) or not isinstance(ports, dict) or peer is None:
        return errors.uds_error_envelope(errors.PEER_DENIED_REASON)
    action = turn.get("action")
    if action not in _ALLOWED_ACTIONS:
        _logger.warning("M17 单步门拒放 action=%r", action)
        return errors.uds_error_envelope(errors.PEER_DENIED_REASON)
    rpc_method = turn.get("rpc_method")
    if not isinstance(rpc_method, str) or rpc_method not in ports:
        _logger.warning("M17 单步门拒放未知下游方法 rpc_method=%r", rpc_method)
        return errors.uds_error_envelope(errors.PEER_DENIED_REASON)
    return ports[rpc_method](turn.get("payload"))


def _read_line(conn_fd: int) -> dict:
    data = b""
    with socket.socket(fileno=os.dup(conn_fd)) as conn:
        while b"\n" not in data and len(data) <= _MAX_LINE:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
    line = data.split(b"\n", 1)[0]
    try:
        body = json.loads(line.decode("utf-8")) if line else {}
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _write_line(conn_fd: int, body: dict) -> None:
    with socket.socket(fileno=os.dup(conn_fd)) as conn:
        conn.sendall(json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")


def _build_turn(body: dict) -> errors.OrchestrationTurn:
    """从 UDS 请求体构造纯 stdlib `OrchestrationTurn`；缺字段一律 fail-closed。"""
    return errors.OrchestrationTurn(
        turn_id=str(body.get("turn_id") or ""),
        action=str(body.get("action") or ""),
        rpc_method=str(body.get("rpc_method") or ""),
        payload=body.get("params") if isinstance(body.get("params"), dict) else {},
        credential=body.get("credential") if isinstance(body.get("credential"), str) else None,
        digest=body.get("digest") if isinstance(body.get("digest"), str) else None,
    )


def dispatch(peer: Any, body: dict, ports: dict[str, Callable[[dict], dict]],
             *, target: str, method: str) -> dict:
    """类③ accept 门：直接调 M07 bind_peer 产出的 peer 做白名单判定，再进单步门。"""
    if not peer_auth.authorize_peer(peer, target, method):
        return errors.uds_error_envelope(errors.PEER_DENIED_REASON)
    turn = _build_turn(body)
    # 将服务端已解析的方法与不透明凭证/摘要随 payload 透传给端口；M17 不解析令牌内容
    payload = dict(turn["payload"])
    for key in ("rpc_method", "credential", "digest"):
        if turn.get(key) is not None:
            payload[key] = turn[key]
    return run({**turn, "payload": payload}, ports, peer=peer)


def main(ports: dict[str, Callable[[dict], dict]], *, sock_path: str | None = None) -> None:
    """M17 独立单元入口：env 装配 + 自绑 quant-agent:quant-agent 0660 socket + 监听。"""
    bootstrap_from_env()
    path = sock_path or peer_auth.SOCKET_PATHS["orchestrator"]
    gid = grp.getgrnam("quant-agent").gr_gid
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if os.path.exists(path):
            os.unlink(path)
        srv.bind(path)
        os.chown(path, -1, gid)
        os.chmod(path, 0o660)
        srv.listen(16)
    except Exception as e:
        _logger.error("M17 自绑 UDS 失败: %s", e)
        raise RuntimeError("M17 自绑 UDS 失败") from e
    fd = srv.detach()
    srv.close()
    serve_uds(fd, target=os.path.basename(path), method="POST", ports=ports)


def serve_uds(sock_fd: int, *, target: str, method: str,
              ports: dict[str, Callable[[dict], dict]]) -> None:
    """M17 自绑 socket 监听：accept 侧直接调用 M07.bind_peer，不经 M08。"""
    try:
        srv = socket.socket(fileno=os.dup(sock_fd))
    except Exception as e:
        _logger.error("M17 accept 启动失败: %s", e)
        raise RuntimeError("M17 accept 启动失败") from e
    try:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError as e:
                _logger.error("M17 accept 失败: %s", e)
                raise RuntimeError("M17 accept 失败") from e
            try:
                # 唯一 peer 绑定点：M07.bind_peer（低信任 AST 白名单内）
                peer = peer_auth.bind_peer(conn.fileno())
                body = _read_line(conn.fileno())
                resp = dispatch(peer, body, ports, target=target, method=method)
                _write_line(conn.fileno(), resp)
            except Exception:
                _logger.exception("M17 单连接处理失败，fail-closed 关闭")
                try:
                    _write_line(conn.fileno(), errors.uds_error_envelope(
                        errors.ApiErrorBase(503, "FAIL_CLOSED", "M17 服务不可用")))
                except Exception:
                    pass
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
