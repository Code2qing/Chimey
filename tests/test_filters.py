from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.filters.admin import SuperAdminFilter
from src.bot.filters.invocation import BotInvocationFilter, BotInvokedInactiveFilter
from src.bot.manager import bot_manager
from tests.conftest import FakeSessionFactory


def _make_msg(
    chat_id: int = -100999,
    text: str = "Hey @chimey_bot what time is it?",
    *,
    chat_type: str = "supergroup",
    is_bot: bool = False,
    reply_to_message=None,
):
    msg = MagicMock()
    msg.chat.id = chat_id
    msg.chat.type = chat_type
    msg.from_user.is_bot = is_bot
    msg.text = text
    msg.caption = None
    msg.reply_to_message = reply_to_message
    msg.entities = None
    msg.caption_entities = None
    return msg


@pytest.mark.asyncio
async def test_bot_invocation_filter_basic_cases(mock_bot, fake_redis):
    """验证 BotInvocationFilter 对私聊、未激活、艾特、回复、/ask 变体、普通消息与 Bot 发言的过滤逻辑。"""
    filt = BotInvocationFilter()
    active_chat, inactive_chat = -100999, -100998
    await fake_redis.set(f"tg:chat:{active_chat}:is_active", "1")
    await fake_redis.set(f"tg:chat:{inactive_chat}:is_active", "0")

    reply_to_bot = MagicMock()
    reply_to_bot.from_user.id = 123456
    reply_to_bot.forum_topic_created = None

    cases = [
        ("private", _make_msg(active_chat, "Hello", chat_type="private"), False),
        ("active_mention", _make_msg(active_chat, "Hey @chimey_bot what time is it?"), True),
        ("inactive_mention", _make_msg(inactive_chat, "Hey @chimey_bot what time is it?"), False),
        ("reply_to_bot", _make_msg(active_chat, "Tell me more", chat_type="group", reply_to_message=reply_to_bot), True),
        ("ask_plain", _make_msg(active_chat, "/ask 帮我总结一下"), True),
        ("ask_self", _make_msg(active_chat, "/ask@chimey_bot 帮我总结一下"), True),
        ("ask_empty", _make_msg(active_chat, "/ask"), True),
        ("ask_other_bot", _make_msg(active_chat, "/ask@other_bot 帮我总结一下"), False),
        ("ask_prefix_word", _make_msg(active_chat, "/asking 帮我总结一下"), False),
        ("unrelated", _make_msg(active_chat, "Just chatting with others", chat_type="group"), False),
        ("from_bot", _make_msg(active_chat, "@chimey_bot hello", chat_type="group", is_bot=True), False),
    ]
    for label, msg, expected in cases:
        assert await filt(msg, mock_bot, redis_client=fake_redis) is expected, label


@pytest.mark.asyncio
async def test_super_admin_filter():
    admin_filter = SuperAdminFilter(admin_ids=[111, 222])

    msg_group = MagicMock()
    msg_group.from_user.id = 111
    msg_group.chat.type = "group"
    assert await admin_filter(msg_group) is False

    msg_private_user = MagicMock()
    msg_private_user.from_user.id = 333
    msg_private_user.chat.type = "private"
    assert await admin_filter(msg_private_user) is False

    msg_private_admin = MagicMock()
    msg_private_admin.from_user.id = 111
    msg_private_admin.chat.type = "private"
    assert await admin_filter(msg_private_admin) is True

    for uid, ctype, expected in [
        (111, "private", True),
        (999, "private", False),
        (111, "supergroup", False),
    ]:
        cb = MagicMock(chat=None)
        cb.from_user.id = uid
        cb.message = MagicMock()
        cb.message.chat.type = ctype
        assert await admin_filter(cb) is expected


