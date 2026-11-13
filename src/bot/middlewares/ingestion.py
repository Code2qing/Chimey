import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram import BaseMiddleware, Bot
from aiogram.types import Message

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import (
    get_chat_proactive_mode,
    get_or_elect_chat_bot,
    is_chat_active,
    is_chat_proactive_enabled,
)
from src.bot.utils.invocation import is_bot_invoked_by_identity
from src.db.session import SessionFactory
from src.services.ingestion import push_message_to_stream
from src.services.proactive.radar import ProactiveRadar
from src.services.proactive.state import ProactiveStateManager

logger = logging.getLogger("memoflow.ingestion.middleware")


class RedisStreamIngestionMiddleware(BaseMiddleware):
    def __init__(
        self,
        redis_client: aioredis.Redis,
        stream_key: str = "tg:stream:messages",
        state_manager: ProactiveStateManager | None = None,
        radar: ProactiveRadar | None = None,
        session_factory: SessionFactory | None = None,
    ):
        super().__init__()
        self.redis = redis_client
        self.stream_key = stream_key
        self.state_manager = state_manager or ProactiveStateManager(redis_client)
        self.radar = radar or ProactiveRadar(self.state_manager)
        self.session_factory = session_factory
        # bot 身份缓存字典：映射 bot_id -> (bot_id, username_lower)，避免单例冲突与重复网络调用
        self._bot_identities: dict[int, tuple[int, str]] = {}

    async def _bot_identity(self, bot: Bot) -> tuple[int, str]:
        username = bot_manager.get_bot_username(bot.id)
        if username:
            return bot.id, username
        if bot.id not in self._bot_identities:
            me = await bot.get_me()
            self._bot_identities[bot.id] = (me.id, (me.username or "").lower())
        return self._bot_identities[bot.id]

    async def _is_invocation(self, event: Message, bot: Bot | None) -> bool:
        """检查消息是否显式呼叫了当前机器人"""
        if bot is None:
            return False
        bot_id, bot_username = await self._bot_identity(bot)
        return is_bot_invoked_by_identity(event, bot_id, bot_username)

    async def _dispatch_proactive_task(
        self,
        event: Message,
        chat_id: int,
        bot: Bot | None,
        scan_res: Any,
    ) -> None:
        """构建延迟评估任务载荷并推入调度队列"""
        speaker = (
            (event.from_user.full_name or event.from_user.username or "群友")
            if event.from_user
            else "群友"
        )
        reply_to_parent_id = event.reply_to_message.message_id if event.reply_to_message else None
        payload = {
            "bot_id": bot.id if bot else None,
            "chat_id": chat_id,
            "message_id": event.message_id,
            "user_id": event.from_user.id if event.from_user else 0,
            "speaker": speaker,
            "text": event.text or "",
            "reply_to_parent_id": reply_to_parent_id,
            "track": scan_res.track,
            "sub_type": scan_res.sub_type,
            "trigger_time": time.time(),
        }
        task_id = f"{chat_id}:{event.message_id}:{scan_res.track}"
        await self.state_manager.schedule_delayed_task(
            task_id=task_id,
            payload=payload,
            delay_seconds=scan_res.delay_seconds,
        )

    async def _handle_proactive_evaluation(
        self,
        event: Message,
        chat_id: int,
        session_factory: SessionFactory | None,
        bot: Bot | None,
    ) -> None:
        """评估消息是否触发 AI 自助讨论，并完成延迟任务调度"""
        if not await is_chat_proactive_enabled(self.redis, chat_id, session_factory=session_factory):
            return

        raw_text = event.text or ""
        is_bot = bool(event.from_user and event.from_user.is_bot)
        is_invocation = await self._is_invocation(event, bot)
        if not self.radar.is_eligible_message(raw_text, is_bot=is_bot, is_invocation=is_invocation):
            return

        proactive_mode = await get_chat_proactive_mode(
            self.redis, chat_id, session_factory=session_factory
        )
        scan_res = await self.radar.scan(
            chat_id=chat_id,
            message_id=event.message_id,
            user_id=event.from_user.id if event.from_user else 0,
            text=raw_text,
            proactive_mode=proactive_mode,
        )
        if scan_res.matched and scan_res.track:
            await self._dispatch_proactive_task(event, chat_id, bot, scan_res)

    async def _record_radar_and_evaluate(
        self,
        event: Message,
        chat_id: int,
        session_factory: SessionFactory | None,
        bot: Bot | None,
    ) -> None:
        """旁路：记录热度流水与评估是否触发 AI 自助讨论 (严格过滤机器人发言)"""
        try:
            is_bot = bool(event.from_user and event.from_user.is_bot)
            if is_bot:
                return
            user_id = event.from_user.id if event.from_user else 0
            await self.state_manager.record_incoming_message(
                chat_id=chat_id,
                message_id=event.message_id,
                user_id=user_id,
                is_bot=False,
            )
            await self._handle_proactive_evaluation(event, chat_id, session_factory, bot)
        except Exception as e:
            logger.warning("主动交互旁路雷达处理异常 (chat_id: %s): %s", chat_id, e)

    async def _process_group_ingestion(
        self, event: Message, current_bot: Bot | None, current_bot_id: int, session_factory: SessionFactory | None,
    ) -> None:
        """执行群消息激活校验、负责 Bot 竞选、推流及旁路雷达评估"""
        chat_id = event.chat.id
        if not await is_chat_active(self.redis, chat_id, session_factory=session_factory):
            return
        source = await self.redis.get(f"tg:chat:{chat_id}:source")
        if source in (b"userbot", "userbot"):
            return
        if not current_bot_id:
            await push_message_to_stream(
                redis_client=self.redis, message=event, stream_key=self.stream_key, is_self=False, bot_id=None,
            )
            return
        assigned_bot_id = await get_or_elect_chat_bot(
            self.redis, chat_id, current_bot_id, session_factory=session_factory,
            title=event.chat.title or "Telegram Group", is_active_fn=bot_manager.is_bot_active,
        )
        if assigned_bot_id == current_bot_id:
            await push_message_to_stream(
                redis_client=self.redis, message=event, stream_key=self.stream_key,
                is_self=False, bot_id=current_bot.id if current_bot else None,
            )
            await self._record_radar_and_evaluate(event, chat_id, session_factory, current_bot)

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
