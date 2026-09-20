import logging

from aiogram import Bot
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeDefault,
)

logger = logging.getLogger(__name__)


async def setup_bot_commands(bot: Bot) -> None:
    """注册机器人快捷命令列表至 Telegram Bot API：

    - 群组/超级群：显示 /ask 命令
    - 全局默认：显示 /ask 与 /start 命令
    """
    try:
        # 1. 群组与超级群专属命令（群聊中输入 / 时优先显示）
        await bot.set_my_commands(
            commands=[
                BotCommand(command="ask", description="向 AI 提问或检索群聊记忆"),
            ],
            scope=BotCommandScopeAllGroupChats(),
        )

        # 2. 全局默认兜底命令
        await bot.set_my_commands(
            commands=[
                BotCommand(command="ask", description="向 AI 提问或检索群聊记忆"),
                BotCommand(command="start", description="查看使用说明与状态"),
            ],
            scope=BotCommandScopeDefault(),
        )
        logger.info("Bot commands successfully registered with Telegram API.")
    except Exception as e:
        logger.warning(f"Failed to register bot commands with Telegram API: {e}")
