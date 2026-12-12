from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

from src.bot.handlers.admin.bots import (
    cb_admin_bot_legacy_removed,
    cb_admin_bot_view,
    cb_admin_bots_root,
    cb_admin_chat_bot_clear,
    cb_admin_chat_bot_menu,
    cb_admin_chat_bot_set,
    msg_admin_bot_legacy_token_input,
)
from src.bot.manager import bot_manager
from tests.conftest import FakeSessionFactory


def make_callback(data: str):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=12345)
    cb.bot = AsyncMock()
    return cb


def make_online_bot(status: str = "administrator"):
    bot = MagicMock()
    bot.get_chat_member = AsyncMock(return_value=MagicMock(status=status))
    return bot


@pytest.mark.asyncio
async def test_admin_bots_root_reads_loaded_env_bots():
    bot_manager.register_bot_instance(make_online_bot(), 1001, "alpha_bot", "Alpha")
    bot_manager.register_bot_instance(make_online_bot(), 1002, "beta_bot", "Beta")
    cb = make_callback("adm:bots")
    state = AsyncMock()

    await cb_admin_bots_root(cb, state)
    cb.message.edit_text.assert_awaited_once()
    text = cb.message.edit_text.call_args[0][0]
    assert "Telegram 机器人状态" in text
    assert "<code>2</code>" in text
    assert ".env" in text
    cb.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_bot_view_escapes_html_and_lists_chats():
    bot_manager.register_bot_instance(make_online_bot(), 1001, "evil<bot", "Bob & <Co>")
    cb = make_callback("adm:bot:view:1001")
    state = AsyncMock()
    c_repo = AsyncMock()
    c_repo.list_chats_by_bot = AsyncMock(
        return_value=[
            MagicMock(chat_id=-1001, title="技术群", is_active=True),
            MagicMock(chat_id=-1002, title="闲聊群", is_active=False),
        ]
    )

    await cb_admin_bot_view(cb, state, FakeSessionFactory(), chat_repository=c_repo)
    cb.message.edit_text.assert_awaited_once()
    text = cb.message.edit_text.call_args[0][0]
    assert "@evil&lt;bot" in text
    assert "Bob &amp; &lt;Co&gt;" in text
    assert "<code>2</code>" in text
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "adm:menu:-1001" in cbs
    assert "adm:menu:-1002" in cbs


