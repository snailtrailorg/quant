"""M08 可信域 UDS 启动原语（D35 P0-1）。

stdlib 自绑 UDS（显式 chown/chmod，避开 uvicorn --uds 强制 0666）、fd 继承交接
（--fd，禁 --uds）与 accept 侧统一 peer 绑定 wrapper。三函数失败抛 M01 异常并留痕。
"""
from __future__ import annotations

import grp
import logging
import os
import socket
from typing import Callable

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
