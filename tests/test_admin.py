"""管理员内联面板重构后的测试：控制台面板 / 群组设置 / 文本输入 FSM / 代理会话。"""

from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from src.bot.handlers.admin.entry import (
    cmd_activate_group,
    cmd_admin_start,
    cmd_cancel_input,
    cmd_exit_proxy,
    cmd_proxy_chat,
    cmd_user_start,
)
from src.bot.handlers.admin.keyboards import _render_chat_menu_text
from src.bot.handlers.admin.panel import (
    cb_basic_settings,
    cb_chat_menu,
    cb_panel_groups,
    cb_panel_proxy_entry,
    cb_panel_root,
    cb_toggle_active,
    cb_toggle_source,
)
from src.bot.handlers.admin.proactive import _parse_config_value, handle_config_value_input
from src.bot.handlers.admin.prompt import (
    cb_prompt_clear,
    cb_prompt_input,
    cb_prompt_menu,
    handle_prompt_input,
)
from src.bot.handlers.admin.proxy import cb_select_proxy_chat, handle_proxy_chat_message
from src.bot.handlers.admin.timezone import (
    cb_set_timezone,
    cb_timezone_custom,
    cb_timezone_menu,
    handle_custom_timezone_input,
)
from src.bot.states import AdminPanelInputState, AdminProxyChatState
from tests.conftest import FakeSessionFactory


def make_chat(
    chat_id=-100456,
    title="测试群",
    is_active=True,
    timezone="Asia/Shanghai",
    ingestion_source="bot",
    system_prompt=None,
    proactive_enabled=False,
    proactive_mode="all",
):
    c = MagicMock()
    c.chat_id = chat_id
    c.title = title
    c.is_active = is_active
    c.timezone = timezone
    c.ingestion_source = ingestion_source
    c.system_prompt = system_prompt
    c.proactive_enabled = proactive_enabled
    c.proactive_mode = proactive_mode
    c.proactive_cooldown_utility = 1800
    c.proactive_cooldown_banter = 7200
    c.proactive_min_message_gap = 20
    c.proactive_max_daily_banter = 3
    c.proactive_quiet_hours = "01:00-08:00"
    c.proactive_negative_feedback_count = 0
    c.agent_max_concurrency = 2
    c.agent_daily_limit = 60
    c.agent_user_rate_limit_count = 5
    c.agent_user_rate_limit_window = 600
    return c


def make_callback(data, chat_id=123):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=chat_id)
    cb.bot = AsyncMock()
    return cb


# ---------------------------------------------------------------------------
# /start 控制台面板与 /cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_admin_start_shows_panel(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 105
    mock_state = AsyncMock()

    await cmd_admin_start(message, mock_state)

    # 打开控制台即清理残留状态，并只发送一条统一主面板消息
    mock_state.clear.assert_called_once()
    assert mock_bot.send_message.call_count == 1
    first_text = mock_bot.send_message.call_args_list[0].kwargs["text"]
    assert "超级管理员控制台" in first_text
    kb = mock_bot.send_message.call_args_list[0].kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:groups" in callbacks
    assert "adm:proxy" in callbacks
    assert "adm:bots" in callbacks
    assert "adm:personas:0" in callbacks
    assert "adm:gcfg" in callbacks
    assert "adm:llmhub" not in callbacks
    assert "adm:ttshub" not in callbacks


