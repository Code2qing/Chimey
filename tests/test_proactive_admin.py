from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.filters import CommandObject
from aiogram.types import Chat as TgChat
from aiogram.types import Message, MessageReactionUpdated, ReactionTypeEmoji
from aiogram.types import User as TgUser

from src.bot.handlers.admin import cmd_proactive_config, cmd_proactive_stats, cmd_set_proactive
from src.bot.handlers.chat import (
    check_and_handle_negative_feedback,
    handle_agent_chat,
    handle_message_reaction,
)
from src.db.models import Chat


@pytest.fixture
def mock_admin_message():
    msg = AsyncMock(spec=Message)
    msg.chat = TgChat(id=12345, type="private", title=None)
    msg.from_user = TgUser(id=12345, is_bot=False, first_name="Admin")
    msg.message_id = 99
    msg.bot = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_cmd_set_proactive(mock_admin_message):
    session = AsyncMock()
    redis_mock = AsyncMock()
    pipe_mock = MagicMock()
    pipe_mock.execute = AsyncMock(return_value=[])
    redis_mock.pipeline = MagicMock(return_value=pipe_mock)
    chat_repo = AsyncMock()

    cmd = CommandObject(prefix="/", command="set_proactive", args="-1001234567890 on utility_only")

    with patch("src.bot.handlers.admin.safe_send_message", new_callable=AsyncMock) as mock_send:
        await cmd_set_proactive(
            message=mock_admin_message,
            command=cmd,
            session=session,
            chat_repo=chat_repo,
            redis_client=redis_mock,
        )

        assert chat_repo.update_proactive_config.called
        # 验证重新开启时重置了负反馈记录
        assert chat_repo.reset_negative_feedback.called
        assert mock_send.called
        sent_text = mock_send.call_args[0][2]
        assert "已成功更新" in sent_text
        assert "utility_only" in sent_text


@pytest.mark.asyncio
async def test_cmd_proactive_config(mock_admin_message):
    session = AsyncMock()
    redis_mock = AsyncMock()
    pipe_mock = MagicMock()
    pipe_mock.execute = AsyncMock(return_value=[])
    redis_mock.pipeline = MagicMock(return_value=pipe_mock)

    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = Chat(
        chat_id=-1001234567890,
        title="Test Group",
        is_active=True,
    )

    cmd = CommandObject(
        prefix="/",
        command="proactive_config",
        args="-1001234567890 cooldown_utility=900 min_message_gap=25 max_daily_banter=5 reset_negative=true",
    )

    with patch("src.bot.handlers.admin.safe_send_message", new_callable=AsyncMock) as mock_send:
        await cmd_proactive_config(
            message=mock_admin_message,
            command=cmd,
            session=session,
            chat_repo=chat_repo,
            redis_client=redis_mock,
        )

        assert chat_repo.update_proactive_config.called
        call_kwargs = chat_repo.update_proactive_config.call_args[1]
        assert call_kwargs.get("proactive_min_message_gap") == 25
        assert call_kwargs.get("proactive_max_daily_banter") == 5
        assert call_kwargs.get("proactive_negative_feedback_count") == 0
        assert mock_send.called
        sent_text = mock_send.call_args[0][2]
        assert "高级配置已更新" in sent_text
        assert "900" in sent_text


@pytest.mark.asyncio
async def test_check_and_handle_negative_feedback_unit(fake_redis):
    bot = AsyncMock()
    msg = AsyncMock(spec=Message)
    msg.chat = TgChat(id=-1001, type="supergroup", title="Test Group")
    msg.from_user = TgUser(id=111, is_bot=False, first_name="User")
    msg.message_id = 500

    reply_msg = MagicMock()
    reply_msg.from_user = TgUser(id=888, is_bot=True, first_name="Memoflow")
    msg.reply_to_message = reply_msg

    session = AsyncMock()
    chat_repo = AsyncMock()
    chat_repo.increment_negative_feedback.return_value = 1

    with patch("src.bot.handlers.chat.safe_send_message", new_callable=AsyncMock) as mock_send:
        handled = await check_and_handle_negative_feedback(
            message=msg,
            bot=bot,
            session=session,
            chat_repo=chat_repo,
            redis_client=fake_redis,
            user_query="吵死了闭嘴",
            bot_id=888,
        )

        assert handled is True
        assert chat_repo.update_proactive_config.called
        assert mock_send.called
        assert "7天内负反馈累计" in mock_send.call_args[1]["text"]


