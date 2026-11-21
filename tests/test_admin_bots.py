from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.handlers.admin.bots import (
    cb_admin_bot_add,
    cb_admin_bot_setdefault,
    cb_admin_bot_toggle,
    cb_admin_bot_view,
    cb_admin_bots_root,
    cb_admin_chat_bot_menu,
    cb_admin_chat_bot_set,
    msg_admin_bot_token_input,
)
from src.bot.manager import bot_manager
from src.bot.states import AdminBotInputState
from src.db.models import BotAccount
from tests.conftest import FakeSessionFactory


def make_bot_account(bot_id=1001, username="test_bot", is_active=True, is_default=False):
    bot = MagicMock(spec=BotAccount)
    bot.bot_id = bot_id
    bot.username = username
    bot.display_name = f"Bot {bot_id}"
    bot.is_active = is_active
    bot.is_default = is_default
    return bot


def make_callback(data: str):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=12345)
    cb.bot = AsyncMock()
    return cb


@pytest.mark.asyncio
async def test_admin_bots_root():
    cb = make_callback("adm:bots")
    state = AsyncMock()
    repo = AsyncMock()
    repo.list_all_bots = AsyncMock(return_value=[make_bot_account(1001), make_bot_account(1002)])

    await cb_admin_bots_root(cb, state, FakeSessionFactory(), bot_repository=repo)
    cb.message.edit_text.assert_awaited_once()
    assert "Telegram 机器人管理" in cb.message.edit_text.call_args[0][0]


@pytest.mark.asyncio
async def test_admin_bot_view():
    cb = make_callback("adm:bot:view:1001")
    state = AsyncMock()
    b_repo = AsyncMock()
    b_repo.get_bot = AsyncMock(return_value=make_bot_account(1001))
    c_repo = AsyncMock()
    c_repo.list_chats_by_bot = AsyncMock(return_value=[MagicMock(), MagicMock()])

    await cb_admin_bot_view(cb, state, FakeSessionFactory(), bot_repository=b_repo, chat_repository=c_repo)
    cb.message.edit_text.assert_awaited_once()
    assert "@test_bot" in cb.message.edit_text.call_args[0][0]
    assert "2" in cb.message.edit_text.call_args[0][0]


@pytest.mark.asyncio
async def test_admin_bot_toggle():
    cb = make_callback("adm:bot:toggle:1001")
    session = AsyncMock()
    fake_factory = FakeSessionFactory(session)
    b_repo = AsyncMock()
    b_repo.get_bot = AsyncMock(return_value=make_bot_account(1001, is_active=True))
    b_repo.set_bot_active = AsyncMock()
    b_repo.list_all_bots = AsyncMock(return_value=[make_bot_account(1001, is_active=False)])

    dummy_bot = MagicMock()
    bot_manager.register_bot_instance(dummy_bot, 1001, "test_bot")

    try:
        await cb_admin_bot_toggle(cb, fake_factory, bot_repository=b_repo)
        b_repo.set_bot_active.assert_awaited_once_with(fake_factory.write_sessions[0], 1001, is_active=False)
        assert fake_factory.commit_count == 1
        assert bot_manager.is_bot_active(1001) is False
    finally:
        bot_manager.set_bot_active(1001, is_active=True)
        bot_manager._bots.pop(1001, None)


@pytest.mark.asyncio
async def test_admin_bot_toggle_default_protected():
    """验证默认主控机器人受保护，禁止被管理员停用"""
    cb = make_callback("adm:bot:toggle:1001")
    fake_factory = FakeSessionFactory()
    b_repo = AsyncMock()
    b_repo.get_bot = AsyncMock(return_value=make_bot_account(1001, is_active=True, is_default=True))
    b_repo.set_bot_active = AsyncMock()

    await cb_admin_bot_toggle(cb, fake_factory, bot_repository=b_repo)
    b_repo.set_bot_active.assert_not_called()
    assert fake_factory.commit_count == 0
    cb.answer.assert_awaited_once()
    assert "受保护，禁止停用" in cb.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_admin_bot_setdefault():
    cb = make_callback("adm:bot:setdefault:1002")
    session = AsyncMock()
    fake_factory = FakeSessionFactory(session)
    b_repo = AsyncMock()
    b_repo.set_default_bot = AsyncMock()
    b_repo.list_all_bots = AsyncMock(return_value=[make_bot_account(1002, is_default=True)])

    await cb_admin_bot_setdefault(cb, fake_factory, bot_repository=b_repo)
    b_repo.set_default_bot.assert_awaited_once_with(fake_factory.write_sessions[0], 1002)
    assert fake_factory.commit_count == 1
    assert bot_manager._default_bot_id == 1002


