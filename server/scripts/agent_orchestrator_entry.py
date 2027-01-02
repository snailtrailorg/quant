#!/usr/bin/env python3
"""D35 P0-4 可信组合根：构造 M17 端口集并启动低信任编排器。

由 `bin/run-current-agent` 以系统 `/usr/bin/python3.12` 纯 stdlib 执行（PYTHONPATH=<root>/server）；
组合根位于部署面，不构成 `docs/design/D35-模块分解与接口契约.md` §1 模块集内 import DAG 边。
M17 模块自身仅导入 M01/M07 + stdlib，AST 白名单守门。
"""
from __future__ import annotations

from src.quant_common import errors
from src.agent_platform import orchestrator, uds_launcher


def main() -> None:
    model_port = uds_launcher.UdsModelPort()
    tool_port = uds_launcher.UdsToolPort()
    ports = {
        errors.MODEL_RPC_CHAT: model_port,
        errors.MODEL_RPC_CHAT_STREAM: model_port,
        errors.RPC_TOOLS_LIST: tool_port,
        errors.RPC_TOOLS_CALL: tool_port,
    }
    orchestrator.main(ports)


if __name__ == "__main__":
    main()
