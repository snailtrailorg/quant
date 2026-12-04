"""批208 · 急停命令 GETDEL 消费线程：从主循环移出，避免被 tick 发单回执阻塞。

整轮急停（撤/平/回执）仍在 EmergencyWorker 线程执行（批171s 五闸不变）；
本线程只做「GETDEL → 投递 cmd_queue」，可被 stop() 中断。
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from src.quant_common.redis_client import business_redis

logger = logging.getLogger("strategy_runner.risk_cmd_poller")


class RiskCmdPoller:
    def __init__(self, *, consume: Callable, interval: float = 1.0) -> None:
        self._consume = consume
        self._interval = max(0.05, float(interval))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="risk-cmd-poll", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 4.0) -> None:
        # 超时须 > consume 的 Valkey socket_timeout(2s)，否则在飞 GETDEL 未返回就退出，
        # 命令已取走但无人消费=静默丢失（双盲审 B-P1-2）
        self._stop.set()
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            logger.error("急停轮询线程退出超时（%ss）——在飞 GETDEL 可能已取走命令未投递", timeout)

    def _run(self) -> None:
        try:
            r = business_redis(decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
        except Exception as e:  # noqa: BLE001
            logger.error("急停轮询线程无法连接 Valkey: %s", e)
            return
        while not self._stop.is_set():
            try:
                self._consume(r)
            except Exception as e:  # noqa: BLE001
                logger.warning("急停命令轮询失败: %s", e)
            self._stop.wait(self._interval)