@pytest.mark.asyncio
async def test_admin_bot_view_invalid_and_offline_alerts():
    bot_manager.register_bot_instance(make_online_bot(), 1001, "alpha_bot", "Alpha")
    for bad_data in ("adm:bot:view:abc", "adm:bot:view:²", "adm:bot:view:9999"):
        cb = make_callback(bad_data)
        await cb_admin_bot_view(cb, AsyncMock(), FakeSessionFactory(), chat_repository=AsyncMock())
        cb.answer.assert_awaited_once()
        assert cb.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_admin_bot_legacy_callbacks_and_token_fsm_fallback():
    """升级后旧版按钮回调弹窗并刷新面板；残留旧 Token FSM 立即删消息并清状态。"""
    bot_manager.register_bot_instance(make_online_bot(), 1001, "alpha_bot", "Alpha")
    for legacy_cb in ("adm:bot:add", "adm:bot:toggle:1001", "adm:bot:setdefault:1001"):
        cb = make_callback(legacy_cb)
        state = AsyncMock()
        await cb_admin_bot_legacy_removed(cb, state)
        state.clear.assert_awaited_once()
        cb.message.edit_text.assert_awaited_once()
        assert cb.answer.call_args.kwargs.get("show_alert") is True
        assert ".env" in cb.answer.call_args.args[0]

    msg = MagicMock()
    msg.text = "12345:secret_token_must_be_deleted"
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    state = AsyncMock()
    await msg_admin_bot_legacy_token_input(msg, state)
    msg.delete.assert_awaited_once()
    state.clear.assert_awaited_once()
    assert ".env" in msg.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_admin_chat_bot_menu_set_membership_and_clear(fake_redis):
    bot_a = make_online_bot("administrator")
    bot_b = make_online_bot("member")
    bot_outside = MagicMock()
    bot_outside.get_chat_member = AsyncMock(
        side_effect=TelegramBadRequest(method="getChatMember", message="chat not found")
    )
    bot_left = make_online_bot("left")
    bot_manager.register_bot_instance(bot_a, 1001, "alpha_bot", "Alpha")
    bot_manager.register_bot_instance(bot_b, 1002, "beta_bot", "Beta")
    bot_manager.register_bot_instance(bot_outside, 1003, "outside_bot", "Outside")
    bot_manager.register_bot_instance(bot_left, 1004, "left_bot", "Left")

    cb = make_callback("adm:cbot_menu:-1001234")
    fake_factory = FakeSessionFactory()
    c_repo = AsyncMock()
    c_repo.get_chat = AsyncMock(
        return_value=MagicMock(chat_id=-1001234, title="Test Group", bot_id=1001)
    )

    await cb_admin_chat_bot_menu(cb, fake_factory, chat_repository=c_repo)
    cb.message.edit_text.assert_awaited_once()
    assert "@alpha_bot" in cb.message.edit_text.call_args[0][0]
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "adm:cbot_set:-1001234:1001" in cbs
    assert "adm:cbot_set:-1001234:1002" in cbs
    assert "adm:cbot_clear:-1001234" in cbs

    # 手动切换到在群内的在线 Bot 1002
    cb_set = make_callback("adm:cbot_set:-1001234:1002")
    with (
        patch("src.bot.handlers.admin.bots.set_chat_assigned_bot_id", new=AsyncMock()) as mock_set,
        patch("src.bot.handlers.admin.bots._refresh_basic_settings", new=AsyncMock()) as mock_refresh,
    ):
        await cb_admin_chat_bot_set(
            cb_set, fake_factory, chat_repository=c_repo, redis_client=fake_redis
        )
        bot_b.get_chat_member.assert_awaited_once_with(-1001234, 1002)
        mock_set.assert_awaited_once_with(
            fake_redis, fake_factory, -1001234, 1002, chat_repo=c_repo
        )
        mock_refresh.assert_awaited_once()

    # 切换到不在线 / 不在群内 / 已离群 Bot 均被拦截
    for bad_bot_id in (9999, 1003, 1004):
        cb_bad = make_callback(f"adm:cbot_set:-1001234:{bad_bot_id}")
        with patch("src.bot.handlers.admin.bots.set_chat_assigned_bot_id", new=AsyncMock()) as m:
            await cb_admin_chat_bot_set(
                cb_bad, fake_factory, chat_repository=c_repo, redis_client=fake_redis
            )
            m.assert_not_awaited()
            assert cb_bad.answer.call_args.kwargs.get("show_alert") is True

    # 不存在的群组禁止写入幽灵记录
    missing_repo = AsyncMock()
    missing_repo.get_chat = AsyncMock(return_value=None)
    for bad_cb, fn in (
        (make_callback("adm:cbot_set:-100999:1002"), cb_admin_chat_bot_set),
        (make_callback("adm:cbot_clear:-100999"), cb_admin_chat_bot_clear),
    ):
        with patch("src.bot.handlers.admin.bots.set_chat_assigned_bot_id", new=AsyncMock()) as m:
            await fn(bad_cb, fake_factory, chat_repository=missing_repo, redis_client=fake_redis)
            m.assert_not_awaited()
            assert bad_cb.answer.call_args.kwargs.get("show_alert") is True

    # 恢复自动分配（清空 bot_id）
    cb_clear = make_callback("adm:cbot_clear:-1001234")
    with (
        patch("src.bot.handlers.admin.bots.set_chat_assigned_bot_id", new=AsyncMock()) as mock_set,
        patch("src.bot.handlers.admin.bots._refresh_basic_settings", new=AsyncMock()) as mock_refresh,
    ):
        await cb_admin_chat_bot_clear(
            cb_clear, fake_factory, chat_repository=c_repo, redis_client=fake_redis
        )
        mock_set.assert_awaited_once_with(
            fake_redis, fake_factory, -1001234, None, chat_repo=c_repo
        )
        mock_refresh.assert_awaited_once()

    # 非法参数必须 answer callback
    for bad_cb, fn in (
        (make_callback("adm:cbot_set:-1001"), cb_admin_chat_bot_set),
        (make_callback("adm:cbot_clear:abc"), cb_admin_chat_bot_clear),
    ):
        await fn(bad_cb, FakeSessionFactory())
        bad_cb.answer.assert_awaited_once()
        assert bad_cb.answer.call_args.kwargs.get("show_alert") is True
