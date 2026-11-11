from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot

from src.bot.manager import BotManager


@pytest.fixture
def mock_bot():
    bot = MagicMock(spec=Bot)
    bot.session = AsyncMock()
    user_me = MagicMock()
    user_me.id = 12345
    user_me.username = "test_bot"
    user_me.full_name = "Test Bot"
    bot.get_me = AsyncMock(return_value=user_me)
    return bot


@pytest.mark.asyncio
async def test_bot_manager_register_and_query(mock_bot):
    mgr = BotManager()
    mgr.register_bot_instance(mock_bot, bot_id=12345, username="test_bot", is_default=True)

    assert mgr.is_known_bot(12345) is True
    assert mgr.is_known_bot(99999) is False
    assert mgr.get_bot(12345) == mock_bot
    assert mgr.get_bot() == mock_bot
    assert mgr.get_bot_username(12345) == "test_bot"
    assert mgr.get_all_bots() == [mock_bot]
    assert mgr.get_active_bot_ids() == [12345]


@pytest.mark.asyncio
async def test_bot_manager_multiple_bots():
    mgr = BotManager()
    bot1 = MagicMock(spec=Bot)
    bot2 = MagicMock(spec=Bot)

    mgr.register_bot_instance(bot1, bot_id=101, username="first_bot", is_default=True)
    mgr.register_bot_instance(bot2, bot_id=102, username="second_bot", is_default=False)

    assert mgr.get_bot(101) == bot1
    assert mgr.get_bot(102) == bot2
    assert mgr.get_bot() == bot1  # 默认命中 default
    assert len(mgr.get_all_bots()) == 2


@pytest.mark.asyncio
async def test_bot_manager_close_all(mock_bot):
    mgr = BotManager()
    mgr.register_bot_instance(mock_bot, bot_id=12345, username="test_bot")

    await mgr.close_all()
    mock_bot.session.close.assert_awaited_once()
    assert len(mgr.get_all_bots()) == 0
    assert mgr.is_known_bot(12345) is False


@pytest.mark.asyncio
async def test_bot_manager_fallback_load(mock_bot):
    mgr = BotManager()
    with patch.object(BotManager, "create_bot", return_value=mock_bot):
        await mgr.load_all(session_factory=None, fallback_tokens=["dummy_token:123"])

    assert mgr.is_known_bot(12345) is True
    assert mgr.get_bot(12345) == mock_bot
