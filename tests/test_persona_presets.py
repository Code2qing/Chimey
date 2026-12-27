"""预设人设领域逻辑、仓储层、生效消费端与超管后台 CRUD 测试。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy.exc import IntegrityError

from src.bot.handlers.admin.keyboards import (
    _build_chat_menu_keyboard,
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
    handle_create_persona_desc,
    handle_create_persona_name,
    handle_create_persona_prompt,
    handle_edit_persona_field,
)
from src.bot.handlers.admin.prompt import (
    cb_prompt_menu,
    cb_prompt_preset_list,
    cb_prompt_set_preset,
)
from src.bot.handlers.admin.proxy import cb_select_proxy_chat, handle_proxy_chat_message
from src.bot.handlers.admin.utils import _edit_panel
from src.bot.handlers.chat_helpers import load_chat_agent_context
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


def make_callback(data: str, *, chat_id: int = 123):
    cb = MagicMock()
    cb.data = data
    cb.message = MagicMock()
    cb.message.chat = MagicMock(id=chat_id, type="private", title="私聊")
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    cb.from_user = MagicMock(id=chat_id, full_name="超管", username="superadmin")
    cb.bot = AsyncMock()
    return cb


def test_resolve_chat_persona_priority_and_mock_safety():
    preset = make_preset(preset_id=7, name="冷面导师", prompt="你是冷面导师")

    raw_mock = MagicMock()
    raw_mock.system_prompt = None
    assert resolve_chat_persona(raw_mock).mode == "default"
    assert resolve_effective_system_prompt(raw_mock) is None
    assert format_persona_summary_label(raw_mock) == "默认"

    preset_chat = make_chat(persona_preset_id=7, persona_preset=preset)
    st = resolve_chat_persona(preset_chat)
    assert st.mode == "preset"
    assert st.preset_id == 7
    assert st.preset_name == "冷面导师"
    assert st.prompt == "你是冷面导师"
    assert format_persona_summary_label(preset_chat) == "预设：冷面导师"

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


@pytest.mark.asyncio
async def test_chat_repo_persona_mutual_exclusion_and_atomic_unlock_update():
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

    # 原子条件更新：SQL 包含 is_active 与 system_prompt 为空约束，按 rowcount 返回布尔
    session.execute.return_value = SimpleNamespace(rowcount=1)
    assert await repo.update_persona_preset_if_unlocked(session, -1001, 5, title="技术群") is True
    sql_text = str(session.execute.call_args.args[0])
    assert "is_active" in sql_text
    assert "system_prompt" in sql_text

    session.execute.return_value = SimpleNamespace(rowcount=0)
    assert await repo.update_persona_preset_if_unlocked(session, -1001, 5) is False


@pytest.mark.asyncio
async def test_persona_repo_crud_uses_core_delete():
    repo = PersonaPresetRepository()
    session = MagicMock()
    session.flush = AsyncMock()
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

    # Core DELETE：不触发 session.delete
    session.execute.return_value = SimpleNamespace(rowcount=1)
    assert await repo.delete_preset(session, 3) is True
    assert "DELETE FROM persona_presets" in str(session.execute.call_args.args[0])
    session.delete.assert_not_called()


@pytest.mark.asyncio
async def test_effective_prompt_resolved_across_all_consumers_including_live_proxy(mock_bot):
    preset_v1 = make_preset(preset_id=2, name="海盗船长", prompt="你是热情的海盗船长 v1")
    preset_v2 = make_preset(preset_id=2, name="海盗船长", prompt="你是热情的海盗船长 v2")
    chat = make_chat(persona_preset_id=2, persona_preset=preset_v1)

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.return_value = chat

    # 1) 群聊问答上下文加载
    with (
        patch("src.bot.handlers.chat_helpers.resolve_chat_llm_config", AsyncMock(return_value=MagicMock())),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", AsyncMock(return_value=[])),
    ):
        ctx, err = await load_chat_agent_context(
            FakeSessionFactory(), mock_chat_repo, -100456, 10, None, 999
        )
    assert err is None
    assert ctx is not None
    assert ctx.custom_system_prompt == "你是热情的海盗船长 v1"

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
    assert proactive_cfg.custom_system_prompt == "你是热情的海盗船长 v1"

    # 3) 超管私聊代理会话：先以 v1 进入，随后预设更新为 v2，下一轮提问应实时拿到 v2
    cb = make_callback("proxy_chat:-100456")
    state = AsyncMock()
    await cb_select_proxy_chat(cb, state, FakeSessionFactory(), chat_repo=mock_chat_repo)
    assert "预设：海盗船长" in cb.message.edit_text.call_args.args[0]

    chat.persona_preset = preset_v2
    state.get_data.return_value = {
        "target_chat_id": -100456,
        "target_chat_title": "测试群",
        "timezone": "Asia/Shanghai",
        "custom_prompt": "你是热情的海盗船长 v1",  # 旧缓存
    }
    query_msg = MagicMock(
        bot=mock_bot,
        chat=MagicMock(id=123),
        message_id=20,
        text="测试最新人设",
        caption=None,
        photo=None,
        reply_to_message=None,
        from_user=MagicMock(id=123, full_name="超管", username="admin"),
    )
    mock_agent = AsyncMock(return_value="ok")
    with (
        patch("src.bot.handlers.admin.proxy.resolve_chat_llm_config", AsyncMock(return_value=MagicMock(is_custom=False))),
        patch("src.bot.handlers.admin.proxy.memory_service.build_working_memory", AsyncMock(return_value=[])),
        patch("src.bot.handlers.admin.proxy.agent_service.chat", mock_agent),
    ):
        await handle_proxy_chat_message(
            query_msg, state, FakeSessionFactory(), chat_repo=mock_chat_repo
        )
    assert mock_agent.call_args.kwargs["custom_system_prompt"] == "你是热情的海盗船长 v2"


@pytest.mark.asyncio
async def test_admin_preset_crud_flow_and_html_escaping(mock_bot):
    tricky_prompt = "[角色](说明) <tg-spoiler attr=1>x</tg-spoiler> ||secret||\n第二行"
    preset = make_preset(
        preset_id=10, name="猫娘 <A&B>", description="简介 ||C||", prompt=tricky_prompt
    )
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

    cb_list = make_callback("adm:personas:0")
    await cb_personas_list(cb_list, state, factory, persona_repo=mock_persona_repo)
    kb_list = cb_list.message.edit_text.call_args.kwargs["reply_markup"]
    assert any("3群" in b.text for row in kb_list.inline_keyboard for b in row)

    # 新增步骤 1 -> 2（文本填写简介）-> 3（特殊字符提示词转义输出）
    await cb_persona_add_start(make_callback("adm:persona:add"), state)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_name)

    msg_name = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=1, text="猫娘 <A&B>")
    await handle_create_persona_name(msg_name, state, factory, persona_repo=mock_persona_repo)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_desc)

    state.get_data.return_value = {"create_name": "猫娘 <A&B>"}
    msg_desc = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=2, text="简介 ||C||")
    await handle_create_persona_desc(msg_desc, state)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_prompt)

    # 也覆盖点击「跳过简介」分支
    state.get_state.return_value = AdminPersonaPresetState.waiting_create_desc
    await cb_persona_skip_desc(make_callback("adm:persona:skip_desc"), state)
    state.set_state.assert_awaited_with(AdminPersonaPresetState.waiting_create_prompt)

    state.get_data.return_value = {"create_name": "猫娘 <A&B>", "create_desc": "简介 ||C||"}
    msg_prompt = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=3, text=tricky_prompt)
    await handle_create_persona_prompt(msg_prompt, state, factory, persona_repo=mock_persona_repo)
    detail_html = mock_bot.send_message.call_args.kwargs["text"]
    assert "&lt;A&amp;B&gt;" in detail_html
    assert "<blockquote>" in detail_html
    assert "<a href=" not in detail_html
    assert "&lt;tg-spoiler" in detail_html

    # 详情、编辑改名重名拦截、清空简介、删除确认与执行
    cb_view = make_callback("adm:persona:view:10")
    await cb_persona_detail(cb_view, state, factory, persona_repo=mock_persona_repo)
    assert "&lt;A&amp;B&gt;" in cb_view.message.edit_text.call_args.args[0]

    await cb_persona_edit_start(
        make_callback("adm:persona:edit:10:name"), state, factory, persona_repo=mock_persona_repo
    )
    mock_persona_repo.get_preset_by_name.return_value = make_preset(preset_id=99, name="已存在名称")
    state.get_data.return_value = {"preset_id": 10, "edit_field": "name"}
    msg_dup = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=4, text="已存在名称")
    await handle_edit_persona_field(msg_dup, state, factory, persona_repo=mock_persona_repo)
    mock_persona_repo.update_preset.assert_not_awaited()

    await cb_persona_clear_desc(
        make_callback("adm:persona:clear_desc:10"), state, factory, persona_repo=mock_persona_repo
    )
    mock_persona_repo.update_preset.assert_awaited_with(
        factory.write_sessions[1], 10, description=None
    )

    cb_del = make_callback("adm:persona:del:10")
    await cb_persona_delete_confirm(cb_del, state, factory, persona_repo=mock_persona_repo)
    assert "3" in cb_del.message.edit_text.call_args.args[0]

    await cb_persona_delete_execute(
        make_callback("adm:persona:delok:10"), state, factory, persona_repo=mock_persona_repo
    )
    mock_persona_repo.delete_preset.assert_awaited_once_with(factory.write_sessions[2], 10)


@pytest.mark.asyncio
async def test_admin_group_prompt_preset_assignment_and_integrity_error():
    preset = make_preset(preset_id=5, name="二次元助手", description="轻松活泼", prompt="你是二次元助手")
    chat_default = make_chat()
    chat_bound = make_chat(persona_preset_id=5, persona_preset=preset)

    assert "预设：二次元助手" in _render_chat_menu_text(chat_bound)
    kb_menu = _build_chat_menu_keyboard(chat_bound)
    assert any("二次元助手" in b.text for row in kb_menu.inline_keyboard for b in row)

    mock_chat_repo = AsyncMock()
    mock_chat_repo.get_chat.side_effect = [chat_default, chat_default, chat_default, chat_bound]
    mock_persona_repo = AsyncMock()
    mock_persona_repo.list_presets.return_value = [preset]
    mock_persona_repo.get_preset.return_value = preset
    factory = FakeSessionFactory()

    cb_menu = make_callback("adm:promptmenu:-100456")
    await cb_prompt_menu(cb_menu, AsyncMock(), factory, chat_repo=mock_chat_repo)
    pm_cbs = [
        b.callback_data
        for row in cb_menu.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]
    assert "adm:prompt_presets:-100456:0" in pm_cbs

    cb_pick = make_callback("adm:prompt_presets:-100456:0")
    await cb_prompt_preset_list(
        cb_pick, AsyncMock(), factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    assert "adm:prompt_setpreset:-100456:5" in [
        b.callback_data
        for row in cb_pick.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    ]

    cb_set = make_callback("adm:prompt_setpreset:-100456:5")
    await cb_prompt_set_preset(
        cb_set, AsyncMock(), factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    mock_chat_repo.update_persona_preset.assert_awaited_once_with(
        factory.write_sessions[0], chat_id=-100456, persona_preset_id=5
    )

    # 并发删除预设导致 FK IntegrityError -> 捕获并弹窗刷新，不崩溃
    mock_chat_repo.get_chat.side_effect = None
    mock_chat_repo.get_chat.return_value = chat_default
    mock_chat_repo.update_persona_preset.side_effect = IntegrityError("fk", {}, Exception("fk"))
    cb_fk = make_callback("adm:prompt_setpreset:-100456:5")
    await cb_prompt_set_preset(
        cb_fk, AsyncMock(), factory, chat_repo=mock_chat_repo, persona_repo=mock_persona_repo
    )
    assert cb_fk.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_edit_panel_plaintext_fallback():
    # _edit_panel 遇到 Telegram HTML 解析错误时自动降级纯文本
    cb = make_callback("adm:test")
    cb.message.edit_text.side_effect = [
        TelegramBadRequest(method=MagicMock(), message="Bad Request: can't parse entities"),
        None,
    ]
    await _edit_panel(cb, "<b>标题</b>", is_html=True)
    assert cb.message.edit_text.await_count == 2
    assert cb.message.edit_text.call_args_list[1].args[0] == "标题"
    assert cb.message.edit_text.call_args_list[1].kwargs.get("parse_mode") is None


@pytest.mark.asyncio
async def test_admin_panels_escape_markdown_and_html_in_chat_title():
    from src.bot.handlers.admin.group_keyboards import (
        _render_basic_settings_text,
        _render_proactive_center_text,
    )
    from src.bot.handlers.admin.llm_keyboards import _render_chat_llm_binding_text
    from src.bot.handlers.admin.proxy import cb_exit_proxy_chat

    tricky_title = "群 [link](https://evil.example) <tg-spoiler>x</tg-spoiler> & ||sec||"
    chat = make_chat(chat_id=-100456, title=tricky_title)

    for rendered in (
        _render_chat_menu_text(chat),
        _render_basic_settings_text(chat),
        _render_proactive_center_text(chat),
        _render_chat_llm_binding_text(chat.title, chat.chat_id, None, None),
    ):
        assert "&lt;tg-spoiler&gt;" in rendered
        assert "&amp;" in rendered
        assert "<a href=" not in rendered
        assert "<tg-spoiler>" not in rendered

    cb_exit = make_callback("proxy_exit")
    exit_state = AsyncMock()
    exit_state.get_data.return_value = {"target_chat_title": tricky_title}
    await cb_exit_proxy_chat(cb_exit, exit_state)
    exit_state.clear.assert_awaited_once()
    sent_text = cb_exit.message.edit_text.call_args.args[0]
    assert cb_exit.message.edit_text.call_args.kwargs.get("parse_mode") == "HTML"
    assert "&lt;tg-spoiler&gt;" in sent_text
    assert "<a href=" not in sent_text


@pytest.mark.asyncio
async def test_persona_prompt_4000_cap_and_system_prompt_isolation(mock_bot):
    from src.bot.handlers.admin.prompt import handle_prompt_input
    from src.services.agent_prompt import build_agent_system_prompt
    from src.services.persona import PERSONA_PROMPT_MAX_LEN

    assert PERSONA_PROMPT_MAX_LEN == 4000
    assert len(validate_persona_prompt("x" * 4000)) == 4000
    with pytest.raises(PersonaValidationError) as exc_info:
        validate_persona_prompt("x" * 4001)
    assert "4000" in str(exc_info.value)

    mock_chat_repo = AsyncMock()
    state = AsyncMock()
    state.get_data.return_value = {"panel_chat_id": -100456}
    msg = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=9, text="y" * 4001)
    await handle_prompt_input(msg, state, FakeSessionFactory(), chat_repo=mock_chat_repo)
    mock_chat_repo.update_system_prompt.assert_not_awaited()
    state.clear.assert_not_awaited()
    assert mock_bot.send_message.call_args.kwargs.get("parse_mode") is None
    assert "4000" in mock_bot.send_message.call_args.kwargs["text"]

    sys_prompt = build_agent_system_prompt(
        "测试Bot", "测试群", -100456, "Asia/Shanghai", custom_system_prompt="z" * 4500
    )
    assert "NEVER overrides Security Rule 6 above" in sys_prompt
    assert f"<group_persona>\n{'z' * 4000}\n</group_persona>" in sys_prompt
    assert "z" * 4001 not in sys_prompt


def _install_sqlite_async_module(monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    import sys
    import types

    class _MiniAsyncCursor:
        def __init__(self, cur: sqlite3.Cursor) -> None:
            self._cur = cur

        def __getattr__(self, name: str):
            return getattr(self._cur, name)

        async def execute(self, *args, **kwargs):
            return self._cur.execute(*args, **kwargs)

        async def executemany(self, *args, **kwargs):
            return self._cur.executemany(*args, **kwargs)

        async def fetchone(self):
            return self._cur.fetchone()

        async def fetchall(self):
            return self._cur.fetchall()

        async def fetchmany(self, *args, **kwargs):
            return self._cur.fetchmany(*args, **kwargs)

        async def close(self):
            return self._cur.close()

    class _MiniAsyncConn:
        def __init__(self, raw: sqlite3.Connection) -> None:
            self._raw = raw
            self._thread = types.SimpleNamespace(daemon=False)

        def __getattr__(self, name: str):
            return getattr(self._raw, name)

        async def create_function(self, *args, **kwargs):
            return self._raw.create_function(*args, **kwargs)

        async def cursor(self):
            return _MiniAsyncCursor(self._raw.cursor())

        async def execute(self, *args, **kwargs):
            return _MiniAsyncCursor(self._raw.execute(*args, **kwargs))

        async def commit(self):
            return self._raw.commit()

        async def rollback(self):
            return self._raw.rollback()

        async def close(self):
            return self._raw.close()

        def stop(self) -> None:
            pass

        def __await__(self):
            async def _ready():
                return self

            return _ready().__await__()

    mod = types.ModuleType("aiosqlite")
    for attr in dir(sqlite3):
        if "Error" in attr or attr in (
            "Warning",
            "sqlite_version",
            "sqlite_version_info",
            "paramstyle",
            "Binary",
        ):
            setattr(mod, attr, getattr(sqlite3, attr))
    mod.Connection = _MiniAsyncConn
    mod.Cursor = _MiniAsyncCursor
    mod.connect = lambda database, **kw: _MiniAsyncConn(
        sqlite3.connect(database, check_same_thread=False)
    )
    monkeypatch.setitem(sys.modules, "aiosqlite", mod)


@pytest.mark.asyncio
async def test_resolve_chat_persona_unloaded_orm_and_check_constraint(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.orm.exc import DetachedInstanceError

    from src.bot.handlers.admin.utils import _get_chat_or_alert
    from src.db.models import Base, Chat, PersonaPreset
    from src.db.repositories.chat import ChatRepository

    _install_sqlite_async_module(monkeypatch)
    db_path = tmp_path / "persona_s3_m14.db"
    sync_engine = create_engine(f"sqlite:///{db_path}")
    for tbl in ("persona_presets", "chats"):
        Base.metadata.tables[tbl].create(sync_engine)
    sync_engine.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with factory.begin() as session:
        session.add(PersonaPreset(id=1, name="猫娘", prompt="你是猫娘"))
        session.add(Chat(chat_id=-100777, title="真实群", persona_preset_id=1))
        session.add(Chat(chat_id=-100778, title="回归群", timezone="Asia/Shanghai"))

    # M14: 非空 CheckConstraint 阻止空字符串及纯空格 prompt 入库
    for blank_prompt in ("", "   "):
        with pytest.raises(IntegrityError):
            async with factory.begin() as session:
                session.add(PersonaPreset(name="空白人设", prompt=blank_prompt))

    # S3: 未 selectinload(Chat.persona_preset) 的脱离会话 ORM 对象不抛 DetachedInstanceError
    async with factory() as session:
        chat_row = (await session.execute(select(Chat).where(Chat.chat_id == -100777))).scalar_one()

    state = resolve_chat_persona(chat_row)
    assert state.mode == "default"
    assert state.prompt is None

    # M8: _get_chat_or_alert 返回脱离会话的 Chat，列属性可读、未预加载关系抛 DetachedInstanceError
    cb = MagicMock(answer=AsyncMock())
    detached_chat = await _get_chat_or_alert(cb, factory, -100778, ChatRepository())
    assert detached_chat is not None
    assert (detached_chat.chat_id, detached_chat.title, detached_chat.timezone) == (
        -100778,
        "回归群",
        "Asia/Shanghai",
    )
    cb.answer.assert_not_called()
    for rel in ("messages", "chunks"):
        with pytest.raises(DetachedInstanceError):
            getattr(detached_chat, rel)
    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_preset_create_and_edit_integrity_error_recovery(mock_bot):
    mock_persona_repo = AsyncMock()
    mock_persona_repo.create_preset.side_effect = IntegrityError("uq", {}, Exception("uq"))
    state = AsyncMock()
    state.get_data.return_value = {"create_name": "重复预设", "create_desc": None}
    msg_create = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=10, text="人设正文")
    await handle_create_persona_prompt(
        msg_create, state, FakeSessionFactory(), persona_repo=mock_persona_repo
    )
    state.clear.assert_awaited_once()
    assert mock_bot.send_message.call_args.kwargs.get("parse_mode") is None
    assert "已存在" in mock_bot.send_message.call_args.kwargs["text"]

    mock_bot.send_message.reset_mock()
    mock_persona_repo.get_preset_by_name.return_value = None
    mock_persona_repo.update_preset.side_effect = IntegrityError("uq", {}, Exception("uq"))
    edit_state = AsyncMock()
    edit_state.get_data.return_value = {"preset_id": 10, "edit_field": "name"}
    msg_edit = MagicMock(bot=mock_bot, chat=MagicMock(id=123), message_id=11, text="竞态占用名")
    await handle_edit_persona_field(
        msg_edit, edit_state, FakeSessionFactory(), persona_repo=mock_persona_repo
    )
    edit_state.clear.assert_not_awaited()
    assert mock_bot.send_message.call_args.kwargs.get("parse_mode") is None
    assert "已被占用" in mock_bot.send_message.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_send_panel_message_drops_missing_reply_target_preserving_html(mock_bot):
    from src.bot.handlers.admin.utils import _send_panel_message

    mock_bot.send_message.side_effect = [
        TelegramBadRequest(method=MagicMock(), message="Bad Request: message to be replied not found"),
        MagicMock(),
    ]
    await _send_panel_message(
        mock_bot,
        123,
        "<b>保留 HTML</b>",
        is_html=True,
        reply_to_message_id=999,
    )
    assert mock_bot.send_message.await_count == 2
    assert mock_bot.send_message.call_args_list[0].kwargs["reply_to_message_id"] == 999
    retry_kwargs = mock_bot.send_message.call_args_list[1].kwargs
    assert "reply_to_message_id" not in retry_kwargs
    assert retry_kwargs["parse_mode"] == "HTML"
    assert retry_kwargs["text"] == "<b>保留 HTML</b>"

