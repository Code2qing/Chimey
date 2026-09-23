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

# 超管私聊专属快捷管理命令列表
ADMIN_PRIVATE_COMMANDS = [
    BotCommand(command="chats", description="列出已接入群组与状态"),
    BotCommand(command="chat", description="选择群组进入私聊代理问答"),
    BotCommand(command="exit", description="退出群组代理问答模式"),
    BotCommand(command="set_active", description="启用或停用群组 <chat_id> <true|false>"),
    BotCommand(command="set_proactive", description="启闭主动讨论 <chat_id> <on|off> [mode]"),
    BotCommand(command="proactive_config", description="配置主动讨论频控 <chat_id> k=v..."),
    BotCommand(command="proactive_stats", description="查看主动讨论状态与统计 <chat_id>"),
    BotCommand(command="stats", description="查看群组记忆统计 <chat_id>"),
    BotCommand(command="timezone", description="设置群组时区 <chat_id> <时区>"),
    BotCommand(command="set_prompt", description="设置群组人设 <chat_id> [人设]"),
    BotCommand(command="set_source", description="切换消息抓取通道 <chat_id> <bot|userbot>"),
    BotCommand(command="start", description="打开超级管理员控制台"),
]

# 普通用户私聊命令列表
USER_PRIVATE_COMMANDS = [
    BotCommand(command="start", description="查看使用说明与帮助"),
]


async def setup_bot_commands(bot: Bot) -> None:
    """注册机器人快捷命令列表至 Telegram Bot API：

    - 群组/超级群：显示 /ask 命令
    - 普通私聊：显示 /start 命令
    - 超级管理员私聊：显示全量管理命令菜单 (/chats, /set_proactive, /proactive_config 等)
    - 全局兜底：显示 /ask 与 /start 命令
    """
    try:
        # 1. 群组与超级群专属命令（群聊中输入 / 时优先显示）
        await bot.set_my_commands(
            commands=[
                BotCommand(command="ask", description="向 AI 提问或检索群聊记忆"),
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
