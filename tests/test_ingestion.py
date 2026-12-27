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

    from tests.conftest import FakeSessionFactory

    session_factory = FakeSessionFactory(mock_session)

    worker = StreamIngestionWorker(
        redis_client=fake_redis,
        session_factory=session_factory,
        stream_key="tg:stream:messages",
    )
    await worker.setup_group()

    processed = await worker.process_batch(count=10)
    assert processed == 1
    # 验证执行了 3 次 execute (Chat upsert, User upsert 查询与 Message insert) 及 UoW begin 提交
    assert mock_session.execute.call_count >= 3
    assert session_factory.begin_count == 1
    assert session_factory.commit_count == 1


def _make_worker_with_mock_db(fake_redis, stream_key="tg:stream:messages"):
    """构造带 mock DB 会话的 ingestion worker（复用 FakeSessionFactory UoW）"""
    mock_session = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = []
    mock_session.execute = AsyncMock(return_value=mock_res)

    from tests.conftest import FakeSessionFactory

    session_factory = FakeSessionFactory(mock_session)
    worker = StreamIngestionWorker(
        redis_client=fake_redis,
        session_factory=session_factory,
        stream_key=stream_key,
    )
    return worker, session_factory


@pytest.mark.asyncio
async def test_ingestion_worker_drain_pending_on_startup(fake_redis):
    """模拟崩溃场景：消息已投递（pending）但没 ack，重启后 drain_pending 应重放并 ack"""
    stream_key = "tg:stream:messages"
    group = "db_ingest_group"

    await fake_redis.xgroup_create(stream_key, group, id="0", mkstream=True)
    await fake_redis.xadd(
        stream_key,
        {
            "chat_id": "-100111",
            "chat_title": "AI Group",
            "message_id": "201",
            "user_id": "301",
            "username": "tester",
            "full_name": "Tester",
            "reply_to_message_id": "",
            "text": "Testing pending recovery",
            "media_type": "text",
            "media_meta": "{}",
            "created_at": "2026-09-18T10:00:00",
            "is_bot": "0",
            "is_self": "0",
        },
    )
    # 用 worker_1 投递但故意不 ack，模拟崩溃前状态
    delivered = await fake_redis.xreadgroup(
        group, "worker_1", streams={stream_key: ">"}, count=10
    )
    assert delivered and delivered[0][1], "消息应已投递"
    # 投递后未 ack：直接读 pending 历史应能看到它
    pending_read = await fake_redis.xreadgroup(
        group, "worker_1", streams={stream_key: "0"}, count=10
    )
    assert pending_read and pending_read[0][1], "应有 1 条 pending"

    # 新 worker（同消费者名）启动时重放 pending
    worker, session_factory = _make_worker_with_mock_db(fake_redis, stream_key)
    recovered = await worker.drain_pending(count=10)

    assert recovered == 1
    assert session_factory.commit_count == 1
    # 重放后 pending 清空（已 xack）：再读 pending 历史为空，且 drain 返回 0
    pending_read = await fake_redis.xreadgroup(
        group, "worker_1", streams={stream_key: "0"}, count=10
    )
    assert not pending_read or not pending_read[0][1]
    assert await worker.drain_pending(count=10) == 0


@pytest.mark.asyncio
async def test_middleware_handles_bot_me_failure_gracefully(fake_redis):
    chat_id = -100999888777
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    await fake_redis.set(f"tg:chat:{chat_id}:bot_id", "42")

    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis, stream_key="tg:stream:messages")
    handler = AsyncMock(return_value="ok")
    mock_bot = MagicMock()
    mock_bot.id = 42
    mock_bot.me = AsyncMock(side_effect=RuntimeError("telegram timeout"))

    event = Message.model_construct(
        message_id=777,
        date=datetime(2026, 9, 18, 12, 0, 0),
        chat=TgChat(id=chat_id, type="supergroup", title="Resilient Group"),
        from_user=TgUser(id=123, is_bot=False, first_name="Bob"),
        text="hello still works",
        photo=None,
        document=None,
        voice=None,
        sticker=None,
        video=None,
        caption=None,
        reply_to_message=None,
        forward_origin=None,
    )

    res = await middleware(handler, event, {"bot": mock_bot})
    assert res == "ok"
    assert len(fake_redis.streams["tg:stream:messages"]) == 1
    _, fields = fake_redis.streams["tg:stream:messages"][0]
    assert fields["text"] == "hello still works"
    assert fields["is_invocation"] == "0"