@pytest.mark.asyncio
async def test_cmd_user_start_unchanged(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 106

    await cmd_user_start(message)
    sent = mock_bot.send_message.call_args.kwargs["text"]
    assert "Chimey" in sent
    assert "私聊管理面板仅限超级管理员使用" in sent


@pytest.mark.asyncio
async def test_cmd_cancel_input_with_active_state(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 107
    mock_state = AsyncMock()
    mock_state.get_state.return_value = AdminPanelInputState.waiting_prompt

    await cmd_cancel_input(message, mock_state)

    mock_state.clear.assert_called_once()
    assert "已取消" in mock_bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_cmd_cancel_input_without_state(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 108
    mock_state = AsyncMock()
    mock_state.get_state.return_value = None

    await cmd_cancel_input(message, mock_state)

    mock_state.clear.assert_called_once()
    assert "没有进行中" in mock_bot.send_message.call_args.kwargs["text"]


# ---------------------------------------------------------------------------
# 群组列表与设置面板
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cb_panel_groups_lists_chats():
    cb = make_callback("adm:groups")
    mock_state = AsyncMock()
    mock_session = AsyncMock()
    chat1 = make_chat(chat_id=-1001, title="群组一", is_active=True)
    mock_repo = AsyncMock()
    mock_repo.list_all_chats.return_value = [chat1]

    await cb_panel_groups(cb, mock_state, FakeSessionFactory(mock_session), chat_repo=mock_repo)

    mock_state.clear.assert_called_once()
    text = cb.message.edit_text.call_args.args[0]
    assert "已托管群组列表" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:menu:-1001" in callbacks
    assert "adm:root" in callbacks


@pytest.mark.asyncio
async def test_cb_panel_groups_empty():
    cb = make_callback("adm:groups")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.list_all_chats.return_value = []

    await cb_panel_groups(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    text = cb.message.edit_text.call_args.args[0]
    assert "暂无任何已记录" in text


@pytest.mark.asyncio
async def test_cb_chat_menu_renders_summary(monkeypatch, fake_redis):
    chat = make_chat()
    cb = make_callback("adm:menu:-100456")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 150, "chunk_count": 6}

    async def fake_flow_stats(redis_client, chat_id, session_factory=None, timezone_str="Asia/Shanghai"):
        # M10：fake 签名与真实 get_flow_control_stats 对齐（接受 session_factory/
        # timezone_str），不再依赖 keyboards.py 的 except TypeError 垫片
        assert redis_client is fake_redis
        assert chat_id == -100456
        assert session_factory is not None
        assert timezone_str == "Asia/Shanghai"
        return {"sem_in_use": 1, "daily_used": 5}

    monkeypatch.setattr(
        "src.bot.handlers.admin.keyboards.get_flow_control_stats", fake_flow_stats
    )

    await cb_chat_menu(
        cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo, redis_client=fake_redis
    )

    text = cb.message.edit_text.call_args.args[0]
    assert "群组设置" in text
    assert "测试群" in text
    assert "🟢 已启用" in text
    # 记忆统计已并入群设置面板
    assert "记忆消息" in text and "150" in text
    assert "长期分块" in text and "6" in text
    # 流控实时统计已并入群设置面板
    assert "问答流控" in text
    assert "1/2" in text and "5/60" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert callbacks == [
        "adm:toggle_active:-100456",
        "proxy_chat:-100456",
        "adm:promptmenu:-100456",
        "adm:llmmenu:-100456",
        "adm:promenu:-100456",
        "adm:flowmenu:-100456",
        "adm:ttsmenu:-100456",
        "adm:umem:-100456",
        "adm:rpt:-100456",
        "adm:basic:-100456",
        "adm:groups",
    ]
    assert "adm:tzmenu:-100456" not in callbacks
    assert "adm:pmode:-100456:all" not in callbacks
    assert "adm:stats:-100456" not in callbacks


@pytest.mark.asyncio
async def test_cb_panel_groups_filter_and_pagination():
    chats = [make_chat(chat_id=-1000 - i, title=f"群{i}", is_active=(i < 7)) for i in range(8)]
    mock_repo = AsyncMock()
    mock_repo.list_all_chats.return_value = chats

    # 第 2 页（共 2 页：6 + 2）
    cb_page2 = make_callback("adm:groups:all:1")
    await cb_panel_groups(cb_page2, AsyncMock(), FakeSessionFactory(), chat_repo=mock_repo)
    kb2 = cb_page2.message.edit_text.call_args.kwargs["reply_markup"]
    cbs2 = [b.callback_data for row in kb2.inline_keyboard for b in row]
    assert "adm:menu:-1006" in cbs2
    assert "adm:menu:-1007" in cbs2
    assert "adm:menu:-1000" not in cbs2
    assert "adm:groups:all:0" in cbs2  # 上一页

    # 筛选仅已停用（只有第 7 个群）
    cb_inact = make_callback("adm:groups:inactive:0")
    await cb_panel_groups(cb_inact, AsyncMock(), FakeSessionFactory(), chat_repo=mock_repo)
    kb_inact = cb_inact.message.edit_text.call_args.kwargs["reply_markup"]
    cbs_inact = [b.callback_data for row in kb_inact.inline_keyboard for b in row]
    assert "adm:menu:-1007" in cbs_inact
    assert "adm:menu:-1000" not in cbs_inact


@pytest.mark.asyncio
async def test_cb_basic_settings_and_prompt_menu():
    chat = make_chat(system_prompt="自定义人设文本")
    chat.bot_id = None
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    cb_basic = make_callback("adm:basic:-100456")
    await cb_basic_settings(cb_basic, AsyncMock(), FakeSessionFactory(), chat_repo=mock_repo)
    basic_text = cb_basic.message.edit_text.call_args.args[0]
    assert "基础设置" in basic_text
    basic_cbs = [
        b.callback_data
        for row in cb_basic.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    assert "adm:tzmenu:-100456" in basic_cbs
    assert "adm:toggle_source:-100456" in basic_cbs
    assert "adm:cbot_menu:-100456" in basic_cbs
    assert "adm:menu:-100456" in basic_cbs

    cb_pm = make_callback("adm:promptmenu:-100456")
    await cb_prompt_menu(cb_pm, AsyncMock(), FakeSessionFactory(), chat_repo=mock_repo)
    pm_text = cb_pm.message.edit_text.call_args.args[0]
    assert "自定义人设文本" in pm_text
    pm_cbs = [
        b.callback_data
        for row in cb_pm.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    assert "adm:prompt:-100456" in pm_cbs
    assert "adm:prompt_clear:-100456" in pm_cbs


def test_render_chat_menu_text_daily_limit_zero_shows_disabled():
    """daily_limit=0 时流控行显示"已禁用"而非 0/0"""
    chat = make_chat()
    chat.agent_daily_limit = 0
    text = _render_chat_menu_text(
        chat,
        mem_stats={"message_count": 10, "chunk_count": 2},
        flow_stats={"sem_in_use": 0, "daily_used": 0},
    )
    assert "问答流控" in text
    assert "已禁用" in text


@pytest.mark.asyncio
async def test_cb_panel_root_clears_state():
    cb = make_callback("adm:root")
    mock_state = AsyncMock()

    await cb_panel_root(cb, mock_state)

    mock_state.clear.assert_called_once()
    text = cb.message.edit_text.call_args.args[0]
    assert "超级管理员控制台" in text


@pytest.mark.asyncio
async def test_edit_panel_message_not_modified_no_duplicate():
    """内容无变化时 edit 报 not modified：直接返回，不降级新发一条面板"""
    from aiogram.exceptions import TelegramBadRequest

    from src.bot.handlers.admin.utils import _edit_panel

    cb = make_callback("adm:menu:-100456")
    cb.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(
            method=MagicMock(), message="Bad Request: message is not modified"
        )
    )
    cb.bot.send_message = AsyncMock()

    await _edit_panel(cb, "面板文本")

    cb.bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_edit_panel_other_error_falls_back_to_new_message():
    """其他编辑异常仍降级为发送新消息"""
    from aiogram.exceptions import TelegramBadRequest

    from src.bot.handlers.admin.utils import _edit_panel

    cb = make_callback("adm:menu:-100456")
    cb.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(
            method=MagicMock(), message="Bad Request: message can't be edited"
        )
    )
    cb.bot.send_message = AsyncMock()

    await _edit_panel(cb, "面板文本")

    cb.bot.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_cb_panel_proxy_entry():
    cb = make_callback("adm:proxy")
    mock_state = AsyncMock()
    chat1 = make_chat(chat_id=-1001, title="群组一")
    mock_repo = AsyncMock()
    mock_repo.list_all_chats.return_value = [chat1]

    await cb_panel_proxy_entry(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    text = cb.message.edit_text.call_args.args[0]
    assert "请选择要进入对话上下文的目标群组" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "proxy_chat:-1001" in callbacks


# ---------------------------------------------------------------------------
# 开关类操作
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cb_toggle_active(fake_redis):
    chat = make_chat(is_active=True)
    cb = make_callback("adm:toggle_active:-100456")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_toggle_active(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    mock_repo.update_is_active.assert_called_once_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], chat_id=-100456, is_active=False
    )
    assert fake_factory.commit_count == 1
    assert fake_redis.data["tg:chat:-100456:is_active"] == "0"
    # 面板被原地刷新
    text = cb.message.edit_text.call_args.args[0]
    assert "群组设置" in text


@pytest.mark.asyncio
async def test_cb_toggle_source(fake_redis):
    chat = make_chat(ingestion_source="bot")
    cb = make_callback("adm:toggle_source:-100456")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_toggle_source(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    mock_repo.update_ingestion_source.assert_called_once_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], chat_id=-100456, source="userbot"
    )
    assert fake_factory.commit_count == 1
    assert fake_redis.data["tg:chat:-100456:source"] == "userbot"


# ---------------------------------------------------------------------------
# 时区设置
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cb_timezone_menu():
    cb = make_callback("adm:tzmenu:-100456")

    await cb_timezone_menu(cb)

    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "adm:settz:-100456:Asia/Shanghai" in callbacks
    assert "adm:settz:-100456:UTC" in callbacks
    assert "adm:tzcustom:-100456" in callbacks


@pytest.mark.asyncio
async def test_cb_set_timezone_preset(fake_redis):
    chat = make_chat()
    cb = make_callback("adm:settz:-100456:UTC")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_set_timezone(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    mock_repo.update_timezone.assert_called_once_with(fake_factory.write_sessions[0], chat_id=-100456, timezone="UTC")
    assert fake_factory.commit_count == 1
    cb.answer.assert_called_with("时区已更新为 UTC")


@pytest.mark.asyncio
async def test_cb_timezone_custom_enters_fsm():
    chat = make_chat()
    cb = make_callback("adm:tzcustom:-100456")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_timezone_custom(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_state.set_state.assert_called_once_with(AdminPanelInputState.waiting_tz_custom)
    mock_state.update_data.assert_called_once_with(panel_chat_id=-100456)


@pytest.mark.asyncio
async def test_handle_custom_timezone_input_valid(mock_bot, monkeypatch, fake_redis):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 200
    message.text = "America/New_York"
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {"panel_chat_id": -100456}
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    chat = make_chat()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}
    monkeypatch.setattr(
        "src.bot.handlers.admin.keyboards.get_flow_control_stats",
        AsyncMock(return_value={"sem_in_use": 0, "daily_used": 0}),
    )

    await handle_custom_timezone_input(
        message, mock_state, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
    )

    mock_repo.update_timezone.assert_called_once_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], chat_id=-100456, timezone="America/New_York"
    )
    assert fake_factory.commit_count == 1
    mock_state.clear.assert_called_once()


@pytest.mark.asyncio
async def test_handle_custom_timezone_input_invalid_stays_in_state(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 201
    message.text = "火星/奥林帕斯山"
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {"panel_chat_id": -100456}
    mock_repo = AsyncMock()

    await handle_custom_timezone_input(message, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_repo.update_timezone.assert_not_called()
    mock_state.clear.assert_not_called()  # 保持在输入状态，允许重试
    sent = mock_bot.send_message.call_args.kwargs["text"]
    assert "无效的时区名称" in sent


# ---------------------------------------------------------------------------
# 人设设置
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cb_prompt_input_enters_fsm():
    chat = make_chat()
    cb = make_callback("adm:prompt:-100456")
    mock_state = AsyncMock()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await cb_prompt_input(cb, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_state.set_state.assert_called_once_with(AdminPanelInputState.waiting_prompt)
    mock_state.update_data.assert_called_once_with(panel_chat_id=-100456)


@pytest.mark.asyncio
async def test_handle_prompt_input(mock_bot, monkeypatch, fake_redis):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 202
    message.text = "你是一个专业的助手"
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {"panel_chat_id": -100456}
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    chat = make_chat()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}
    monkeypatch.setattr(
        "src.bot.handlers.admin.keyboards.get_flow_control_stats",
        AsyncMock(return_value={"sem_in_use": 0, "daily_used": 0}),
    )

    await handle_prompt_input(
        message, mock_state, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
    )

    mock_repo.update_system_prompt.assert_called_once_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], chat_id=-100456, system_prompt="你是一个专业的助手"
    )
    assert fake_factory.commit_count == 1
    mock_state.clear.assert_called_once()


@pytest.mark.asyncio
async def test_cb_prompt_clear(fake_redis):
    chat = make_chat(system_prompt="旧人设")
    cb = make_callback("adm:prompt_clear:-100456")
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat
    mock_repo.get_chat_message_counts.return_value = {"message_count": 0, "chunk_count": 0}

    await cb_prompt_clear(cb, fake_factory, chat_repo=mock_repo, redis_client=fake_redis)

    mock_repo.update_system_prompt.assert_called_once_with(
        # S3：写仓储收到的是本次 begin() 发出的写会话，而非构造时传入的原型
        fake_factory.write_sessions[0], chat_id=-100456, system_prompt=None
    )
    assert fake_factory.commit_count == 1


# ---------------------------------------------------------------------------
# 高级配置输入解析
# ---------------------------------------------------------------------------


def test_parse_config_value_int():
    ok, val = _parse_config_value("cooldown_utility", "1800")
    assert ok and val == 1800

    ok, _ = _parse_config_value("min_message_gap", "abc")
    assert not ok

    ok, _ = _parse_config_value("max_daily_banter", "-1")
    assert not ok


def test_parse_config_value_quiet_hours():
    ok, val = _parse_config_value("quiet_hours", "01:00-08:00")
    assert ok and val == "01:00-08:00"

    ok, val = _parse_config_value("quiet_hours", "无")
    assert ok and val is None

    ok, _ = _parse_config_value("quiet_hours", "1:00-8:00")
    assert not ok


@pytest.mark.asyncio
async def test_handle_config_value_input_int(mock_bot, fake_redis):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 203
    message.text = "25"
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {"panel_chat_id": -100456, "config_key": "min_message_gap"}
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    chat = make_chat()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = chat

    await handle_config_value_input(
        message, mock_state, fake_factory, chat_repo=mock_repo, redis_client=fake_redis
    )

    mock_repo.update_proactive_config.assert_called_once()
    kwargs = mock_repo.update_proactive_config.call_args.kwargs
    assert kwargs["proactive_min_message_gap"] == 25
    assert fake_factory.commit_count == 1
    mock_state.clear.assert_called_once()


@pytest.mark.asyncio
async def test_handle_config_value_input_invalid_stays(mock_bot):
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 123
    message.message_id = 204
    message.text = "不是数字"
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {"panel_chat_id": -100456, "config_key": "cooldown_utility"}
    mock_repo = AsyncMock()

    await handle_config_value_input(message, mock_state, FakeSessionFactory(), chat_repo=mock_repo)

    mock_repo.update_proactive_config.assert_not_called()
    mock_state.clear.assert_not_called()
    assert "请输入整数" in mock_bot.send_message.call_args.kwargs["text"]


# ---------------------------------------------------------------------------
# 代理会话流程（入口已并入控制台）
# ---------------------------------------------------------------------------


def _attach_default_llm_config(chat_repo: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config import settings
    from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
    from src.services.llm_config import encrypt_api_key

    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())
    prov = LLMProvider(
        id=1,
        name="DeepSeek",
        api_base="https://api.deepseek.com/v1",
        api_key_enc=encrypt_api_key("sk-test"),
    )
    mdl = LLMModel(
        id=1,
        provider_id=1,
        model_key="deepseek-chat",
        display_name="DeepSeek-V3",
        supports_vision=False,
        supports_reasoning=False,
    )
    mdl.provider = prov
    cfg_row = ChatLLMConfig(chat_id=0, main_model_id=1)
    cfg_row.main_model = mdl
    cfg_row.vision_model = None
    cfg_row.scorer_model = None
    chat_repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: cfg_row if cid == 0 else None
    )


