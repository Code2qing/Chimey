from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.filters.admin import SuperAdminFilter
from src.bot.filters.invocation import BotInvocationFilter, BotInvokedInactiveFilter
from src.bot.manager import bot_manager
from tests.conftest import FakeSessionFactory


@pytest.mark.asyncio
async def test_filter_private_chat(mock_bot):
    filt = BotInvocationFilter()

    msg = MagicMock()
    msg.from_user.is_bot = False
    msg.chat.type = "private"
    msg.text = "Hello"
    msg.caption = None

    # 新规则：私聊一律不触发智能问答
    assert await filt(msg, mock_bot) is False


@pytest.mark.asyncio
async def test_filter_group_mention(mock_bot, fake_redis):
    filt = BotInvocationFilter()
    chat_id = -100999
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    msg = MagicMock()
    msg.chat.id = chat_id
    msg.from_user.is_bot = False
    msg.chat.type = "supergroup"
    msg.text = "Hey @memoflow_bot what time is it?"
    msg.caption = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None

    assert await filt(msg, mock_bot, redis_client=fake_redis) is True


@pytest.mark.asyncio
async def test_filter_group_mention_inactive(mock_bot, fake_redis):
    filt = BotInvocationFilter()
    chat_id = -100999
    # 未激活群组
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "0")

    msg = MagicMock()
    msg.chat.id = chat_id
    msg.from_user.is_bot = False
    msg.chat.type = "supergroup"
    msg.text = "Hey @memoflow_bot what time is it?"
    msg.caption = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None

    # is_active 为 False，不放行
    assert await filt(msg, mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_filter_group_reply_to_bot(mock_bot, fake_redis):
    filt = BotInvocationFilter()
    chat_id = -100888
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    msg = MagicMock()
    msg.chat.id = chat_id
    msg.from_user.is_bot = False
    msg.chat.type = "group"
    msg.text = "Tell me more"
    msg.caption = None
    msg.entities = None
    msg.caption_entities = None

    reply_mock = MagicMock()
    reply_mock.from_user.id = 123456  # 与 mock_bot.id 一致
    msg.reply_to_message = reply_mock

    assert await filt(msg, mock_bot, redis_client=fake_redis) is True


@pytest.mark.asyncio
async def test_filter_group_ask_command(mock_bot, fake_redis):
    filt = BotInvocationFilter()
    chat_id = -100777
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    # 1. 普通 /ask 命令
    msg = MagicMock()
    msg.chat.id = chat_id
    msg.from_user.is_bot = False
    msg.chat.type = "supergroup"
    msg.text = "/ask 帮我总结一下"
    msg.caption = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None

    assert await filt(msg, mock_bot, redis_client=fake_redis) is True

    # 2. 带当前机器人 username 的 /ask@memoflow_bot
    msg.text = "/ask@memoflow_bot 帮我总结一下"
    assert await filt(msg, mock_bot, redis_client=fake_redis) is True

    # 3. 仅发送 /ask 无额外文本
    msg.text = "/ask"
    assert await filt(msg, mock_bot, redis_client=fake_redis) is True

    # 4. 指向其他机器人的 /ask@other_bot 不触发
    msg.text = "/ask@other_bot 帮我总结一下"
    assert await filt(msg, mock_bot, redis_client=fake_redis) is False

    # 5. 非独立命令（如 /asking）不触发
    msg.text = "/asking 帮我总结一下"
    assert await filt(msg, mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_filter_group_unrelated_message(mock_bot):
    filt = BotInvocationFilter()

    msg = MagicMock()
    msg.from_user.is_bot = False
    msg.chat.type = "group"
    msg.text = "Just chatting with others"
    msg.caption = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None

    assert await filt(msg, mock_bot) is False


@pytest.mark.asyncio
async def test_filter_ignore_other_bots(mock_bot):
    filt = BotInvocationFilter()

    msg = MagicMock()
    msg.from_user.is_bot = True  # 机器人发出的消息
    msg.chat.type = "group"
    msg.text = "@memoflow_bot hello"

    assert await filt(msg, mock_bot) is False


@pytest.mark.asyncio
async def test_super_admin_filter():
    admin_filter = SuperAdminFilter(admin_ids=[111, 222])

    # 1. 群聊场景，即便是超管也不放行管理指令
    msg_group = MagicMock()
    msg_group.from_user.id = 111
    msg_group.chat.type = "group"
    assert await admin_filter(msg_group) is False

    # 2. 私聊场景，非超管不放行
    msg_private_user = MagicMock()
    msg_private_user.from_user.id = 333
    msg_private_user.chat.type = "private"
    assert await admin_filter(msg_private_user) is False

    # 3. 私聊场景，超管放行
    msg_private_admin = MagicMock()
    msg_private_admin.from_user.id = 111
    msg_private_admin.chat.type = "private"
    assert await admin_filter(msg_private_admin) is True

    # 4. CallbackQuery 场景测试（按钮点击事件）
    cb_admin = MagicMock()
    cb_admin.from_user.id = 111
    cb_admin.chat = None
    cb_admin.message = MagicMock()
    cb_admin.message.chat.type = "private"
    assert await admin_filter(cb_admin) is True

    # CallbackQuery 非超管拒绝
    cb_non_admin = MagicMock()
    cb_non_admin.from_user.id = 999
    cb_non_admin.chat = None
    cb_non_admin.message = MagicMock()
    cb_non_admin.message.chat.type = "private"
    assert await admin_filter(cb_non_admin) is False

    # CallbackQuery 来自群聊拒绝
    cb_group = MagicMock()
    cb_group.from_user.id = 111
    cb_group.chat = None
    cb_group.message = MagicMock()
    cb_group.message.chat.type = "supergroup"
    assert await admin_filter(cb_group) is False


def _make_invoke_msg(chat_id):
    msg = MagicMock()
    msg.chat.id = chat_id
    msg.from_user.is_bot = False
    msg.chat.type = "supergroup"
    msg.text = "Hey @memoflow_bot what time is it?"
    msg.caption = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None
    return msg


def _make_normal_msg(chat_id):
    msg = _make_invoke_msg(chat_id)
    msg.text = "Just chatting"
    return msg


@pytest.mark.asyncio
async def test_inactive_filter_invoked_but_inactive(mock_bot, fake_redis):
    """被呼叫 + 未激活 → 命中友好提示 filter"""
    filt = BotInvokedInactiveFilter()
    chat_id = -100999
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "0")

    assert await filt(_make_invoke_msg(chat_id), mock_bot, redis_client=fake_redis) is True


@pytest.mark.asyncio
async def test_inactive_filter_active_group(mock_bot, fake_redis):
    """被呼叫 + 已激活 → 不命中（走正常问答流程）"""
    filt = BotInvokedInactiveFilter()
    chat_id = -100999
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    assert await filt(_make_invoke_msg(chat_id), mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_inactive_filter_not_invoked(mock_bot, fake_redis):
    """未被呼叫 + 未激活 → 不命中（普通聊天不打扰）"""
    filt = BotInvokedInactiveFilter()
    chat_id = -100999
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "0")
    assert await filt(_make_normal_msg(chat_id), mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_multi_bot_bare_ask_command_routing(fake_redis):
    """验证多 Bot 同群时：裸 /ask 仅群主服务 Bot 命中，非主服务 Bot 拒绝"""
    filt = BotInvocationFilter()
    chat_id = -100777
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")
    # 模拟群组已绑定 Bot A (ID: 1001)
    await fake_redis.set(f"tg:chat:{chat_id}:bot_id", "1001")

    bot_a = MagicMock()
    bot_a.id = 1001
    bot_a.me = AsyncMock(return_value=MagicMock(id=1001, username="bot_a"))

    bot_b = MagicMock()
    bot_b.id = 1002
    bot_b.me = AsyncMock(return_value=MagicMock(id=1002, username="bot_b"))

    msg = MagicMock()
    msg.chat.id = chat_id
    msg.from_user.is_bot = False
    msg.chat.type = "supergroup"
    msg.caption = None
    msg.reply_to_message = None
    msg.entities = None
    msg.caption_entities = None

    # 1. 发送裸 /ask 命令：Bot A (负责 Bot) 命中，Bot B (非负责 Bot) 拒绝
    msg.text = "/ask 帮我总结一下"
    assert await filt(msg, bot_a, redis_client=fake_redis) is True
    assert await filt(msg, bot_b, redis_client=fake_redis) is False

    # 2. 发送显式 /ask@bot_b 命令：Bot B 命中，Bot A 拒绝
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

    msg = _make_invoke_msg(chat_id)
    msg.text = "/ask 帮我总结一下"
    session_factory = FakeSessionFactory()

    with patch(
        "src.bot.filters.invocation.get_or_elect_chat_bot",
        new_callable=AsyncMock,
    ) as mock_elect:
        assert (
            await inactive_filt(
                msg, mock_bot, session_factory=session_factory, redis_client=fake_redis
            )
            is True
        )
        assert (
            await active_filt(
                msg, mock_bot, session_factory=session_factory, redis_client=fake_redis
            )
            is False
        )
        mock_elect.assert_not_awaited()

    assert session_factory.begin_count == 0
    assert await fake_redis.get(f"tg:chat:{chat_id}:bot_id") is None


@pytest.mark.asyncio
async def test_inactive_group_bare_ask_skips_unloaded_bot(mock_bot, fake_redis):
    """未激活群组收到裸 /ask 时，未在 bot_manager 在线池中的 Bot 不应匹配未激活提示。"""
    inactive_filt = BotInvokedInactiveFilter()
    chat_id = -100555777
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "0")
    bot_manager.register_bot_instance(MagicMock(), 999888, "other_bot")

    msg = _make_invoke_msg(chat_id)
    msg.text = "/ask"
    assert await inactive_filt(msg, mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_inactive_filter_short_circuits_on_active_group(mock_bot, fake_redis):
    """已激活群组在 BotInvokedInactiveFilter 入口即短路，不重复调用 me() 与选举。"""
    inactive_filt = BotInvokedInactiveFilter()
    chat_id = -100555888
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    msg = _make_invoke_msg(chat_id)
    msg.text = "/ask 测试"
    with patch(
        "src.bot.filters.invocation.get_or_elect_chat_bot",
        new_callable=AsyncMock,
    ) as mock_elect:
        assert await inactive_filt(msg, mock_bot, redis_client=fake_redis) is False
        mock_elect.assert_not_awaited()
    mock_bot.me.assert_not_awaited()


@pytest.mark.asyncio
async def test_filter_username_prefix_boundary_and_forum_topic_guard(fake_redis):
    """验证 @bot 严格用户名边界（不误匹配 @bot_2）以及 ForumTopicCreated 不被误判为回复 Bot。"""
    from aiogram.types import ForumTopicCreated

    filt = BotInvocationFilter()
    chat_id = -100555999
    await fake_redis.set(f"tg:chat:{chat_id}:is_active", "1")

    bot_short = MagicMock()
    bot_short.id = 2001
    bot_short.me = AsyncMock(return_value=MagicMock(id=2001, username="memo_bot"))

    bot_long = MagicMock()
    bot_long.id = 2002
    bot_long.me = AsyncMock(return_value=MagicMock(id=2002, username="memo_bot_2"))

    # 1. @memo_bot_2 与 /ask@memo_bot_2 不能误触发 memo_bot
    msg = _make_invoke_msg(chat_id)
    msg.text = "@memo_bot_2 帮我查一下"
    assert await filt(msg, bot_short, redis_client=fake_redis) is False
    assert await filt(msg, bot_long, redis_client=fake_redis) is True

    msg.text = "/ask@memo_bot_2 帮我查一下"
    assert await filt(msg, bot_short, redis_client=fake_redis) is False
    assert await filt(msg, bot_long, redis_client=fake_redis) is True

    # URL 路径里的 /@memo_bot 不应被误判为艾特机器人
    msg_url = _make_invoke_msg(chat_id)
    msg_url.text = "这篇文章不错 https://medium.com/@memo_bot/post"
    assert await filt(msg_url, bot_short, redis_client=fake_redis) is False

    # 2. ForumTopicCreated 服务消息（话题创建者为 Bot）不应误触发回复唤醒
    msg_topic = _make_invoke_msg(chat_id)
    msg_topic.text = "请问今天天气怎么样"
    topic_reply = MagicMock()
    topic_reply.from_user = MagicMock(id=2001, is_bot=True, username="memo_bot")
    topic_reply.forum_topic_created = ForumTopicCreated(name="Topic", icon_color=0)
    msg_topic.reply_to_message = topic_reply
    assert await filt(msg_topic, bot_short, redis_client=fake_redis) is False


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
            # 1. 多次调用过滤器也仅首次触发 1 次 get_me()
            msg = _make_invoke_msg(chat_id)
            msg.text = "普通群聊消息"
            assert await filt(msg, real_bot, redis_client=fake_redis) is False
            assert await filt(msg, real_bot, redis_client=fake_redis) is False
            assert await real_bot.me() is user_me
            assert mock_get_me.await_count == 1

            # 2. 经由 bot.me() 验活的新 Bot，后续经过过滤器 0 次 get_me()
            bot2 = Bot(token="1002:AAECAwQFBgcICQoLDA0ODw")
            try:
                me2 = MagicMock(id=1002, username="bot_two", full_name="Bot Two")
                mock_get_me.return_value = me2
                mock_get_me.reset_mock()
                assert await bot2.me() is me2
                assert mock_get_me.await_count == 1

                mock_get_me.reset_mock()
                msg2 = _make_invoke_msg(chat_id)
                msg2.text = "@bot_two 你好"
                assert await filt(msg2, bot2, redis_client=fake_redis) is True
                assert await bot2.me() is me2
                mock_get_me.assert_not_awaited()
            finally:
                await bot2.session.close()
    finally:
        await real_bot.session.close()

