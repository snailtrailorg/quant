#!/usr/bin/env python3
"""D35 P0-4 可信 launcher 四实例组合根（部署面，非模块集 DAG 边）。

由 `bin/run-current` 以 shared/venv python3.12 执行：按用途从 M28 装载当前签发密钥
与宽限验签窗口，注入 M09/M16 后进入 M08 `--fd` 交接的 accept 循环。
缺密钥或轮换失败态一律 fail-closed（M28 抛 ApiErrorBase，进程退出由 systemd 重启）。
"""
from __future__ import annotations

import sys

from src.quant_common.agent_dto import SigningKey
from src.agent_platform import (
    key_supply, llm_proxy, mcp_gateway, session_service, token_broker, uds_launcher,
)

_SERVE = {
    "token-broker": ("token", token_broker, token_broker.serve_uds),
    "session": (None, None, session_service.serve_uds),
    "llm-proxy": (None, None, llm_proxy.serve_uds),
    "mcp-gateway": ("tools_digest", mcp_gateway, mcp_gateway.serve_uds),
}


def configure_keys(service: str) -> None:
    """按用途注入 M28 密钥；无用途的服务不接触密钥面。"""
    purpose, target, _serve = _SERVE[service]
    if purpose is None or target is None:
        return
    kid, key = key_supply.active_signing_key(purpose)
    target.configure(signing_key=SigningKey(kid, key),
                     verify_keys=key_supply.load_signing_keys(purpose))


def main() -> None:
    args = sys.argv[1:]
    if not args or args[0] not in _SERVE:
        raise RuntimeError(f"未知可信 launcher 实例: {args[:1]}")
    service = args[0]
    configure_keys(service)
    uds_launcher.main_from_argv(_SERVE[service][2])


if __name__ == "__main__":
    main()
