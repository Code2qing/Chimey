"""Agent 问答流控面板测试：菜单 / 输入状态 / 保存分支。"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers.admin.flowctl import cb_flowctl_input, cb_flowctl_menu
from src.bot.handlers.admin.keyboards import _build_flowctl_keyboard
from src.bot.handlers.admin.proactive import handle_config_value_input
from src.bot.states import AdminPanelInputState
from tests.conftest import FakeSessionFactory


def make_flow_chat(**overrides):
    chat = MagicMock()
    chat.chat_id = -1001234567890
    chat.title = "Test Group"
    chat.agent_max_concurrency = 2
    chat.agent_daily_limit = 60
    chat.agent_user_rate_limit_count = 5
    chat.agent_user_rate_limit_window = 600
    for k, v in overrides.items():
        setattr(chat, k, v)
    return chat


def make_callback(data):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=12345)
    cb.bot = AsyncMock()
    return cb


def make_message(text):
    msg = MagicMock()
    msg.text = text
    msg.chat.id = 12345
    msg.message_id = 99
    msg.bot = AsyncMock()
    return msg


def make_state(scope="agent_flow", key="max_concurrency"):
    state = AsyncMock()
    state.get_data = AsyncMock(
        return_value={
            "panel_chat_id": -1001234567890,
            "config_key": key,
            "config_scope": scope,
        }
    )
    return state


@pytest.mark.asyncio
async def test_cb_flowctl_menu():
    chat = make_flow_chat()
    cb = make_callback("adm:flowmenu:-1001234567890")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_flowctl_menu(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_state.clear.assert_called_once()  # 进入菜单清理残留输入状态
    text = cb.message.edit_text.call_args.args[0]
    assert "问答流控" in text
    assert "个人频次上限" in text
    assert "个人时间窗口" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:flow:-1001234567890:max_concurrency" in callbacks
    assert "adm:flow:-1001234567890:daily_limit" in callbacks
    assert "adm:flow:-1001234567890:user_rate_limit_count" in callbacks
    assert "adm:flow:-1001234567890:user_rate_limit_window" in callbacks


@pytest.mark.asyncio
async def test_cb_flowctl_input_enters_fsm():
    chat = make_flow_chat()
    cb = make_callback("adm:flow:-1001234567890:daily_limit")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_flowctl_input(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_state.set_state.assert_called_once_with(AdminPanelInputState.waiting_config_value)
    mock_state.update_data.assert_called_once_with(
        panel_chat_id=-1001234567890, config_key="daily_limit", config_scope="agent_flow"
    )
    text = cb.message.edit_text.call_args.args[0]
    assert "每日 Credits 限额" in text
    assert "60" in text  # 当前值


@pytest.mark.asyncio
async def test_handle_config_value_input_agent_flow_saves(fake_redis):
    """agent_flow 分支：保存走 update_agent_flow_control"""
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat()
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    state = make_state(scope="agent_flow", key="daily_limit")
    msg = make_message("100")

    await handle_config_value_input(
        msg, state, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
    )

    mock_repo.update_agent_flow_control.assert_called_once_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], chat_id=-1001234567890, agent_daily_limit=100
    )
    assert fake_factory.commit_count == 1
    state.clear.assert_called_once()
    # 回复的更新面板包含完整的流控详情说明而非仅标题
    menu_text = msg.bot.send_message.call_args_list[-1].kwargs["text"]
    assert "并发问答数" in menu_text
    assert "每日 Credits 限额" in menu_text


@pytest.mark.asyncio
async def test_handle_config_value_input_user_rate_saves(fake_redis):
    """个人频次与窗口更新保存"""
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat()
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)

    # 1. 保存频次
    state1 = make_state(scope="agent_flow", key="user_rate_limit_count")
    await handle_config_value_input(
        make_message("10"), state1, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
    )
    mock_repo.update_agent_flow_control.assert_called_with(
        # S3：第一次保存收到的是第一次 begin() 发出的写会话
        fake_factory.write_sessions[0], chat_id=-1001234567890, agent_user_rate_limit_count=10
    )

    # 2. 保存时间窗口
    state2 = make_state(scope="agent_flow", key="user_rate_limit_window")
    await handle_config_value_input(
        make_message("120"), state2, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
    )
    mock_repo.update_agent_flow_control.assert_called_with(
        # S3：第二次保存收到的是第二次 begin() 发出的写会话，与第一次不同
        fake_factory.write_sessions[1], chat_id=-1001234567890, agent_user_rate_limit_window=120
    )
    assert fake_factory.write_sessions[0] is not fake_factory.write_sessions[1]
    assert fake_factory.commit_count == 2


@pytest.mark.asyncio
async def test_handle_config_value_input_concurrency_min_one(fake_redis):
    """并发数至少为 1：输入 0 被拒绝且不保存"""
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat()
    state = make_state(scope="agent_flow", key="max_concurrency")
    msg = make_message("0")

    await handle_config_value_input(
        msg, state, FakeSessionFactory(), chat_repo=mock_repo, redis_client=fake_redis
    )

    mock_repo.update_agent_flow_control.assert_not_called()
    state.clear.assert_not_called()


@pytest.mark.asyncio
async def test_handle_config_value_input_user_rate_min_one(fake_redis):
    """个人频次和时间窗口至少为 1：输入 0 被拒绝且不保存"""
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat()

    # 频次测试
    state1 = make_state(scope="agent_flow", key="user_rate_limit_count")
    await handle_config_value_input(
        make_message("0"), state1, FakeSessionFactory(), chat_repo=mock_repo, redis_client=fake_redis
    )
    mock_repo.update_agent_flow_control.assert_not_called()
    state1.clear.assert_not_called()

    # 时间窗口测试
    state2 = make_state(scope="agent_flow", key="user_rate_limit_window")
    await handle_config_value_input(
        make_message("0"), state2, FakeSessionFactory(), chat_repo=mock_repo, redis_client=fake_redis
    )
    mock_repo.update_agent_flow_control.assert_not_called()
    state2.clear.assert_not_called()


@pytest.mark.asyncio
async def test_build_flowctl_keyboard_shows_current_values():
    chat = make_flow_chat(
        agent_max_concurrency=3,
        agent_daily_limit=120,
        agent_user_rate_limit_count=8,
        agent_user_rate_limit_window=300,
    )
    kb = _build_flowctl_keyboard(chat, -1001234567890)
    texts = [b.text for row in kb.inline_keyboard for b in row]
    assert any("并发问答数：3" in t for t in texts)
    assert any("每日 Credits 限额：120" in t for t in texts)
    assert any("个人频次上限：8" in t for t in texts)
    assert any("个人时间窗口(秒)：300" in t for t in texts)
