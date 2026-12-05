"""Telegram 聊天动作状态（typing / record_voice）保活通用辅助。"""

import asyncio
import logging
from typing import Any

logger = logging.getLogger("memoflow.typing")


async def keep_chat_action_alive(bot: Any, chat_id: int, action: str = "typing") -> None:
    """每 4 秒向 Telegram 发送一次指定 chat_action（如 typing / record_voice）维持状态动画。

    网络抖动或限流异常仅记调试日志并终止保活，绝不向上抛出干扰主回复流程。
    """
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action=action)
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.debug("chat_action=%s 保活提前结束 (chat=%s): %s", action, chat_id, exc)


async def keep_typing_alive(bot: Any, chat_id: int) -> None:
    """每 4 秒向 Telegram 发送一次 typing 状态以维持输入动画。"""
    await keep_chat_action_alive(bot, chat_id, action="typing")


async def stop_typing_task(typing_task: asyncio.Task[Any]) -> None:
    """取消并等待状态保活协程退出（吞掉非取消异常，防止穿透 finally）。"""
    typing_task.cancel()
    try:
        await typing_task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.debug("停止状态保活协程时忽略异常: %s", exc)
