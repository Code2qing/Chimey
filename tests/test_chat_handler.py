from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.handlers.chat import handle_agent_chat


@pytest.mark.asyncio
async def test_handle_agent_chat_pushes_bot_reply_to_stream(fake_redis):
    # 构造用户输入消息
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 1001
    message.text = "@test_bot 帮我总结一下"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)

    # 构造 Bot
    bot = AsyncMock()
    bot.get_me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    # 构造 Session 与 Service mocks
    mock_session = AsyncMock()
    mock_agent_svc = AsyncMock()
    mock_agent_svc.chat.return_value = "这是我的回答内容。"

    mock_mem_svc = AsyncMock()
    mock_mem_svc.build_working_memory.return_value = []

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = MagicMock(timezone="Asia/Shanghai", system_prompt=None)

    # 模拟 safe_send_message 返回发送成功的 bot message
    bot_sent_msg = MagicMock()
    bot_sent_msg.chat.id = -100123456789
    bot_sent_msg.chat.title = "Test Group"
    bot_sent_msg.message_id = 1002
    bot_sent_msg.from_user = MagicMock(id=999, full_name="Test Bot", username="test_bot", is_bot=True)
    bot_sent_msg.text = "这是我的回答内容。"
    bot_sent_msg.caption = None
    bot_sent_msg.photo = None
    bot_sent_msg.document = None
    bot_sent_msg.voice = None
    bot_sent_msg.sticker = None
    bot_sent_msg.video = None
    bot_sent_msg.forward_origin = None
    bot_sent_msg.reply_to_message = message
    bot_sent_msg.date = datetime(2026, 9, 18, 12, 0, 0)

    with patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent_msg])) as mock_send, \
         patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()):

        await handle_agent_chat(
            message=message,
            session=mock_session,
            agent_service=mock_agent_svc,
            memory_service=mock_mem_svc,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

        # 验证发送成功
        mock_send.assert_called_once()

        # 验证透传了 bot_id=999 与 current_message_id=1001 给 build_working_memory
        mock_mem_svc.build_working_memory.assert_called_once_with(
            session=mock_session,
            chat_id=-100123456789,
            reply_to_message_id=None,
            current_message_id=1001,
            timezone_str="Asia/Shanghai",
            bot_id=999,
        )

        # 验证机器人自身的消息被推入 Redis Stream
        assert "tg:stream:messages" in fake_redis.streams
        assert len(fake_redis.streams["tg:stream:messages"]) == 1
        _, stream_data = fake_redis.streams["tg:stream:messages"][0]
        assert stream_data["chat_id"] == "-100123456789"
        assert stream_data["message_id"] == "1002"
        assert stream_data["reply_to_message_id"] == "1001"
        assert stream_data["is_bot"] == "1"
        assert stream_data["is_self"] == "1"
        assert stream_data["text"] == "这是我的回答内容。"


def test_clean_query_text():
    from src.bot.handlers.chat import clean_query_text

    bot_username = "memoflow_bot"

    # 1. 常见 /ask 提问形式
    assert clean_query_text("/ask 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ask@memoflow_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ASK 帮我总结一下", bot_username) == "帮我总结一下"

    # 2. 混合 @mention 提问
    assert clean_query_text("@memoflow_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ask @memoflow_bot 帮我总结一下", bot_username) == "帮我总结一下"

    # 3. 仅发送 /ask
    assert clean_query_text("/ask", bot_username) == ""
    assert clean_query_text("/ask@memoflow_bot", bot_username) == ""

    # 4. 无 bot_username 场景
    assert clean_query_text("/ask 帮我总结一下", None) == "帮我总结一下"
    assert clean_query_text("/ask", None) == ""

    # 5. 空文本
    assert clean_query_text("", bot_username) == ""


@pytest.mark.asyncio
async def test_handle_agent_chat_with_ask_command(fake_redis):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 2001
    message.text = "/ask 昨天群里发了什么链接？"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Bob", username="bob", is_bot=False)

    bot = AsyncMock()
    bot.get_me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_session = AsyncMock()
    mock_agent_svc = AsyncMock()
    mock_agent_svc.chat.return_value = "找到了相关链接..."

    mock_mem_svc = AsyncMock()
    mock_mem_svc.build_working_memory.return_value = []

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = MagicMock(timezone="Asia/Shanghai", system_prompt=None)

    bot_sent_msg = MagicMock()
    bot_sent_msg.chat.id = -100123456789
    bot_sent_msg.message_id = 2002
    bot_sent_msg.from_user = MagicMock(id=999, is_bot=True)
    bot_sent_msg.text = "找到了相关链接..."
    bot_sent_msg.date = datetime(2026, 9, 18, 12, 0, 0)
    bot_sent_msg.caption = None
    bot_sent_msg.photo = None
    bot_sent_msg.document = None
    bot_sent_msg.voice = None
    bot_sent_msg.sticker = None
    bot_sent_msg.video = None
    bot_sent_msg.forward_origin = None
    bot_sent_msg.reply_to_message = message

    with patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent_msg])), \
         patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()):

        await handle_agent_chat(
            message=message,
            session=mock_session,
            agent_service=mock_agent_svc,
            memory_service=mock_mem_svc,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

        # 验证传入 agent_service 的 query 是去除 /ask 后的干净文本
        mock_agent_svc.chat.assert_called_once()
        call_kwargs = mock_agent_svc.chat.call_args.kwargs
        assert call_kwargs["user_query"] == "昨天群里发了什么链接？"

