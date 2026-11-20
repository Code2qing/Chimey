"""预设人设功能全链路测试：领域逻辑 / 仓储互斥 / 超管后台 CRUD / 群内 /persona 鉴权与锁定。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from src.bot.handlers.admin.keyboards import (
    _build_chat_menu_keyboard,
    _build_root_keyboard,
    _render_chat_menu_text,
)
from src.bot.handlers.admin.personas import (
    cb_persona_add_start,
    cb_persona_clear_desc,
    cb_persona_delete_confirm,
    cb_persona_delete_execute,
    cb_persona_detail,
    cb_persona_edit_start,
    cb_persona_skip_desc,
    cb_personas_list,
    handle_create_persona_name,
    handle_create_persona_prompt,
    handle_edit_persona_field,
)
from src.bot.handlers.admin.prompt import (
    cb_prompt_menu,
    cb_prompt_preset_list,
    cb_prompt_set_preset,
)
from src.bot.handlers.admin.proxy import cb_select_proxy_chat
from src.bot.handlers.chat_helpers import load_chat_agent_context
from src.bot.handlers.persona import (
    GroupPersonaCommandFilter,
    cb_group_persona_close,
    cb_group_persona_page,
    cb_group_persona_reset,
    cb_group_persona_set,
    cmd_group_persona,
    has_group_persona_permission,
)
from src.bot.manager import bot_manager
from src.bot.states import AdminPersonaPresetState
from src.db.repositories.chat import ChatRepository
from src.db.repositories.persona import PersonaPresetRepository
from src.services.persona import (
    PersonaValidationError,
    format_persona_summary_label,
    resolve_chat_persona,
    resolve_effective_system_prompt,
    validate_persona_description,
    validate_persona_name,
    validate_persona_prompt,
)
from src.workers.proactive_prompts import ProactiveTaskMeta, build_chat_config_if_eligible
from tests.conftest import FakeSessionFactory


def make_preset(
    preset_id: int = 1,
    name: str = "毒舌猫娘",
    description: str | None = "嘴硬心软，回复带喵",
    prompt: str = "SECRET_PROMPT_DO_NOT_LEAK_CATGIRL",
):
    return SimpleNamespace(
        id=preset_id,
        name=name,
        description=description,
        prompt=prompt,
    )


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
    c.timezone = "Asia/Shanghai"
    c.ingestion_source = "bot"
    c.bot_id = None
    c.system_prompt = system_prompt
    c.persona_preset_id = persona_preset_id
    c.persona_preset = persona_preset
    c.proactive_enabled = True
    c.proactive_mode = "all"
    c.proactive_cooldown_utility = 1800
    c.proactive_cooldown_banter = 7200
    c.proactive_min_message_gap = 20
    c.proactive_max_daily_banter = 3
    c.proactive_quiet_hours = None
    c.proactive_negative_feedback_count = 0
    c.agent_max_concurrency = 2
    c.agent_daily_limit = 1000.0
    c.agent_daily_question_limit = 200
    c.agent_user_rate_limit_count = 5
    c.agent_user_rate_limit_window = 600
    return c


def make_callback(data: str, *, chat_id: int = 123, chat_type: str = "private", user_id: int = 123):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.chat = MagicMock(id=chat_id, type=chat_type, title="测试群")
    cb.message.edit_text = AsyncMock()
    cb.message.delete = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=user_id, full_name="群管小明", username="admin_ming")
    cb.bot = AsyncMock()
    return cb


# ---------------------------------------------------------------------------
# 1. 领域逻辑与校验
# ---------------------------------------------------------------------------


def test_resolve_chat_persona_priority_and_mock_safety():
    preset = make_preset(preset_id=7, name="冷面导师", prompt="你是冷面导师")

    # 1) 默认（含未设置 persona_preset_id 的 MagicMock 安全降级）
    raw_mock = MagicMock()
    raw_mock.system_prompt = None
    assert resolve_chat_persona(raw_mock).mode == "default"
    assert resolve_effective_system_prompt(raw_mock) is None
    assert format_persona_summary_label(raw_mock) == "默认"

    # 2) 预设模式
    preset_chat = make_chat(persona_preset_id=7, persona_preset=preset)
    st = resolve_chat_persona(preset_chat)
    assert st.mode == "preset"
    assert st.preset_id == 7
    assert st.preset_name == "冷面导师"
    assert st.prompt == "你是冷面导师"
    assert format_persona_summary_label(preset_chat) == "预设：冷面导师"

    # 3) 手动自定义优先于预设
    custom_chat = make_chat(
        system_prompt="手动定制提示词", persona_preset_id=7, persona_preset=preset
    )
    st_custom = resolve_chat_persona(custom_chat)
    assert st_custom.mode == "custom"
    assert st_custom.prompt == "手动定制提示词"
    assert format_persona_summary_label(custom_chat) == "已自定义"


def test_persona_validators():
    assert validate_persona_name("  毒舌猫娘 ") == "毒舌猫娘"
    with pytest.raises(PersonaValidationError):
        validate_persona_name("   ")
    with pytest.raises(PersonaValidationError):
        validate_persona_name("第一行\n第二行")
    with pytest.raises(PersonaValidationError):
        validate_persona_name("a" * 65)

    assert validate_persona_description("无") is None
    assert validate_persona_description("-") is None
    assert validate_persona_description("  第一行\n第二行 ") == "第一行 第二行"
    with pytest.raises(PersonaValidationError):
        validate_persona_description("b" * 257)

    assert validate_persona_prompt("第一行\n第二行") == "第一行\n第二行"
    with pytest.raises(PersonaValidationError):
        validate_persona_prompt("   ")


# ---------------------------------------------------------------------------
# 2. 仓储层：互斥写入与预设 CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_repo_persona_mutual_exclusion():
    repo = ChatRepository()
    repo.upsert_chat = AsyncMock()
    session = AsyncMock()

    await repo.update_system_prompt(session, chat_id=-1001, system_prompt="手动人设")
    repo.upsert_chat.assert_awaited_once_with(
        session, chat_id=-1001, title=None, system_prompt="手动人设", persona_preset_id=None
    )

    repo.upsert_chat.reset_mock()
    await repo.update_persona_preset(session, chat_id=-1001, persona_preset_id=5, title="技术群")
    repo.upsert_chat.assert_awaited_once_with(
        session, chat_id=-1001, title="技术群", system_prompt=None, persona_preset_id=5
    )


@pytest.mark.asyncio
async def test_persona_repo_crud():
    repo = PersonaPresetRepository()
    session = MagicMock()
    session.flush = AsyncMock()
    session.delete = AsyncMock()
    session.execute = AsyncMock()

    created = await repo.create_preset(session, name="学者", prompt="严谨客观", description="学术风")
    assert created.name == "学者"
    assert created.description == "学术风"
    assert created.prompt == "严谨客观"
    session.add.assert_called_once_with(created)
    session.flush.assert_awaited_once()

    preset = make_preset(preset_id=3, name="旧名", prompt="旧词")
    repo.get_preset = AsyncMock(return_value=preset)
    updated = await repo.update_preset(session, 3, name="新名", ignored_field="x")
    assert updated.name == "新名"
    assert not hasattr(updated, "ignored_field")

    deleted = await repo.delete_preset(session, 3)
    assert deleted is True
    session.delete.assert_awaited_once_with(preset)


# ---------------------------------------------------------------------------
# 3. 生效人设消费端（群聊问答 / 主动讨论 / 超管代理会话）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_effective_prompt_resolved_across_all_consumers():
    preset = make_preset(preset_id=2, name="海盗船长", prompt="你是热情的海盗船长")
    chat = make_chat(persona_preset_id=2, persona_preset=preset)

    # 1) 群聊问答上下文加载
    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = chat
    with (
        patch("src.bot.handlers.chat_helpers.resolve_chat_llm_config", AsyncMock(return_value=MagicMock())),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", AsyncMock(return_value=[])),
    ):
        ctx, err = await load_chat_agent_context(
            FakeSessionFactory(), mock_chat_repo, -100456, 10, None, 999
        )
    assert err is None
    assert ctx is not None
    assert ctx.custom_system_prompt == "你是热情的海盗船长"

    # 2) 主动讨论配置构造
    task = ProactiveTaskMeta(
        chat_id=-100456,
        message_id=11,
        user_id=1,
        speaker="张三",
        text="hi",
        track="utility",
        sub_type="q",
        reply_to_parent_id=None,
        trigger_dt=datetime.now(UTC),
    )
    proactive_cfg = build_chat_config_if_eligible(chat, task)
    assert proactive_cfg is not None
    assert proactive_cfg.custom_system_prompt == "你是热情的海盗船长"

    # 3) 超管私聊代理会话
    cb = make_callback("proxy_chat:-100456")
    state = AsyncMock()
    await cb_select_proxy_chat(cb, state, FakeSessionFactory(), chat_repo=mock_chat_repo)
    state.update_data.assert_awaited_once_with(
        target_chat_id=-100456,
        target_chat_title="测试群",
        timezone="Asia/Shanghai",
        custom_prompt="你是热情的海盗船长",
    )
    assert "预设：海盗船长" in cb.message.edit_text.call_args.args[0]


# ---------------------------------------------------------------------------
# 4. 超管控制台：预设人设 CRUD 与群组选用预设
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_preset_crud_flow(mock_bot):
    root_cbs = [b.callback_data for row in _build_root_keyboard().inline_keyboard for b in row]
    assert "adm:personas:0" in root_cbs

    preset = make_preset(preset_id=10, name="毒舌猫娘", description=None, prompt="第一行\n第二行")
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets_with_counts.return_value = [(preset, 3)]
    mock_persona_repo.get_preset_by_name.return_value = None
    mock_persona_repo.create_preset.return_value = preset
    mock_persona_repo.get_preset.return_value = preset
    mock_persona_repo.count_bound_chats.return_value = 3
    mock_persona_repo.update_preset.return_value = preset
    mock_persona_repo.delete_preset.return_value = True

    state = AsyncMock()
    factory = FakeSessionFactory()

    # 列表展示绑定群数
    cb_list = make_callback("adm:personas:0")
    await cb_personas_list(cb_list, state, factory, persona_repo=mock_persona_repo)
    kb_list = cb_list.message.edit_text.call_args.kwargs["reply_markup"]
    btn_texts = [b.text for row in kb_list.inline_keyboard for b in row]
    assert any("毒舌猫娘" in t and "3群" in t for t in btn_texts)

    # 新增步骤 1/3 -> 名称
    cb_add = make_callback("adm:persona:add")
    await cb_persona_add_start(cb_add, state)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_name)

    msg_name = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=1, text="毒舌猫娘")
    await handle_create_persona_name(msg_name, state, factory, persona_repo=mock_persona_repo)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_desc)

    # 新增步骤 2/3 -> 跳过简介
    state.get_state.return_value = AdminPersonaPresetState.waiting_create_desc
    state.get_data.return_value = {"create_name": "毒舌猫娘"}
    cb_skip = make_callback("adm:persona:skip_desc")
    await cb_persona_skip_desc(cb_skip, state)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_prompt)

    # 新增步骤 3/3 -> 多行提示词入库
    state.get_data.return_value = {"create_name": "毒舌猫娘", "create_desc": None}
    msg_prompt = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=2, text="第一行\n第二行")
    await handle_create_persona_prompt(msg_prompt, state, factory, persona_repo=mock_persona_repo)
    mock_persona_repo.create_preset.assert_awaited_once_with(
        factory.write_sessions[0], name="毒舌猫娘", prompt="第一行\n第二行", description=None
    )

    # 详情与修改简介
    cb_view = make_callback("adm:persona:view:10")
    await cb_persona_detail(cb_view, state, factory, persona_repo=mock_persona_repo)
    assert "毒舌猫娘" in cb_view.message.edit_text.call_args.args[0]

    cb_edit = make_callback("adm:persona:edit:10:description")
    await cb_persona_edit_start(cb_edit, state, factory, persona_repo=mock_persona_repo)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_edit_field)

    state.get_data.return_value = {"preset_id": 10, "edit_field": "description"}
    msg_desc = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=3, text="傲娇又专业")
    await handle_edit_persona_field(msg_desc, state, factory, persona_repo=mock_persona_repo)
    mock_persona_repo.update_preset.assert_awaited_with(
        factory.write_sessions[1], 10, description="傲娇又专业"
    )

    # 一键清空简介
    cb_clr = make_callback("adm:persona:clear_desc:10")
    await cb_persona_clear_desc(cb_clr, state, factory, persona_repo=mock_persona_repo)
    mock_persona_repo.update_preset.assert_awaited_with(
        factory.write_sessions[2], 10, description=None
    )

    # 删除二次确认（提示受影响群数）与执行删除
    cb_del = make_callback("adm:persona:del:10")
    await cb_persona_delete_confirm(cb_del, state, factory, persona_repo=mock_persona_repo)
    assert "3" in cb_del.message.edit_text.call_args.args[0]
    assert "系统默认" in cb_del.message.edit_text.call_args.args[0]

    cb_delok = make_callback("adm:persona:delok:10")
    await cb_persona_delete_execute(cb_delok, state, factory, persona_repo=mock_persona_repo)
    mock_persona_repo.delete_preset.assert_awaited_once_with(factory.write_sessions[3], 10)


@pytest.mark.asyncio
async def test_admin_create_persona_handles_integrity_error(mock_bot):
    mock_persona_repo = AsyncMock()
    mock_persona_repo.create_preset.side_effect = IntegrityError("stmt", {}, Exception("dup"))
    state = AsyncMock()
    state.get_data.return_value = {"create_name": "重名预设", "create_desc": None}
    msg = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=4, text="提示词正文")

    await handle_create_persona_prompt(
        msg, state, FakeSessionFactory(), persona_repo=mock_persona_repo
    )
    state.clear.assert_awaited_once()
    assert "已存在" in mock_bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_admin_group_prompt_menu_and_preset_assignment():
    preset = make_preset(preset_id=5, name="二次元助手", description="轻松活泼", prompt="你是二次元助手")
    chat_default = make_chat()
    chat_bound = make_chat(persona_preset_id=5, persona_preset=preset)

    # 群主面板渲染预设名称
    assert "预设：二次元助手" in _render_chat_menu_text(chat_bound)
    kb_menu = _build_chat_menu_keyboard(chat_bound)
    menu_btns = [b.text for row in kb_menu.inline_keyboard for b in row]
    assert any("二次元助手" in t for t in menu_btns)

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.side_effect = [chat_default, chat_default, chat_default, chat_bound]
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset]
    mock_persona_repo.get_preset.return_value = preset
    factory = FakeSessionFactory()

    # 1) 默认状态进入人设配置子菜单（可选择预设或手动输入）
    cb_menu = make_callback("adm:promptmenu:-100456")
    await cb_prompt_menu(cb_menu, AsyncMock(), factory, chat_repo=mock_chat_repo)
    pm_cbs = [
        b.callback_data
        for row in cb_menu.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    assert "adm:prompt_presets:-100456:0" in pm_cbs
    assert "adm:prompt:-100456" in pm_cbs

    # 2) 打开群组预设选择器
    cb_pick = make_callback("adm:prompt_presets:-100456:0")
    await cb_prompt_preset_list(
        cb_pick, AsyncMock(), factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    pick_cbs = [
        b.callback_data
        for row in cb_pick.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    assert "adm:prompt_setpreset:-100456:5" in pick_cbs

    # 3) 绑定预设人设
    cb_set = make_callback("adm:prompt_setpreset:-100456:5")
    await cb_prompt_set_preset(
        cb_set, AsyncMock(), factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    mock_chat_repo.update_persona_preset.assert_awaited_once_with(
        factory.write_sessions[0], chat_id=-100456, persona_preset_id=5
    )
    assert "二次元助手" in cb_set.message.edit_text.call_args.args[0]


# ---------------------------------------------------------------------------
# 5. 群内 /persona：路由过滤、权限校验、防泄露、自定义锁定与切换反馈
# ---------------------------------------------------------------------------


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

    # 负责 Bot 响应裸 /persona
    assert await flt(_msg("/persona"), mock_bot, redis_client=fake_redis) is True
    # 显式 @本Bot 放行，@其他Bot 拒绝
    assert await flt(_msg("/persona@memoflow_bot"), mock_bot, redis_client=fake_redis) is True
    assert await flt(_msg("/persona@other_bot"), mock_bot, redis_client=fake_redis) is False
    # 匿名管理员允许触发
    assert await flt(_msg("/persona", is_bot=True, sender_chat_id=-100456), mock_bot, redis_client=fake_redis) is True
    # 未激活群拒绝
    await fake_redis.set("tg:chat:-100999:is_active", "0")
    assert await flt(_msg("/persona", chat_id=-100999), mock_bot, redis_client=fake_redis) is False
    # 非负责 Bot 拒绝裸 /persona
    await fake_redis.set("tg:chat:-100456:bot_id", "999999")
    bot_manager._bots[999999] = MagicMock()
    assert await flt(_msg("/persona"), mock_bot, redis_client=fake_redis) is False


@pytest.mark.asyncio
async def test_has_group_persona_permission_matrix():
    bot = AsyncMock()
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", [9001]):
        # 超管放行
        assert await has_group_persona_permission(bot, -100456, 9001) is True
        bot.get_chat_member.assert_not_awaited()

        # 群主放行
        bot.get_chat_member.return_value = SimpleNamespace(status="creator")
        assert await has_group_persona_permission(bot, -100456, 1001) is True

        # 有 can_change_info 的管理员放行
        bot.get_chat_member.return_value = SimpleNamespace(
            status="administrator", can_change_info=True
        )
        assert await has_group_persona_permission(bot, -100456, 1002) is True

        # 无 can_change_info 的管理员拒绝
        bot.get_chat_member.return_value = SimpleNamespace(
            status="administrator", can_change_info=False
        )
        assert await has_group_persona_permission(bot, -100456, 1003) is False

        # 普通群员拒绝
        bot.get_chat_member.return_value = SimpleNamespace(status="member")
        assert await has_group_persona_permission(bot, -100456, 1004) is False

        # API 异常保守拒绝
        bot.get_chat_member.side_effect = RuntimeError("tg error")
        assert await has_group_persona_permission(bot, -100456, 1005) is False


@pytest.mark.asyncio
async def test_cmd_group_persona_hides_raw_prompt_and_respects_custom_lock(mock_bot):
    preset = make_preset(
        preset_id=1,
        name="毒舌猫娘",
        description="嘴硬心软",
        prompt="SUPER_SECRET_RAW_SYSTEM_PROMPT_999",
    )
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset]

    # 场景 1：正常群组（默认人设）展示名称和简介，但严格不泄露原始提示词
    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = make_chat()
    msg = MagicMock(bot=mock_bot, chat=MagicMock(id=-100456), message_id=77)
    await cmd_group_persona(
        msg, FakeSessionFactory(), chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "毒舌猫娘" in sent_text
    assert "嘴硬心软" in sent_text
    assert "SUPER_SECRET_RAW_SYSTEM_PROMPT_999" not in sent_text

    # 场景 2：超管手动自定义人设群组 -> 锁定提示，仅提供关闭按钮
    mock_bot.send_message.reset_mock()
    mock_chat_repo.get_chat.return_value = make_chat(system_prompt="超管私密定制提示词")
    await cmd_group_persona(
        msg, FakeSessionFactory(), chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    locked_text = mock_bot.send_message.call_args.kwargs["text"]
    locked_kb = mock_bot.send_message.call_args.kwargs["reply_markup"]
    locked_cbs = [b.callback_data for row in locked_kb.inline_keyboard for b in row]
    assert "自定义人设" in locked_text
    assert "超管私密定制提示词" not in locked_text
    assert locked_cbs == ["grp_persona:close"]


@pytest.mark.asyncio
async def test_group_persona_callbacks_permissions_switch_reset_lock_and_close():
    preset1 = make_preset(preset_id=1, name="猫娘", description="带喵", prompt="SECRET_1")
    preset2 = make_preset(preset_id=2, name="学者", description="严谨", prompt="SECRET_2")
    factory = FakeSessionFactory()

    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset1, preset2]

    # 1) 无权限普通群员点击切换 -> Alert 拒绝，不写库
    cb_unauth = make_callback("grp_persona:set:1:0", chat_id=-100456, chat_type="supergroup", user_id=2001)
    cb_unauth.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    mock_chat_repo = AsyncMock()
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_unauth, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    cb_unauth.answer.assert_awaited_once()
    assert cb_unauth.answer.call_args.kwargs.get("show_alert") is True
    mock_chat_repo.update_persona_preset.assert_not_awaited()

    # 2) 有权限群管切换预设 -> 写库 + 原地刷新（带操作人）+ Toast
    cb_ok = make_callback("grp_persona:set:1:0", chat_id=-100456, chat_type="supergroup", user_id=2002)
    cb_ok.bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_change_info=True
    )
    mock_chat_repo.get_chat.side_effect = [
        make_chat(),
        make_chat(persona_preset_id=1, persona_preset=preset1),
    ]
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_ok, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    mock_chat_repo.update_persona_preset.assert_awaited_once_with(
        factory.write_sessions[0], chat_id=-100456, persona_preset_id=1, title="测试群"
    )
    edited_text = cb_ok.message.edit_text.call_args.args[0]
    assert "猫娘" in edited_text
    assert "群管小明" in edited_text
    assert "SECRET_1" not in edited_text
    cb_ok.answer.assert_awaited_with("已切换为「猫娘」")

    # 3) 群管点击恢复系统默认
    mock_chat_repo.update_persona_preset.reset_mock()
    cb_reset = make_callback("grp_persona:reset:0", chat_id=-100456, chat_type="supergroup", user_id=2002)
    cb_reset.bot.get_chat_member.return_value = SimpleNamespace(status="creator")
    mock_chat_repo.get_chat.side_effect = [
        make_chat(persona_preset_id=1, persona_preset=preset1),
        make_chat(),
    ]
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_reset(
            cb_reset, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    mock_chat_repo.update_persona_preset.assert_awaited_once_with(
        factory.write_sessions[1], chat_id=-100456, persona_preset_id=None, title="测试群"
    )
    cb_reset.answer.assert_awaited_with("已恢复系统默认人设")

    # 4) 群已为超管手动自定义人设时，即使点击旧面板按钮也拒绝覆盖并刷新为锁定态
    mock_chat_repo.update_persona_preset.reset_mock()
    cb_locked = make_callback("grp_persona:set:2:0", chat_id=-100456, chat_type="supergroup", user_id=2002)
    cb_locked.bot.get_chat_member.return_value = SimpleNamespace(status="creator")
    mock_chat_repo.get_chat.side_effect = None
    mock_chat_repo.get_chat.return_value = make_chat(system_prompt="超管手动锁定提示词")
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_set(
            cb_locked, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
        )
    mock_chat_repo.update_persona_preset.assert_not_awaited()
    assert cb_locked.answer.call_args.kwargs.get("show_alert") is True
    assert "自定义人设" in cb_locked.message.edit_text.call_args.args[0]

    # 5) 普通群员可只读翻页，但不可关闭面板；管理员可关闭面板
    cb_page = make_callback("grp_persona:page:0", chat_id=-100456, chat_type="supergroup", user_id=2001)
    mock_chat_repo.get_chat.return_value = make_chat()
    await cb_group_persona_page(
        cb_page, factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    cb_page.message.edit_text.assert_awaited_once()

    cb_close_denied = make_callback("grp_persona:close", chat_id=-100456, chat_type="supergroup", user_id=2001)
    cb_close_denied.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_close(cb_close_denied)
    cb_close_denied.message.delete.assert_not_awaited()

    cb_close_ok = make_callback("grp_persona:close", chat_id=-100456, chat_type="supergroup", user_id=2002)
    cb_close_ok.bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_change_info=True
    )
    cb_close_ok.message.delete.side_effect = RuntimeError("no delete permission")
    with patch("src.bot.handlers.persona.settings.SUPER_ADMIN_IDS", []):
        await cb_group_persona_close(cb_close_ok)
    cb_close_ok.message.edit_text.assert_awaited_once()
