import asyncio
from datetime import datetime
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet

from src.bot.handlers.chat import clean_query_text, handle_agent_chat, handle_inactive_group_prompt
from src.bot.utils.sender import split_message_text
from src.config import settings
from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
from src.services.billing import LLMCallUsage
from src.services.global_config import global_config_store
from src.services.llm_config import encrypt_api_key
from tests.conftest import FakeRedis, FakeSessionFactory


@pytest.fixture(autouse=True)
def _llm_enc_key(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _make_chat_repo(timezone: str = "Asia/Shanghai", system_prompt: str | None = None) -> AsyncMock:
    prov = LLMProvider(
        id=1, name="DeepSeek", api_base="https://api.deepseek.com/v1", api_key_enc=encrypt_api_key("sk-test")
    )
    mdl = LLMModel(
        id=1, provider_id=1, model_key="deepseek-chat", display_name="DeepSeek-V3",
        supports_vision=False, supports_reasoning=False,
    )
    mdl.provider = prov
    cfg_row = ChatLLMConfig(chat_id=0, main_model_id=1)
    cfg_row.main_model = mdl
    cfg_row.vision_model = None
    cfg_row.scorer_model = None

    repo = AsyncMock()
    repo.get_chat.return_value = MagicMock(timezone=timezone, system_prompt=system_prompt)
    repo.get_llm_config = AsyncMock(side_effect=lambda _s, cid: cfg_row if cid == 0 else None)
    return repo


def _make_user_msg(
    *,
    msg_id: int = 1001,
    text: str | None = "@test_bot 帮我总结一下",
    caption: str | None = None,
    photo=None,
    reply_to_message=None,
    quote=None,
    sender_name: str = "Alice",
    sender_id: int = 101,
):
    message = MagicMock()
    message.chat.type = "supergroup"
    message.chat.id = -100123456789
    message.chat.title = "Test Group"
    message.message_id = msg_id
    message.text = text
    message.caption = caption
    message.photo = photo
    message.reply_to_message = reply_to_message
    message.quote = quote
    message.from_user = MagicMock(id=sender_id, full_name=sender_name, username=sender_name.lower(), is_bot=False)
    bot = AsyncMock()
    bot.me.return_value = MagicMock(id=999, username="test_bot", full_name="Test Bot", is_bot=True)
    message.bot = bot
    return message


def _make_sent_msg(message_id: int, text: str, reply_to=None):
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


@pytest.mark.asyncio
async def test_handle_agent_chat_pushes_bot_reply_to_stream(fake_redis):
    message = _make_user_msg()
    fake_factory = FakeSessionFactory(AsyncMock())
    mock_run_agent = AsyncMock(return_value="这是我的回答内容。")
    mock_build_mem = AsyncMock(return_value=[])
    bot_sent_msg = _make_sent_msg(1002, "这是我的回答内容。", message)

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent_msg])) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", mock_build_mem),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message, session_factory=fake_factory, chat_repo=_make_chat_repo(), redis_client=fake_redis
        )

    mock_send.assert_called_once()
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
    wm_kwargs = mock_build_mem.call_args.kwargs
    assert wm_kwargs["chat_id"] == -100123456789 and wm_kwargs["current_message_id"] == 1001 and wm_kwargs["bot_id"] == 999
    assert wm_kwargs["session"] in fake_factory.read_sessions
    assert wm_kwargs["session"] not in fake_factory.write_sessions

    assert len(fake_redis.streams["tg:stream:messages"]) == 1
    _, stream_data = fake_redis.streams["tg:stream:messages"][0]
    assert stream_data["message_id"] == "1002"
    assert stream_data["reply_to_message_id"] == "1001"
    assert stream_data["is_bot"] == "1" and stream_data["is_self"] == "1"
    assert stream_data["text"] == "这是我的回答内容。"


@pytest.mark.asyncio
async def test_handle_agent_chat_chunk_alignment_and_footer_overflow(fake_redis):
    """验证长回复按 Markdown 原文分段入库（仅首条挂 reply）、配额尾段溢出不污染历史、尾随空格对齐不丢段。"""
    long_reply = "甲" * 3000 + "\n\n" + "乙" * 3000
    expected_long = split_message_text(long_reply)
    assert len(expected_long) == 2

    trailing_reply = "x" * 3880 + "\n\n" + "y" * 40 + " " * 80

    cases = [
        (
            "long_chunks",
            long_reply,
            [_make_sent_msg(1002, "渲染后文本一"), _make_sent_msg(1003, "渲染后文本二")],
            expected_long,
            ["1001", ""],
        ),
        (
            "footer_overflow",
            long_reply,
            [_make_sent_msg(1002, "第一段"), _make_sent_msg(1003, "第二段"), _make_sent_msg(1004, "⚡ 本次消耗 1.00 Credits")],
            expected_long,
            ["1001", ""],
        ),
        (
            "trailing_spaces",
            trailing_reply,
            [_make_sent_msg(1002, "渲染文本")],
            [trailing_reply.rstrip()],
            ["1001"],
        ),
    ]
    for label, reply_text, sent_messages, exp_texts, exp_replies in cases:
        case_redis = FakeRedis()
        with (
            patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=sent_messages)),
            patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
            patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
            patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(return_value=reply_text)),
        ):
            await handle_agent_chat(
                message=_make_user_msg(), session_factory=FakeSessionFactory(), chat_repo=_make_chat_repo(), redis_client=case_redis
            )
        records = case_redis.streams["tg:stream:messages"]
        assert [r[1]["text"] for r in records] == exp_texts, label
        assert [r[1]["reply_to_message_id"] for r in records] == exp_replies, label


