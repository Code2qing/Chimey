import logging
from collections.abc import Awaitable, Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram import BaseMiddleware, Bot
from aiogram.types import Message

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import get_or_elect_chat_bot, is_chat_active
from src.bot.utils.invocation import is_any_bot_invoked
from src.db.session import SessionFactory
from src.services.ingestion import push_message_to_stream

logger = logging.getLogger("memoflow.ingestion.middleware")


class RedisStreamIngestionMiddleware(BaseMiddleware):
    """快轨消息接入中间件：仅负责群激活校验、主 Bot 原子竞选、调用标记与推流（<1ms）。"""

    def __init__(
        self,
        redis_client: aioredis.Redis,
        stream_key: str = "tg:stream:messages",
        session_factory: SessionFactory | None = None,
    ):
        super().__init__()
        self.redis = redis_client
        self.stream_key = stream_key
        self.session_factory = session_factory
        # bot 身份缓存字典：映射 bot_id -> (bot_id, username_lower)，避免单例冲突与重复网络调用
        self._bot_identities: dict[int, tuple[int, str]] = {}

    async def _bot_identity(self, bot: Bot) -> tuple[int, str]:
        raw_id = getattr(bot, "id", None)
        has_int_id = isinstance(raw_id, int) and not isinstance(raw_id, bool)
        if has_int_id:
            username = bot_manager.get_bot_username(raw_id)
            if username:
                return raw_id, username
            if raw_id in self._bot_identities:
                return self._bot_identities[raw_id]
        me = await bot.me()
        identity = (me.id, (me.username or "").lower())
        if has_int_id:
            self._bot_identities[raw_id] = identity
        return identity

    async def _is_invocation(self, event: Message, bot: Bot | None) -> bool:
        """检查消息是否显式呼叫了当前机器人或系统内其他在线纳管机器人"""
        if bot is None:
            return False
        bot_id, bot_username = await self._bot_identity(bot)
        bot_ids = {bot_id, *bot_manager.get_active_bot_ids()}
        bot_usernames = {u for u in (bot_username, *bot_manager.get_active_bot_usernames()) if u}
        return is_any_bot_invoked(event, bot_ids=bot_ids, bot_usernames=bot_usernames)

    async def _process_group_ingestion(
        self,
        event: Message,
        current_bot: Bot | None,
        current_bot_id: int,
        session_factory: SessionFactory | None,
    ) -> None:
        """执行群消息激活校验、负责 Bot 竞选与极速推流"""
        chat_id = event.chat.id
        if not await is_chat_active(self.redis, chat_id, session_factory=session_factory):
            return
        source = await self.redis.get(f"tg:chat:{chat_id}:source")
        if source in (b"userbot", "userbot"):
            return
        if not current_bot_id:
            await push_message_to_stream(
                redis_client=self.redis,
                message=event,
                stream_key=self.stream_key,
                is_self=False,
                bot_id=None,
            )
            return
        assigned_bot_id = await get_or_elect_chat_bot(
            self.redis,
            chat_id,
            current_bot_id,
            session_factory=session_factory,
            title=event.chat.title or "Telegram Group",
            is_active_fn=bot_manager.is_bot_active,
        )
        if assigned_bot_id != current_bot_id:
            return
        try:
            is_invocation = await self._is_invocation(event, current_bot)
        except Exception as exc:
            logger.warning("获取 Bot 身份判定唤醒标记失败，按非唤醒降级继续入库 (chat=%s): %s", chat_id, exc)
            is_invocation = False
        await push_message_to_stream(
            redis_client=self.redis,
            message=event,
            stream_key=self.stream_key,
            is_self=False,
            bot_id=current_bot.id if current_bot else None,
            is_invocation=is_invocation,
        )

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        current_bot = data.get("bot") or getattr(event, "bot", None)
        current_bot_id = current_bot.id if current_bot else 0
        if current_bot_id and not bot_manager.is_bot_active(current_bot_id):
            logger.debug("Bot %s is deactivated, dropping update", current_bot_id)
            return None

        if isinstance(event, Message) and event.chat.type in ("group", "supergroup"):
            session_factory = data.get("session_factory") or self.session_factory
            await self._process_group_ingestion(event, current_bot, current_bot_id, session_factory)

        return await handler(event, data)
