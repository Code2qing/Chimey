from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import Chat as TgChat
from aiogram.types import Message
from aiogram.types import User as TgUser

from src.bot.middlewares.ingestion import RedisStreamIngestionMiddleware
from src.services.proactive.state import ProactiveStateManager
from src.workers.ingestion_worker import StreamIngestionWorker


def _is_delayed_queue_key_absent(fake_redis) -> bool:
    return ProactiveStateManager.DELAYED_QUEUE_KEY not in fake_redis.sorted_sets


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


# ---------- is_bot_invoked 搬迁等价性 ----------


def _invocation_msg(text, message_id=701, reply_to_bot=False):
    from aiogram.types import MessageEntity

    reply = None
    if reply_to_bot:
        reply = Message.model_construct(
            message_id=message_id - 1,
            from_user=TgUser(id=999, is_bot=True, first_name="TestBot", username="testbot"),
        )
    return Message.model_construct(
        message_id=message_id,
        date=datetime(2026, 9, 18, 10, 0, 0),
        chat=TgChat(id=-100987654321, type="supergroup", title="Tech Group"),
        from_user=TgUser(id=111, is_bot=False, first_name="User", username="user1"),
        text=text,
        entities=[MessageEntity(type="mention", offset=0, length=8)] if text.startswith("@testbot") else None,
        reply_to_message=reply,
    )


@pytest.mark.asyncio
async def test_is_bot_invoked_moved_to_utils_equivalent():
    """is_bot_invoked 已搬迁至 utils；re-export 为同一对象；纯函数版本行为一致"""
    from src.bot.filters.invocation import is_bot_invoked as reexported
    from src.bot.utils.invocation import is_bot_invoked, is_bot_invoked_by_identity

    assert reexported is is_bot_invoked

    bot = MagicMock()
    bot.get_me = AsyncMock(return_value=MagicMock(id=999, username="TestBot"))

    cases = [
        ("@testbot 请问这个怎么解决", True),
        ("/ask 今天天气怎么样", True),
        ("请问这个怎么解决", False),
        ("今天天气不错", False),
    ]
    for text, expected in cases:
        msg = _invocation_msg(text)
        assert await is_bot_invoked(msg, bot) is expected, text
        assert is_bot_invoked_by_identity(msg, 999, "testbot") is expected, text

    # 回复 bot 的发言也算呼叫
    reply_msg = _invocation_msg("这个呢？", reply_to_bot=True)
    assert await is_bot_invoked(reply_msg, bot) is True
    assert is_bot_invoked_by_identity(reply_msg, 999, "testbot") is True


# ---------- 主动雷达防双重触发 ----------


@pytest.mark.asyncio
async def test_middleware_tags_invocation_without_running_proactive_radar(fake_redis):
    """接入层只负责极速推流与标记 is_invocation，不再在中间件内同步触发主动雷达。"""
    chat_id = -100987654321
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    await fake_redis.set(f"tg:chat:{chat_id}:proactive_enabled", "1")

    middleware = RedisStreamIngestionMiddleware(
        redis_client=fake_redis,
        stream_key="tg:stream:messages",
    )
    handler = AsyncMock(return_value="handled")
    bot = MagicMock()
    bot.id = 999
    bot.get_me = AsyncMock(return_value=MagicMock(id=999, username="TestBot"))
    data = {"bot": bot}

    await middleware(handler, _invocation_msg("@testbot 请问这个报错怎么解决", message_id=801), data)
    await middleware(handler, _invocation_msg("请问这个报错怎么解决", message_id=802), data)

    stream_entries = fake_redis.streams["tg:stream:messages"]
    assert len(stream_entries) == 2
    assert stream_entries[0][1]["is_invocation"] == "1"
    assert stream_entries[1][1]["is_invocation"] == "0"
    assert _is_delayed_queue_key_absent(fake_redis)


@pytest.mark.asyncio
async def test_middleware_handles_get_me_failure_gracefully(fake_redis):
    chat_id = -100999888777
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    await fake_redis.set(f"tg:chat:{chat_id}:primary_bot", "42")

    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis, stream_key="tg:stream:messages")
    handler = AsyncMock(return_value="ok")
    mock_bot = MagicMock()
    mock_bot.id = 42
    mock_bot.get_me = AsyncMock(side_effect=RuntimeError("telegram timeout"))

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
