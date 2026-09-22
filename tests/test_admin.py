from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.filters import CommandObject

from src.bot.handlers.admin import (
    cb_select_proxy_chat,
    cmd_admin_start,
    cmd_chats,
    cmd_exit_proxy,
    cmd_proxy_chat,
    cmd_set_active,
    cmd_set_prompt,
    cmd_set_source,
    cmd_stats,
    cmd_timezone,
    cmd_user_start,
    handle_proxy_chat_message,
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


@pytest.mark.asyncio
async def test_proxy_chat_fsm_flow(mock_bot):
    """测试管理员通过 FSM 代理特定群组进行问答的完整生命周期"""
    mock_session = AsyncMock()
    mock_state = AsyncMock()

    # 1. 测试 /chat 列出群组列表
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 888  # 管理员私聊窗口
    message.message_id = 200
    command = CommandObject(prefix="/", command="chat", args="")

    chat1 = MagicMock(chat_id=-100111, title="独立开发者群", is_active=True, timezone="Asia/Shanghai", system_prompt=None)
    mock_chat_repo = AsyncMock()
    mock_chat_repo.list_all_chats.return_value = [chat1]
    mock_chat_repo.get_chat.return_value = chat1

    await cmd_proxy_chat(message, command, mock_state, mock_session, chat_repo=mock_chat_repo)
    mock_bot.send_message.assert_called_once()
    assert "请选择您要进入对话上下文的目标群组" in mock_bot.send_message.call_args.kwargs["text"]
    reply_markup = mock_bot.send_message.call_args.kwargs["reply_markup"]
    assert reply_markup.inline_keyboard[0][0].callback_data == "proxy_chat:-100111"

    # 2. 测试点击按钮进入 FSM 状态
    mock_bot.send_message.reset_mock()
    cb = MagicMock()
    cb.data = "proxy_chat:-100111"
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()

    await cb_select_proxy_chat(cb, mock_state, mock_session, chat_repo=mock_chat_repo)
    mock_state.set_state.assert_called_once()
    mock_state.update_data.assert_called_once_with(
        target_chat_id=-100111,
        target_chat_title="独立开发者群",
        timezone="Asia/Shanghai",
        custom_prompt=None,
    )
    assert "已进入【独立开发者群】的代理会话模式" in cb.message.edit_text.call_args.args[0]

    # 3. 模拟在 FSM chatting 状态下发送普通文本，触发智能体代聊
    mock_state.get_data.return_value = {
        "target_chat_id": -100111,
        "target_chat_title": "独立开发者群",
        "timezone": "Asia/Shanghai",
        "custom_prompt": "极简技术导师",
    }

    mock_agent = AsyncMock()
    mock_agent.chat.return_value = "独立开发者群今天讨论了自动化构建部署。"
    mock_memory = AsyncMock()
    mock_memory.build_working_memory.return_value = [{"role": "user", "content": "张三: CI/CD 怎么配？"}]

    mock_bot.get_me.return_value = MagicMock(full_name="测试Bot", username="test_bot")

    query_msg = MagicMock()
    query_msg.bot = mock_bot
    query_msg.chat.id = 888  # 发在私聊
    query_msg.message_id = 205
    query_msg.text = "今天群里聊了什么？"
    query_msg.from_user = MagicMock(full_name="管理员大佬", username="admin_boss")

    await handle_proxy_chat_message(
        message=query_msg,
        state=mock_state,
        session=mock_session,
        agent_service=mock_agent,
        memory_service=mock_memory,
    )

    # 验证检索了目标群的目标上下文，并使用了正确的发送者
    mock_memory.build_working_memory.assert_called_once_with(
        session=mock_session,
        chat_id=-100111,
        timezone_str="Asia/Shanghai",
    )
    mock_agent.chat.assert_called_once_with(
        session=mock_session,
        chat_id=-100111,
        chat_title="独立开发者群",
        timezone_str="Asia/Shanghai",
        user_query="今天群里聊了什么？",
        recent_context=[{"role": "user", "content": "张三: CI/CD 怎么配？"}],
        custom_system_prompt="极简技术导师",
        sender_name="管理员大佬",
        bot_name="测试Bot",
    )
    # 验证回答严格发回管理员的私聊窗口 (888)，未打扰目标群 (-100111)
    mock_bot.send_message.assert_called_once()
    assert mock_bot.send_message.call_args.kwargs["chat_id"] == 888
    assert "自动化构建部署" in mock_bot.send_message.call_args.kwargs["text"]

    # 4. 测试退出代理状态
    from src.bot.states import AdminProxyChatState
    mock_state.get_state.return_value = AdminProxyChatState.chatting
    exit_msg = MagicMock()
    exit_msg.bot = mock_bot
    exit_msg.chat.id = 888
    exit_msg.message_id = 210

    mock_bot.send_message.reset_mock()
    await cmd_exit_proxy(exit_msg, mock_state)
    mock_state.clear.assert_called_once()
    assert "已退出【独立开发者群】的代理会话模式" in mock_bot.send_message.call_args.kwargs["text"]