@pytest.mark.asyncio
async def test_proxy_chat_fsm_flow(mock_bot, monkeypatch):
    """管理员通过面板/命令进入 FSM 代理问答的完整生命周期"""
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_state = AsyncMock()

    # 1. /chat 直接列出群组选择键盘（不再接受 chat_id 参数）
    message = MagicMock()
    message.bot = mock_bot
    message.chat.id = 888
    message.message_id = 200

    chat1 = make_chat(chat_id=-100111, title="独立开发者群")
    mock_chat_repo = AsyncMock()
    mock_chat_repo.list_all_chats.return_value = [chat1]
    mock_chat_repo.get_chat.return_value = chat1

    await cmd_proxy_chat(message, mock_state, fake_factory, chat_repo=mock_chat_repo)
    mock_bot.send_message.assert_called_once()
    assert "请选择您要进入对话上下文的目标群组" in mock_bot.send_message.call_args.kwargs["text"]
    reply_markup = mock_bot.send_message.call_args.kwargs["reply_markup"]
    assert reply_markup.inline_keyboard[0][0].callback_data == "proxy_chat:-100111"

    # 2. 点击按钮进入 FSM 状态（先清理残留状态）
    mock_bot.send_message.reset_mock()
    cb = make_callback("proxy_chat:-100111")
    await cb_select_proxy_chat(cb, mock_state, fake_factory, chat_repo=mock_chat_repo)
    # cmd_proxy_chat 与 cb_select_proxy_chat 各清理一次残留状态
    assert mock_state.clear.call_count == 2
    mock_state.set_state.assert_called_once_with(AdminProxyChatState.chatting)
    mock_state.update_data.assert_called_once_with(
        target_chat_id=-100111,
        target_chat_title="独立开发者群",
        timezone="Asia/Shanghai",
        custom_prompt=None,
    )
    assert "已进入" in cb.message.edit_text.call_args.args[0]
    assert "独立开发者群" in cb.message.edit_text.call_args.args[0]

    # 3. 在 chatting 状态下发送普通文本，触发智能体代聊（实时从 DB 读取最新人设）
    chat1.system_prompt = "极简技术导师"
    mock_state.get_data.return_value = {
        "target_chat_id": -100111,
        "target_chat_title": "独立开发者群",
        "timezone": "Asia/Shanghai",
        "custom_prompt": "极简技术导师",
    }

    mock_bot.me.return_value = MagicMock(full_name="测试Bot", username="test_bot")

    query_msg = MagicMock()
    query_msg.bot = mock_bot
    query_msg.chat.id = 888
    query_msg.message_id = 205
    query_msg.text = "今天群里聊了什么？"
    query_msg.from_user = MagicMock(full_name="管理员大佬", username="admin_boss")

    _attach_default_llm_config(mock_chat_repo, monkeypatch)

    mock_run_agent = AsyncMock(return_value="独立开发者群今天讨论了自动化构建部署。")
    mock_build_mem = AsyncMock(return_value=[{"role": "user", "content": "张三: CI/CD 怎么配？"}])
    with (
        patch("src.bot.handlers.admin.proxy.agent_service.chat", mock_run_agent),
        patch("src.bot.handlers.admin.proxy.memory_service.build_working_memory", mock_build_mem),
    ):
        await handle_proxy_chat_message(
            message=query_msg,
            state=mock_state,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
        )

    mock_build_mem.assert_called_once()
    _wm_kwargs = mock_build_mem.call_args.kwargs
    assert _wm_kwargs["chat_id"] == -100111
    assert _wm_kwargs["timezone_str"] == "Asia/Shanghai"
    # S3：读上下文拿到的须是 factory 本次发出的读会话之一，而非写会话
    assert _wm_kwargs["session"] in fake_factory.read_sessions
    assert _wm_kwargs["session"] not in fake_factory.write_sessions
    mock_run_agent.assert_called_once_with(
        session_factory=fake_factory,
        chat_id=-100111,
        chat_title="独立开发者群",
        timezone_str="Asia/Shanghai",
        user_query="今天群里聊了什么？",
        recent_context=[{"role": "user", "content": "张三: CI/CD 怎么配？"}],
        llm_config=ANY,
        custom_system_prompt="极简技术导师",
        sender_name="管理员大佬",
        bot_name="测试Bot",
        image_data_url=None,
        chat_language="zh-CN",
    )
    mock_bot.send_message.assert_called_once()
    assert mock_bot.send_message.call_args.kwargs["chat_id"] == 888
    assert "自动化构建部署" in mock_bot.send_message.call_args.kwargs["text"]

    # 4. /exit 退出代理状态
    mock_state.get_state.return_value = AdminProxyChatState.chatting
    exit_msg = MagicMock()
    exit_msg.bot = mock_bot
    exit_msg.chat.id = 888
    exit_msg.message_id = 210

    mock_bot.send_message.reset_mock()
    await cmd_exit_proxy(exit_msg, mock_state)
    assert mock_state.clear.call_count == 3
    assert "已退出" in mock_bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_proxy_chat_with_image(mock_bot, monkeypatch):
    """管理员在私聊代理状态下发送图片"""
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {
        "target_chat_id": -100111,
        "target_chat_title": "独立开发者群",
        "timezone": "Asia/Shanghai",
        "custom_prompt": None,
    }

    mock_bot.me.return_value = MagicMock(full_name="测试Bot", username="test_bot")

    query_msg = MagicMock()
    query_msg.bot = mock_bot
    query_msg.chat.id = 888
    query_msg.message_id = 205
    query_msg.text = None
    query_msg.caption = "看下这个报错"
    query_msg.photo = [MagicMock(file_id="p123")]
    query_msg.reply_to_message = None
    query_msg.from_user = MagicMock(full_name="管理员", username="admin")

    mock_chat_repo = AsyncMock()
    _attach_default_llm_config(mock_chat_repo, monkeypatch)

    mock_run_agent = AsyncMock(return_value="图里显示的是 500 内部服务器错误。")
    with (
        patch(
            "src.bot.handlers.admin.proxy.extract_and_download_photo",
            new=AsyncMock(return_value="data:image/jpeg;base64,proxyimg"),
        ),
        patch("src.bot.handlers.admin.proxy.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.admin.proxy.agent_service.chat", mock_run_agent),
    ):
        await handle_proxy_chat_message(
            message=query_msg,
            state=mock_state,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
        )

    mock_run_agent.assert_called_once_with(
        session_factory=fake_factory,
        chat_id=-100111,
        chat_title="独立开发者群",
        timezone_str="Asia/Shanghai",
        user_query="看下这个报错",
        recent_context=[],
        llm_config=ANY,
        custom_system_prompt=None,
        sender_name="管理员",
        bot_name="测试Bot",
        image_data_url="data:image/jpeg;base64,proxyimg",
        chat_language="zh-CN",
    )
    mock_bot.send_message.assert_called_once()
    assert "500 内部服务器错误" in mock_bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_proxy_chat_with_image_download_failure(mock_bot):
    """管理员在私聊代理状态下发图但下载失败，直接返回提示不调 Agent"""
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {
        "target_chat_id": -100111,
        "target_chat_title": "独立开发者群",
        "timezone": "Asia/Shanghai",
        "custom_prompt": None,
    }

    mock_run_agent = AsyncMock()
    query_msg = MagicMock()
    query_msg.bot = mock_bot
    query_msg.chat.id = 888
    query_msg.message_id = 206
    query_msg.text = None
    query_msg.caption = None
    query_msg.photo = [MagicMock(file_id="bad_img")]
    query_msg.reply_to_message = None

    with (
        patch(
            "src.bot.handlers.admin.proxy.extract_and_download_photo",
            new=AsyncMock(return_value=None),
        ),
        patch("src.bot.handlers.admin.proxy.agent_service.chat", mock_run_agent),
    ):
        await handle_proxy_chat_message(
            message=query_msg,
            state=mock_state,
            session_factory=fake_factory,
        )

    mock_run_agent.assert_not_called()
    mock_bot.send_message.assert_called_once()
    assert "图片获取失败" in mock_bot.send_message.call_args.kwargs["text"]


