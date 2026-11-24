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
async def test_bot_manager_register_duplicate_rejected(mock_bot, fake_session_factory):
    """验证重复添加已挂载的机器人时被拦截，且正确关闭连接会话"""
    mgr = BotManager()
    mgr.register_bot_instance(mock_bot, 12345, "test_bot")

    new_bot = MagicMock()
    new_bot.me = AsyncMock(return_value=MagicMock(id=12345, username="test_bot"))
    new_bot.session = MagicMock()
    new_bot.session.close = AsyncMock()

    with patch.object(BotManager, "create_bot", return_value=new_bot):
        with pytest.raises(ValueError, match="已经在管理列表中"):
            await mgr.register_new_bot(fake_session_factory, "12345:new_token")

    new_bot.session.close.assert_awaited_once()
    assert fake_session_factory.begin_count == 0


@pytest.mark.asyncio
async def test_bot_manager_persist_placeholder_without_encryption_key(
    mock_bot, fake_session_factory
):
    """验证未配置加密密钥时，fallback bot 仍落库 token_enc='' 占位账号以满足外键约束"""
    from src.services.llm_config import LLMConfigValidationError

    mock_repo = MagicMock()
    mock_repo.get_bot = AsyncMock(return_value=None)
    mock_repo.upsert_bot = AsyncMock()

    mgr = BotManager(repository=mock_repo)
    with patch("src.bot.manager.encrypt_api_key", side_effect=LLMConfigValidationError("No key")):
        await mgr._persist_token_if_possible(
            bot_id=12345,
            token="12345:dummy",
            username="bot12345",
            display_name="Bot 12345",
            session_factory=fake_session_factory,
        )

    mock_repo.upsert_bot.assert_awaited_once()
    call_kwargs = mock_repo.upsert_bot.call_args.kwargs
    assert call_kwargs["token_enc"] == ""
    assert call_kwargs["bot_id"] == 12345
    assert fake_session_factory.read_count == 1
    assert fake_session_factory.begin_count == 1
    assert fake_session_factory.commit_count == 1


@pytest.mark.asyncio
async def test_bot_manager_mount_failure_closes_bot_session():
    """挂载 DB Bot 账号过程中 get_me() 异常时，必须关闭已创建的 Bot.session 防泄漏"""
    mock_repo = MagicMock()
    active_acc = MagicMock()
    active_acc.bot_id = 777
    active_acc.username = "broken_bot"
    active_acc.token_enc = "enc_token"
    active_acc.is_active = True
    active_acc.is_default = False
    mock_repo.list_all_bots = AsyncMock(return_value=[active_acc])

    broken_bot = MagicMock(spec=Bot)
    broken_bot.session = MagicMock()
    broken_bot.session.close = AsyncMock()
    broken_bot.me = AsyncMock(side_effect=RuntimeError("network timeout"))

    session_mock = AsyncMock()
    session_factory = MagicMock(return_value=session_mock)
    session_mock.__aenter__.return_value = session_mock

    mgr = BotManager(repository=mock_repo)
    with (
        patch("src.bot.manager.decrypt_api_key", return_value="777:token"),
        patch.object(BotManager, "create_bot", return_value=broken_bot),
    ):
        await mgr.load_all(session_factory=session_factory)

    broken_bot.session.close.assert_awaited_once()
    assert mgr.is_known_bot(777) is False


@pytest.mark.asyncio
async def test_bot_manager_register_new_bot_concurrent_race_closes_second_session(
    mock_bot, fake_session_factory
):
    """并发录入同一个 Bot 时，锁内二次校验必须拦截覆盖并关闭后到达的 Bot.session"""
    mgr = BotManager()
    racing_bot = MagicMock(spec=Bot)
    racing_bot.session = MagicMock()
    racing_bot.session.close = AsyncMock()
    racing_bot.me = AsyncMock(
        return_value=MagicMock(id=12345, username="race_bot", full_name="Race Bot")
    )

    async def _save_and_simulate_winner(*args, **kwargs):
        _ = (args, kwargs)
        mgr.register_bot_instance(mock_bot, 12345, "winner_bot", is_default=True)
        return MagicMock(bot_id=12345)

    with (
        patch.object(BotManager, "create_bot", return_value=racing_bot),
        patch.object(mgr, "_save_new_bot_account", side_effect=_save_and_simulate_winner),
    ):
        with pytest.raises(ValueError, match="已经在管理列表中"):
            await mgr.register_new_bot(fake_session_factory, "12345:race_token")

    racing_bot.session.close.assert_awaited_once()
    assert mgr.get_bot(12345) is mock_bot