def test_clean_query_text():
    bot_username = "chimey_bot"
    assert clean_query_text("/ask 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ask@chimey_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ASK 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("@chimey_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("/ask @chimey_bot 帮我总结一下", bot_username) == "帮我总结一下"
    assert clean_query_text("@chimey_bot 评价一下 @chimey_bot_2 的回答", bot_username) == "评价一下 @chimey_bot_2 的回答"
    assert clean_query_text("@chimey_bot 总结 https://medium.com/@chimey_bot/post", bot_username) == "总结 https://medium.com/@chimey_bot/post"
    assert clean_query_text("/ask", bot_username) == ""
    assert clean_query_text("/ask@chimey_bot", bot_username) == ""
    assert clean_query_text("/ask 帮我总结一下", None) == "帮我总结一下"
    assert clean_query_text("/ask", None) == ""
    assert clean_query_text("", bot_username) == ""


@pytest.mark.asyncio
async def test_handle_agent_chat_with_reply_and_quote(fake_redis):
    """回复消息并携带 quote 时，正确解析 quoted_message_info 并传给 agent_service。"""
    replied_msg = MagicMock(
        message_id=8888,
        from_user=MagicMock(id=50, full_name="Charlie", username="charlie", is_bot=False),
        text="推荐大家去试试这家咖啡馆",
    )
    message = _make_user_msg(
        msg_id=9999, text="@test_bot 这家好喝吗？", reply_to_message=replied_msg,
        quote=MagicMock(text="这家咖啡馆"), sender_name="Dave", sender_id=102,
    )
    mock_run_agent = AsyncMock(return_value="挺不错的！")
    bot_sent = _make_sent_msg(10000, "挺不错的！", message)

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[bot_sent])),
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=message, session_factory=FakeSessionFactory(), chat_repo=_make_chat_repo(), redis_client=fake_redis
        )

    call_kwargs = mock_run_agent.call_args.kwargs
    assert call_kwargs["current_message_id"] == 9999
    assert call_kwargs["quoted_message_info"] == {
        "message_id": 8888, "speaker": "Charlie", "quote_text": "这家咖啡馆"
    }


@pytest.mark.asyncio
async def test_handle_inactive_group_prompt_cooldown_and_admin_contact(fake_redis):
    """验证未激活提示的冷却去重、群 ID / 激活命令展示，以及管理员用户名 @ 规范化。"""
    bot = AsyncMock()
    message = MagicMock(chat=MagicMock(id=-100123456789), message_id=111)

    with patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])) as mock_send:
        await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
        await handle_inactive_group_prompt(message=message, bot=bot, redis_client=fake_redis)
    assert mock_send.await_count == 1
    send_kwargs = mock_send.await_args.kwargs
    assert send_kwargs["chat_id"] == -100123456789 and send_kwargs["reply_to_message_id"] == 111
    assert "尚未激活" in send_kwargs["text"]
    assert "**Chimey（轻铃）**" in send_kwargs["text"]
    assert "/activate -100123456789" in send_kwargs["text"]

    for chat_id, raw_admin, expected_contact in [
        (-100111, "myadmin", "BOT 管理员 @myadmin"),
        (-100222, "@boss", "BOT 管理员 @boss"),
    ]:
        global_config_store.override_for_test(inactive_prompt_admin_username=raw_admin)
        msg_c = MagicMock(chat=MagicMock(id=chat_id), message_id=222)
        with patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])) as mock_send:
            await handle_inactive_group_prompt(message=msg_c, bot=bot, redis_client=fake_redis)
        sent_text = mock_send.await_args.kwargs["text"]
        assert expected_contact in sent_text and "@@" not in sent_text


@pytest.mark.asyncio
async def test_handle_inactive_group_prompt_concurrency_and_error_lock_release(fake_redis):
    """多 Bot 并发进入时仅抢锁者发一次；发送抛异常时释放冷却锁以便下次重试。"""
    bot_a, bot_b = AsyncMock(), AsyncMock()
    msg1 = MagicMock(chat=MagicMock(id=-100123456789), message_id=111)

    async def slow_send(**kwargs):
        await asyncio.sleep(0)
        return []

    with patch("src.bot.handlers.chat.safe_send_message", side_effect=slow_send) as mock_send:
        await asyncio.gather(
            handle_inactive_group_prompt(message=msg1, bot=bot_a, redis_client=fake_redis),
            handle_inactive_group_prompt(message=msg1, bot=bot_b, redis_client=fake_redis),
        )
    assert mock_send.await_count == 1

    msg2 = MagicMock(chat=MagicMock(id=-100222333444), message_id=333)
    with patch(
        "src.bot.handlers.chat.safe_send_message", side_effect=[RuntimeError("network error"), []]
    ) as mock_send2:
        with pytest.raises(RuntimeError, match="network error"):
            await handle_inactive_group_prompt(message=msg2, bot=bot_a, redis_client=fake_redis)
        assert await fake_redis.get(f"tg:chat:{msg2.chat.id}:inactive_prompt") is None
        await handle_inactive_group_prompt(message=msg2, bot=bot_a, redis_client=fake_redis)
    assert mock_send2.await_count == 2