# ---------------------------------------------------------------------------
# /activate 私聊按 ID 激活群组
# ---------------------------------------------------------------------------


def _make_private_activate_message(args, chat_id=111):
    msg = MagicMock()
    msg.chat.id = chat_id
    msg.chat.type = "private"
    msg.from_user.id = chat_id
    msg.message_id = 7
    msg.bot = AsyncMock()
    cmd = MagicMock()
    cmd.args = args
    return msg, cmd


@pytest.mark.asyncio
async def test_cmd_activate_group_private_success(fake_redis, monkeypatch):
    # S6：不再 whole-mock set_chat_active，改为跑真实实现并断言其提交行为：
    # update_is_active 在 begin() 写会话内执行且事务提交，随后 Redis 缓存同步为 "1"。
    mock_update = AsyncMock()
    monkeypatch.setattr("src.bot.utils.chat_status.default_chat_repo.update_is_active", mock_update)
    mock_send = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.safe_send_message", mock_send)

    msg, cmd = _make_private_activate_message("-100999")
    msg.bot.get_chat = AsyncMock(return_value=MagicMock(title="目标群"))
    fake_factory = FakeSessionFactory()

    await cmd_activate_group(msg, cmd, fake_factory, redis_client=fake_redis)

    mock_update.assert_awaited_once_with(
        fake_factory.write_sessions[0], chat_id=-100999, is_active=True, title="目标群"
    )
    assert fake_factory.begin_count == 1
    assert fake_factory.commit_count == 1
    assert fake_factory.rollback_count == 0
    assert fake_redis.data["tg:chat:-100999:is_active"] == "1"
    assert "已激活" in mock_send.call_args.args[2]
    assert "-100999" in mock_send.call_args.args[2]


