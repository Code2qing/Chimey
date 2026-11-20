from unittest.mock import AsyncMock, patch

import pytest
from aiogram.types import (
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
)

from src.bot.commands import setup_bot_commands


@pytest.mark.asyncio
async def test_setup_bot_commands_success():
    bot = AsyncMock()
    bot.set_my_commands = AsyncMock(return_value=True)

    with patch("src.bot.commands.settings.SUPER_ADMIN_IDS", [12345678]):
        await setup_bot_commands(bot)

    # 验证调用了 4 次 set_my_commands:
    # 1: 全体群组 (BotCommandScopeAllGroupChats)
    # 2: 全体私聊普通用户 (BotCommandScopeAllPrivateChats)
    # 3: 超管专属私聊 (BotCommandScopeChat)
    # 4: 全局兜底 (BotCommandScopeDefault)
    assert bot.set_my_commands.call_count == 4

    # 1. 验证群组命令
    call_group = bot.set_my_commands.call_args_list[0]
    assert isinstance(call_group.kwargs["scope"], BotCommandScopeAllGroupChats)
    group_cmds = {cmd.command for cmd in call_group.kwargs["commands"]}
    assert "ask" in group_cmds
    assert "persona" in group_cmds

    # 2. 验证普通私聊命令
    call_private = bot.set_my_commands.call_args_list[1]
    assert isinstance(call_private.kwargs["scope"], BotCommandScopeAllPrivateChats)
    assert any(cmd.command == "start" for cmd in call_private.kwargs["commands"])

    # 3. 验证管理员专属私聊命令（群组配置已迁移至 /start 内联面板，仅保留入口命令）
    call_admin = bot.set_my_commands.call_args_list[2]
    assert isinstance(call_admin.kwargs["scope"], BotCommandScopeChat)
    assert call_admin.kwargs["scope"].chat_id == 12345678
    admin_cmds = [cmd.command for cmd in call_admin.kwargs["commands"]]
    assert set(admin_cmds) == {"start", "chat", "activate", "exit", "cancel"}
    assert "chats" not in admin_cmds
    assert "set_active" not in admin_cmds
    assert "set_proactive" not in admin_cmds
    assert "proactive_config" not in admin_cmds
    assert "proactive_stats" not in admin_cmds

    # 4. 验证默认兜底命令
    call_default = bot.set_my_commands.call_args_list[3]
    assert isinstance(call_default.kwargs["scope"], BotCommandScopeDefault)
    default_cmds = call_default.kwargs["commands"]
    assert any(cmd.command == "ask" for cmd in default_cmds)


@pytest.mark.asyncio
async def test_setup_bot_commands_handles_exception():
    bot = AsyncMock()
    bot.set_my_commands = AsyncMock(side_effect=RuntimeError("API error"))

    # 发生异常时应优雅捕获日志，不应向上抛出阻断启动
    await setup_bot_commands(bot)
