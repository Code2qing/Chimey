"""Agent 问答流控面板测试：菜单 / 输入状态 / 保存分支。"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers.admin.flowctl import cb_flowctl_reset
from src.bot.handlers.admin.proactive import handle_config_value_input
from tests.conftest import FakeSessionFactory


def make_flow_chat(**overrides):
    chat = MagicMock()
    chat.chat_id = -1001234567890
    chat.title = "Test Group"
    chat.agent_max_concurrency = 2
    chat.agent_daily_limit = 60
    chat.agent_user_rate_limit_count = 5
    chat.agent_user_rate_limit_window = 600
    chat.agent_max_iterations = None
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
async def test_handle_config_value_input_agent_flow_saves(fake_redis):
    """agent_flow 合法值与 '-' 恢复全局均走独立写会话落库并清理 FSM。"""
    cases = [
        ("daily_limit", "100", "agent_daily_limit", 100),
        ("user_rate_limit_count", "10", "agent_user_rate_limit_count", 10),
        ("user_rate_limit_window", "120", "agent_user_rate_limit_window", 120),
        ("max_iterations", "12", "agent_max_iterations", 12),
        ("max_iterations", "1", "agent_max_iterations", 1),
        ("max_iterations", "20", "agent_max_iterations", 20),
        ("max_iterations", "-", "agent_max_iterations", None),
    ]
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat()
    fake_factory = FakeSessionFactory(AsyncMock())

    for idx, (key, raw, expected_kwarg, expected_val) in enumerate(cases):
        state = make_state(scope="agent_flow", key=key)
        await handle_config_value_input(
            make_message(raw), state, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
        )
        mock_repo.update_agent_flow_control.assert_called_with(
            fake_factory.write_sessions[idx], chat_id=-1001234567890, **{expected_kwarg: expected_val}
        )
        state.clear.assert_called_once()

    assert fake_factory.write_sessions[0] is not fake_factory.write_sessions[1]
    assert fake_factory.commit_count == len(cases)


@pytest.mark.asyncio
async def test_handle_config_value_input_agent_flow_rejects_out_of_bounds(fake_redis):
    """越界或非法流控输入应被拦截，不落库且保留 FSM 状态。"""
    bad_cases = [
        ("max_concurrency", "0"),
        ("user_rate_limit_count", "0"),
        ("user_rate_limit_window", "0"),
        ("max_iterations", "0"),
        ("max_iterations", "-1"),
        ("max_iterations", "25"),
        ("max_iterations", "abc"),
    ]
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat()

    for key, bad_raw in bad_cases:
        state = make_state(scope="agent_flow", key=key)
        await handle_config_value_input(
            make_message(bad_raw),
            state,
            FakeSessionFactory(),
            chat_repo=mock_repo,
            redis_client=fake_redis,
        )
        state.clear.assert_not_called()

    mock_repo.update_agent_flow_control.assert_not_called()


@pytest.mark.asyncio
async def test_cb_flowctl_reset_clears_max_iterations_and_rejects_non_resettable():
    """cb_flowctl_reset 仅允许重置 max_iterations，非法 key 弹窗告警。"""
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = make_flow_chat(agent_max_iterations=12)
    fake_factory = FakeSessionFactory()
    state = AsyncMock()

    cb_ok = make_callback("adm:flowreset:-1001234567890:max_iterations")
    await cb_flowctl_reset(cb_ok, state, fake_factory, chat_repo=mock_repo)
    assert mock_repo.update_agent_flow_control.await_args.kwargs["agent_max_iterations"] is None
    assert fake_factory.commit_count == 1

    mock_repo.update_agent_flow_control.reset_mock()
    cb_bad = make_callback("adm:flowreset:-1001234567890:daily_limit")
    await cb_flowctl_reset(cb_bad, state, fake_factory, chat_repo=mock_repo)
    mock_repo.update_agent_flow_control.assert_not_awaited()
    assert cb_bad.answer.await_args.kwargs.get("show_alert") is True