@pytest.mark.asyncio
async def test_cmd_activate_group_private_no_args_shows_usage(fake_redis, monkeypatch):
    mock_set_active = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.set_chat_active", mock_set_active)
    mock_send = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.safe_send_message", mock_send)

    msg, cmd = _make_private_activate_message(None)

    await cmd_activate_group(msg, cmd, FakeSessionFactory(), redis_client=fake_redis)

    mock_set_active.assert_not_called()
    assert "用法" in mock_send.call_args.args[2]


@pytest.mark.asyncio
async def test_cmd_activate_group_private_bad_id(fake_redis, monkeypatch):
    mock_set_active = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.set_chat_active", mock_set_active)
    mock_send = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.safe_send_message", mock_send)

    msg, cmd = _make_private_activate_message("not-a-number")

    await cmd_activate_group(msg, cmd, FakeSessionFactory(), redis_client=fake_redis)

    mock_set_active.assert_not_called()
    assert "格式不正确" in mock_send.call_args.args[2]


@pytest.mark.asyncio
async def test_cmd_activate_group_private_get_chat_fails(fake_redis, monkeypatch):
    from aiogram.exceptions import TelegramBadRequest

    mock_set_active = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.set_chat_active", mock_set_active)
    mock_send = AsyncMock()
    monkeypatch.setattr("src.bot.handlers.admin.entry.safe_send_message", mock_send)

    msg, cmd = _make_private_activate_message("-100999")
    msg.bot.get_chat = AsyncMock(
        side_effect=TelegramBadRequest(method="getChat", message="Bad Request: chat not found")
    )
    fake_factory = FakeSessionFactory()

    await cmd_activate_group(msg, cmd, fake_factory, redis_client=fake_redis)

    mock_set_active.assert_not_called()
    assert fake_factory.commit_count == 0
    assert "无法获取该群组信息" in mock_send.call_args.args[2]


