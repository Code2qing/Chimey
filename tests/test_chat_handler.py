import asyncio
from datetime import datetime
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from src.bot.handlers.chat import handle_agent_chat, handle_inactive_group_prompt
from src.config import settings
from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
from src.services.llm_config import encrypt_api_key
from tests.conftest import FakeSessionFactory


@pytest.fixture(autouse=True)
def _llm_enc_key(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _make_chat_repo(timezone: str = "Asia/Shanghai", system_prompt: str | None = None) -> AsyncMock:
    prov = LLMProvider(
        id=1,
        name="DeepSeek",
        api_base="https://api.deepseek.com/v1",
        api_key_enc=encrypt_api_key("sk-test"),
    )
    mdl = LLMModel(
        id=1,
        provider_id=1,
        model_key="deepseek-chat",
        display_name="DeepSeek-V3",
        supports_vision=False,
        supports_reasoning=False,
    )
    mdl.provider = prov
    cfg_row = ChatLLMConfig(chat_id=0, main_model_id=1)
    cfg_row.main_model = mdl
    cfg_row.vision_model = None
    cfg_row.scorer_model = None

    repo = AsyncMock()
    repo.get_chat.return_value = MagicMock(timezone=timezone, system_prompt=system_prompt)
    repo.get_llm_config = AsyncMock(
        side_effect=lambda _s, cid: cfg_row if cid == 0 else None
    )
    return repo


@pytest.mark.asyncio
async def test_handle_agent_chat_pushes_bot_reply_to_stream(fake_redis):
    # 构造用户输入消息
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 1001
    message.text = "@test_bot 帮我总结一下"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)

    # 构造 Bot
    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    # 构造 Session 与 mocks
    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_run_agent = AsyncMock(return_value="这是我的回答内容。")
    mock_build_mem = AsyncMock(return_value=[])
    mock_chat_repo = _make_chat_repo()

    # 模拟 safe_send_message 返回发送成功的 bot message
    bot_sent_msg = MagicMock()
    bot_sent_msg.chat.id = -100123456789
    bot_sent_msg.chat.title = "Test Group"
    bot_sent_msg.message_id = 1002
    bot_sent_msg.from_user = MagicMock(id=999, full_name="Test Bot", username="test_bot", is_bot=True)
    bot_sent_msg.text = "这是我的回答内容。"
    bot_sent_msg.caption = None
    bot_sent_msg.photo = None
    bot_sent_msg.document = None
    bot_sent_msg.voice = None
    bot_sent_msg.sticker = None
    bot_sent_msg.video = None
    bot_sent_msg.forward_origin = None
    bot_sent_msg.reply_to_message = message
    bot_sent_msg.date = datetime(2026, 9, 18, 12, 0, 0)

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent_msg])) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", mock_build_mem),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

        # 验证发送成功
        mock_send.assert_called_once()

        # 验证透传了 current_message_id=1001 与 quoted_message_info 给 agent_service.chat
        mock_run_agent.assert_called_once_with(
            session_factory=fake_factory,
            chat_id=-100123456789,
            chat_title="Test Group",
            timezone_str="Asia/Shanghai",
            user_query="帮我总结一下",
            recent_context=[],
            llm_config=ANY,
            custom_system_prompt=None,
            sender_name="Alice",
            current_message_id=1001,
            quoted_message_info=None,
            bot_name="Test Bot",
            image_data_url=None,
            chat_language="zh-CN",
        )

        # 验证透传了 bot_id=999 与 current_message_id=1001 给 build_working_memory
        mock_build_mem.assert_called_once()
        _wm_kwargs = mock_build_mem.call_args.kwargs
        assert _wm_kwargs["chat_id"] == -100123456789
        assert _wm_kwargs["reply_to_message_id"] is None
        assert _wm_kwargs["current_message_id"] == 1001
        assert _wm_kwargs["timezone_str"] == "Asia/Shanghai"
        assert _wm_kwargs["bot_id"] == 999
        # S3：读上下文拿到的须是 factory 本次发出的读会话之一，而非写会话
        assert _wm_kwargs["session"] in fake_factory.read_sessions
        assert _wm_kwargs["session"] not in fake_factory.write_sessions

        # 验证机器人自身的消息被推入 Redis Stream
        assert "tg:stream:messages" in fake_redis.streams
        assert len(fake_redis.streams["tg:stream:messages"]) == 1
        _, stream_data = fake_redis.streams["tg:stream:messages"][0]
        assert stream_data["chat_id"] == "-100123456789"
        assert stream_data["message_id"] == "1002"
        assert stream_data["reply_to_message_id"] == "1001"
        assert stream_data["is_bot"] == "1"
        assert stream_data["is_self"] == "1"
        assert stream_data["text"] == "这是我的回答内容。"


