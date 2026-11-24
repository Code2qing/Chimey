import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import Chat as TgChat
from aiogram.types import Message as TgMessage
from aiogram.types import User as TgUser

from src.bot.filters.invocation import BotInvocationFilter
from src.bot.manager import bot_manager
from src.bot.middlewares.ingestion import RedisStreamIngestionMiddleware
from src.bot.utils.chat_status import _persist_chat_bot_id, get_or_elect_chat_bot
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
async def test_middleware_elects_bot_and_deduplicates_stream(fake_redis, fake_session_factory):
    """验证中间件顶层竞选与防重流：两个 Bot 并发到达，原子竞选决出一人推流，另一人跳过但放行 handler"""
    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis)
    chat_id = -100555
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    bot_a = MagicMock()
    bot_a.id = 1001
    bot_a.me = AsyncMock(return_value=MagicMock(id=1001, username="bot_a"))

    bot_b = MagicMock()
    bot_b.id = 1002
    bot_b.me = AsyncMock(return_value=MagicMock(id=1002, username="bot_b"))

    bot_manager.register_bot_instance(bot_a, 1001, "bot_a")
    bot_manager.register_bot_instance(bot_b, 1002, "bot_b")

    msg = make_tg_message(chat_id, "Hello everyone in new group")
    handler_mock = AsyncMock(return_value="handler_result")

    # 使用 asyncio.gather 模拟 Bot A 与 Bot B 真正并发到达
    with (
        patch("src.bot.utils.chat_status._persist_chat_bot_id", new_callable=AsyncMock),
        patch(
            "src.bot.utils.chat_status.default_chat_repo.get_chat",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        res_a, res_b = await asyncio.gather(
            middleware(handler_mock, msg, {"bot": bot_a, "session_factory": fake_session_factory}),
            middleware(handler_mock, msg, {"bot": bot_b, "session_factory": fake_session_factory}),
        )

    assert res_a == "handler_result"
    assert res_b == "handler_result"

    # Stream 中确保证明只有 1 条记录，绝无 2 倍重复推流！
    stream_entries = fake_redis.streams.get(middleware.stream_key, [])
    assert len(stream_entries) == 1
    assert stream_entries[0][1]["bot_id"] in ("1001", "1002")


@pytest.mark.asyncio
async def test_persist_chat_bot_id_rolls_back_on_error(fake_session_factory):
    """验证 _persist_chat_bot_id 使用独立 begin() 写事务并在异常时自动回滚"""
    with patch(
        "src.bot.utils.chat_status.default_chat_repo.update_bot_id",
        side_effect=Exception("DB Foreign Key constraint error"),
    ):
        await _persist_chat_bot_id(
            chat_id=-100123, bot_id=1001, session_factory=fake_session_factory
        )

    assert fake_session_factory.begin_count == 1
    assert fake_session_factory.rollback_count == 1
    assert fake_session_factory.commit_count == 0


@pytest.mark.asyncio
async def test_get_or_elect_chat_bot_self_heals_when_assigned_bot_inactive(fake_redis):
    """验证当旧归属 Bot 失效/停用时，get_or_elect_chat_bot 自动清理过期缓存并由当前活跃 Bot 重新竞选接管"""
    chat_id = -100888
    # 模拟 Redis 缓存了失效的旧 Bot 999
    await fake_redis.set(f"tg:chat:{chat_id}:bot_id", "999")

    # 定义活跃判定：仅 1002 为当前活跃 Bot，999 已失效
    is_active = lambda bid: bid == 1002  # noqa: E731

    with patch("src.bot.utils.chat_status._persist_chat_bot_id", new_callable=AsyncMock) as mock_p:
        winner = await get_or_elect_chat_bot(
            redis_client=fake_redis,
            chat_id=chat_id,
            current_bot_id=1002,
            is_active_fn=is_active,
        )

    # 验证旧缓存 999 被清退，新活跃 Bot 1002 成功胜出并写透持久化
    assert winner == 1002
    mock_p.assert_awaited_once()
    cached = await fake_redis.get(f"tg:chat:{chat_id}:bot_id")
    val = cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
    assert val == "1002"


@pytest.mark.asyncio
async def test_elect_bot_cache_has_ttl_and_re_elects_after_expiry(fake_redis, fake_session_factory):
    """S1 回归：竞选胜者键带 TTL=3600（脏状态有界）；DB 写透失败后 TTL 到期即重读 DB 重选，不再永久命中脏缓存"""
    from src.bot.utils.chat_status import CHAT_CACHE_TTL_SECONDS

    chat_id = -1001
    key = f"tg:chat:{chat_id}:bot_id"
    with (
        patch(
            "src.bot.utils.chat_status.default_chat_repo.get_chat",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_get_chat,
        patch(
            "src.bot.utils.chat_status.default_chat_repo.update_bot_id",
            side_effect=Exception("DB down"),
        ),
    ):
        winner1 = await get_or_elect_chat_bot(
            redis_client=fake_redis,
            chat_id=chat_id,
            current_bot_id=777,
            session_factory=fake_session_factory,
        )
        assert winner1 == 777
        assert fake_redis.ttls.get(key) == CHAT_CACHE_TTL_SECONDS == 3600
        assert fake_session_factory.begin_count == 1

        # 模拟 TTL 到期（FakeRedis 不自动过期，删键即模拟到期后的状态）
        await fake_redis.delete(key)
        calls_before = mock_get_chat.await_count
        winner2 = await get_or_elect_chat_bot(
            redis_client=fake_redis,
            chat_id=chat_id,
            current_bot_id=888,
            session_factory=fake_session_factory,
        )
        assert winner2 == 888
        assert mock_get_chat.await_count > calls_before  # 第二次调用重读 DB，未命中脏缓存
        assert fake_session_factory.begin_count == 2


@pytest.mark.asyncio
async def test_filter_atomic_occupy_on_first_bare_ask(fake_redis):
    """验证问答 Filter：主负责 Bot 响应裸 /ask，其他并发 Bot 保持沉默"""
    filt = BotInvocationFilter()
    chat_id = -100666
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    bot_a = MagicMock()
    bot_a.id = 1001
    bot_a.me = AsyncMock(return_value=MagicMock(id=1001, username="bot_a"))

    bot_b = MagicMock()
    bot_b.id = 1002
    bot_b.me = AsyncMock(return_value=MagicMock(id=1002, username="bot_b"))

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


@pytest.mark.asyncio
async def test_middleware_marks_invocation_for_other_managed_bots_and_blocks_stage0(fake_redis):
    """多 Bot 同群时，主服务 Bot 推流应识别对其他纳管 Bot 的艾特/回复并打标 is_invocation=1，确保 Stage 0 拦截。"""
    from aiogram.types import ForumTopicCreated, MessageEntity

    from src.db.models import Chat
    from src.services.proactive.radar import ProactiveRadar
    from src.services.proactive.state import ProactiveStateManager
    from src.workers.proactive_stream import ProactiveStreamEvaluator

    middleware = RedisStreamIngestionMiddleware(redis_client=fake_redis)
    chat_id = -100901
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    await fake_redis.set(f"tg:chat:{chat_id}:bot_id", "1001")

    bot_a = MagicMock()
    bot_a.id = 1001
    bot_a.me = AsyncMock(return_value=MagicMock(id=1001, username="bot_a"))

    bot_b = MagicMock()
    bot_b.id = 1002
    bot_b.me = AsyncMock(return_value=MagicMock(id=1002, username="bot_b"))

    bot_manager.register_bot_instance(bot_a, 1001, "bot_a")
    bot_manager.register_bot_instance(bot_b, 1002, "bot_b")

    handler_mock = AsyncMock(return_value="ok")

    # 1. 艾特副 Bot (@bot_b)
    msg_mention_b = make_tg_message(chat_id, "@bot_b 请问这个报错怎么排查？")
    msg_mention_b.message_id = 101

    # 2. 回复副 Bot 的发言
    msg_reply_b = make_tg_message(chat_id, "请问怎么配置才不会报错？")
    msg_reply_b.message_id = 102
    reply_b = MagicMock()
    reply_b.from_user = MagicMock(id=1002, is_bot=True, username="bot_b")
    reply_b.forum_topic_created = None
    msg_reply_b.reply_to_message = reply_b

    # 3. text_mention 指向副 Bot
    msg_text_mention_b = make_tg_message(chat_id, "BotB 请问这个怎么修？")
    msg_text_mention_b.message_id = 103
    msg_text_mention_b.entities = [
        MessageEntity(
            type="text_mention",
            offset=0,
            length=4,
            user=TgUser(id=1002, is_bot=True, first_name="BotB", username="bot_b"),
        )
    ]

    # 4. 回复第三方外部 Bot（非纳管 Bot）：不应打标 is_invocation
    msg_reply_external = make_tg_message(chat_id, "请问这条推送怎么解决？")
    msg_reply_external.message_id = 104
    reply_ext = MagicMock()
    reply_ext.from_user = MagicMock(id=9999, is_bot=True, username="rss_bot")
    reply_ext.forum_topic_created = None
    msg_reply_external.reply_to_message = reply_ext

    # 5. Forum Topic 内无回复直接发言（自动挂载了 Bot 创建的话题服务消息）：不应误判为回复 Bot
    msg_topic = make_tg_message(chat_id, "请问大家平时用什么数据库？")
    msg_topic.message_id = 105
    reply_topic = MagicMock()
    reply_topic.from_user = MagicMock(id=1002, is_bot=True, username="bot_b")
    reply_topic.forum_topic_created = ForumTopicCreated(name="General", icon_color=0)
    msg_topic.reply_to_message = reply_topic

    for msg in (
        msg_mention_b,
        msg_reply_b,
        msg_text_mention_b,
        msg_reply_external,
        msg_topic,
    ):
        await middleware(handler_mock, msg, {"bot": bot_a})

    entries = fake_redis.streams[middleware.stream_key]
    assert len(entries) == 5
    assert [e[1]["is_invocation"] for e in entries] == ["1", "1", "1", "0", "0"]

    # 验证与 Stage 0 (ProactiveStreamEvaluator) 联动：前三条被 Stage 0 直接拦截
    chat_obj = Chat(
        chat_id=chat_id,
        title="Test Group",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_cooldown_utility=1800,
        proactive_cooldown_banter=7200,
        proactive_min_message_gap=1,
        proactive_max_daily_banter=3,
        proactive_quiet_hours=None,
        timezone="Asia/Shanghai",
        bot_id=1001,
    )
    await fake_redis.set(f"tg:proactive:msg_counter:{chat_id}", "10")
    state = ProactiveStateManager(fake_redis)
    sys_one = AsyncMock()
    sys_one.is_configured = False
    radar = ProactiveRadar(state, system_one_client=sys_one, utility_delay_seconds=60.0)
    evaluator = ProactiveStreamEvaluator(
        redis_client=fake_redis,
        session_factory=MagicMock(),
        state_manager=state,
        radar=radar,
    )
    with patch(
        "src.bot.utils.chat_status.default_chat_repo.get_chat",
        new_callable=AsyncMock,
        return_value=chat_obj,
    ):
        assert await evaluator.evaluate_message(entries[0][1]) is False
        assert await evaluator.evaluate_message(entries[1][1]) is False
        assert await evaluator.evaluate_message(entries[2][1]) is False
        assert ProactiveStateManager.DELAYED_QUEUE_KEY not in fake_redis.sorted_sets