@pytest.mark.asyncio
async def test_cb_select_proxy_chat_closes_db_before_callback_answer():
    """目标群组不存在时，必须先释放 DB 读会话再执行 callback.answer HTTP I/O"""
    timeline: list[str] = []

    class _TrackedReadCtx:
        async def __aenter__(self):
            timeline.append("db:enter")
            return AsyncMock()

        async def __aexit__(self, *_args):
            timeline.append("db:exit")

    factory = MagicMock()
    factory.side_effect = lambda: _TrackedReadCtx()
    mock_repo = AsyncMock()
    mock_repo.get_chat.return_value = None
    cb = make_callback("proxy_chat:-100404")

    async def _tracked_answer(*_args, **_kwargs):
        timeline.append("cb:answer")

    cb.answer.side_effect = _tracked_answer

    await cb_select_proxy_chat(cb, AsyncMock(), factory, chat_repo=mock_repo)

    assert timeline == ["db:enter", "db:exit", "cb:answer"]
    # M15：除只读会话外全程未开写会话（begin 绝不能被调用）
    factory.begin.assert_not_called()
    cb.answer.assert_awaited_once_with("未找到该群组记录", show_alert=True)


@pytest.mark.asyncio
async def test_proxy_chat_message_forwards_chat_and_llm_repos(monkeypatch):
    """代理消息主链路应将自定义 chat_repo 与 llm_repo 向下游透传而非回退默认全局仓储"""
    from cryptography.fernet import Fernet

    from src.config import settings
    from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
    from src.services.agent_types import AgentChatResponse
    from src.services.billing import LLMCallUsage
    from src.services.llm_config import encrypt_api_key

    # M15：直接通过真实配置解析路径，注入的 chat_repo 必须被用于解析按群 LLM 配置并透传给 agent_service.chat
    monkeypatch.setattr(
        settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    prov = LLMProvider(
        id=1, name="DeepSeek", api_base="https://api.deepseek.com/v1",
        api_key_enc=encrypt_api_key("sk-test"),
    )
    mdl = LLMModel(
        id=10, provider_id=1, model_key="deepseek-chat", display_name="DeepSeek-V3",
        supports_vision=False, supports_reasoning=False,
        input_price_per_m=2000.0, cached_input_price_per_m=500.0, output_price_per_m=8000.0,
    )
    mdl.provider = prov
    chat_cfg = ChatLLMConfig(chat_id=-100111, main_model_id=10)
    chat_cfg.main_model = mdl

    async def _get_llm_config(session, chat_id):
        return chat_cfg if chat_id == -100111 else None

    fake_factory = FakeSessionFactory()
    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_llm_config = AsyncMock(side_effect=_get_llm_config)
    mock_llm_repo = AsyncMock()
    mock_run_agent = AsyncMock(
        return_value=AgentChatResponse(
            "代理回答完成",
            total_credits=1.2,
            usage_records=[
                LLMCallUsage(
                    provider_name="DeepSeek",
                    model_key="deepseek-chat",
                    prompt_tokens=80,
                    cached_tokens=0,
                    completion_tokens=20,
                    credits_cost=1.2,
                )
            ],
        )
    )
    mock_state = AsyncMock()
    mock_state.get_data.return_value = {
        "target_chat_id": -100111,
        "target_chat_title": "Test Group",
        "timezone": "Asia/Shanghai",
        "custom_prompt": None,
    }
    mock_bot = AsyncMock()
    mock_bot.me.return_value = MagicMock(full_name="Bot", username="test_bot")
    query_msg = MagicMock(
        bot=mock_bot,
        chat=MagicMock(id=888),
        message_id=205,
        text="总结今天",
        caption=None,
        photo=None,
        from_user=MagicMock(id=1, full_name="Admin", username="admin"),
    )

    with (
        patch("src.bot.handlers.admin.proxy._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.admin.proxy.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.admin.proxy.agent_service.chat", mock_run_agent),
    ):
        await handle_proxy_chat_message(
            message=query_msg,
            state=mock_state,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            llm_repo=mock_llm_repo,
        )

    # M15：注入的 chat_repo 必须真被用于配置解析（单群 + 全局各查一次），
    # 且查的是本次发出的读会话——实现若忽略传入的 chat_repo 回退默认仓储即变红
    assert mock_chat_repo.get_llm_config.await_count == 2
    assert mock_chat_repo.get_llm_config.call_args_list[0].args[1] == -100111
    assert mock_chat_repo.get_llm_config.call_args_list[1].args[1] == 0
    assert mock_chat_repo.get_llm_config.call_args_list[0].args[0] in fake_factory.read_sessions
    # M15：agent_service.chat 的参数全量断言（含解析后的群 llm_config）
    mock_run_agent.assert_awaited_once_with(
        session_factory=fake_factory,
        chat_id=-100111,
        chat_title="Test Group",
        timezone_str="Asia/Shanghai",
        user_query="总结今天",
        recent_context=[],
        llm_config=ANY,
        custom_system_prompt=None,
        sender_name="Admin",
        bot_name="Bot",
        image_data_url=None,
        chat_language="zh-CN",
    )
    resolved_cfg = mock_run_agent.call_args.kwargs["llm_config"]
    assert resolved_cfg.model == "deepseek-chat"
    assert resolved_cfg.is_custom is True
    mock_llm_repo.record_usage.assert_awaited_once()
    assert mock_llm_repo.record_usage.call_args.kwargs["scene"] == "admin_proxy"
    assert fake_factory.commit_count == 1


@pytest.mark.asyncio
async def test_chat_status_ttl_and_redis_write_failure_clears_stale_key(fake_redis):
    """状态缓存写回设置 TTL，跳过空 pipeline，且写失败时删除旧键防脏读"""
    from src.bot.utils.chat_status import (
        CHAT_CACHE_TTL_SECONDS,
        set_chat_active,
        set_chat_assigned_bot_id,
        set_chat_proactive_config,
    )

    mock_repo = AsyncMock()
    factory = FakeSessionFactory()

    await set_chat_active(fake_redis, factory, -1001, True, title=None, chat_repo=mock_repo)
    assert fake_redis.ttls["tg:chat:-1001:is_active"] == CHAT_CACHE_TTL_SECONDS

    # 无缓存字段更新时不应触发空 pipeline 执行
    with patch.object(fake_redis, "pipeline") as mock_pipe:
        await set_chat_proactive_config(
            fake_redis, factory, -1001, chat_repo=mock_repo, proactive_cooldown_utility=900
        )
        mock_pipe.assert_not_called()

    # 缓存写入异常时尽力删除旧缓存键而不阻断返回
    fake_redis.data["tg:chat:-1001:bot_id"] = "999"

    async def _boom_set(*_args, **_kwargs):
        raise RuntimeError("redis down")

    fake_redis.set = _boom_set  # type: ignore[method-assign]
    await set_chat_assigned_bot_id(fake_redis, factory, -1001, 1002, chat_repo=mock_repo)
    assert "tg:chat:-1001:bot_id" not in fake_redis.data
