"""部署分片配置 reader（D32 §十一 / 批192a）。

deploy_markets 是**第三个配置作用域**：机器级、release 树外（`/etc/quant/deploy.toml`），
由 Ansible host_vars 生成、michael 装位；不进 DB、不进 systemd Environment。
缺文件 / 拼错字段 / 未知市场 / 空列表 ⇒ EX_CONFIG(78)，**绝不默认全市场**
（默认全市场会让分片机同时拉起两个市场的 hub，放大租约与授权费）。

本模块是 layer 0 纯 reader：只依赖 tomllib（标准库）+ 同层 markets.MARKETS。
- `load_deploy_markets`：纯读+校验，失败抛 DeployConfigError（带 reason 码）。
- `ensure_deploy_markets`：**启动期**统一包装，失败 logger.error + SystemExit(78)
  （对齐 `strategy_runner.main.EX_CONFIG=78` 与 `RestartPreventExitStatus=78`）。

运行期重读失败走 192b 各消费者的降级 warning 语义，不炸进程——与启动期 fail-fast 两件事。
"""
from __future__ import annotations

import logging
import tomllib
from pathlib import Path

from src.quant_common.markets import MARKETS

logger = logging.getLogger(__name__)

DEFAULT_PATH = "/etc/quant/deploy.toml"

REASON_MISSING_FILE = "missing_file"
REASON_BAD_TOML = "bad_toml"
REASON_BAD_FIELD = "bad_field"
REASON_UNKNOWN_MARKET = "unknown_market"
REASON_EMPTY = "empty"


class DeployConfigError(Exception):
    """deploy.toml 配置错误（reason ∈ REASON_*），由入口映射 EX_CONFIG(78)。"""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"deploy_markets 配置错误 reason={reason}{': ' + detail if detail else ''}")


def load_deploy_markets(path: str | Path = DEFAULT_PATH) -> tuple[str, ...]:
    """读 deploy.toml 的 deploy_markets；成功返回规范化 tuple。

    校验顺序（失败原因可分辨，钉"路径不可分辨"反面）：
      path 存在 → TOML 可解析 → 字段存在且为 list → 元素均为 str → 非空 → ⊆ MARKETS。
    """
    p = Path(path)
    if not p.is_file():
        raise DeployConfigError(REASON_MISSING_FILE, f"文件不存在: {p}")
    try:
        with p.open("rb") as fh:
            doc = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise DeployConfigError(REASON_BAD_TOML, f"TOML 解析失败: {e}") from e
    val = doc.get("deploy_markets")
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise DeployConfigError(REASON_BAD_FIELD, "deploy_markets 须为字符串数组")
    if not val:
        raise DeployConfigError(REASON_EMPTY, "deploy_markets 不可为空")
    unknown = [m for m in val if m not in MARKETS]
    if unknown:
        raise DeployConfigError(REASON_UNKNOWN_MARKET, f"未知市场: {unknown}")
    return tuple(val)


def ensure_deploy_markets(path: str | Path = DEFAULT_PATH) -> tuple[str, ...]:
    """启动期统一包装（各入口模块顶层调用一次）：
    成功 → logger.info 打印解析值后返回；失败 → logger.error + SystemExit(78)。
    """
    try:
        markets = load_deploy_markets(path)
    except DeployConfigError as e:
        logger.error("deploy_markets 配置错误 reason=%s path=%s: %s", e.reason, path, e.detail)
        raise SystemExit(78) from e
    logger.info("deploy_markets=%s (path=%s)", list(markets), path)
    return markets