@pytest.mark.asyncio
async def test_handle_agent_chat_empty_query_usage_and_cooldown(fake_redis):
    """空 @ / 空命令直接返回用法说明、30s 冷却内不重复发且不消耗配额。"""
    mock_run_agent = AsyncMock()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock()) as mock_send,
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=_make_user_msg(msg_id=1001, text="@test_bot"),
            session_factory=FakeSessionFactory(), chat_repo=AsyncMock(), redis_client=fake_redis,
        )
        await handle_agent_chat(
            message=_make_user_msg(msg_id=1002, text="@test_bot"),
            session_factory=FakeSessionFactory(), chat_repo=AsyncMock(), redis_client=fake_redis,
        )

    assert mock_send.call_count == 1
    text = mock_send.call_args.args[2]
    assert "用法" in text and "/ask" in text
    mock_run_agent.assert_not_called()
    assert await fake_redis.zcard("tg:ratelimit:-100123456789:101") == 0
    assert await fake_redis.zcard("tg:ratelimit:daily:-100123456789") == 0


@pytest.mark.asyncio
async def test_handle_agent_chat_image_success_and_download_failure(fake_redis):
    """验证带图提问透传 base64 给 Agent，以及图片下载失败时拦截并给出提示。"""
    msg_ok = _make_user_msg(
        msg_id=2001, text=None, caption="@test_bot 提取图里的文字",
        photo=[MagicMock(file_id="img_123")], sender_name="Bob",
    )
    mock_run_agent = AsyncMock(return_value="识别结果如下")
    fake_factory = FakeSessionFactory(AsyncMock())
    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat.extract_and_download_photo", new=AsyncMock(return_value="data:image/jpeg;base64,mockb64")),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=msg_ok, session_factory=fake_factory, chat_repo=_make_chat_repo(), redis_client=fake_redis
        )
    mock_send.assert_called_once()
    assert mock_run_agent.call_args.kwargs["user_query"] == "提取图里的文字"
    assert mock_run_agent.call_args.kwargs["image_data_url"] == "data:image/jpeg;base64,mockb64"

    msg_fail = _make_user_msg(
        msg_id=2002, text=None, caption=None, photo=[MagicMock(file_id="bad_img")], sender_name="Bob",
    )
    mock_run_agent.reset_mock()
    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock(return_value=[])) as mock_send_fail,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat.extract_and_download_photo", new=AsyncMock(return_value=None)),
        patch("src.bot.handlers.chat.agent_service.chat", mock_run_agent),
    ):
        await handle_agent_chat(
            message=msg_fail, session_factory=FakeSessionFactory(), chat_repo=AsyncMock(), redis_client=FakeRedis()
        )
    mock_run_agent.assert_not_called()
    assert "图片获取失败" in mock_send_fail.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_handle_agent_chat_records_partial_usage_when_agent_raises(fake_redis):
    """S6 回归：agent.chat 带着 partial_usage_records 抛错时仍独立落账，异常上抛且不发回复。"""
    fake_factory = FakeSessionFactory()
    err = RuntimeError("round 2 timeout")
    err.partial_usage_records = [  # type: ignore[attr-defined]
        LLMCallUsage(
            provider_name="DeepSeek", model_key="deepseek-chat",
            prompt_tokens=200, cached_tokens=0, completion_tokens=40, credits_cost=0.5,
        )
    ]
    mock_llm_repo = AsyncMock()

    with (
        patch("src.bot.handlers.chat.safe_send_message", new=AsyncMock()) as mock_send,
        patch("src.bot.handlers.chat._keep_typing_alive", new=AsyncMock()),
        patch("src.bot.handlers.chat_helpers.memory_service.build_working_memory", new=AsyncMock(return_value=[])),
        patch("src.bot.handlers.chat.agent_service.chat", new=AsyncMock(side_effect=err)),
    ):
        with pytest.raises(RuntimeError, match="round 2 timeout"):
            await handle_agent_chat(
                message=_make_user_msg(),
                session_factory=fake_factory,
                chat_repo=_make_chat_repo(),
                llm_repo=mock_llm_repo,
                redis_client=fake_redis,
            )

    mock_llm_repo.record_usage.assert_awaited_once()
    record_kwargs = mock_llm_repo.record_usage.call_args.kwargs
    assert record_kwargs["scene"] == "agent_chat"
    assert record_kwargs["chat_id"] == -100123456789
    assert record_kwargs["prompt_tokens"] == 200 and record_kwargs["completion_tokens"] == 40
    assert record_kwargs["credits_cost"] == 0.5
    assert fake_factory.commit_count == 1
    mock_send.assert_not_called()
