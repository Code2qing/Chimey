import redis.asyncio as aioredis
from aiogram import Bot
from aiogram.filters import Filter
from aiogram.types import Message

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import (
    get_or_elect_chat_bot,
    is_chat_active,
)
from src.bot.utils.invocation import (
    is_bare_ask_command,
    is_bot_invoked,  # noqa: F401  re-export 供旧引用兼容
    is_explicitly_invoked,
)
from src.db.redis import get_redis_client
from src.db.session import SessionFactory


async def _check_assigned_bot(
    r: aioredis.Redis, message: Message, bot: Bot, session_factory: SessionFactory | None
) -> bool:
    """检查当前 Bot 是否为该群负责 Bot"""
    if not bot_manager.is_bot_active(bot.id):
        return False
    assigned = await get_or_elect_chat_bot(
        r,
        message.chat.id,
        bot.id,
        session_factory=session_factory,
        title=message.chat.title or "Telegram Group",
        is_active_fn=bot_manager.is_bot_active,
    )
    return assigned == bot.id


async def _is_target_bot_invoked(
    message: Message,
    bot: Bot,
    session_factory: SessionFactory | None,
    redis_client: aioredis.Redis | None,
) -> bool:
    """高效判定当前 Bot 是否被呼叫（优先显式指名，裸 /ask 由群主bot负责 Bot 响应）"""
    if not message or not message.from_user or message.from_user.is_bot:
        return False
    if message.chat.type not in ("group", "supergroup"):
        return False

    bot_info = await bot.get_me()
    bot_username = (bot_info.username or "").lower()

    if is_explicitly_invoked(message, bot_info.id, bot_username):
        return True

    if is_bare_ask_command(message):
        r = redis_client or get_redis_client()
        return await _check_assigned_bot(r, message, bot, session_factory)

    return False


class BotInvocationFilter(Filter):
    """判断消息是否触发智能体对话：被呼叫 且 群组处于已激活状态。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not await _is_target_bot_invoked(message, bot, session_factory, redis_client):
            return False

        r = redis_client or get_redis_client()
        return await is_chat_active(r, message.chat.id, session_factory=session_factory)


class BotInvokedInactiveFilter(Filter):
    """机器人被呼叫但群组未激活时命中，用于给出友好提示。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not await _is_target_bot_invoked(message, bot, session_factory, redis_client):
            return False

        r = redis_client or get_redis_client()
        return not await is_chat_active(r, message.chat.id, session_factory=session_factory)
