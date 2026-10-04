import re

import redis.asyncio as aioredis
from aiogram import Bot
from aiogram.filters import Filter
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.utils.chat_status import is_chat_active
from src.db.redis import get_redis_client


async def is_bot_invoked(message: Message, bot: Bot) -> bool:
    """判断消息是否在呼叫机器人（与群组激活状态无关）：

    1. 只有群组与超级群消息才能触发（私聊一律不触发智能问答）
    2. 必须满足呼叫条件（/ask 命令、@机器人 或 回复机器人的发言）
    """
    if not message or not message.from_user:
        return False

    # 忽略来自机器人自身的发言
    if message.from_user.is_bot:
        return False

    # 私聊一律不触发智能问答，仅限群组与超级群
    if message.chat.type not in ("group", "supergroup"):
        return False

    # 检查是否满足呼叫机器人的条件（回复机器人的发言、/ask 命令 或 @提及）
    bot_info = await bot.get_me()
    bot_username = bot_info.username.lower() if bot_info.username else ""
    bot_id = bot_info.id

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


class BotInvocationFilter(Filter):
    """判断消息是否触发智能体对话：被呼叫 且 群组处于已激活状态。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session: AsyncSession | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not await is_bot_invoked(message, bot):
            return False

        # 仅当群组处于激活状态 (is_active == True) 时才放行触发问答
        r = redis_client or get_redis_client()
        return await is_chat_active(r, message.chat.id, session=session)


class BotInvokedInactiveFilter(Filter):
    """机器人被呼叫但群组未激活时命中，用于给出友好提示。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session: AsyncSession | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not await is_bot_invoked(message, bot):
            return False

        r = redis_client or get_redis_client()
        return not await is_chat_active(r, message.chat.id, session=session)