@pytest.mark.asyncio
async def test_handle_agent_chat_long_reply_stores_source_chunks(fake_redis):
    # 长回复分段发送时，每条入库记录存发送前原文的对应段（Markdown 原文），
    # 而不是 Telegram 渲染后的文本；仅首条挂 reply 链
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 1001
    message.text = "@test_bot 帮我总结一下"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    long_reply = "甲" * 3000 + "\n\n" + "乙" * 3000  # 两段各 3000 字，合计超 4096 必被分段
    mock_chat_repo = _make_chat_repo()

    def _sent_msg(message_id, rendered_text, reply_to):
        m = MagicMock()
        m.chat.id = -100123456789
        m.chat.title = "Test Group"
        m.message_id = message_id
        m.from_user = MagicMock(id=999, full_name="Test Bot", username="test_bot", is_bot=True)
        m.text = rendered_text  # 故意写成与原文不同的渲染文本，验证入库不使用它
        m.caption = None
        m.photo = None
        m.document = None
        m.voice = None
        m.sticker = None
        m.video = None
        m.forward_origin = None
        m.reply_to_message = reply_to
        m.date = datetime(2026, 9, 18, 12, 0, 0)
        return m

    sent_messages = [
        _sent_msg(1002, "渲染后文本一", message),
        _sent_msg(1003, "渲染后文本二", None),
    ]

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=sent_messages)),
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(return_value=long_reply)),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

    from src.bot.utils.sender import split_message_text

    expected_chunks = split_message_text(long_reply)
    assert len(expected_chunks) == 2

    records = fake_redis.streams["tg:stream:messages"]
    assert len(records) == 2
    assert records[0][1]["text"] == expected_chunks[0]
    assert records[1][1]["text"] == expected_chunks[1]
    assert records[0][1]["reply_to_message_id"] == "1001"
    assert records[1][1]["reply_to_message_id"] == ""


def _make_sent_msg(message_id, text, reply_to):
    m = MagicMock()
    m.chat.id = -100123456789
    m.chat.title = "Test Group"
    m.message_id = message_id
    m.from_user = MagicMock(id=999, full_name="Test Bot", username="test_bot", is_bot=True)
    m.text = text
    m.caption = None
    m.photo = None
    m.document = None
    m.voice = None
    m.sticker = None
    m.video = None
    m.forward_origin = None
    m.reply_to_message = reply_to
    m.date = datetime(2026, 9, 18, 12, 0, 0)
    return m


async def _run_agent_chat(fake_redis, agent_reply, sent_messages):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 1001
    message.text = "@test_bot 帮我总结一下"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_chat_repo = _make_chat_repo()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=sent_messages)),
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(return_value=agent_reply)),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=FakeSessionFactory(),
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )
    return fake_redis.streams["tg:stream:messages"]


