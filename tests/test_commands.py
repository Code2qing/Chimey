from unittest.mock import AsyncMock

import pytest
from aiogram.types import BotCommandScopeAllGroupChats, BotCommandScopeDefault

from src.bot.commands import setup_bot_commands


@pytest.mark.asyncio
async def test_setup_bot_commands_success():
    bot = AsyncMock()
    bot.set_my_commands = AsyncMock(return_value=True)

    await setup_bot_commands(bot)

    # 验证调用了两次 set_my_commands（一次群组 scope，一次默认 scope）
    assert bot.set_my_commands.call_count == 2

    # 第一次调用针对群组
    call_group = bot.set_my_commands.call_args_list[0]
    assert isinstance(call_group.kwargs["scope"], BotCommandScopeAllGroupChats)
    group_cmds = call_group.kwargs["commands"]
    assert any(cmd.command == "ask" for cmd in group_cmds)

    # 第二次调用针对默认兜底
    call_default = bot.set_my_commands.call_args_list[1]
    assert isinstance(call_default.kwargs["scope"], BotCommandScopeDefault)
    default_cmds = call_default.kwargs["commands"]
    assert any(cmd.command == "ask" for cmd in default_cmds)


@pytest.mark.asyncio
async def test_setup_bot_commands_handles_exception():
    bot = AsyncMock()
    bot.set_my_commands = AsyncMock(side_effect=RuntimeError("API error"))

    # 发生异常时应优雅捕获日志，不应向上抛出阻断启动
    await setup_bot_commands(bot)
