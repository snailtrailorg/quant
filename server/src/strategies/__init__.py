"""内置策略包——import 即注册（@register_strategy）。

注册入口在 factory：`Strategy.from_config()` 首次调用时懒加载本包（2026-12-01 起），
因此任何进程（live runner / 回测 / Web）都不需要各自记得 import。
新增内置策略：在本文件加一行 import，type 与 Web 策略配置的 type 对齐。
"""
from __future__ import annotations

from . import convertible_doublelow  # noqa: F401  type=convertible_t0
from . import crypto_cta_trend  # noqa: F401  type=crypto_perp