@pytest.mark.asyncio
async def test_handle_agent_chat_footer_overflow_chunk_ignored(fake_redis):
    # 尾巴自成一段多发一条时，多出的气泡不入库，避免空记录污染历史
    long_reply = "甲" * 3000 + "\n\n" + "乙" * 3000
    sent_messages = [
        _make_sent_msg(1002, "第一段", None),
        _make_sent_msg(1003, "第二段", None),
        _make_sent_msg(1004, "⚡ 本次消耗 1.00 Credits", None),  # 尾巴自成一段
    ]

    records = await _run_agent_chat(fake_redis, long_reply, sent_messages)

    from src.bot.utils.sender import split_message_text

    expected_chunks = split_message_text(long_reply)
    assert len(expected_chunks) == 2
    assert len(records) == 2
    assert records[0][1]["text"] == expected_chunks[0]
    assert records[1][1]["text"] == expected_chunks[1]


@pytest.mark.asyncio
async def test_handle_agent_chat_trailing_spaces_alignment(fake_redis):
    # 正文带大量尾随空格且卡在分段边界：发送侧拼尾巴前 rstrip 后只发一段，
    # 入库必须按 rstrip 后的正文对齐，整段正文（含末尾的 y 段）完整存入一条，不能丢段
    reply = "x" * 3880 + "\n\n" + "y" * 40 + " " * 80
    sent_messages = [_make_sent_msg(1002, "渲染文本", None)]

    records = await _run_agent_chat(fake_redis, reply, sent_messages)

    assert len(records) == 1
    assert records[0][1]["text"] == reply.rstrip()
    assert "y" * 40 in records[0][1]["text"]


def test_clean_query_text():
    from src.bot.handlers.chat import clean_query_text

    bot_username = "chimey_bot"

    # 1. 常见 /ask 提问形式
    assert clean_query_text("/ask 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ask@chimey_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ASK 帮我总结一下", bot_username) == "帮我总结一下"

    # 2. 混合 @mention 提问（含前缀相似用户名与 URL 路径防误删）
    assert clean_query_text("@chimey_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ask @chimey_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert (
        clean_query_text("@chimey_bot 评价一下 @chimey_bot_2 的回答", bot_username)
        == "评价一下 @chimey_bot_2 的回答"
    )
    assert (
        clean_query_text("@chimey_bot 总结 https://medium.com/@chimey_bot/post", bot_username)
        == "总结 https://medium.com/@chimey_bot/post"
    )

    # 3. 仅发送 /ask
    assert clean_query_text("/ask", bot_username) == ""
    assert clean_query_text("/ask@chimey_bot", bot_username) == ""

    # 4. 无 bot_username 场景
    assert clean_query_text("/ask 帮我总结一下", None) == "帮我总结一下"
    assert clean_query_text("/ask", None) == ""

    # 5. 空文本
    assert clean_query_text("", bot_username) == ""


@pytest.mark.asyncio
async def test_handle_agent_chat_with_ask_command(fake_redis):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 2001
    message.text = "/ask 昨天群里发了什么链接？"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Bob", username="bob", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_run_agent = AsyncMock(return_value="找到了相关链接...")
    mock_chat_repo = _make_chat_repo()

    bot_sent_msg = MagicMock()
    bot_sent_msg.chat.id = -100123456789
    bot_sent_msg.message_id = 2002
    bot_sent_msg.from_user = MagicMock(id=999, is_bot=True)
    bot_sent_msg.text = "找到了相关链接..."
    bot_sent_msg.date = datetime(2026, 9, 18, 12, 0, 0)
    bot_sent_msg.caption = None
    bot_sent_msg.photo = None
    bot_sent_msg.document = None
    bot_sent_msg.voice = None
    bot_sent_msg.sticker = None
    bot_sent_msg.video = None
    bot_sent_msg.forward_origin = None
    bot_sent_msg.reply_to_message = message

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent_msg])),
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

        # 验证传入 agent_service.chat 的 query 是去除 /ask 后的干净文本
        mock_run_agent.assert_called_once()
        call_kwargs = mock_run_agent.call_args.kwargs
        assert call_kwargs["user_query"] == "昨天群里发了什么链接？"