def _make_raw_event(**overrides):
    event = MagicMock()
    event.chat.id = overrides.get("chat_id", -100123456789)
    event.chat.title = overrides.get("chat_title", "Test Group")
    event.message_id = overrides.get("message_id", 101)
    event.from_user.id = overrides.get("user_id", 42)
    event.from_user.username = overrides.get("username", "alice")
    event.from_user.full_name = overrides.get("full_name", "Alice Wonder")
    event.from_user.is_bot = overrides.get("is_bot", False)
    event.reply_to_message = overrides.get("reply_to_message", None)
    event.text = overrides.get("text", "Hello world")
    event.caption = overrides.get("caption", None)
    event.photo = overrides.get("photo", None)
    event.document = overrides.get("document", None)
    event.voice = overrides.get("voice", None)
    event.sticker = overrides.get("sticker", None)
    event.video = overrides.get("video", None)
    event.forward_origin = None
    event.date = datetime(2026, 9, 18, 12, 0, 0)
    return event


def test_extract_message_payload_media_and_reply_variants():
    """验证 extract_message_payload 对纯文本、图片、文档、语音及自发回复的规范化抽取。"""
    from src.bot.utils.normalizer import extract_message_payload

    plain = extract_message_payload(_make_raw_event())
    assert plain["chat_id"] == "-100123456789"
    assert plain["media_type"] == "text"
    assert plain["text"] == "Hello world"
    assert plain["is_bot"] == "0" and plain["is_self"] == "0"

    photo = extract_message_payload(
        _make_raw_event(
            text=None,
            caption="Look at this chart",
            photo=[MagicMock(file_id="photo_123", file_unique_id="u_123", width=800, height=600)],
        )
    )
    assert photo["media_type"] == "photo"
    assert photo["text"] == "Look at this chart"
    assert photo["media_meta"]["file_id"] == "photo_123"
    assert photo["media_meta"]["width"] == 800

    doc = extract_message_payload(
        _make_raw_event(
            text=None,
            document=MagicMock(
                file_id="doc_456",
                file_name="architecture.pdf",
                file_size=10240,
                mime_type="application/pdf",
            ),
        )
    )
    assert doc["media_type"] == "document"
    assert doc["text"] == "[文档: architecture.pdf]"
    assert doc["media_meta"]["file_name"] == "architecture.pdf"

    voice = extract_message_payload(
        _make_raw_event(
            text=None,
            reply_to_message=MagicMock(message_id=101),
            voice=MagicMock(file_id="voice_789", duration=15),
        )
    )
    assert voice["media_type"] == "voice"
    assert voice["text"] == "[语音留言]"
    assert voice["reply_to_message_id"] == "101"
    assert voice["media_meta"]["duration"] == 15

    self_reply = extract_message_payload(
        _make_raw_event(is_bot=True, reply_to_message=MagicMock(message_id=101), text="Bot answer"),
        is_self=True,
    )
    assert self_reply["is_bot"] == "1"
    assert self_reply["is_self"] == "1"
    assert self_reply["reply_to_message_id"] == "101"


@pytest.mark.asyncio
async def test_push_message_to_stream_overrides_and_media_meta_extra():
    """验证 IngestionService 与 push_message_to_stream 的 is_self/reply_to/text_override/media_meta_extra 透传。"""
    from src.services.ingestion import IngestionService, push_message_to_stream

    mock_redis = AsyncMock()
    service = IngestionService(redis_client=mock_redis, stream_key="tg:test:stream")
    data = await service.push_message_to_stream(_make_raw_event(message_id=555, text="Via service"))
    key, fields = mock_redis.xadd.call_args[0]
    assert key == "tg:test:stream"
    assert fields == data and fields["message_id"] == "555" and fields["is_self"] == "0"

    mock_redis.xadd.reset_mock()
    bot_event = _make_raw_event(message_id=557, is_bot=True, text="Rendered Plain Text")
    stream_data = await push_message_to_stream(
        redis_client=mock_redis,
        message=bot_event,
        stream_key="tg:custom:stream",
        is_self=True,
        reply_to_message_id=555,
        text_override="**Markdown Original Text**",
        media_meta_extra={"is_proactive": True, "proactive_trigger": "system_one"},
    )
    key, fields = mock_redis.xadd.call_args[0]
    assert key == "tg:custom:stream"
    assert fields["is_self"] == "1" and fields["is_bot"] == "1"
    assert fields["reply_to_message_id"] == "555"
    assert fields["text"] == stream_data["text"] == "**Markdown Original Text**"
    assert '"is_proactive": true' in stream_data["media_meta"]
    assert '"proactive_trigger": "system_one"' in stream_data["media_meta"]

