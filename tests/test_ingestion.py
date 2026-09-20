from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Chat as TgChat
from aiogram.types import Message
from aiogram.types import User as TgUser

from src.bot.middlewares.ingestion import RedisStreamIngestionMiddleware
from src.workers.ingestion_worker import StreamIngestionWorker


@pytest.mark.asyncio
async def test_middleware_ingest_bot_source(fake_redis):
    chat_id = -100987654321
    # 启用群组
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis, stream_key="tg:stream:messages")

    handler = AsyncMock(return_value="handled")

    event = Message.model_construct(
        message_id=555,
        date=datetime(2026, 9, 18, 10, 0, 0),
        chat=TgChat(id=chat_id, type="supergroup", title="Tech Group"),
        from_user=TgUser(id=111, is_bot=False, first_name="User", last_name="One", username="user1"),
        text="Hello stream",
        photo=None,
        document=None,
        voice=None,
        sticker=None,
        video=None,
        caption=None,
        reply_to_message=None,
        forward_origin=None,
    )

    res = await middleware(handler, event, {})

    assert res == "handled"
    assert "tg:stream:messages" in fake_redis.streams
    assert len(fake_redis.streams["tg:stream:messages"]) == 1
    msg_id, fields = fake_redis.streams["tg:stream:messages"][0]
    assert fields["chat_id"] == str(chat_id)
    assert fields["text"] == "Hello stream"


@pytest.mark.asyncio
async def test_middleware_skip_inactive_chat(fake_redis):
    chat_id = -100987654321
    # 未激活群组
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "0")

    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis, stream_key="tg:stream:messages")
    handler = AsyncMock(return_value="handled")

    event = Message.model_construct(
        message_id=557,
        date=datetime(2026, 9, 18, 10, 0, 0),
        chat=TgChat(id=chat_id, type="supergroup", title="Tech Group"),
        from_user=TgUser(id=111, is_bot=False, first_name="User", last_name="One"),
        text="Inactive message",
    )

    res = await middleware(handler, event, {})

    assert res == "handled"
    # 未激活群组不入库
    assert "tg:stream:messages" not in fake_redis.streams


@pytest.mark.asyncio
async def test_middleware_skip_userbot_source(fake_redis):
    chat_id = -100987654321
    # 启用群组但导入源为 userbot
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    await fake_redis.set(f"tg:chat:{chat_id}:source", "userbot")

    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis, stream_key="tg:stream:messages")
    handler = AsyncMock(return_value="handled")

    event = Message.model_construct(
        message_id=556,
        date=datetime(2026, 9, 18, 10, 0, 0),
        chat=TgChat(id=chat_id, type="supergroup", title="Tech Group"),
        from_user=TgUser(id=111, is_bot=False, first_name="User", last_name="One"),
        text="Userbot message",
    )

    res = await middleware(handler, event, {})

    assert res == "handled"
    # 没有写入 stream
    assert "tg:stream:messages" not in fake_redis.streams


@pytest.mark.asyncio
async def test_ingestion_worker_process_batch(fake_redis):
    # 向 Redis stream 预先推入一条消息
    await fake_redis.xadd(
        "tg:stream:messages",
        {
            "chat_id": "-100111",
            "chat_title": "AI Group",
            "message_id": "201",
            "user_id": "301",
            "username": "tester",
            "full_name": "Tester",
            "reply_to_message_id": "",
            "text": "Testing ingestion",
            "media_type": "text",
            "media_meta": "{}",
            "created_at": "2026-09-18T10:00:00",
            "is_bot": "0",
            "is_self": "0",
        },
    )

    mock_session = AsyncMock()
    # 模拟 execute 返回具有 scalars().all() 的结果对象
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = []
    mock_session.execute = AsyncMock(return_value=mock_res)
    mock_session.commit = AsyncMock()

    class SessionContext:
        async def __aenter__(self):
            return mock_session

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    session_factory = MagicMock(return_value=SessionContext())

    worker = StreamIngestionWorker(
        redis_client=fake_redis,
        session_factory=session_factory,
        stream_key="tg:stream:messages",
    )

    processed = await worker.process_batch(count=10)
    assert processed == 1
    # 验证执行了 3 次 execute (Chat upsert, User upsert 查询与 Message insert) 及 commit
    assert mock_session.execute.call_count >= 3
    mock_session.commit.assert_called_once()