@pytest.mark.asyncio
async def test_bot_manager_persist_fallback_token_rolls_back_on_upsert_failure(
    fake_session_factory,
):
    """S6 回归：_persist_token_if_possible 的 begin()（manager.py:175）内 upsert
    失败时回滚一次、_bots 未被污染，随后一次重试仍能成功落库。"""
    mock_repo = MagicMock()
    mock_repo.get_bot = AsyncMock(return_value=None)
    mock_repo.upsert_bot = AsyncMock(side_effect=RuntimeError("DB down"))

    mgr = BotManager(repository=mock_repo)
    with patch("src.bot.manager.encrypt_api_key", return_value="enc_token"):
        await mgr._persist_token_if_possible(
            bot_id=777,
            token="777:token",
            username="probe_bot",
            display_name="Probe Bot",
            session_factory=fake_session_factory,
        )

    assert fake_session_factory.begin_count == 1
    assert fake_session_factory.rollback_count == 1
    assert fake_session_factory.commit_count == 0
    assert mgr._bots == {}
    assert mgr.is_known_bot(777) is False

    # 随后一次重试仍能成功落库（失败未毒化 factory/仓储）
    mock_repo.upsert_bot = AsyncMock()
    with patch("src.bot.manager.encrypt_api_key", return_value="enc_token"):
        await mgr._persist_token_if_possible(
            bot_id=777,
            token="777:token",
            username="probe_bot",
            display_name="Probe Bot",
            session_factory=fake_session_factory,
        )
    assert fake_session_factory.commit_count == 1
    mock_repo.upsert_bot.assert_awaited_once()


@pytest.mark.asyncio
async def test_bot_manager_register_new_bot_rolls_back_on_save_failure(
    mock_bot, fake_session_factory
):
    """S6 回归：_save_new_bot_account 的 begin()（manager.py:240）内 upsert
    失败时注册抛错、回滚一次、_bots 未被污染，随后一次注册仍能成功。"""
    mock_repo = MagicMock()
    mock_repo.upsert_bot = AsyncMock(side_effect=RuntimeError("DB down"))
    mock_repo.get_bot = AsyncMock(return_value=MagicMock(bot_id=12345))

    mgr = BotManager(repository=mock_repo)
    with (
        patch("src.bot.manager.encrypt_api_key", return_value="enc_token"),
        patch.object(BotManager, "create_bot", return_value=mock_bot),
        patch("src.bot.manager.setup_bot_commands", new_callable=AsyncMock),
    ):
        with pytest.raises(RuntimeError, match="DB down"):
            await mgr.register_new_bot(fake_session_factory, "12345:new_token")

    assert fake_session_factory.begin_count == 1
    assert fake_session_factory.rollback_count == 1
    assert fake_session_factory.commit_count == 0
    assert mgr._bots == {}
    assert mgr.is_known_bot(12345) is False

    # 随后一次注册仍能成功（失败未毒化 factory/内存池）
    mock_repo.upsert_bot = AsyncMock()
    with (
        patch("src.bot.manager.encrypt_api_key", return_value="enc_token"),
        patch.object(BotManager, "create_bot", return_value=mock_bot),
        patch("src.bot.manager.setup_bot_commands", new_callable=AsyncMock),
    ):
        acc = await mgr.register_new_bot(fake_session_factory, "12345:new_token")

    assert acc is mock_repo.get_bot.return_value
    assert fake_session_factory.commit_count == 1
    assert mgr.is_known_bot(12345) is True
    assert mgr.get_bot(12345) is mock_bot


@pytest.mark.asyncio
async def test_bot_manager_active_usernames_and_prewarms_real_bot_me():
    """验证 get_active_bot_usernames 过滤已停用 Bot，且 fallback/load_all 通过 bot.me() 缓存身份。"""
    from aiogram import Bot

    mgr = BotManager()
    b1 = MagicMock(spec=Bot)
    b2 = MagicMock(spec=Bot)
    mgr.register_bot_instance(b1, 101, "Alpha_Bot", is_default=True)
    mgr.register_bot_instance(b2, 102, "Beta_Bot")
    assert set(mgr.get_active_bot_usernames()) == {"alpha_bot", "beta_bot"}

    mgr.set_bot_active(102, False)
    assert mgr.get_active_bot_usernames() == ["alpha_bot"]

    # 真实 Bot 在 load_all 时通过 bot.me() 缓存，后续再次调用 bot.me() 零 API 调用
    real_bot = Bot(token="555:AAECAwQFBgcICQoLDA0ODw")
    me_obj = MagicMock(id=555, username="real_five", full_name="Real Five")
    try:
        with (
            patch.object(BotManager, "create_bot", return_value=real_bot),
            patch.object(Bot, "get_me", new=AsyncMock(return_value=me_obj)) as mock_get_me,
        ):
            await mgr.load_all(session_factory=None, fallback_tokens=["555:AAECAwQFBgcICQoLDA0ODw"])
            assert mock_get_me.await_count == 1
            assert await real_bot.me() is me_obj
            assert mock_get_me.await_count == 1
    finally:
        await real_bot.session.close()

