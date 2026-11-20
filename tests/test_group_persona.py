"""群内 /persona 命令路由、权限校验、防泄露防注入、竞态保护与过期面板容错测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import InaccessibleMessage
from sqlalchemy.exc import IntegrityError

from src.bot.handlers.persona import (
    GroupPersonaCommandFilter,
    cb_group_persona_close,
    cb_group_persona_page,
    cb_group_persona_reset,
    cb_group_persona_set,
    check_group_persona_permission,
    cmd_group_persona,
    has_group_persona_permission,
)
from src.bot.manager import bot_manager
from tests.conftest import FakeSessionFactory


def make_preset(
    preset_id: int = 1,
    name: str = "毒舌猫娘",
    description: str | None = "嘴硬心软，回复带喵",
    prompt: str = "SECRET_PROMPT_DO_NOT_LEAK",
):
    return SimpleNamespace(id=preset_id, name=name, description=description, prompt=prompt)


def make_chat(
    chat_id: int = -100456,
    title: str = "测试群",
    is_active: bool = True,
    system_prompt: str | None = None,
    persona_preset_id: int | None = None,
    persona_preset=None,
):
    c = MagicMock()
    c.chat_id = chat_id
    c.title = title
    c.is_active = is_active
    c.system_prompt = system_prompt
    c.persona_preset_id = persona_preset_id
    c.persona_preset = persona_preset
    return c


def make_group_callback(
    data: str,
    *,
    chat_id: int = -100456,
    user_id: int = 2002,
    full_name: str = "群管小明",
    bot_id: int = 123456,
):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.chat = MagicMock(id=chat_id, type="supergroup", title="测试群")
    cb.message.edit_text = AsyncMock()
    cb.message.delete = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=user_id, full_name=full_name, username="admin_ming")
    cb.bot = AsyncMock()
    cb.bot.id = bot_id
    return cb


@pytest.mark.asyncio
async def test_group_persona_command_filter_routing(fake_redis, mock_bot):
    flt = GroupPersonaCommandFilter()
    bot_manager._bots[mock_bot.id] = mock_bot
    await fake_redis.set("tg:chat:-100456:is_active", "1")
    await fake_redis.set("tg:chat:-100456:bot_id", str(mock_bot.id))

    def _msg(text: str, *, chat_id: int = -100456, is_bot: bool = False, sender_chat_id=None):
        m = MagicMock()
        m.text = text
        m.chat = MagicMock(id=chat_id, type="supergroup", title="测试群")
        m.from_user = MagicMock(id=555, is_bot=is_bot)
        m.sender_chat = MagicMock(id=sender_chat_id) if sender_chat_id else None
        return m

    assert await flt(_msg("/persona"), mock_bot, redis_client=fake_redis) is True
    assert await flt(_msg("/persona@memoflow_bot"), mock_bot, redis_client=fake_redis) is True
    assert await flt(_msg("/persona@other_bot"), mock_bot, redis_client=fake_redis) is False
    assert (
        await flt(_msg("/persona", is_bot=True, sender_chat_id=-100456), mock_bot, redis_client=fake_redis)
        is True
    )
    await fake_redis.set("tg:chat:-100999:is_active", "0")
    assert await flt(_msg("/persona", chat_id=-100999), mock_bot, redis_client=fake_redis) is False

    await fake_redis.set("tg:chat:-100456:bot_id", "999999")
    bot_manager._bots[999999] = MagicMock()
    assert await flt(_msg("/persona"), mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_group_persona_permission_matrix_and_anonymity():
    bot = AsyncMock()
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", [9001]):
        # 超管放行（若在群内匿名，亦识别匿名标记）
        bot.get_chat_member.return_value = SimpleNamespace(status="administrator", is_anonymous=True)
        assert await check_group_persona_permission(bot, -100456, 9001) == (True, True)

        # 超管查询成员异常时仍放行
        bot.get_chat_member.side_effect = RuntimeError("tg error")
        assert await check_group_persona_permission(bot, -100456, 9001) == (True, False)
        bot.get_chat_member.side_effect = None

        # 群主（非匿名 / 匿名）
        bot.get_chat_member.return_value = SimpleNamespace(status="creator", is_anonymous=False)
        assert await check_group_persona_permission(bot, -100456, 1001) == (True, False)

        # 具备 can_change_info 的匿名管理员
        bot.get_chat_member.return_value = SimpleNamespace(
            status="administrator", can_change_info=True, is_anonymous=True
        )
        assert await check_group_persona_permission(bot, -100456, 1002) == (True, True)

        # 缺少 can_change_info 的管理员拒绝
        bot.get_chat_member.return_value = SimpleNamespace(
            status="administrator", can_change_info=False, is_anonymous=False
        )
        assert await has_group_persona_permission(bot, -100456, 1003) is False

        # 普通群员与 API 异常拒绝
        bot.get_chat_member.return_value = SimpleNamespace(status="member")
        assert await has_group_persona_permission(bot, -100456, 1004) is False

        bot.get_chat_member.side_effect = RuntimeError("network")
        assert await has_group_persona_permission(bot, -100456, 1005) is False


@pytest.mark.asyncio
async def test_cmd_group_persona_hides_prompt_escapes_html_and_respects_custom_lock(mock_bot):
    preset = make_preset(
        preset_id=1,
        name="猫娘 ||A|| [角色](说明)",
        description="<b>描述</b> ||B||",
        prompt="SUPER_SECRET_RAW_SYSTEM_PROMPT_999",
    )
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset]
    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = make_chat()

    msg = MagicMock(bot=mock_bot, chat=MagicMock(id=-100456), message_id=77)
    await cmd_group_persona(
        msg, FakeSessionFactory(), chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "SUPER_SECRET_RAW_SYSTEM_PROMPT_999" not in sent_text
    assert "<a href=" not in sent_text
    assert "<tg-spoiler>" not in sent_text
    assert "&lt;b&gt;描述&lt;/b&gt;" in sent_text

    # 自定义人设锁定
    mock_bot.send_message.reset_mock()
    mock_chat_repo.get_chat.return_value = make_chat(system_prompt="超管私密定制提示词")
    await cmd_group_persona(
        msg, FakeSessionFactory(), chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    locked_text = mock_bot.send_message.call_args.kwargs["text"]
    locked_kb = mock_bot.send_message.call_args.kwargs["reply_markup"]
    assert "自定义人设" in locked_text
    assert "超管私密定制提示词" not in locked_text
    assert [b.callback_data for row in locked_kb.inline_keyboard for b in row] == ["grp_persona:close"]


@pytest.mark.asyncio
async def test_group_persona_switch_escapes_operator_and_hides_anonymous_admin():
    preset1 = make_preset(preset_id=1, name="猫娘", description="带喵", prompt="SECRET_1")
    factory = FakeSessionFactory()
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset1]
    mock_chat_repo = AsyncMock()
    mock_chat_repo.update_persona_preset_if_unlocked.return_value = True

    # 1) 恶意昵称含 Markdown 链接：必须转义，不可渲染为 <a href=...>
    cb_phish = make_group_callback(
        "grp_persona:set:1:0", full_name="[点我领红包](https://evil.com) <script>"
    )
    cb_phish.bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_change_info=True, is_anonymous=False
    )
    mock_chat_repo.get_chat.side_effect = [
        make_chat(),
        make_chat(persona_preset_id=1, persona_preset=preset1),
    ]
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_phish, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    edited_html = cb_phish.message.edit_text.call_args.args[0]
    assert "<a href=" not in edited_html
    assert "&lt;script&gt;" in edited_html
    assert "SECRET_1" not in edited_html

    # 2) 匿名管理员切换：不暴露真实 full_name，显示为「匿名管理员」
    cb_anon = make_group_callback("grp_persona:set:1:0", full_name="真实姓名张三")
    cb_anon.bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_change_info=True, is_anonymous=True
    )
    mock_chat_repo.get_chat.side_effect = [
        make_chat(),
        make_chat(persona_preset_id=1, persona_preset=preset1),
    ]
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_anon, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    anon_html = cb_anon.message.edit_text.call_args.args[0]
    assert "匿名管理员" in anon_html
    assert "真实姓名张三" not in anon_html


@pytest.mark.asyncio
async def test_group_persona_toctou_race_integrity_error_and_locked_reset():
    preset1 = make_preset(preset_id=1, name="猫娘", description="带喵", prompt="SECRET_1")
    factory = FakeSessionFactory()
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset1]
    mock_chat_repo = AsyncMock()

    # 1) 写事务遇并发删除预设（FK IntegrityError）-> 捕获、刷新面板并 Alert
    cb_fk = make_group_callback("grp_persona:set:1:0")
    cb_fk.bot.get_chat_member.return_value = SimpleNamespace(status="creator", is_anonymous=False)
    mock_chat_repo.get_chat.side_effect = [make_chat(), make_chat()]
    mock_chat_repo.update_persona_preset_if_unlocked.side_effect = IntegrityError(
        "fk", {}, Exception("fk")
    )
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_fk, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    assert cb_fk.answer.call_args.kwargs.get("show_alert") is True
    assert "已不存在" in cb_fk.answer.call_args.args[0]

    # 2) TOCTOU：读时未锁定，写时已被超管设为自定义人设 -> 条件更新返回 False，拒绝覆盖并刷新为锁定态
    mock_chat_repo.update_persona_preset_if_unlocked.side_effect = None
    mock_chat_repo.update_persona_preset_if_unlocked.return_value = False
    mock_chat_repo.get_chat.side_effect = [
        make_chat(),
        make_chat(system_prompt="超管刚设置的自定义人设"),
    ]
    cb_race = make_group_callback("grp_persona:set:1:0")
    cb_race.bot.get_chat_member.return_value = SimpleNamespace(status="creator", is_anonymous=False)
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_race, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    assert cb_race.answer.call_args.kwargs.get("show_alert") is True
    assert "自定义人设" in cb_race.answer.call_args.args[0]
    assert "自定义人设" in cb_race.message.edit_text.call_args.args[0]

    # 3) 重置人设时若已锁定 -> 拒绝覆盖
    cb_reset_lock = make_group_callback("grp_persona:reset:0")
    cb_reset_lock.bot.get_chat_member.return_value = SimpleNamespace(
        status="creator", is_anonymous=False
    )
    mock_chat_repo.get_chat.side_effect = None
    mock_chat_repo.get_chat.return_value = make_chat(system_prompt="超管锁定人设")
    mock_chat_repo.update_persona_preset_if_unlocked.reset_mock()
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_reset(
            cb_reset_lock, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    mock_chat_repo.update_persona_preset_if_unlocked.assert_not_awaited()
    assert cb_reset_lock.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_group_persona_inaccessible_message_deactivated_bot_and_close():
    factory = FakeSessionFactory()
    mock_chat_repo = AsyncMock()
    mock_persona_repo = AsyncMock()

    # 1) 运行时已停用的 Bot 忽略群内旧面板回调
    bot_manager.set_bot_active(777, False)
    cb_inactive_bot = make_group_callback("grp_persona:set:1:0", bot_id=777)
    await cb_group_persona_set(
        cb_inactive_bot, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    cb_inactive_bot.answer.assert_not_awaited()
    mock_chat_repo.get_chat.assert_not_awaited()

    # 2) InaccessibleMessage（过期旧面板）优雅提示不抛 AttributeError
    cb_expired = make_group_callback("grp_persona:page:1", bot_id=123456)
    cb_expired.message = InaccessibleMessage.model_construct(
        chat=MagicMock(id=-100456, type="supergroup"), message_id=1, date=0
    )
    await cb_group_persona_page(
        cb_expired, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    assert cb_expired.answer.call_args.kwargs.get("show_alert") is True
    assert "过期" in cb_expired.answer.call_args.args[0]

    # 3) 关闭按钮权限校验与删除失败降级
    cb_close_ok = make_group_callback("grp_persona:close")
    cb_close_ok.bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_change_info=True, is_anonymous=False
    )
    cb_close_ok.message.delete.side_effect = RuntimeError("no delete permission")
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_close(cb_close_ok)
    cb_close_ok.message.edit_text.assert_awaited_once()
