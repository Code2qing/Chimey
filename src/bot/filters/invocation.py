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


def _is_group_human_message(message: Message) -> bool:
    """检查消息是否来自群组/超级群中的非机器人用户。"""
    if not message or not message.from_user or message.from_user.is_bot:
        return False
    return message.chat.type in ("group", "supergroup")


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
    *,
    allow_election: bool = True,
) -> bool:
    """高效判定当前 Bot 是否被呼叫（优先显式指名，裸 /ask 仅已激活群走选主）"""
    if not _is_group_human_message(message):
        return False

    bot_info = await bot.get_me()
    bot_username = (bot_info.username or "").lower()

    if is_explicitly_invoked(message, bot_info.id, bot_username):
        return True

    if not is_bare_ask_command(message):
        return False

    if not allow_election:
        # 未激活群不触发主 Bot 选举与 chats 表落库，多 Bot 并发防刷屏交由提示冷却锁控制
        return bot_manager.is_bot_active(bot.id)

    r = redis_client or get_redis_client()
    return await _check_assigned_bot(r, message, bot, session_factory)


class BotInvocationFilter(Filter):
    """判断消息是否触发智能体对话：群组已激活 且 当前 Bot 被呼叫。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not _is_group_human_message(message):
            return False

        r = redis_client or get_redis_client()
        if not await is_chat_active(r, message.chat.id, session_factory=session_factory):
            return False

        return await _is_target_bot_invoked(
            message, bot, session_factory, r, allow_election=True
        )


class BotInvokedInactiveFilter(Filter):
    """机器人被呼叫但群组未激活时命中，用于给出友好提示（不触发选主写库）。"""

    async def __call__(
        self,
        message: Message,
        bot: Bot,
        session_factory: SessionFactory | None = None,
        redis_client: aioredis.Redis | None = None,
    ) -> bool:
        if not _is_group_human_message(message):
            return False

        r = redis_client or get_redis_client()
        if await is_chat_active(r, message.chat.id, session_factory=session_factory):
            return False

        return await _is_target_bot_invoked(
            message, bot, session_factory, r, allow_election=False
        )
