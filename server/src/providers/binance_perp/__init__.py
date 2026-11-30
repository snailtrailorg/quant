from __future__ import annotations

from src.registry import DOMAIN_TRADING, register

from .plugin import Plugin

register(DOMAIN_TRADING, 'binance_perp', Plugin())

__all__ = ['Plugin']
