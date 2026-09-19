from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject

from src.bot.handlers.admin import (
    cmd_admin_start,
    cmd_chats,
    cmd_set_active,
    cmd_set_prompt,
    cmd_set_source,
    cmd_stats,
    cmd_timezone,
    cmd_user_start,
)


@pytest.mark.asyncio
async def test_cmd_timezone_invalid(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 99
    command = CommandObject(prefix="/", command="timezone", args="-100123 Invalid/Timezone")

    mock_session = AsyncMock()

    await cmd_timezone(message, command, mock_session)

    mock_bot.send_message.assert_called_once()
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "无效的时区名称" in sent_text


@pytest.mark.asyncio
async def test_cmd_timezone_valid(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 99
    command = CommandObject(prefix="/", command="timezone", args="-100123 UTC")

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    await cmd_timezone(message, command, mock_session)

    mock_session.commit.assert_called_once()
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "已成功将群组" in sent_text
    assert "-100123" in sent_text
    assert "UTC" in sent_text


@pytest.mark.asyncio
async def test_cmd_set_active(mock_bot, fake_redis):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 100
    command = CommandObject(prefix="/", command="set_active", args="-100456 true")

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    await cmd_set_active(message, command, mock_session, redis_client=fake_redis)

    mock_session.commit.assert_called_once()
    cached = await fake_redis.get("tg:chat:-100456:is_active")
    assert cached == b"1"

    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "已成功将群组" in sent_text
    assert "-100456" in sent_text
    assert "已启用" in sent_text


@pytest.mark.asyncio
async def test_cmd_set_prompt(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 101
    command = CommandObject(prefix="/", command="set_prompt", args="-100456 专业助手")

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    await cmd_set_prompt(message, command, mock_session)

    mock_session.commit.assert_called_once()
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "已成功更新群组" in sent_text
    assert "-100456" in sent_text
    assert "专业助手" in sent_text


@pytest.mark.asyncio
async def test_cmd_set_source(mock_bot, fake_redis):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 102
    command = CommandObject(prefix="/", command="set_source", args="-100456 userbot")

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    await cmd_set_source(message, command, mock_session, redis_client=fake_redis)

    mock_session.commit.assert_called_once()
    cached_source = await fake_redis.get("tg:chat:-100456:source")
    assert cached_source == b"userbot"

    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "群组" in sent_text
    assert "-100456" in sent_text
    assert "userbot" in sent_text


@pytest.mark.asyncio
async def test_cmd_stats(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 103
    command = CommandObject(prefix="/", command="stats", args="-100456")

    mock_session = AsyncMock()

    chat_mock = MagicMock()
    chat_mock.chat_id = -100456
    chat_mock.timezone = "Asia/Shanghai"
    chat_mock.ingestion_source = "bot"
    chat_mock.is_active = True
    chat_mock.system_prompt = "Be helpful"
    chat_mock.title = "Test Group"

    res_chat = MagicMock()
    res_chat.scalar_one_or_none.return_value = chat_mock

    res_msg = MagicMock()
    res_msg.scalar.return_value = 150

    res_chunk = MagicMock()
    res_chunk.scalar.return_value = 6

    mock_session.execute.side_effect = [res_chat, res_msg, res_chunk]

    await cmd_stats(message, command, mock_session)

    mock_bot.send_message.assert_called_once()
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "群组记忆统计" in sent_text
    assert "-100456" in sent_text
    assert "🟢 已启用" in sent_text
    assert "150" in sent_text


@pytest.mark.asyncio
async def test_cmd_chats(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 104

    mock_session = AsyncMock()
    chat1 = MagicMock()
    chat1.title = "群组一"
    chat1.chat_id = -1001
    chat1.is_active = True
    chat1.timezone = "Asia/Shanghai"
    chat1.ingestion_source = "bot"
    chat1.system_prompt = None

    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = [chat1]
    mock_session.execute = AsyncMock(return_value=mock_res)

    await cmd_chats(message, mock_session)

    mock_bot.send_message.assert_called_once()
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "已托管群组列表" in sent_text
    assert "群组一" in sent_text
    assert "🟢 已启用" in sent_text


@pytest.mark.asyncio
async def test_cmd_admin_and_user_start(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 105

    await cmd_admin_start(message)
    sent_admin = mock_bot.send_message.call_args.kwargs["text"]
    assert "超级管理员控制台" in sent_admin
    assert "/set_active" in sent_admin

    mock_bot.send_message.reset_mock()
    await cmd_user_start(message)
    sent_user = mock_bot.send_message.call_args.kwargs["text"]
    assert "Memoflow" in sent_user
    assert "超级管理员在私聊中使用" in sent_user