@pytest.mark.asyncio
async def test_inactive_filter_basic_short_circuit_and_unloaded_bot(mock_bot, fake_redis):
    """验证 BotInvokedInactiveFilter 的未激活命中、普通聊天放过、已激活短路及离线 Bot 跳过。"""
    filt = BotInvokedInactiveFilter()
    inactive_chat, active_chat = -100999, -100555888
    await fake_redis.set(f"tg:chat:{inactive_chat}:is_active", "0")
    await fake_redis.set(f"tg:chat:{active_chat}:is_active", "1")

    assert await filt(_make_msg(inactive_chat), mock_bot, redis_client=fake_redis) is True
    assert await filt(_make_msg(inactive_chat, "Just chatting"), mock_bot, redis_client=fake_redis) is False

    # 已激活群组入口即短路，不重复调用 me() 与选举
    mock_bot.me.reset_mock()
    with patch("src.bot.filters.invocation.get_or_elect_chat_bot", new_callable=AsyncMock) as mock_elect:
        assert await filt(_make_msg(active_chat, "/ask 测试"), mock_bot, redis_client=fake_redis) is False
        mock_elect.assert_not_awaited()
    mock_bot.me.assert_not_awaited()

    # 未在 bot_manager 在线池中的 Bot 收到未激活群裸 /ask 时不匹配
    bot_manager.register_bot_instance(MagicMock(), 999888, "other_bot")
    assert await filt(_make_msg(inactive_chat, "/ask"), mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_multi_bot_bare_ask_command_routing(fake_redis):
    """验证多 Bot 同群时：未绑定群裸 /ask 原子占位，已绑定群仅主 Bot 命中，显式 /ask@bot_b 精准路由。"""
    filt = BotInvocationFilter()
    bot_a = MagicMock(id=1001, me=AsyncMock(return_value=MagicMock(id=1001, username="bot_a")))
    bot_b = MagicMock(id=1002, me=AsyncMock(return_value=MagicMock(id=1002, username="bot_b")))

    # 1. 未绑定活跃群首次裸 /ask：先到者原子占位胜出，后者保持沉默
    unbound_chat = -100666
    await fake_redis.set(f"tg:chat:{unbound_chat}:is_active", "1")
    unbound_msg = _make_msg(unbound_chat, "/ask 谁是负责机器人")
    assert await filt(unbound_msg, bot_a, redis_client=fake_redis) is True
    assert await filt(unbound_msg, bot_b, redis_client=fake_redis) is False

    # 2. 已绑定群：裸 /ask 仅主 Bot 命中；显式 /ask@bot_b 路由给 Bot B
    bound_chat = -100777
    await fake_redis.set(f"tg:chat:{bound_chat}:is_active", "1")
    await fake_redis.set(f"tg:chat:{bound_chat}:bot_id", "1001")
    msg = _make_msg(bound_chat, "/ask 帮我总结一下")
    assert await filt(msg, bot_a, redis_client=fake_redis) is True
    assert await filt(msg, bot_b, redis_client=fake_redis) is False

    msg.text = "/ask@bot_b 帮我总结一下"
    assert await filt(msg, bot_a, redis_client=fake_redis) is False
    assert await filt(msg, bot_b, redis_client=fake_redis) is True


@pytest.mark.asyncio
async def test_inactive_group_bare_ask_does_not_trigger_election(mock_bot, fake_redis):
    """未激活群组发送裸 /ask：命中未激活提示 filter，但绝不触发选主与 chats 写库。"""
    inactive_filt = BotInvokedInactiveFilter()
    active_filt = BotInvocationFilter()
    chat_id = -100555666
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "0")

    msg = _make_msg(chat_id, "/ask 帮我总结一下")
    session_factory = FakeSessionFactory()

    with patch("src.bot.filters.invocation.get_or_elect_chat_bot", new_callable=AsyncMock) as mock_elect:
        assert await inactive_filt(msg, mock_bot, session_factory=session_factory, redis_client=fake_redis) is True
        assert await active_filt(msg, mock_bot, session_factory=session_factory, redis_client=fake_redis) is False
        mock_elect.assert_not_awaited()

    assert session_factory.begin_count == 0
    assert await fake_redis.get(f"tg:chat:{chat_id}:bot_id") is None


@pytest.mark.asyncio
async def test_filter_username_prefix_boundary_and_forum_topic_guard(fake_redis):
    """验证 @bot 严格用户名边界（不误匹配 @bot_2）以及 ForumTopicCreated 不被误判为回复 Bot。"""
    from aiogram.types import ForumTopicCreated

    filt = BotInvocationFilter()
    chat_id = -100555999
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    bot_short = MagicMock(id=2001, me=AsyncMock(return_value=MagicMock(id=2001, username="memo_bot")))
    bot_long = MagicMock(id=2002, me=AsyncMock(return_value=MagicMock(id=2002, username="memo_bot_2")))

    for text in ("@memo_bot_2 帮我查一下", "/ask@memo_bot_2 帮我查一下"):
        msg = _make_msg(chat_id, text)
        assert await filt(msg, bot_short, redis_client=fake_redis) is False
        assert await filt(msg, bot_long, redis_client=fake_redis) is True

    assert await filt(_make_msg(chat_id, "看文章 https://medium.com/@memo_bot/post"), bot_short, redis_client=fake_redis) is False

    topic_reply = MagicMock()
    topic_reply.from_user = MagicMock(id=2001, is_bot=True, username="memo_bot")
    topic_reply.forum_topic_created = ForumTopicCreated(name="Topic", icon_color=0)
    assert await filt(_make_msg(chat_id, "请问今天天气怎么样", reply_to_message=topic_reply), bot_short, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_filter_and_cached_me_avoid_repeated_get_me_calls(fake_redis):
    """验证真实 aiogram.Bot 多次经过过滤器仅触发一次底层的 get_me() 请求。"""
    from aiogram import Bot

    chat_id = -100556000
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    filt = BotInvocationFilter()

    real_bot = Bot(token="1001:AAECAwQFBgcICQoLDA0ODw")
    user_me = MagicMock(id=1001, username="real_memo_bot", full_name="Real Memo")
    try:
        with patch.object(Bot, "get_me", new=AsyncMock(return_value=user_me)) as mock_get_me:
            msg = _make_msg(chat_id, "普通群聊消息")
            assert await filt(msg, real_bot, redis_client=fake_redis) is False
            assert await filt(msg, real_bot, redis_client=fake_redis) is False
            assert await real_bot.me() is user_me
            assert mock_get_me.await_count == 1

            bot2 = Bot(token="1002:AAECAwQFBgcICQoLDA0ODw")
            try:
                me2 = MagicMock(id=1002, username="bot_two", full_name="Bot Two")
                mock_get_me.return_value = me2
                mock_get_me.reset_mock()
                assert await bot2.me() is me2
                assert mock_get_me.await_count == 1

                mock_get_me.reset_mock()
                assert await filt(_make_msg(chat_id, "@bot_two 你好"), bot2, redis_client=fake_redis) is True
                assert await bot2.me() is me2
                mock_get_me.assert_not_awaited()
            finally:
                await bot2.session.close()
    finally:
        await real_bot.session.close()
