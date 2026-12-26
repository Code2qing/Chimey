"""后台常驻 Worker 统一生命周期与可中断等待支持。"""

from __future__ import annotations

import asyncio


class StoppableWorkerMixin:
    """为后台常驻 Worker 提供可被 stop() 立即唤醒的等待机制。"""

    running: bool
    _stop_event: asyncio.Event

    def _init_lifecycle(self) -> None:
        self.running = True
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        """标记停止并立即唤醒正在等待的轮询/退避睡眠。"""
        self.running = False
        self._stop_event.set()

    async def _wait_or_stop(self, seconds: float) -> bool:
        """等待指定秒数；若期间收到停止信号则立即返回 True，正常超时返回 False。"""
        if not self.running or self._stop_event.is_set():
            return True
        if seconds <= 0:
            return False
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
            return True
        except TimeoutError:
            return not self.running
