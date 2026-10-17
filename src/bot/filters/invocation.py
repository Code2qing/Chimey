import redis.asyncio as aioredis
from aiogram import Bot
from aiogram.filters import Filter
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.utils.chat_status import is_chat_active
from src.bot.utils.invocation import is_bot_invoked  # noqa: F401  re-export 供旧引用兼容
from src.db.redis import get_redis_client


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
