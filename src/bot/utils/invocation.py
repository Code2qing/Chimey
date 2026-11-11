"""机器人被呼叫判定工具（从 src.bot.filters.invocation 迁移而来）。

放在 utils 而非 filters：这是纯判定逻辑，被 filters 与 middlewares 平级引用；
filters 本就依赖 utils，不会产生循环引用。
"""

import re

from aiogram import Bot
from aiogram.types import Message


def is_explicitly_invoked(message: Message, bot_id: int, bot_username: str) -> bool:
    """判断消息是否明确指定呼叫当前机器人（@机器人、/ask@bot_username 或 回复该机器人的消息）"""
    if not message or not message.from_user or message.from_user.is_bot:
        return False
    if message.chat.type not in ("group", "supergroup"):
        return False

    # 1. 回复了当前机器人的发言
    if (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_id
    ):
        return True

    raw_text = (message.text or message.caption or "").strip()
    clean_user = (bot_username or "").lower()

    # 2. 显式带有 @bot_username 的 /ask 命令
    if clean_user and re.match(
        rf"^/ask@{re.escape(clean_user)}(?:\s+|$)", raw_text, flags=re.IGNORECASE
    ):
        return True

    # 3. 文本或实体中包含 @bot_username
    if clean_user and f"@{clean_user}" in raw_text.lower():
        return True

    for entity in message.entities or message.caption_entities or []:
        if entity.type == "text_mention" and entity.user and entity.user.id == bot_id:
            return True

    return False


def is_bare_ask_command(message: Message) -> bool:
    """检查是否为未携带任何 @ 目标后缀的纯 /ask 斜杠命令"""
    if not message or not message.from_user or message.from_user.is_bot:
        return False
    if message.chat.type not in ("group", "supergroup"):
        return False
    raw_text = (message.text or message.caption or "").strip()
    return bool(re.match(r"^/ask(?:\s+|$)", raw_text, flags=re.IGNORECASE))


def is_bot_invoked_by_identity(
    message: Message, bot_id: int, bot_username: str, is_assigned_bot: bool = True
) -> bool:
    """判断消息是否在呼叫机器人（显式呼叫直接放行，纯 /ask 仅负责该群的主服务 Bot 放行）"""
    if is_explicitly_invoked(message, bot_id, bot_username):
        return True
    if is_assigned_bot and is_bare_ask_command(message):
        return True
    return False


async def is_bot_invoked(message: Message, bot: Bot, is_assigned_bot: bool = True) -> bool:
    """判断消息是否在呼叫机器人（与群组激活状态无关）。"""
    bot_info = await bot.get_me()
    bot_username = bot_info.username.lower() if bot_info.username else ""
    return is_bot_invoked_by_identity(
        message, bot_info.id, bot_username, is_assigned_bot=is_assigned_bot
    )