@pytest.mark.asyncio
async def test_handle_agent_chat_with_reply_and_quote(fake_redis):
    """测试回复消息并携带 quote 时，正确解析 quoted_message_info 并传给 agent_service"""
    replied_user = MagicMock(id=50, full_name="Charlie", username="charlie", is_bot=False)
    replied_message = MagicMock(
        message_id=8888,
        from_user=replied_user,
        text="推荐大家去试试这家咖啡馆",
    )

    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 9999
    message.text = "@test_bot 这家好喝吗？"
    message.caption = None
    message.reply_to_message = replied_message
    message.quote = MagicMock(text="这家咖啡馆")
    message.from_user = MagicMock(id=102, full_name="Dave", username="dave", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_run_agent = AsyncMock(return_value="挺不错的！")
    mock_chat_repo = _make_chat_repo()

    bot_sent_msg = MagicMock(
        chat=MagicMock(id=-100123456789, title="Test Group"),
        message_id=10000,
        from_user=MagicMock(id=999, is_bot=True),
        text="挺不错的！",
        date=datetime(2026, 9, 18, 12, 0, 0),
        caption=None, photo=None, document=None, voice=None, sticker=None, video=None, forward_origin=None,
        reply_to_message=message,
    )

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent_msg])),
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

        mock_run_agent.assert_called_once()
        call_kwargs = mock_run_agent.call_args.kwargs
        assert call_kwargs["current_message_id"] == 9999
        assert call_kwargs["quoted_message_info"] == {
            "message_id": 8888,
            "speaker": "Charlie",
            "quote_text": "这家咖啡馆",
        }




@pytest.mark.asyncio
async def test_handle_inactive_group_prompt_replies_once_per_cooldown(fake_redis):
    bot = AsyncMock()
    message = MagicMock()
    message.chat.id = -100123456789
    message.message_id = 111

    with patch(
        "src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])
    ) as mock_send:
        # 第一次呼叫：回复友好提示
        await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
        assert mock_send.await_count == 1
        send_kwargs = mock_send.await_args.kwargs
        assert send_kwargs["chat_id"] == -100123456789
        assert send_kwargs["reply_to_message_id"] == 111
        assert "尚未激活" in send_kwargs["text"]
        # Chimey 加粗（走 safe_send_message 的 Markdown 管道：**x** -> <b>x</b>）
        assert "**Chimey（轻铃）**" in send_kwargs["text"]
        # 提示中带上群组 ID 与激活指令，方便超管直接复制启用
        assert "-100123456789" in send_kwargs["text"]
        assert "/activate -100123456789" in send_kwargs["text"]

        # 冷却期内再次呼叫：不再回复
        await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
        assert mock_send.await_count == 1


@pytest.mark.asyncio
async def test_handle_inactive_group_prompt_with_admin_contact(fake_redis):
    from src.services.global_config import global_config_store

    bot = AsyncMock()

    # 配置了管理员用户名（不带 @）：提示中自动补 @
    message = MagicMock()
    message.chat.id = -100123456789
    message.message_id = 111
    global_config_store.override_for_test(inactive_prompt_admin_username="myadmin")
    with patch(
        "src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])
    ) as mock_send:
        await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
    sent_text = mock_send.await_args.kwargs["text"]
    assert "BOT 管理员 @myadmin" in sent_text

    # 已带 @ 的不再重复加
    message2 = MagicMock()
    message2.chat.id = -100987654321
    message2.message_id = 222
    global_config_store.override_for_test(inactive_prompt_admin_username="@boss")
    with patch(
        "src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])
    ) as mock_send:
        await handle_inactive_group_prompt(message=message2, bot=bot, redis_client=fake_redis)
    sent_text = mock_send.await_args.kwargs["text"]
    assert "BOT 管理员 @boss" in sent_text and "@@boss" not in sent_text


