from collections.abc import Awaitable, Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram import BaseMiddleware
from aiogram.types import Message

from src.bot.utils.chat_status import is_chat_active
from src.services.ingestion import push_message_to_stream


class RedisStreamIngestionMiddleware(BaseMiddleware):
    def __init__(
        self,
        redis_client: aioredis.Redis,
        stream_key: str = "tg:stream:messages",
    ):
        super().__init__()
        self.redis = redis_client
        self.stream_key = stream_key

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.chat.type in ("group", "supergroup"):
            chat_id = event.chat.id

            # 检查群组是否已激活，仅 is_active 为 True 的群组才入库
            session = data.get("session")
            if not await is_chat_active(self.redis, chat_id, session=session):
                return await handler(event, data)

            # 检查群组是否被配置为由 Userbot 托管导入（缓存于 Redis，默认 'bot'）
            source = await self.redis.get(f"tg:chat:{chat_id}:source")
            if source in (b"userbot", "userbot"):
                # 由 Userbot 负责入库，Bot 接入层跳过防重
                return await handler(event, data)

            # 极速推入 Redis Stream (<1ms)，依赖 Redis AOF 磁盘持久化保障
            await push_message_to_stream(
                redis_client=self.redis,
                message=event,
                stream_key=self.stream_key,
                is_self=False,
            )

        return await handler(event, data)
