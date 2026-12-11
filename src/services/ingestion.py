import logging
from typing import Any

import redis.asyncio as aioredis
from aiogram.types import Message as TgMessage

from src.bot.utils.normalizer import extract_message_payload, serialize_stream_payload
from src.config import settings
from src.db.redis import get_redis_client
from src.services.global_config import get_global_config
from src.utils.stream import retention_minid

logger = logging.getLogger("memoflow.services.ingestion")


class IngestionService:
    """消息摄入流服务（Redis Stream 生产者）

    专门负责将 Telegram 群聊消息（包括外部用户发言与智能体自身回复）
    提取标准化元数据、序列化后极速推入 Redis 消息缓冲总线。
    """

    def __init__(
        self,
        redis_client: aioredis.Redis | None = None,
        stream_key: str | None = None,
    ):
        self._redis = redis_client
        self._stream_key = stream_key

    @property
    def stream_key(self) -> str:
        return self._stream_key or settings.REDIS_STREAM_KEY

    def _get_redis(self, client_override: aioredis.Redis | None = None) -> aioredis.Redis:
        return client_override or self._redis or get_redis_client()

    async def push_message_to_stream(
        self,
        message: TgMessage,
        redis_client: aioredis.Redis | None = None,
        stream_key: str | None = None,
        is_self: bool = False,
        reply_to_message_id: int | None = None,
        text_override: str | None = None,
        bot_id: int | None = None,
        is_invocation: bool = False,
        media_meta_extra: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """提取消息并极速推入 Redis Stream 缓冲总线 (<1ms)"""
        payload = extract_message_payload(
            message, is_self=is_self, bot_id=bot_id, is_invocation=is_invocation
        )
        if text_override is not None:
            payload["text"] = text_override
        if reply_to_message_id is not None and not payload["reply_to_message_id"]:
            payload["reply_to_message_id"] = str(reply_to_message_id)
        if media_meta_extra:
            existing_meta = payload.get("media_meta")
            merged_meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
            merged_meta.update(media_meta_extra)
            payload["media_meta"] = merged_meta

        stream_data = serialize_stream_payload(payload)
        target_stream = stream_key or self.stream_key
        r = self._get_redis(redis_client)
        # 写入时按时间裁剪 (MINID)，只保留最近 N 天的消息，防止 stream 无限增长
        await r.xadd(
            target_stream,
            stream_data,
            minid=retention_minid(get_global_config().redis_stream_retention_days),
            approximate=True,
        )
        return stream_data


# 单例与便捷模块函数
default_ingestion_service = IngestionService()


async def push_message_to_stream(
    redis_client: aioredis.Redis,
    message: TgMessage,
    stream_key: str | None = None,
    is_self: bool = False,
    reply_to_message_id: int | None = None,
    text_override: str | None = None,
    bot_id: int | None = None,
    is_invocation: bool = False,
    media_meta_extra: dict[str, Any] | None = None,
) -> dict[str, str]:
    """快捷推流函数，直接复用 IngestionService 逻辑"""
    return await default_ingestion_service.push_message_to_stream(
        message=message,
        redis_client=redis_client,
        stream_key=stream_key,
        is_self=is_self,
        reply_to_message_id=reply_to_message_id,
        text_override=text_override,
        bot_id=bot_id,
        is_invocation=is_invocation,
        media_meta_extra=media_meta_extra,
    )