@pytest.mark.asyncio
async def test_handle_inactive_group_prompt_concurrent_bots_only_reply_once(fake_redis):
    """多 Bot 并发进入未激活提示处理器时，仅抢到 SET NX 冷却锁的 Bot 回复一次。"""
    bot_a, bot_b = AsyncMock(), AsyncMock()
    message = MagicMock()
    message.chat.id = -100123456789
    message.message_id = 111

    async def slow_send(**kwargs):
        await asyncio.sleep(0.01)
        return []

    with patch("src.bot.handlers.chat.safe_send_message", side_effect=slow_send) as mock_send:
        await asyncio.gather(
            handle_inactive_group_prompt(message=message, bot=bot_a, redis_client=fake_redis),
            handle_inactive_group_prompt(message=message, bot=bot_b, redis_client=fake_redis),
        )
        assert mock_send.await_count == 1


@pytest.mark.asyncio
async def test_handle_inactive_group_prompt_releases_lock_on_send_error(fake_redis):
    """发送未激活提示抛出异常时释放冷却锁，确保下次调用仍能正常重试。"""
    bot = AsyncMock()
    message = MagicMock()
    message.chat.id = -100222333444
    message.message_id = 333

    with patch(
        "src.bot.handlers.chat.safe_send_message",
        side_effect=[RuntimeError("network error"), []],
    ) as mock_send:
        with pytest.raises(RuntimeError, match="network error"):
            await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
        assert await fake_redis.get(f"tg:chat:{message.chat.id}:inactive_prompt") is None

        await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
        assert mock_send.await_count == 2


@pytest.mark.asyncio
async def test_handle_agent_chat_empty_query_returns_usage(fake_redis):
    """空 @ / 空命令不再兜底“你好！”调 Agent，直接返回用法说明"""
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 1001
    message.text = "@test_bot"  # 清理 mention 后为空
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_run_agent = AsyncMock()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock()) as mock_send,
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=FakeSessionFactory(),
            chat_repo=AsyncMock(),
            redis_client=fake_redis,
        )

    # Agent 未被调用（省 token）
    mock_run_agent.assert_not_called()
    # 返回了用法说明
    mock_send.assert_called_once()
    text = mock_send.call_args.args[2]
    assert "用法" in text
    assert "/ask" in text


def _make_empty_query_message(msg_id=1001):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = msg_id
    message.text = "@test_bot"  # 清理 mention 后为空
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)
    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot
    return message


@pytest.mark.asyncio
async def test_handle_agent_chat_empty_query_cooldown(fake_redis):
    """空消息用法说明按群+用户 30s 冷却：冷却期内不再重复发送，且全程不消耗配额"""
    mock_run_agent = AsyncMock()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock()) as mock_send,
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=_make_empty_query_message(1001),
            session_factory=FakeSessionFactory(),
            chat_repo=AsyncMock(),
            redis_client=fake_redis,
        )
        await handle_agent_chat(
            message=_make_empty_query_message(1002),
            session_factory=FakeSessionFactory(),
            chat_repo=AsyncMock(),
            redis_client=fake_redis,
        )

    # 只发送一次用法说明
    assert mock_send.call_count == 1
    mock_run_agent.assert_not_called()
    # 未消耗任何配额：用户级窗口与 24h 窗口均无计数
    assert await fake_redis.zcard("tg:ratelimit:-100123456789:101") == 0
    assert await fake_redis.zcard("tg:ratelimit:daily:-100123456789") == 0