@pytest.mark.asyncio
async def test_admin_bot_add_and_input():
    cb = make_callback("adm:bot:add")
    state = AsyncMock()
    await cb_admin_bot_add(cb, state)
    state.set_state.assert_awaited_once_with(AdminBotInputState.waiting_token)

    msg = MagicMock()
    msg.text = "123456789:ABC_def_valid_token"
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    session_factory = MagicMock()

    mock_account = make_bot_account(123456789, username="new_bot")
    with patch(
        "src.bot.handlers.admin.bots.bot_manager.register_new_bot",
        new=AsyncMock(return_value=mock_account),
    ) as mock_register:
        await msg_admin_bot_token_input(msg, state, session_factory)
        mock_register.assert_awaited_once_with(
            session_factory=session_factory, token="123456789:ABC_def_valid_token"
        )
        msg.delete.assert_awaited_once()
        state.clear.assert_awaited_once()
        msg.answer.assert_awaited_once()
        assert "新机器人添加成功" in msg.answer.call_args[0][0]
        assert "重启后生效" in msg.answer.call_args[0][0] or "重启" in msg.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_admin_chat_bot_menu_and_set(fake_redis):
    cb = make_callback("adm:cbot_menu:-1001234")
    fake_factory = FakeSessionFactory()
    c_repo = AsyncMock()
    c_repo.get_chat = AsyncMock(
        return_value=MagicMock(chat_id=-1001234, title="Test Group", bot_id=1001)
    )
    b_repo = AsyncMock()
    b_repo.list_active_bots = AsyncMock(
        return_value=[make_bot_account(1001), make_bot_account(1002)]
    )

    await cb_admin_chat_bot_menu(cb, fake_factory, chat_repository=c_repo, bot_repository=b_repo)
    cb.message.edit_text.assert_awaited_once()

    cb_set = make_callback("adm:cbot_set:-1001234:1002")
    with patch("src.bot.handlers.admin.bots.set_chat_assigned_bot_id", new=AsyncMock()) as mock_set:
        with patch(
            "src.bot.handlers.admin.bots._refresh_basic_settings", new=AsyncMock()
        ) as mock_refresh:
            await cb_admin_chat_bot_set(
                cb_set, fake_factory, chat_repository=c_repo, redis_client=fake_redis
            )
            mock_set.assert_awaited_once()
            assert mock_set.call_args.args[0] is fake_redis
            assert mock_set.call_args.args[1] is fake_factory
            mock_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_bot_m15_html_escape_and_invalid_callback_answers():
    from aiogram.exceptions import TelegramBadRequest

    # 1) msg_admin_bot_token_input 转义 display_name / username 并显式传 parse_mode="HTML"
    msg = MagicMock()
    msg.text = "123456789:ABC_def_valid_token"
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    state = AsyncMock()
    session_factory = MagicMock()
    evil_acc = make_bot_account(123456789, username="evil<bot")
    evil_acc.display_name = "Bob & <Co>"
    with patch(
        "src.bot.handlers.admin.bots.bot_manager.register_new_bot",
        new=AsyncMock(return_value=evil_acc),
    ):
        await msg_admin_bot_token_input(msg, state, session_factory)
    assert msg.answer.call_args.kwargs.get("parse_mode") == "HTML"
    sent_html = msg.answer.call_args.args[0]
    assert "Bob &amp; &lt;Co&gt;" in sent_html
    assert "@evil&lt;bot" in sent_html

    # 2) 若 HTML 发送遭遇 TelegramBadRequest，降级为纯文本 (parse_mode=None)
    msg_fb = MagicMock()
    msg_fb.text = "123456789:ABC_def_valid_token"
    msg_fb.answer = AsyncMock(
        side_effect=[TelegramBadRequest(method=MagicMock(), message="can't parse"), None]
    )
    msg_fb.delete = AsyncMock()
    with patch(
        "src.bot.handlers.admin.bots.bot_manager.register_new_bot",
        new=AsyncMock(return_value=evil_acc),
    ):
        await msg_admin_bot_token_input(msg_fb, AsyncMock(), session_factory)
    assert msg_fb.answer.await_count == 2
    assert msg_fb.answer.call_args_list[1].kwargs.get("parse_mode") is None
    assert "<b>" not in msg_fb.answer.call_args_list[1].args[0]
    assert "Bob & <Co>" in msg_fb.answer.call_args_list[1].args[0]

    # 3) 非法参数与缺失记录的早退必须 answer callback，避免前端按钮一直转圈
    b_repo = AsyncMock()
    b_repo.get_bot = AsyncMock(return_value=None)
    for bad_cb, handler in (
        (make_callback("adm:bot:toggle:abc"), lambda c: cb_admin_bot_toggle(c, FakeSessionFactory(), bot_repository=b_repo)),
        (make_callback("adm:bot:toggle:999"), lambda c: cb_admin_bot_toggle(c, FakeSessionFactory(), bot_repository=b_repo)),
        (make_callback("adm:bot:setdefault:abc"), lambda c: cb_admin_bot_setdefault(c, FakeSessionFactory(), bot_repository=b_repo)),
        (make_callback("adm:cbot_set:-1001"), lambda c: cb_admin_chat_bot_set(c, FakeSessionFactory())),
    ):
        await handler(bad_cb)
        bad_cb.answer.assert_awaited_once()
        assert bad_cb.answer.call_args.kwargs.get("show_alert") is True

