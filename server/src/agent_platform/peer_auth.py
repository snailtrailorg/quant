"""M07 低信任 peer 认证原语（D35 P0-1）。

纯 stdlib + ctypes（允许导入层0 M01，不依赖任何业务/数据层模块；禁 M00/M04 等）。
- peer_pid_from_fd：SO_PEERCRED 唯一读取入口（服务端 accept 后调用）
- bind_peer：不透明 PeerContext 唯一产出
- resolve_peer_unit：动态探测 libsystemd 族共享库 sd_pid_get_unit；失败返回 ""
- authorize_peer / allowed_targets_for_peer：静态白名单行判定；零命中 False + stdlib 留痕
- normalize_target_triple：(target, method, rpc_method) ↔ (aud, target_endpoint, rpc_method)
  唯一同源规范化
"""
from __future__ import annotations

import ctypes
import logging
import os
import socket
import struct
from dataclasses import dataclass

_logger = logging.getLogger("agent_platform.peer_auth")

# 候选库列表唯一常量：禁止在其他模块或验收脚本中复制路径列表
LIB_CANDIDATES: tuple[str, ...] = (
    "libsystemd.so.0",
    "libsystemd.so",
    "libsystemd-shared-239.so",
)
LIB_SEARCH_DIRS: tuple[str, ...] = (
    "",
    "/usr/lib/systemd",
    "/usr/lib64/systemd",
    "/usr/lib",
    "/usr/lib64",
    "/lib",
    "/lib64",
)


@dataclass(frozen=True)
class PeerContext:
    peer_pid: int
    peer_unit: str


@dataclass(frozen=True)
class PeerWhitelistRow:
    peer_unit: str
    target: str
    method: str
    rpc_method: str | None = None
    allowed_targets: tuple[tuple[str, str, str | None], ...] = ()


# socket 路径 ↔ launcher 实例 ↔ 白名单 target 唯一声明（P0-4）
SOCKET_PATHS: dict[str, str] = {
    "token_broker": "/run/quant/agent-token-broker.sock",
    "session": "/run/quant/agent-session.sock",
    "llm_proxy": "/run/quant/agent-llm-proxy.sock",
    "mcp_gateway": "/run/quant/agent-mcp-gateway.sock",
    "orchestrator": "/run/quant/agent-orchestrator.sock",
}

# M07 白名单 target 文件名唯一派生自 SOCKET_PATHS（避免第二份 socket 名字符串）
SOCKET_NAMES: dict[str, str] = {k: os.path.basename(v) for k, v in SOCKET_PATHS.items()}

# systemd 单元名唯一声明（与 deploy/inventory/group_vars/* deploy_waves.agent_infra 等值）
UNIT_NAMES: dict[str, str] = {
    "token_broker": "quant-agent-launcher@token-broker.service",
    "session": "quant-agent-launcher@session.service",
    "llm_proxy": "quant-agent-launcher@llm-proxy.service",
    "mcp_gateway": "quant-agent-launcher@mcp-gateway.service",
    "orchestrator": "quant-agent-orchestrator.service",
    "web_api": "quant-web-api@quant.service",
}

# 生产可签发目标三元组集合（M09 exchange_for_handle allowed_targets 与 mint_credential 交集同源）
# 生产可签发目标三元组：凭证一目标一请求，经 M17 透传的最终下游 socket（M17 自身仅类③ peer 门）
_PROD_TARGETS: tuple[tuple[str, str, str | None], ...] = (
        (SOCKET_NAMES["session"], "POST", "open_session"),
        (SOCKET_NAMES["session"], "POST", "continue_session"),
        (SOCKET_NAMES["session"], "POST", "sanitize_context"),
    (SOCKET_NAMES["llm_proxy"], "POST", "proxy_chat"),
    (SOCKET_NAMES["llm_proxy"], "POST", "proxy_chat_stream"),
    (SOCKET_NAMES["llm_proxy"], "POST", "proxy_reload_config"),
    (SOCKET_NAMES["llm_proxy"], "POST", "proxy_test_model"),
    (SOCKET_NAMES["mcp_gateway"], "POST", "tools/list"),
    (SOCKET_NAMES["mcp_gateway"], "POST", "tools/call"),
)