@pytest.mark.asyncio
async def test_handle_agent_chat_with_image(fake_redis):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 2001
    message.text = None
    message.caption = "@test_bot 提取图里的文字"
    message.photo = [MagicMock(file_id="img_123")]
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Bob", username="bob", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_session = AsyncMock()
    fake_factory = FakeSessionFactory(mock_session)
    mock_run_agent = AsyncMock(return_value="识别结果如下")
    mock_chat_repo = _make_chat_repo()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch(
            "src.bot.handlers.chat.extract_and_download_photo",
            new=AsyncMock(return_value="data:image/jpeg;base64,mockb64"),
        ),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=fake_factory,
            chat_repo=mock_chat_repo,
            redis_client=fake_redis,
        )

        mock_send.assert_called_once()
        mock_run_agent.assert_called_once_with(
            session_factory=fake_factory,
            chat_id=-100123456789,
            chat_title="Test Group",
            timezone_str="Asia/Shanghai",
            user_query="提取图里的文字",
            recent_context=[],
            llm_config=ANY,
            custom_system_prompt=None,
            sender_name="Bob",
            current_message_id=2001,
            quoted_message_info=None,
            bot_name="Test Bot",
            image_data_url="data:image/jpeg;base64,mockb64",
            chat_language="zh-CN",
        )


@pytest.mark.asyncio
async def test_handle_agent_chat_image_download_failure(fake_redis):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 2002
    message.text = None
    message.caption = None
    message.photo = [MagicMock(file_id="bad_img")]
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Bob", username="bob", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    mock_run_agent = AsyncMock(return_value="图片下载失败提示")

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat.extract_and_download_photo", new=AsyncMock(return_value=None)),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message,
            session_factory=FakeSessionFactory(),
            chat_repo=AsyncMock(),
            redis_client=fake_redis,
        )

        mock_run_agent.assert_not_called()
        mock_send.assert_called_once()
        assert "图片获取失败" in mock_send.call_args.kwargs["text"]



@pytest.mark.asyncio
async def test_handle_agent_chat_records_partial_usage_when_agent_raises(fake_redis):
    """S6 回归：agent.chat 带着 partial_usage_records 抛错时，走
    handle_agent_chat → _handle_agent_turn_exception 落账路径：已产生的
    部分用量仍须在独立写事务中落账（commit 1 次），异常继续上抛、不发回复。"""
    from src.services.billing import LLMCallUsage

    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = 1001
    message.text = "@test_bot 帮我总结一下"
    message.caption = None
    message.reply_to_message = None
    message.from_user = MagicMock(id=101, full_name="Alice", username="alice", is_bot=False)

    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot

    fake_factory = FakeSessionFactory()
    err = RuntimeError("round 2 timeout")
    err.partial_usage_records = [  # type: ignore[attr-defined]
        LLMCallUsage(
            provider_name="DeepSeek",
            model_key="deepseek-chat",
            prompt_tokens=200,
            cached_tokens=0,
            completion_tokens=40,
            credits_cost=0.5,
        )
    ]

    mock_chat_repo = _make_chat_repo()
    mock_llm_repo = AsyncMock()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock()) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(side_effect=err)),
    ):
        with pytest.raises(RuntimeError, match="round 2 timeout"):
            await handle_agent_chat(
                message=message,
                session_factory=fake_factory,
                chat_repo=mock_chat_repo,
                llm_repo=mock_llm_repo,
                redis_client=fake_redis,
            )

    # 部分用量已落账：独立写事务提交一次，场景为 agent_chat
    mock_llm_repo.record_usage.assert_awaited_once()
    record_kwargs = mock_llm_repo.record_usage.call_args.kwargs
    assert record_kwargs["scene"] == "agent_chat"
    assert record_kwargs["chat_id"] == -100123456789
    assert record_kwargs["provider_name"] == "DeepSeek"
    assert record_kwargs["model_key"] == "deepseek-chat"
    assert record_kwargs["prompt_tokens"] == 200
    assert record_kwargs["completion_tokens"] == 40
    assert record_kwargs["credits_cost"] == 0.5
    assert fake_factory.commit_count == 1
    # 生成失败不发任何回复
    mock_send.assert_not_called()
