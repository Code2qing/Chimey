"""群友 /memory 私聊自助管理、群管 /groupmemory、超管面板与 MCP 只读记忆工具测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from starlette.testclient import TestClient

from src.bot.handlers.admin.user_memory import (
    cb_admin_umem_cycle_mode,
    handle_gmem_add_input,
    handle_umem_max_items_input,
)
from src.bot.handlers.group_memory import cmd_group_memory, parse_group_memory_add_body
from src.bot.handlers.user_memory import (
    cb_umem_delete,
    cb_umem_toggle_setting,
    cmd_group_memory_self,
    open_user_memory_dm_panel,
    parse_memory_deeplink_chat_id,
)
from src.bot.states import AdminUserMemoryInputState
from src.db.user_memory_models import GroupMemory, UserMemory, UserMemorySetting
from src.mcp import MCPServerConfig, MCPToolContext, create_mcp_http_app
from src.services.user_memory.constants import (
    MEMORY_MODE_INTERACTIVE,
    SOURCE_EXPLICIT,
    STATUS_ACTIVE,
)
from tests.conftest import FakeSessionFactory


def _make_fsm(user_id: int = 1, chat_id: int = 1) -> FSMContext:
    storage = MemoryStorage()
    return FSMContext(storage=storage, key=StorageKey(bot_id=999, chat_id=chat_id, user_id=user_id))


def test_deeplink_and_group_memory_arg_parsers():
    assert parse_memory_deeplink_chat_id("mem_-10012345") == -10012345
    assert parse_memory_deeplink_chat_id("mem_9999999999999999999999999") is None
    assert parse_memory_deeplink_chat_id("other_123") is None
    assert parse_memory_deeplink_chat_id(None) is None

    assert parse_group_memory_add_body("lore: 群梗解释") == ("lore", "群梗解释")
    assert parse_group_memory_add_body("rule 禁止剧透") == ("rule", "禁止剧透")
    assert parse_group_memory_add_body("纯默认背景信息") == ("context", "纯默认背景信息")

    # 超过 6 条时 DM 面板分页按钮使用 umem:noop 而非 adm:noop
    from src.bot.handlers.user_memory_panel import build_user_memory_dm_keyboard

    kb = build_user_memory_dm_keyboard(
        chat_id=-1001, page_items=[], setting=None, cur_page=0, total_pages=2, has_any_memories=True
    )
    cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "umem:noop" in cbs
    assert "adm:noop" not in cbs


@pytest.mark.asyncio
async def test_group_memory_self_sends_private_deeplink_without_leaking_memories():
    bot = AsyncMock()
    bot.me.return_value = SimpleNamespace(id=999, username="chimey_test_bot")
    msg = MagicMock()
    msg.chat.id = -1001
    msg.message_id = 55
    msg.from_user = SimpleNamespace(id=101, language_code="zh-hans")
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = SimpleNamespace(chat_id=-1001, title="Dev", language="zh-CN", user_memory_mode=MEMORY_MODE_INTERACTIVE)
    factory = FakeSessionFactory(AsyncMock())

    with patch("src.bot.handlers.user_memory._send_panel_message", new=AsyncMock()) as mock_send:
        await cmd_group_memory_self(msg, bot, factory, chat_repo=chat_repo)

    mock_send.assert_awaited_once()
    kb = mock_send.await_args.kwargs["reply_markup"]
    btn = kb.inline_keyboard[0][0]
    assert btn.url == "https://t.me/chimey_test_bot?start=mem_-1001"


@pytest.mark.asyncio
async def test_dm_user_memory_panel_delete_and_toggle_settings():
    factory = FakeSessionFactory(AsyncMock())
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = SimpleNamespace(chat_id=-1001, title="Dev Group")
    um_repo = AsyncMock()
    mem = UserMemory(
        id=7, chat_id=-1001, user_id=101, category="profile",
        content="常驻东京", source_type=SOURCE_EXPLICIT, status=STATUS_ACTIVE, confidence=1.0,
        updated_at=datetime.now(UTC),
    )
    um_repo.list_active_for_user.return_value = [mem]
    um_repo.get_setting.return_value = None
    um_repo.get_by_id.return_value = mem

    dm_msg = MagicMock()
    dm_msg.bot = AsyncMock()
    dm_msg.chat.id = 101
    dm_msg.message_id = 1
    dm_msg.from_user = SimpleNamespace(id=101, language_code="zh-CN")

    with (
        patch("src.bot.handlers.user_memory._user_has_group_presence", new=AsyncMock(return_value=True)),
        patch("src.bot.handlers.user_memory._send_panel_message", new=AsyncMock()) as mock_send,
    ):
        await open_user_memory_dm_panel(dm_msg, -1001, factory, chat_repo=chat_repo, um_repo=um_repo)

    assert "常驻东京" in mock_send.await_args.args[2]

    # 删除与切换自动采集开关
    cb_del = MagicMock()
    cb_del.data = "umem:del:-1001:7:0"
    cb_del.from_user = SimpleNamespace(id=101, language_code="zh-CN")
    cb_del.answer = AsyncMock()
    with (
        patch("src.bot.handlers.user_memory._user_has_group_presence", new=AsyncMock(return_value=True)),
        patch("src.bot.handlers.user_memory._edit_panel", new=AsyncMock()),
    ):
        await cb_umem_delete(cb_del, factory, chat_repo=chat_repo, um_repo=um_repo)
    um_repo.mark_status.assert_awaited_once()

    cb_toggle = MagicMock()
    cb_toggle.data = "umem:tauto:-1001:0"
    cb_toggle.from_user = SimpleNamespace(id=101, language_code="zh-CN")
    cb_toggle.answer = AsyncMock()
    with (
        patch("src.bot.handlers.user_memory._user_has_group_presence", new=AsyncMock(return_value=True)),
        patch("src.bot.handlers.user_memory._edit_panel", new=AsyncMock()),
    ):
        await cb_umem_toggle_setting(cb_toggle, factory, chat_repo=chat_repo, um_repo=um_repo)
    um_repo.upsert_setting.assert_awaited_once()
    assert um_repo.upsert_setting.await_args.kwargs["auto_extract_enabled"] is False


@pytest.mark.asyncio
async def test_groupmemory_command_permissions_and_crud():
    bot = AsyncMock()
    factory = FakeSessionFactory(AsyncMock())
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = SimpleNamespace(chat_id=-1001, language="zh-CN")
    gm_repo = AsyncMock()
    svc = AsyncMock()
    svc.add_group_memory.return_value = (
        GroupMemory(id=12, chat_id=-1001, category="lore", content="测试黑话", status=STATUS_ACTIVE),
        None,
    )

    msg = MagicMock()
    msg.chat.id = -1001
    msg.message_id = 88
    msg.sender_chat = None
    msg.from_user = SimpleNamespace(id=201, language_code="zh-CN")
    msg.text = "/groupmemory add lore 测试黑话"

    # 普通成员无权写入
    with (
        patch("src.bot.handlers.group_memory._has_group_memory_write_perm", new=AsyncMock(return_value=False)),
        patch("src.bot.handlers.group_memory.safe_send_message", new=AsyncMock()) as mock_send,
    ):
        await cmd_group_memory(msg, bot, factory, chat_repo=chat_repo, gm_repo=gm_repo, service=svc)
    assert "仅群主" in mock_send.await_args.args[2]
    svc.add_group_memory.assert_not_awaited()

    # 群管有权写入
    with (
        patch("src.bot.handlers.group_memory._has_group_memory_write_perm", new=AsyncMock(return_value=True)),
        patch("src.bot.handlers.group_memory.safe_send_message", new=AsyncMock()) as mock_send2,
    ):
        await cmd_group_memory(msg, bot, factory, chat_repo=chat_repo, gm_repo=gm_repo, service=svc)
    svc.add_group_memory.assert_awaited_once()
    assert "#12" in mock_send2.await_args.args[2]


@pytest.mark.asyncio
async def test_admin_user_memory_panel_mode_cycle_and_fsm_inputs():
    factory = FakeSessionFactory(AsyncMock())
    chat = SimpleNamespace(
        chat_id=-1001, title="Dev Group", timezone="Asia/Shanghai",
        user_memory_mode="off", user_memory_max_items=30, user_memory_daily_extract_limit=20,
    )
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat
    um_repo = AsyncMock()
    um_repo.get_chat_stats.return_value = {
        "user_count": 2, "total_count": 5, "explicit_count": 2, "inferred_count": 3, "last_run_at": None
    }
    gm_repo = AsyncMock()
    gm_repo.count_active.return_value = 1
    gm_repo.list_active.return_value = [
        GroupMemory(id=3, chat_id=-1001, category="rule", content="不要发广告", status=STATUS_ACTIVE)
    ]

    fsm = _make_fsm()
    cb = MagicMock()
    cb.data = "adm:umem_mode:-1001"
    cb.from_user = SimpleNamespace(id=1, language_code="zh-CN")
    cb.answer = AsyncMock()

    with patch("src.bot.handlers.admin.user_memory._edit_panel", new=AsyncMock()):
        await cb_admin_umem_cycle_mode(cb, fsm, factory, chat_repo=chat_repo, um_repo=um_repo, gm_repo=gm_repo)
    chat_repo.update_user_memory_config.assert_awaited_once()
    assert chat_repo.update_user_memory_config.await_args.kwargs["user_memory_mode"] == "explicit_only"

    # FSM 设置 max_items
    await fsm.set_state(AdminUserMemoryInputState.waiting_max_items)
    await fsm.update_data(panel_chat_id=-1001)
    msg_in = MagicMock()
    msg_in.bot = AsyncMock()
    msg_in.chat.id = 1
    msg_in.from_user = SimpleNamespace(id=1, language_code="zh-CN")
    msg_in.text = "45"
    with patch("src.bot.handlers.admin.user_memory._send_panel_message", new=AsyncMock()):
        await handle_umem_max_items_input(msg_in, fsm, factory, chat_repo=chat_repo, um_repo=um_repo, gm_repo=gm_repo)
    assert chat_repo.update_user_memory_config.await_args.kwargs["user_memory_max_items"] == 45
    assert await fsm.get_state() is None

    # FSM 添加群公共常识
    await fsm.set_state(AdminUserMemoryInputState.waiting_group_memory_add)
    await fsm.update_data(panel_chat_id=-1001)
    msg_g = MagicMock()
    msg_g.bot = AsyncMock()
    msg_g.chat.id = 1
    msg_g.from_user = SimpleNamespace(id=1, language_code="zh-CN")
    msg_g.text = "rule: 不要发广告"
    svc = AsyncMock()
    svc.add_group_memory.return_value = (gm_repo.list_active.return_value[0], None)
    with patch("src.bot.handlers.admin.user_memory._send_panel_message", new=AsyncMock()):
        await handle_gmem_add_input(msg_g, fsm, factory, chat_repo=chat_repo, gm_repo=gm_repo, service=svc)
    svc.add_group_memory.assert_awaited_once()


def test_mcp_get_user_memory_and_get_group_memory_readonly():
    fake_session = AsyncMock()
    factory = FakeSessionFactory(fake_session)
    chat_repo = AsyncMock()
    chat_repo.get_chat_metadata.return_value = (-1001, "Dev Group", "Asia/Shanghai")
    chat_repo.get_chat.return_value = SimpleNamespace(chat_id=-1001, user_memory_mode=MEMORY_MODE_INTERACTIVE)
    user_repo = AsyncMock()
    user_repo.get_user.return_value = SimpleNamespace(user_id=101, current_full_name="Alice")
    um_repo = AsyncMock()
    um_repo.user_has_group_presence.return_value = True
    um_repo.list_active_for_users.return_value = {
        101: [
            UserMemory(
                id=1, chat_id=-1001, user_id=101, category="profile",
                content="Go 工程师", source_type=SOURCE_EXPLICIT, status=STATUS_ACTIVE, confidence=1.0,
            )
        ]
    }
    um_repo.get_settings_for_users.return_value = {}
    gm_repo = AsyncMock()
    gm_repo.list_active.return_value = [
        GroupMemory(id=2, chat_id=-1001, category="lore", content="内部黑话", status=STATUS_ACTIVE)
    ]

    ctx = MCPToolContext(
        session_factory=factory,
        allowed_chat_ids=frozenset({-1001}),
        chat_repo=chat_repo,
        user_repo=user_repo,
        user_memory_repo=um_repo,
        group_memory_repo=gm_repo,
    )
    cfg = MCPServerConfig(auth_token="tok", allowed_chat_ids=frozenset({-1001}))
    app = create_mcp_http_app(cfg, ctx)
    headers = {
        "Authorization": "Bearer tok",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "mcp.example.com",
    }

    with TestClient(app) as client:
        r_user = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "get_user_memory", "arguments": {"chat_id": -1001, "user_id": 101}},
            },
        ).json()
        assert "Go 工程师" in str(r_user)

        # 关闭 memory_enabled 后 MCP 不返回记忆
        um_repo.get_settings_for_users.return_value = {
            101: UserMemorySetting(chat_id=-1001, user_id=101, memory_enabled=False, auto_extract_enabled=False)
        }
        r_hidden = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "get_user_memory", "arguments": {"chat_id": -1001, "user_id": 101}},
            },
        ).json()
        assert "Go 工程师" not in str(r_hidden)

        r_group = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "get_group_memory", "arguments": {"chat_id": -1001}},
            },
        ).json()
        assert "内部黑话" in str(r_group)

        # 群关闭用户记忆模式后 MCP get_user_memory 拒返回旧记忆
        chat_repo.get_chat.return_value = SimpleNamespace(chat_id=-1001, user_memory_mode="off")
        r_off = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "get_user_memory", "arguments": {"chat_id": -1001, "user_id": 101}},
            },
        ).json()
        assert "Go 工程师" not in str(r_off)


@pytest.mark.asyncio
async def test_admin_memory_panel_direct_mode_selection_and_llm_menu_placement():
    """验证 2x2 直选模式按钮、模式对照说明以及 LLM 菜单中记忆提炼模型归位。"""
    from src.bot.handlers.admin.llm_keyboards import (
        _render_chat_llm_binding_text,
        _render_llmhub_text,
    )
    from src.bot.handlers.admin.user_memory_keyboards import (
        build_admin_user_memory_keyboard,
        render_admin_user_memory_text,
    )

    chat = SimpleNamespace(
        chat_id=-1001,
        title="Dev Group",
        timezone="Asia/Shanghai",
        user_memory_mode="interactive",
        user_memory_max_items=30,
        user_memory_daily_extract_limit=20,
    )
    stats = {
        "user_count": 2,
        "total_count": 5,
        "explicit_count": 2,
        "inferred_count": 3,
        "last_run_at": None,
    }
    body = render_admin_user_memory_text(chat, stats, group_count=2, locale="zh-CN")
    assert "聊天顺手记" in body
    assert "模式说明" in body
    assert "2/5" in body

    kb = build_admin_user_memory_keyboard(chat, group_count=2, locale="zh-CN")
    mode_btns = kb.inline_keyboard[0] + kb.inline_keyboard[1]
    assert [b.callback_data for b in mode_btns] == [
        "adm:umem_mode:-1001:off",
        "adm:umem_mode:-1001:explicit_only",
        "adm:umem_mode:-1001:interactive",
        "adm:umem_mode:-1001:auto_background",
    ]
    assert mode_btns[2].text.startswith("✅ ")
    assert not mode_btns[0].text.startswith("✅ ")

    # 直选切换与点击当前已选模式幂等跳过写库
    factory = FakeSessionFactory(AsyncMock())
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = chat
    um_repo = AsyncMock()
    um_repo.get_chat_stats.return_value = stats
    gm_repo = AsyncMock()
    gm_repo.count_active.return_value = 2
    fsm = _make_fsm()

    cb_same = MagicMock()
    cb_same.data = "adm:umem_mode:-1001:interactive"
    cb_same.from_user = SimpleNamespace(id=1, language_code="zh-CN")
    cb_same.answer = AsyncMock()
    with patch("src.bot.handlers.admin.user_memory._edit_panel", new=AsyncMock()) as edit_mock:
        await cb_admin_umem_cycle_mode(
            cb_same, fsm, factory, chat_repo=chat_repo, um_repo=um_repo, gm_repo=gm_repo
        )
    chat_repo.update_user_memory_config.assert_not_awaited()
    edit_mock.assert_not_awaited()

    cb_direct = MagicMock()
    cb_direct.data = "adm:umem_mode:-1001:auto_background"
    cb_direct.from_user = SimpleNamespace(id=1, language_code="zh-CN")
    cb_direct.answer = AsyncMock()
    with patch("src.bot.handlers.admin.user_memory._edit_panel", new=AsyncMock()):
        await cb_admin_umem_cycle_mode(
            cb_direct, fsm, factory, chat_repo=chat_repo, um_repo=um_repo, gm_repo=gm_repo
        )
    chat_repo.update_user_memory_config.assert_awaited_once()
    assert chat_repo.update_user_memory_config.await_args.kwargs["user_memory_mode"] == "auto_background"

    # 全局 & 单群 LLM 面板：记忆提炼模型位于角色绑定区，不再挂在最底部
    hub_zh = _render_llmhub_text(None, [], locale="zh-CN")
    assert hub_zh.index("记忆提炼模型") < hub_zh.index("已注册供应商")
    chat_zh = _render_chat_llm_binding_text("Dev", -1001, None, None, locale="zh-CN")
    assert chat_zh.index("记忆提炼模型") < chat_zh.index("点击下方按钮")

    hub_en = _render_llmhub_text(None, [], locale="en")
    assert hub_en.index("Memory Scan Model") < hub_en.index("🏢 <b>Providers</b>")
    chat_en = _render_chat_llm_binding_text("Dev", -1001, None, None, locale="en")
    assert chat_en.index("Memory Scan Model") < chat_en.index("Tap a button below")