@pytest.mark.asyncio
async def test_chat_negative_feedback_keyword(fake_redis):
    bot = AsyncMock()
    bot_info = MagicMock()
    bot_info.id = 888
    bot_info.username = "memoflow_bot"
    bot_info.full_name = "Memoflow"
    bot.get_me.return_value = bot_info

    msg = AsyncMock(spec=Message)
    msg.chat = TgChat(id=-1001, type="supergroup", title="Test Group")
    msg.from_user = TgUser(id=111, is_bot=False, first_name="User")
    msg.message_id = 500
    msg.text = "闭嘴！"
    msg.caption = None
    msg.bot = bot

    # 模拟该发言回复了机器人
    reply_msg = MagicMock()
    reply_msg.from_user = TgUser(id=888, is_bot=True, first_name="Memoflow")
    msg.reply_to_message = reply_msg

    session = AsyncMock()
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = Chat(
        chat_id=-1001,
        title="Test Group",
        is_active=True,
    )

    with patch("src.bot.handlers.chat.safe_send_message", new_callable=AsyncMock) as mock_send:
        await handle_agent_chat(
            message=msg,
            session=session,
            chat_repo=chat_repo,
            redis_client=fake_redis,
        )

        assert chat_repo.update_proactive_config.called
        assert mock_send.called
        sent_text = mock_send.call_args[1].get("text") or mock_send.call_args[0][2]
        assert "已为您保持安静" in sent_text


@pytest.mark.asyncio
async def test_chat_reaction_penalty_only_for_bot_messages(fake_redis):
    session = AsyncMock()
    chat_repo = AsyncMock()
    message_repo = AsyncMock()

    reaction_event = MagicMock(spec=MessageReactionUpdated)
    reaction_event.chat = TgChat(id=-1001, type="supergroup", title="Group")
    reaction_event.message_id = 8888
    reaction_event.old_reaction = []
    reaction_event.new_reaction = [ReactionTypeEmoji(type="emoji", emoji="👎")]

    # 1. 目标消息不是 Bot 发的 (is_self=False) -> 绝不触发惩罚
    message_repo.is_message_from_self.return_value = False
    await handle_message_reaction(
        event=reaction_event,
        session=session,
        chat_repo=chat_repo,
        message_repo=message_repo,
        redis_client=fake_redis,
    )
    assert not chat_repo.update_proactive_config.called

    # 2. 目标消息是 Bot 发的 (is_self=True) -> 触发惩罚
    message_repo.is_message_from_self.return_value = True
    # 模拟滑动窗口返回达到 3 次
    with patch("src.services.proactive.state.ProactiveStateManager.record_negative_feedback", new_callable=AsyncMock) as mock_record:
        mock_record.return_value = 3
        await handle_message_reaction(
            event=reaction_event,
            session=session,
            chat_repo=chat_repo,
            message_repo=message_repo,
            redis_client=fake_redis,
        )
        assert chat_repo.update_proactive_config.called
        assert session.commit.called


@pytest.mark.asyncio
async def test_cmd_proactive_stats(mock_admin_message):
    session = AsyncMock()
    redis_mock = AsyncMock()
    redis_mock.get.return_value = "10"

    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = Chat(
        chat_id=-1001234567890,
        title="Test Group",
        is_active=True,
        proactive_enabled=True,
        proactive_mode="all",
        proactive_cooldown_utility=1800,
        proactive_cooldown_banter=7200,
        proactive_min_message_gap=20,
        proactive_max_daily_banter=3,
        proactive_quiet_hours=None,
        proactive_negative_feedback_count=0,
    )

    cmd = CommandObject(
        prefix="/",
        command="proactive_stats",
        args="-1001234567890",
    )

    with patch("src.bot.handlers.admin.safe_send_message", new_callable=AsyncMock) as mock_send, \
         patch("src.services.proactive.state.ProactiveStateManager.is_in_cooldown", new_callable=AsyncMock) as mock_cooldown:
        mock_cooldown.side_effect = [
            (True, 350),   # utility in cooldown, 350s remaining
            (False, 0),    # banter ready
        ]

        await cmd_proactive_stats(
            message=mock_admin_message,
            command=cmd,
            session=session,
            chat_repo=chat_repo,
            redis_client=redis_mock,
        )

        assert mock_send.called
        sent_text = mock_send.call_args[0][2]
        assert "冷却中 (剩余 350s)" in sent_text
        assert "✅就绪" in sent_text