_WEB = UNIT_NAMES["web_api"]
_ORCH = UNIT_NAMES["orchestrator"]
_BROKER = UNIT_NAMES["token_broker"]
_SESSION = UNIT_NAMES["session"]
_LLM = UNIT_NAMES["llm_proxy"]
_MCP = UNIT_NAMES["mcp_gateway"]

# 白名单按真实调用对象落地批次增行；P0-2 三条探针行保留为验收专用受控例外
# （allowed_targets 仅 agent-p02-target.sock，不含生产 socket 与生产方法；探针单元仅 root 经
#  deploy/tests/d35_p0_2_acceptance.sh 创建，peer_unit ∉ UNIT_TABLE ∪ deploy_waves）。
WHITELIST: tuple[PeerWhitelistRow, ...] = (
    # — 验收专用行（P0-2，不对应生产单元）—
    PeerWhitelistRow(
        "quant-p02-token-client.service", "agent-token-broker.sock", "POST", None,
        (("agent-p02-target.sock", "POST", None),),
    ),
    PeerWhitelistRow(
        "quant-p02-entry-server.service", "agent-token-broker.sock", "POST", None,
        (),
    ),
    PeerWhitelistRow(
        "quant-p02-entry-client.service", "agent-p02-target.sock", "POST", None,
        (),
    ),
    # — P0-4 类① 凭证签发编排（M27 于 Web 入口进程；POST 行 rpc_method=None，
    #    仅 JSON-RPC 目标方法入 rpc_method 行选择，见 §2「凭证 claim 绝不入行选择」）—
    PeerWhitelistRow(_WEB, SOCKET_NAMES["token_broker"], "POST", None, _PROD_TARGETS),
    PeerWhitelistRow(_WEB, SOCKET_NAMES["mcp_gateway"], "POST", None, _PROD_TARGETS),
    # — P0-4 类② 凭证消费（M25 于各目标服务同进程调 UDS verify_credential；行选择键=M25 单元/M09/POST）—
    PeerWhitelistRow(_SESSION, SOCKET_NAMES["token_broker"], "POST", None, ()),
    PeerWhitelistRow(_LLM, SOCKET_NAMES["token_broker"], "POST", None, ()),
    PeerWhitelistRow(_MCP, SOCKET_NAMES["token_broker"], "POST", None, ()),
    # — P0-4 Web → M12 会话（类②，服务端解析 op 入行选择）与 → M17 类③ 编排器（service POST 行，rpc=None）—
    PeerWhitelistRow(_WEB, SOCKET_NAMES["session"], "POST", "open_session", ()),
    PeerWhitelistRow(_WEB, SOCKET_NAMES["session"], "POST", "continue_session", ()),
    PeerWhitelistRow(_WEB, SOCKET_NAMES["session"], "POST", "sanitize_context", ()),
    PeerWhitelistRow(_WEB, SOCKET_NAMES["orchestrator"], "POST", None, ()),
    # — P0-4 Web → M13 模型配置重载/连通性探测（类②直连；op 入行选择）—
    PeerWhitelistRow(_WEB, SOCKET_NAMES["llm_proxy"], "POST", "proxy_reload_config", ()),
    PeerWhitelistRow(_WEB, SOCKET_NAMES["llm_proxy"], "POST", "proxy_test_model", ()),
    # — P0-4 低信任 M17 → M13 模型面 / M16 工具面（类②，服务端解析方法入行选择）—
    PeerWhitelistRow(_ORCH, SOCKET_NAMES["llm_proxy"], "POST", "proxy_chat", ()),
    PeerWhitelistRow(_ORCH, SOCKET_NAMES["llm_proxy"], "POST", "proxy_chat_stream", ()),
    PeerWhitelistRow(_ORCH, SOCKET_NAMES["mcp_gateway"], "POST", "tools/list", ()),
    PeerWhitelistRow(_ORCH, SOCKET_NAMES["mcp_gateway"], "POST", "tools/call", ()),
)

_LIB_CACHE = None
_LIB_TRIED = False


