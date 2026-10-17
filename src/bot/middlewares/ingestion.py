import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram import BaseMiddleware, Bot
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.utils.chat_status import (
    get_chat_proactive_mode,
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
        # bot 身份缓存：避免每条消息多一次 get_me() HTTPS 调用
        self._bot_id: int | None = None
        self._bot_username: str = ""

    async def _bot_identity(self, bot: Bot) -> tuple[int, str]:
        if self._bot_id is None:
            me = await bot.get_me()
            self._bot_id = me.id
            self._bot_username = (me.username or "").lower()
        return self._bot_id, self._bot_username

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
        if not self.radar.is_eligible_message(
            raw_text, is_bot=is_bot, is_invocation=is_invocation
        ):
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
        reply_to_parent_id = (
            event.reply_to_message.message_id if event.reply_to_message else None
        )
        task_id = f"{chat_id}:{event.message_id}:{scan_res.track}"
        payload = {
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

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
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

            # 3. 极速推入 Redis Stream (<1ms)，依赖 Redis AOF 磁盘持久化保障
            await push_message_to_stream(
                redis_client=self.redis,
                message=event,
                stream_key=self.stream_key,
                is_self=False,
            )

            # 4. 旁路：记录热度流水与评估是否触发 AI 自助讨论 (严格过滤机器人发言)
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
                    await self._handle_proactive_evaluation(
                        event, chat_id, session, data.get("bot")
                    )
            except Exception as e:
                logger.warning("主动交互旁路雷达处理异常 (chat_id: %s): %s", chat_id, e)

        return await handler(event, data)
