"""Telegram 输入状态（typing）保活通用辅助。"""

import asyncio
from typing import Any


async def keep_typing_alive(bot: Any, chat_id: int) -> None:
    """每 4 秒向 Telegram 发送一次 typing 状态以维持输入动画。"""
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass


async def stop_typing_task(typing_task: asyncio.Task[Any]) -> None:
    """取消并等待 typing 保活协程退出。"""
    typing_task.cancel()
    try:
        await typing_task
    except asyncio.CancelledError:
        pass
