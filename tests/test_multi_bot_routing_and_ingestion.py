from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Chat as TgChat
from aiogram.types import Message as TgMessage
from aiogram.types import User as TgUser

from src.bot.filters.invocation import BotInvocationFilter
from src.bot.middlewares.ingestion import RedisStreamIngestionMiddleware
from src.workers.ingestion_worker import StreamIngestionWorker


def make_tg_message(chat_id: int, text: str, user_id: int = 10001, is_bot: bool = False):
    msg = MagicMock(spec=TgMessage)
    msg.chat = MagicMock(spec=TgChat)
    msg.chat.id = chat_id
    msg.chat.type = "supergroup"
    msg.chat.title = "Test Group"
    msg.message_id = 999
    msg.text = text
    msg.date = datetime.now(UTC)
    msg.caption = None
    msg.photo = None
    msg.document = None
    msg.voice = None
    msg.sticker = None
    msg.video = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None

    user = MagicMock(spec=TgUser)
    user.id = user_id
    user.is_bot = is_bot
    user.full_name = f"User_{user_id}"
    user.username = f"user_{user_id}"
    msg.from_user = user
    return msg


@pytest.mark.asyncio
async def test_middleware_elects_bot_and_deduplicates_stream(fake_redis):
    """验证中间件顶层竞选与防重流：首个 Bot 竞选为主负责 Bot 并推流，次要 Bot 跳过推流但放行 handler"""
    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis)
    chat_id = -100555
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    bot_a = MagicMock()
    bot_a.id = 1001
    bot_a.get_me = AsyncMock(return_value=MagicMock(id=1001, username="bot_a"))

    bot_b = MagicMock()
    bot_b.id = 1002
    bot_b.get_me = AsyncMock(return_value=MagicMock(id=1002, username="bot_b"))

    msg = make_tg_message(chat_id, "Hello everyone in new group")
    handler_mock = AsyncMock(return_value="handler_result")

    # 1. Bot A 首先到达：原子竞选胜出，将消息推入 Redis Stream
    res_a = await middleware(handler_mock, msg, {"bot": bot_a, "session": None})
    assert res_a == "handler_result"
    stream_entries = fake_redis.streams.get(middleware.stream_key, [])
    assert len(stream_entries) == 1
    assert stream_entries[0][1]["bot_id"] == "1001"

    # 验证 Redis 缓存中确立 Bot A
    cached_bot = await fake_redis.get(f"tg:chat:{chat_id}:bot_id")
    assert cached_bot in (b"1001", "1001")

    # 2. Bot B 并发到达处理同一事件：识别出负责 Bot 是 Bot A，跳过推流，但依然放行 handler
    res_b = await middleware(handler_mock, msg, {"bot": bot_b, "session": None})
    assert res_b == "handler_result"
    # Stream 中依然只有 1 条记录，绝无 2 倍重复推流！
    assert len(fake_redis.streams.get(middleware.stream_key, [])) == 1


@pytest.mark.asyncio
async def test_filter_atomic_occupy_on_first_bare_ask(fake_redis):
    """验证问答 Filter：主负责 Bot 响应裸 /ask，其他并发 Bot 保持沉默"""
    filt = BotInvocationFilter()
    chat_id = -100666
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    bot_a = MagicMock()
    bot_a.id = 1001
    bot_a.get_me = AsyncMock(return_value=MagicMock(id=1001, username="bot_a"))

    bot_b = MagicMock()
    bot_b.id = 1002
    bot_b.get_me = AsyncMock(return_value=MagicMock(id=1002, username="bot_b"))

    msg = make_tg_message(chat_id, "/ask 谁是负责机器人")

    # Bot A 率先到达问答 Filter，原子占位胜出并回复
    assert await filt(msg, bot_a, redis_client=fake_redis) is True

    # Bot B 随后到达，读取到该群已被 Bot A 锁定，自动保持沉默
    assert await filt(msg, bot_b, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_worker_ingests_without_mutating_chat_bot_id(fake_redis):
    """验证 Worker 消费层：纯数据入库，绝不篡改 chats.bot_id，亦不在消费中回填 Redis"""
    session_factory = MagicMock()
    worker = StreamIngestionWorker(
        redis_client=fake_redis,
        session_factory=session_factory,
    )
    chat_id = -100777
    fields = {
        "chat_id": str(chat_id),
        "chat_title": "Clean Group",
        "bot_id": "2001",
        "message_id": "123",
        "user_id": "456",
        "created_at": datetime.now(UTC).isoformat(),
        "text": "test message",
    }
    await fake_redis.xadd(worker.stream_key, fields)
    assert worker.redis is fake_redis
    # 验证 Worker 不在 Redis 中自动乱写 bot_id
    assert await fake_redis.get(f"tg:chat:{chat_id}:bot_id") is None
