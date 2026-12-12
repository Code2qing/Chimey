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
    bot.me = AsyncMock(return_value=user_me)
    return bot


@pytest.mark.asyncio
async def test_bot_manager_register_and_query(mock_bot):
    mgr = BotManager()
    mgr.register_bot_instance(mock_bot, bot_id=12345, username="Test_Bot", display_name="测试机")

    assert mgr.is_known_bot(12345) is True
    assert mgr.is_known_bot(99999) is False
    assert mgr.is_bot_active(12345) is True
    assert mgr.is_bot_active(99999) is False
    assert mgr.get_bot(12345) is mock_bot
    assert mgr.get_bot(99999) is None  # 精确查找不静默回退到其他 Bot
    assert mgr.get_bot() is mock_bot
    assert mgr.get_bot_username(12345) == "test_bot"
    assert mgr.format_bot_label(None) == "未指定（自动绑定）"
    assert mgr.format_bot_label(12345) == "@test_bot"
    assert mgr.format_bot_label(99999) == "已下线 (99999)"
    assert mgr.get_all_bots() == [mock_bot]
    assert mgr.get_active_bot_ids() == [12345]
    info = mgr.get_bot_info(12345)
    assert info is not None
    assert info.display_name == "测试机"


@pytest.mark.asyncio
async def test_bot_manager_multiple_bots_strict_lookup():
    mgr = BotManager()
    bot1 = MagicMock(spec=Bot)
    bot2 = MagicMock(spec=Bot)

    mgr.register_bot_instance(bot1, bot_id=101, username="first_bot")
    mgr.register_bot_instance(bot2, bot_id=102, username="second_bot")

    assert mgr.get_bot(101) is bot1
    assert mgr.get_bot(102) is bot2
    assert mgr.get_bot(999) is None  # 不在线不越权回退
    assert mgr.get_bot() is bot1
    assert len(mgr.get_all_bots()) == 2
    assert set(mgr.get_active_bot_usernames()) == {"first_bot", "second_bot"}
    assert set(mgr.get_known_usernames()) == {"first_bot", "second_bot"}


@pytest.mark.asyncio
async def test_bot_manager_close_all(mock_bot):
    mgr = BotManager()
    mgr.register_bot_instance(mock_bot, bot_id=12345, username="test_bot")

    await mgr.close_all()
    mock_bot.session.close.assert_awaited_once()
    assert len(mgr.get_all_bots()) == 0
    assert mgr.is_known_bot(12345) is False
    assert mgr.list_bot_infos() == []


@pytest.mark.asyncio
async def test_bot_manager_load_all_dedup_and_fault_isolation():
    """验证 load_all 按 token 加载、同 bot_id 去重，且单个坏 Token 关闭会话不影响其余健康 Token。"""
    bad_bot = MagicMock(spec=Bot)
    bad_bot.session = MagicMock()
    bad_bot.session.close = AsyncMock()
    bad_bot.me = AsyncMock(side_effect=RuntimeError("401 Unauthorized"))

    good_bot = MagicMock(spec=Bot)
    good_bot.session = MagicMock()
    good_bot.session.close = AsyncMock()
    good_bot.me = AsyncMock(return_value=MagicMock(id=200, username="Good_Bot", full_name="Good Bot"))

    mgr = BotManager()
    with patch.object(BotManager, "create_bot", side_effect=[bad_bot, good_bot]) as mock_create:
        await mgr.load_all(["100:revoked", "200:valid", "200:duplicate_same_id", "   "])

    assert mock_create.call_count == 2  # 第三条同 ID 提前跳过，空白跳过
    bad_bot.session.close.assert_awaited_once()
    assert mgr.is_known_bot(100) is False
    assert mgr.is_known_bot(200) is True
    assert mgr.get_bot(200) is good_bot
    assert mgr.get_bot_username(200) == "good_bot"


@pytest.mark.asyncio
async def test_bot_manager_prewarms_real_bot_me():
    """真实 Bot 在 load_all 时通过 bot.me() 缓存身份，后续调用零 API 请求。"""
    mgr = BotManager()
    real_bot = Bot(token="555:AAECAwQFBgcICQoLDA0ODw")
    me_obj = MagicMock(id=555, username="real_five", full_name="Real Five")
    try:
        with (
            patch.object(BotManager, "create_bot", return_value=real_bot),
            patch.object(Bot, "get_me", new=AsyncMock(return_value=me_obj)) as mock_get_me,
        ):
            await mgr.load_all(["555:AAECAwQFBgcICQoLDA0ODw"])
            assert mock_get_me.await_count == 1
            assert await real_bot.me() is me_obj
            assert mock_get_me.await_count == 1
    finally:
        await real_bot.session.close()


@pytest.mark.asyncio
async def test_bot_manager_isolates_malformed_token_and_validates_extract():
    """畸形 Token 在 create_bot 阶段抛 TokenValidationError 时不得拖垮其他正常 Bot。"""
    from src.bot.manager import extract_bot_id_from_token

    assert extract_bot_id_from_token("12345:abc") == 12345
    assert extract_bot_id_from_token("12345") is None
    assert extract_bot_id_from_token("12345:") is None
    assert extract_bot_id_from_token("²:abc") is None

    good_bot = MagicMock(spec=Bot)
    good_bot.session = AsyncMock()
    good_bot.me = AsyncMock(return_value=MagicMock(id=200, username="ok_bot", full_name="OK"))

    orig_create = BotManager.create_bot

    def _side_effect(tok: str):
        if tok == "200:good_secret":
            return good_bot
        return orig_create(tok)

    mgr = BotManager()
    with patch.object(BotManager, "create_bot", side_effect=_side_effect):
        await mgr.load_all(["not_a_valid_token", "200:good_secret"])

    assert mgr.get_bot(200) is good_bot
    assert len(mgr.get_all_bots()) == 1
