import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram import BaseMiddleware, Bot
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.manager import bot_manager
from src.bot.utils.chat_status import (
    get_chat_proactive_mode,
    get_or_elect_chat_bot,
    is_chat_active,
    is_chat_proactive_enabled,
)
from src.bot.utils.invocation import is_bot_invoked_by_identity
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
    ):
        super().__init__()
        self.redis = redis_client
        self.stream_key = stream_key
        self.state_manager = state_manager or ProactiveStateManager(redis_client)
        self.radar = radar or ProactiveRadar(self.state_manager)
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

    async def _handle_proactive_evaluation(
        self,
        event: Message,
        chat_id: int,
        session: AsyncSession | None,
        bot: Bot | None,
    ) -> None:
        """评估消息是否触发 AI 自助讨论，并完成延迟任务调度"""
        if not await is_chat_proactive_enabled(self.redis, chat_id, session=session):
            return

        raw_text = event.text or ""
        is_bot = bool(event.from_user and event.from_user.is_bot)
        # 已呼叫机器人的消息会走正常问答流程，排除在主动雷达之外，避免双重触发
        is_invocation = False
        if bot is not None:
            bot_id, bot_username = await self._bot_identity(bot)
            is_invocation = is_bot_invoked_by_identity(event, bot_id, bot_username)
        if not self.radar.is_eligible_message(raw_text, is_bot=is_bot, is_invocation=is_invocation):
            return

        user_id = event.from_user.id if event.from_user else 0
        proactive_mode = await get_chat_proactive_mode(self.redis, chat_id, session=session)
        # Stage 1: 扫描 Track A/B 双轨雷达，若命中则推入延迟任务队列
        scan_res = await self.radar.scan(
            chat_id=chat_id,
            message_id=event.message_id,
            user_id=user_id,
            text=raw_text,
            proactive_mode=proactive_mode,
        )
        if not scan_res.matched or not scan_res.track:
            return

        speaker = (
            (event.from_user.full_name or event.from_user.username or "群友")
            if event.from_user
            else "群友"
        )
        # 记录触发消息自身引用的父级消息 ID (如果有)，便于后续准确向上溯源工作记忆
        reply_to_parent_id = event.reply_to_message.message_id if event.reply_to_message else None
        task_id = f"{chat_id}:{event.message_id}:{scan_res.track}"
        payload = {
            "bot_id": bot.id if bot else None,
            "chat_id": chat_id,
            "message_id": event.message_id,
            "user_id": user_id,
            "speaker": speaker,
            "text": raw_text,
            "reply_to_parent_id": reply_to_parent_id,
            "track": scan_res.track,
            "sub_type": scan_res.sub_type,
            "trigger_time": time.time(),
        }
        await self.state_manager.schedule_delayed_task(
            task_id=task_id,
            payload=payload,
            delay_seconds=scan_res.delay_seconds,
        )

    async def _record_radar_and_evaluate(
        self,
        event: Message,
        chat_id: int,
        session: AsyncSession | None,
        bot: Bot | None,
    ) -> None:
        """旁路：记录热度流水与评估是否触发 AI 自助讨论 (严格过滤机器人发言)"""
        try:
            is_bot = bool(event.from_user and event.from_user.is_bot)
            if not is_bot:
                user_id = event.from_user.id if event.from_user else 0
                await self.state_manager.record_incoming_message(
                    chat_id=chat_id,
                    message_id=event.message_id,
                    user_id=user_id,
                    is_bot=False,
                )
                await self._handle_proactive_evaluation(event, chat_id, session, bot)
        except Exception as e:
            logger.warning("主动交互旁路雷达处理异常 (chat_id: %s): %s", chat_id, e)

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
            chat_id = event.chat.id
            session = data.get("session")

            # 1. 检查群组是否已激活，仅 is_active 为 True 的群组才入库
            if not await is_chat_active(self.redis, chat_id, session=session):
                return await handler(event, data)

            # 2. 检查群组是否被配置为由 Userbot 托管导入（默认 'bot'）
            source = await self.redis.get(f"tg:chat:{chat_id}:source")
            if source in (b"userbot", "userbot"):
                return await handler(event, data)

            # 3. 顶层原子竞选负责 Bot：仅中选的主负责 Bot 享有推流与雷达触发权限，杜绝重复做工
            if not current_bot_id:
                await push_message_to_stream(
                    redis_client=self.redis,
                    message=event,
                    stream_key=self.stream_key,
                    is_self=False,
                    bot_id=None,
                )
                return await handler(event, data)

            title = event.chat.title or "Telegram Group"
            assigned_bot_id = await get_or_elect_chat_bot(
                self.redis,
                chat_id,
                current_bot_id,
                session=session,
                title=title,
                is_active_fn=bot_manager.is_bot_active,
            )
            if assigned_bot_id == current_bot_id:
                await push_message_to_stream(
                    redis_client=self.redis,
                    message=event,
                    stream_key=self.stream_key,
                    is_self=False,
                    bot_id=current_bot.id if current_bot else None,
                )
                await self._record_radar_and_evaluate(event, chat_id, session, current_bot)

        return await handler(event, data)
