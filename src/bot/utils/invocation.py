"""机器人被呼叫判定工具（从 src.bot.filters.invocation 迁移而来）。

放在 utils 而非 filters：这是纯判定逻辑，被 filters 与 middlewares 平级引用；
filters 本就依赖 utils，不会产生循环引用。
"""

import re

from aiogram import Bot
from aiogram.types import Message


def is_bot_invoked_by_identity(message: Message, bot_id: int, bot_username: str) -> bool:
    """判断消息是否在呼叫机器人（与群组激活状态无关），纯同步判定。

    呼叫条件（/ask 命令、@机器人 或 回复机器人的发言）：
    1. 只有群组与超级群消息才能触发（私聊一律不触发智能问答）
    """
    if not message or not message.from_user:
        return False

    # 忽略来自机器人自身的发言
    if message.from_user.is_bot:
        return False

    # 私聊一律不触发智能问答，仅限群组与超级群
    if message.chat.type not in ("group", "supergroup"):
        return False

    raw_text = (message.text or message.caption or "").strip()

    # 1. 检查是否以 /ask 命令开头（支持 /ask 与 /ask@bot_username）
    ask_pattern = (
        rf"^/ask(?:@{re.escape(bot_username)})?(?:\s+|$)"
        if bot_username
        else r"^/ask(?:\s+|$)"
    )
    if re.match(ask_pattern, raw_text, flags=re.IGNORECASE):
        return True
    if (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_id
    ):
        return True
    if bot_username and f"@{bot_username}" in (message.text or message.caption or "").lower():
        return True

    entities = message.entities or message.caption_entities or []
    for entity in entities:
        if entity.type == "mention" and bot_username:
            mention_text = raw_text[entity.offset : entity.offset + entity.length]
            if mention_text.lower() == f"@{bot_username}":
                return True
        elif entity.type == "text_mention" and entity.user and entity.user.id == bot_id:
            return True

    return False


async def is_bot_invoked(message: Message, bot: Bot) -> bool:
    """判断消息是否在呼叫机器人（与群组激活状态无关）。

    每次调用会请求一次 get_me()；高频路径请自行缓存 bot 身份后改用
    is_bot_invoked_by_identity。
    """
    bot_info = await bot.get_me()
    bot_username = bot_info.username.lower() if bot_info.username else ""
    return is_bot_invoked_by_identity(message, bot_info.id, bot_username)