def _load_sd_pid_get_unit():
    """运行时探测导出 sd_pid_get_unit 的 libsystemd 族共享库（候选列表唯一于本模块）。"""
    global _LIB_CACHE, _LIB_TRIED
    if _LIB_TRIED:
        return _LIB_CACHE
    _LIB_TRIED = True
    for directory in LIB_SEARCH_DIRS:
        for name in LIB_CANDIDATES:
            path = os.path.join(directory, name) if directory else name
            try:
                lib = ctypes.CDLL(path)
            except OSError:
                continue
            if getattr(lib, "sd_pid_get_unit", None) is not None:
                _LIB_CACHE = lib
                return lib
    return None


def peer_pid_from_fd(conn_fd: int) -> int:
    """SO_PEERCRED 唯一读取入口（服务端 accept 后调用）；失败抛 OSError 由调用方 fail-closed。"""
    sock = socket.socket(fileno=os.dup(conn_fd))
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    finally:
        sock.close()
    pid, _uid, _gid = struct.unpack("3i", raw)
    return int(pid)


def resolve_peer_unit(peer_pid: int) -> str:
    """解析 peer 的 systemd 单元名；解析失败/库符号不可用/未知 pid 返回空串。"""
    if not isinstance(peer_pid, int) or peer_pid <= 0:
        return ""
    lib = _load_sd_pid_get_unit()
    if lib is None:
        return ""
    try:
        fn = lib.sd_pid_get_unit
        fn.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        fn.restype = ctypes.c_int
        raw = ctypes.c_void_p()
        rc = fn(peer_pid, ctypes.byref(raw))
        if rc != 0 or not raw.value:
            return ""
        data = ctypes.cast(raw, ctypes.c_char_p).value
        try:
            return data.decode("utf-8", "replace") if data else ""
        finally:
            try:
                ctypes.CDLL(None).free(raw)
            except Exception:
                pass
    except Exception:
        return ""


def bind_peer(conn_fd: int) -> PeerContext:
    """不透明 PeerContext 唯一产出；解析失败时 peer_unit 为空串。"""
    pid = peer_pid_from_fd(conn_fd)
    unit = resolve_peer_unit(pid)
    return PeerContext(peer_pid=pid, peer_unit=unit)


def normalize_target_triple(target, method, rpc_method=None) -> tuple[str, str, str | None]:
    """(target, method, rpc_method) ↔ (aud, target_endpoint, rpc_method) 唯一同源规范化。

    幂等：去首尾空白；rpc_method 为 None 或空串归一为 None。
    """
    r = None if rpc_method is None else str(rpc_method).strip()
    if r == "":
        r = None
    return (str(target).strip(), str(method).strip(), r)


def _match_rows(peer_unit: str, target, method, rpc_method=None) -> list[PeerWhitelistRow]:
    if not peer_unit:
        return []
    t, m, r = normalize_target_triple(target, method, rpc_method)
    matched: list[PeerWhitelistRow] = []
    for row in WHITELIST:
        if row.peer_unit != peer_unit or row.target != t or row.method != m:
            continue
        if row.rpc_method != r:
            continue
        matched.append(row)
    return matched


def authorize_peer(peer: PeerContext, target, method, rpc_method=None) -> bool:
    """内核单元白名单判定；解析失败或零命中返 False + stdlib 留痕，不导入 M04。"""
    try:
        unit = getattr(peer, "peer_unit", "") or ""
        rows = _match_rows(unit, target, method, rpc_method)
    except Exception:
        rows = []
    if rows:
        return True
    _logger.warning(
        "peer denied: peer_pid=%s peer_unit=%r target=%s method=%s rpc_method=%s",
        getattr(peer, "peer_pid", None), getattr(peer, "peer_unit", ""), target, method, rpc_method,
    )
    return False


def allowed_targets_for_peer(peer: PeerContext, target, method,
                             rpc_method=None) -> frozenset[tuple[str, str, str | None]]:
    """命中白名单行内允许签发目标集（纯 stdlib 三元组 frozenset）；未命中返回空集。"""
    try:
        unit = getattr(peer, "peer_unit", "") or ""
        rows = _match_rows(unit, target, method, rpc_method)
    except Exception:
        rows = []
    out: set[tuple[str, str, str | None]] = set()
    for row in rows:
        for tup in row.allowed_targets:
            out.add(normalize_target_triple(tup[0], tup[1], tup[2] if len(tup) > 2 else None))
    return frozenset(out)
