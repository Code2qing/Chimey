import logging

from aiogram import Bot
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
)

from src.config import settings

logger = logging.getLogger(__name__)

# 超管私聊专属快捷命令列表（群组配置已全部迁移至 /start 内联面板）
ADMIN_PRIVATE_COMMANDS = [
    BotCommand(command="start", description="打开超级管理员控制台"),
    BotCommand(command="chat", description="选择群组进入私聊代理问答"),
    BotCommand(command="activate", description="按群组 ID 激活群组"),
    BotCommand(command="exit", description="退出群组代理问答模式"),
    BotCommand(command="cancel", description="取消当前输入操作并重置状态"),
]

# 普通用户私聊命令列表
USER_PRIVATE_COMMANDS = [
    BotCommand(command="start", description="查看使用说明与帮助"),
]


async def setup_bot_commands(bot: Bot) -> None:
    """注册机器人快捷命令列表至 Telegram Bot API：

    - 群组/超级群：显示 /ask 命令
    - 普通私聊：显示 /start 命令
    - 超级管理员私聊：显示控制台入口与会话命令 (/start, /chat, /exit, /cancel)
    - 全局兜底：显示 /ask 与 /start 命令
    """
    try:
        # 1. 群组与超级群专属命令（群聊中输入 / 时优先显示）
        await bot.set_my_commands(
            commands=[
                BotCommand(command="ask", description="向 AI 提问或检索群聊记忆"),
                BotCommand(command="persona", description="查看或切换本群预设人设"),
            ],
            scope=BotCommandScopeAllGroupChats(),
        )

        # 2. 普通用户私聊默认命令
        await bot.set_my_commands(
            commands=USER_PRIVATE_COMMANDS,
            scope=BotCommandScopeAllPrivateChats(),
        )

        # 3. 超级管理员私聊专属命令菜单（针对每位配置的超管 chat_id 注册个性化菜单）
        admin_ids = settings.SUPER_ADMIN_IDS
        if isinstance(admin_ids, list):
            for admin_id in admin_ids:
                try:
                    await bot.set_my_commands(
                        commands=ADMIN_PRIVATE_COMMANDS,
                        scope=BotCommandScopeChat(chat_id=admin_id),
                    )
                except Exception as ex:
                    logger.debug("为管理员 %s 注册专属命令菜单异常: %s", admin_id, ex)

        # 4. 全局默认兜底命令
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
