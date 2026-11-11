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
        await mgr.load_all(session_factory=None, fallback_tokens=["12345:dummy_token"])

    assert mgr.is_known_bot(12345) is True
    assert mgr.get_bot(12345) == mock_bot


@pytest.mark.asyncio
async def test_bot_manager_respects_deactivated_db_bot():
    """验证当数据库中已存在被停用的 Bot 时，配置文件同 ID 的 Token 不会发网络请求、不会挂载上线且不会覆盖 DB"""
    mock_repo = MagicMock()
    deactivated_acc = MagicMock()
    deactivated_acc.bot_id = 99999
    deactivated_acc.is_active = False
    mock_repo.list_all_bots = AsyncMock(return_value=[deactivated_acc])

    session_mock = AsyncMock()
    session_factory = MagicMock(return_value=session_mock)
    session_mock.__aenter__.return_value = session_mock

    mgr = BotManager(repository=mock_repo)
    with patch.object(BotManager, "create_bot") as mock_create:
        await mgr.load_all(session_factory=session_factory, fallback_tokens=["99999:some_token"])
        # 不应创建任何 Bot 对象或发起网络请求
        mock_create.assert_not_called()

    # 验证内存中绝未挂载被停用的机器人
    assert mgr.is_known_bot(99999) is False
    assert mgr.get_all_bots() == []


@pytest.mark.asyncio
async def test_bot_manager_register_duplicate_rejected(mock_bot):
    """验证重复添加已挂载的机器人时被拦截，且正确关闭连接会话"""
    mgr = BotManager()
    mgr.register_bot_instance(mock_bot, 12345, "test_bot")

    new_bot = MagicMock()
    new_bot.get_me = AsyncMock(return_value=MagicMock(id=12345, username="test_bot"))
    new_bot.session = MagicMock()
    new_bot.session.close = AsyncMock()

    session = AsyncMock()
    with patch.object(BotManager, "create_bot", return_value=new_bot):
        with pytest.raises(ValueError, match="已经在管理列表中"):
            await mgr.register_new_bot(session, "12345:new_token")

    new_bot.session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_bot_manager_persist_placeholder_without_encryption_key(mock_bot):
    """验证未配置加密密钥时，fallback bot 仍落库 token_enc='' 占位账号以满足外键约束"""
    from src.services.llm_config import LLMConfigValidationError

    mock_repo = MagicMock()
    mock_repo.get_bot = AsyncMock(return_value=None)
    mock_repo.upsert_bot = AsyncMock()

    session_mock = AsyncMock()
    session_factory = MagicMock(return_value=session_mock)
    session_mock.__aenter__.return_value = session_mock

    mgr = BotManager(repository=mock_repo)
    with patch("src.bot.manager.encrypt_api_key", side_effect=LLMConfigValidationError("No key")):
        await mgr._persist_token_if_possible(
            bot_id=12345,
            token="12345:dummy",
            username="bot12345",
            display_name="Bot 12345",
            session_factory=session_factory,
        )

    mock_repo.upsert_bot.assert_awaited_once()
    call_kwargs = mock_repo.upsert_bot.call_args.kwargs
    assert call_kwargs["token_enc"] == ""
    assert call_kwargs["bot_id"] == 12345
    session_mock.commit.assert_awaited_once()
