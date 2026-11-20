"""主动讨论面板交互测试：开关 / 模式 / 高级配置 / 负反馈重置 / 统计。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.handlers.admin.group_keyboards import _build_proactive_center_keyboard
from src.bot.handlers.admin.proactive import (
    cb_advanced_config_input,
    cb_advanced_config_menu,
    cb_proactive_center,
    cb_proactive_mode,
    cb_proactive_toggle,
    cb_reset_negative_feedback,
)
from src.bot.handlers.admin.stats import cb_proactive_stats
from src.bot.states import AdminPanelInputState
from tests.conftest import FakeSessionFactory


def make_proactive_chat(**overrides):
    chat = MagicMock()
    chat.chat_id = -1001234567890
    chat.title = "Test Group"
    chat.is_active = True
    chat.timezone = "Asia/Shanghai"
    chat.ingestion_source = "bot"
    chat.system_prompt = None
    chat.proactive_enabled = False
    chat.proactive_mode = "all"
    chat.proactive_cooldown_utility = 1800
    chat.proactive_cooldown_banter = 7200
    chat.proactive_min_message_gap = 20
    chat.proactive_max_daily_banter = 3
    chat.proactive_quiet_hours = "01:00-08:00"
    chat.proactive_negative_feedback_count = 2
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


@pytest.mark.asyncio
async def test_cb_proactive_toggle_enable_resets_penalty(fake_redis):
    chat = make_proactive_chat(proactive_enabled=False)
    cb = make_callback("adm:pro_toggle:-1001234567890")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_proactive_toggle(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    # 开启时重置负反馈并解除惩罚
    # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
    mock_repo.reset_negative_feedback.assert_called_once_with(fake_factory.write_sessions[0], -1001234567890)
    # 通过 set_chat_proactive_config 写入 enabled + 保持原 mode
    mock_repo.update_proactive_config.assert_called_once()
    kwargs = mock_repo.update_proactive_config.call_args.kwargs
    assert kwargs["proactive_enabled"] is True
    assert kwargs["proactive_mode"] == "all"
    assert fake_factory.commit_count == 1
    cb.answer.assert_called_with("🟢 主动讨论已开启")
    # 面板在主动讨论中心原地刷新
    assert "主动讨论中心" in cb.message.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_cb_proactive_toggle_disable(fake_redis):
    chat = make_proactive_chat(proactive_enabled=True)
    cb = make_callback("adm:pro_toggle:-1001234567890")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_proactive_toggle(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    mock_repo.reset_negative_feedback.assert_not_called()
    kwargs = mock_repo.update_proactive_config.call_args.kwargs
    assert kwargs["proactive_enabled"] is False
    assert fake_factory.commit_count == 1
    cb.answer.assert_called_with("🔴 主动讨论已关闭")


@pytest.mark.asyncio
async def test_cb_proactive_mode(fake_redis):
    chat = make_proactive_chat(proactive_enabled=True, proactive_mode="all")
    cb = make_callback("adm:pmode:-1001234567890:utility_only")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_proactive_mode(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    kwargs = mock_repo.update_proactive_config.call_args.kwargs
    assert kwargs["proactive_mode"] == "utility_only"
    assert fake_factory.commit_count == 1
    assert "仅实用" in cb.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_cb_proactive_mode_invalid():
    cb = make_callback("adm:pmode:-1001234567890:nonsense")
    mock_repo = AsyncMock()

    await cb_proactive_mode(cb, FakeSessionFactory(), chat_repo=mock_repo)

    mock_repo.update_proactive_config.assert_not_called()
    cb.answer.assert_called_with("参数解析失败", show_alert=True)


@pytest.mark.asyncio
async def test_cb_advanced_config_menu(fake_redis):
    chat = make_proactive_chat(proactive_enabled=True)
    cb = make_callback("adm:cfgmenu:-1001234567890")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_advanced_config_menu(
        cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo, redis_client=fake_redis
    )

    mock_state.clear.assert_called_once()  # 进入菜单清理残留输入状态
    text = cb.message.edit_text.call_args.args[0]
    assert "主动讨论中心" in text
    assert "实时活跃度指标" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:pro_toggle:-1001234567890" in callbacks
    assert "adm:pmode:-1001234567890:all" in callbacks
    assert "adm:cfg:-1001234567890:cooldown_utility" in callbacks
    assert "adm:cfg:-1001234567890:quiet_hours" in callbacks
    assert "adm:reset_neg:-1001234567890" in callbacks
    assert "adm:menu:-1001234567890" in callbacks


@pytest.mark.asyncio
async def test_proactive_center_hides_mode_and_reset_when_inactive(fake_redis):
    chat = make_proactive_chat(proactive_enabled=False, proactive_negative_feedback_count=0)
    kb = _build_proactive_center_keyboard(chat, is_penalty=False)
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:pmode:-1001234567890:all" not in callbacks
    assert "adm:reset_neg:-1001234567890" not in callbacks

    cb = make_callback("adm:promenu:-1001234567890")
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    await cb_proactive_center(
        cb, AsyncMock(), FakeSessionFactory(), chat_repo=mock_repo, redis_client=fake_redis
    )
    assert "主动讨论中心" in cb.message.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_cb_advanced_config_input_enters_fsm():
    chat = make_proactive_chat()
    cb = make_callback("adm:cfg:-1001234567890:min_message_gap")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_advanced_config_input(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_state.clear.assert_called_once()  # 先清理残留状态
    mock_state.set_state.assert_called_once_with(AdminPanelInputState.waiting_config_value)
    mock_state.update_data.assert_called_once_with(
        panel_chat_id=-1001234567890, config_key="min_message_gap"
    )
    text = cb.message.edit_text.call_args.args[0]
    assert "发言间隔" in text
    assert "20" in text  # 当前值


@pytest.mark.asyncio
async def test_cb_reset_negative_feedback(fake_redis):
    chat = make_proactive_chat()
    cb = make_callback("adm:reset_neg:-1001234567890")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_reset_negative_feedback(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
    mock_repo.reset_negative_feedback.assert_called_once_with(fake_factory.write_sessions[0], -1001234567890)
    assert fake_factory.commit_count == 1
    assert "重置" in cb.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_cb_proactive_stats():
    chat = make_proactive_chat(
        proactive_enabled=True,
        proactive_mode="all",
        proactive_negative_feedback_count=1,
    )
    cb = make_callback("adm:pstats:-1001234567890")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    redis_mock = AsyncMock()
    redis_mock.get.return_value = "10"
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    with (
        patch(
            "src.services.proactive.state.ProactiveStateManager.is_in_cooldown",
            new_callable=AsyncMock,
        ) as mock_cooldown,
        patch(
            "src.services.proactive.state.ProactiveStateManager.is_in_penalty",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            "src.services.proactive.state.ProactiveStateManager.get_recent_velocity_stats",
            new_callable=AsyncMock,
            return_value=(5, 3),
        ),
    ):
        mock_cooldown.side_effect = [
            (True, 350),  # utility 冷却中
            (False, 0),  # banter 就绪
        ]
        await cb_proactive_stats(cb, fake_factory, chat_repo=mock_repo, redis_client=redis_mock)

    text = cb.message.edit_text.call_args.args[0]
    assert "主动讨论状态报告" in text
    assert "冷却中 (剩余 350s)" in text
    assert "✅就绪" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "adm:menu:-1001234567890"
