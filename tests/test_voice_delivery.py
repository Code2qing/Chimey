"""Telegram 语音+文本单气泡发送、降级逻辑与三入口 TTS 集成测试。"""

import logging
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendVoice

from src.bot.handlers.admin.proxy import _send_proxy_success_reply
from src.bot.handlers.chat import _send_and_stream_reply
from src.bot.handlers.chat_helpers import ChatAgentContext
from src.bot.utils.voice_delivery import (
    TELEGRAM_CAPTION_MAX_LENGTH,
    PreparedTTSDelivery,
    deliver_voice_or_text,
    prepare_and_synthesize_tts,
    safe_send_voice_with_text,
)
from src.services.agent import agent_service
from src.services.agent_types import AgentChatResponse
from src.services.billing import LLMCallUsage
from src.services.llm_types import ResolvedLLMConfig
from src.services.tts.types import ResolvedTTSConfig, TTSAudioResult, TTSProviderError
from src.workers.proactive_prompts import PreparedChatConfig, ProactiveTaskMeta
from src.workers.proactive_worker import ProactiveWorker
from tests.conftest import FakeSessionFactory


def _make_tts_cfg() -> ResolvedTTSConfig:
    return ResolvedTTSConfig(
        provider_name="Fish Audio",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key="sk-fish",
        extra_headers={},
        voice_db_id=1,
        voice_display_name="温柔女声",
        voice_source="global",
        model_key="fish-audio/s3-pro",
        voice_id="v1",
        emotion_syntax="fish_s3",
        speed=1.0,
        response_format="opus",
        price_per_m_bytes=1000.0,
        auto_max_chars=80,
        explicit_max_chars=300,
    )


@pytest.mark.asyncio
async def test_safe_send_voice_with_text_single_bubble_and_split_over_1024():
    bot = AsyncMock()
    voice_msg = MagicMock(message_id=2001)
    bot.send_voice.return_value = voice_msg

    all_msgs, text_msgs = await safe_send_voice_with_text(
        bot=bot,
        chat_id=-1001,
        audio_bytes=b"ogg",
        file_ext="ogg",
        display_text="**晚安**，早点睡哦！",
        reply_to_message_id=100,
    )
    assert all_msgs == [voice_msg]
    assert text_msgs == [voice_msg]
    assert bot.send_voice.await_count == 1
    assert "<b>晚安</b>" in bot.send_voice.call_args.kwargs["caption"]

    # 超过 1024 字符 -> 自动拆分为纯语音 + 紧随文本消息，仅文本消息进入 text_msgs
    bot.reset_mock()
    pure_voice = MagicMock(message_id=2002)
    text_msg = MagicMock(message_id=2003)
    bot.send_voice.return_value = pure_voice
    long_text = "字" * (TELEGRAM_CAPTION_MAX_LENGTH + 50)
    with patch(
        "src.bot.utils.voice_delivery.safe_send_message",
        new=AsyncMock(return_value=[text_msg]),
    ) as mock_send_text:
        all_msgs2, text_msgs2 = await safe_send_voice_with_text(
            bot=bot,
            chat_id=-1001,
            audio_bytes=b"ogg",
            file_ext="ogg",
            display_text=long_text,
            reply_to_message_id=100,
        )
    assert all_msgs2 == [pure_voice, text_msg]
    assert text_msgs2 == [text_msg]
    assert "caption" not in bot.send_voice.call_args.kwargs
    mock_send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_safe_send_voice_with_text_downgrades_html_error():
    bot = AsyncMock()
    voice_msg = MagicMock(message_id=2010)
    bad_req = TelegramBadRequest(method=SendVoice(chat_id=-1001, voice="x"), message="can't parse entities")
    bot.send_voice.side_effect = [bad_req, voice_msg]

    all_msgs, text_msgs = await safe_send_voice_with_text(
        bot=bot,
        chat_id=-1001,
        audio_bytes=b"ogg",
        file_ext="ogg",
        display_text="测试文本",
        reply_to_message_id=100,
    )
    assert all_msgs == [voice_msg]
    assert text_msgs == [voice_msg]
    assert bot.send_voice.await_count == 2
    assert bot.send_voice.call_args_list[1].kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_prepare_and_synthesize_tts_failure_degradation():
    bot = AsyncMock()
    cfg = _make_tts_cfg()

    with (
        patch("src.bot.utils.voice_delivery.tts_service.synthesize", new=AsyncMock(side_effect=TTSProviderError("502"))),
        patch("src.bot.utils.voice_delivery.keep_chat_action_alive", new=AsyncMock()),
    ):
        res_explicit = await prepare_and_synthesize_tts(
            bot, -1001, '早安\n<tts mode="explicit">[happy] 早安</tts>', cfg
        )
        res_auto = await prepare_and_synthesize_tts(
            bot, -1001, '早安\n<tts mode="auto">[happy] 早安</tts>', cfg
        )

    assert res_explicit.clean_text == "早安"
    assert res_explicit.audio is None
    assert res_explicit.notice is not None and "暂时失败" in res_explicit.notice
    assert res_auto.clean_text == "早安"
    assert res_auto.audio is None
    assert res_auto.notice is None


@pytest.mark.asyncio
async def test_chat_send_and_stream_reply_integrates_tts_billing_and_clean_stream(fake_redis):
    bot = AsyncMock()
    voice_msg = MagicMock()
    voice_msg.chat.id = -100999
    voice_msg.chat.title = "Voice Group"
    voice_msg.message_id = 3001
    voice_msg.from_user = MagicMock(id=999, full_name="Bot", username="bot", is_bot=True)
    voice_msg.text = None
    voice_msg.caption = "晚安呀"
    voice_msg.photo = None
    voice_msg.document = None
    voice_msg.voice = MagicMock(file_id="f1", duration=2)
    voice_msg.sticker = None
    voice_msg.video = None
    voice_msg.forward_origin = None
    voice_msg.reply_to_message = None
    voice_msg.date = datetime(2026, 12, 5, 20, 0, 0)
    bot.send_voice.return_value = voice_msg

    user_msg = MagicMock()
    user_msg.chat.id = -100999
    user_msg.chat.username = None
    user_msg.message_id = 100
    user_msg.from_user = MagicMock(id=42)

    llm_usage = LLMCallUsage("DeepSeek", "deepseek-chat", 100, 0, 50, credits_cost=1.0, scene="agent_chat")
    reply_obj = AgentChatResponse(
        '晚安呀，好梦！\n<tts mode="auto">[gentle, warm tone] 晚安呀，好梦！</tts>',
        total_credits=1.0,
        prompt_tokens=100,
        completion_tokens=50,
        usage_records=[llm_usage],
    )
    tts_usage = LLMCallUsage("Fish Audio", "fish-audio/s3-pro", 0, 0, 0, credits_cost=0.25, scene="tts")
    audio_res = TTSAudioResult(b"OggS-test", "audio/ogg", "ogg", 250, 0.3)

    ctx = ChatAgentContext(
        timezone_str="Asia/Shanghai",
        custom_system_prompt=None,
        daily_limit=100.0,
        llm_cfg=ResolvedLLMConfig(model="deepseek-chat", api_key="k", api_base="https://api.example.com/v1"),
        recent_context=[],
        tts_cfg=_make_tts_cfg(),
    )
    mock_l_repo = AsyncMock()
    mock_l_repo.get_daily_quota_used.return_value = 1.25
    sf = FakeSessionFactory(AsyncMock())

    with (
        patch("src.bot.utils.voice_delivery.tts_service.synthesize", new=AsyncMock(return_value=(audio_res, tts_usage))),
        patch("src.bot.utils.voice_delivery.keep_chat_action_alive", new=AsyncMock()),
    ):
        await _send_and_stream_reply(bot, user_msg, sf, mock_l_repo, fake_redis, ctx, reply_obj)

    # 1. 发送了单气泡语音+文本，且正文无 <tts> 泄漏、积分包含 LLM(1.0)+TTS(0.25)=1.25
    assert bot.send_voice.await_count == 1
    caption = bot.send_voice.call_args.kwargs["caption"]
    assert "晚安呀，好梦！" in caption
    assert "<tts" not in caption
    assert "1.25" in caption
    # 2. 两笔流水（agent_chat + tts）均已落账
    assert mock_l_repo.record_usage.await_count == 2
    scenes = [call.kwargs["scene"] for call in mock_l_repo.record_usage.call_args_list]
    assert scenes == ["agent_chat", "tts"]
    # 3. 推入 Redis Stream 的文本为干净原文（无 <tts> 块）
    entries = fake_redis.streams.get("tg:stream:messages", [])
    assert len(entries) == 1
    assert entries[0][1]["text"] == "晚安呀，好梦！"


@pytest.mark.asyncio
async def test_proactive_and_proxy_entries_deliver_voice_bubble(fake_redis):
    bot = AsyncMock()
    bot.id = 999
    voice_msg = MagicMock()
    voice_msg.chat.id = -100777
    voice_msg.chat.title = "Proactive Group"
    voice_msg.message_id = 4001
    voice_msg.from_user = MagicMock(id=999, full_name="Bot", username="bot", is_bot=True)
    voice_msg.text = None
    voice_msg.caption = "笑死"
    voice_msg.photo = None
    voice_msg.document = None
    voice_msg.voice = MagicMock(file_id="f2", duration=1)
    voice_msg.sticker = None
    voice_msg.video = None
    voice_msg.forward_origin = None
    voice_msg.reply_to_message = None
    voice_msg.date = datetime(2026, 12, 5, 20, 5, 0)
    bot.send_voice.return_value = voice_msg

    tts_cfg = _make_tts_cfg()
    audio_res = TTSAudioResult(b"OggS-pro", "audio/ogg", "ogg", 30, 0.2)
    tts_usage = LLMCallUsage("Fish Audio", "fish-audio/s3-pro", 0, 0, 0, credits_cost=0.05, scene="proactive_tts")

    mock_l_repo = AsyncMock()
    sf = FakeSessionFactory(AsyncMock())
    worker = ProactiveWorker(bot=bot, session_factory=sf, redis_client=fake_redis, llm_repo=mock_l_repo)
    parsed = ProactiveTaskMeta(
        chat_id=-100777,
        message_id=50,
        user_id=7,
        speaker="Bob",
        text="哈哈哈",
        track="banter",
        sub_type="hot",
        reply_to_parent_id=None,
        trigger_dt=datetime(2026, 12, 5, 20, 4, 0),
    )
    cfg = PreparedChatConfig(
        chat_title="Proactive Group",
        timezone_str="Asia/Shanghai",
        custom_system_prompt=None,
        cooldown_sec=300,
        min_msg_gap=10,
        max_daily_banter=5,
        chat_bot_id=999,
    )

    with (
        patch("src.bot.utils.voice_delivery.tts_service.synthesize", new=AsyncMock(return_value=(audio_res, tts_usage))),
        patch("src.bot.utils.voice_delivery.keep_chat_action_alive", new=AsyncMock()),
    ):
        ok = await worker._deliver_proactive_reply(
            bot, parsed, cfg, '笑死我了！<tts mode="auto">[laughing] 笑死我了！</tts>', "BANTER", 50, tts_cfg=tts_cfg
        )
    assert ok is True
    assert bot.send_voice.await_count == 1
    assert "<tts" not in bot.send_voice.call_args.kwargs["caption"]
    assert mock_l_repo.record_usage.await_count == 1

    # 超管代理对话入口验证
    bot.reset_mock()
    bot.send_voice.return_value = voice_msg
    proxy_msg = MagicMock()
    proxy_msg.chat.id = 88888
    proxy_msg.message_id = 77
    proxy_usage = LLMCallUsage("Fish Audio", "fish-audio/s3-pro", 0, 0, 0, credits_cost=0.05, scene="admin_proxy_tts")
    with (
        patch("src.bot.utils.voice_delivery.tts_service.synthesize", new=AsyncMock(return_value=(audio_res, proxy_usage))),
        patch("src.bot.utils.voice_delivery.keep_chat_action_alive", new=AsyncMock()),
    ):
        await _send_proxy_success_reply(
            sf, -100777, 88888, proxy_msg, bot, '测试回复<tts mode="explicit">[happy] 测试回复</tts>', mock_l_repo, tts_cfg=tts_cfg
        )
    assert bot.send_voice.await_count == 1
    assert bot.send_voice.call_args.kwargs["chat_id"] == 88888
    # 验证代理对话 TTS 用量 scene 正确落账为 admin_proxy_tts 而非被覆写为 admin_proxy
    proxy_call_scenes = [c.kwargs["scene"] for c in mock_l_repo.record_usage.call_args_list]
    assert "admin_proxy_tts" in proxy_call_scenes


@pytest.mark.asyncio
async def test_voice_delivery_edge_cases_record_action_error_utf16_and_empty_guard():
    # 1. record_voice 保活协程抛异常不应逃逸破坏主回复
    bot = AsyncMock()
    bot.send_chat_action.side_effect = RuntimeError("telegram flood")
    cfg = _make_tts_cfg()
    audio_res = TTSAudioResult(b"OggS", "audio/ogg", "ogg", 10, 0.1)
    usage = LLMCallUsage("Fish Audio", "fish-audio/s3-pro", 0, 0, 0, 0.0, "tts")
    with patch("src.bot.utils.voice_delivery.tts_service.synthesize", new=AsyncMock(return_value=(audio_res, usage))):
        delivery = await prepare_and_synthesize_tts(bot, -1001, '早安<tts mode="auto">早安</tts>', cfg)
    assert delivery.audio is not None

    # 2. 4 字节 Emoji 超过 1024 UTF-16 码元（600 个 emoji = 1200 UTF-16 units）自动拆分
    bot.reset_mock()
    pure_voice = MagicMock(message_id=5001)
    text_msg = MagicMock(message_id=5002)
    bot.send_voice.return_value = pure_voice
    emoji_text = "😀" * 600
    with patch("src.bot.utils.voice_delivery.safe_send_message", new=AsyncMock(return_value=[text_msg])) as mock_txt:
        all_m, text_m = await safe_send_voice_with_text(bot, -1001, b"ogg", "ogg", emoji_text)
    assert all_m == [pure_voice, text_msg]
    assert text_m == [text_msg]
    mock_txt.assert_awaited_once()

    # 3. MEDIA_CAPTION_TOO_LONG 触发拆分
    bot.reset_mock()
    err_cap = TelegramBadRequest(method=SendVoice(chat_id=-1001, voice="x"), message="Bad Request: MEDIA_CAPTION_TOO_LONG")
    bot.send_voice.side_effect = [err_cap, pure_voice]
    with patch("src.bot.utils.voice_delivery.safe_send_message", new=AsyncMock(return_value=[text_msg])) as mock_txt2:
        all_m2, text_m2 = await safe_send_voice_with_text(bot, -1001, b"ogg", "ogg", "正常短文")
    assert all_m2 == [pure_voice, text_msg]
    assert text_m2 == [text_msg]
    mock_txt2.assert_awaited_once()

    # 4. deliver_voice_or_text 遇到空文本安全跳过、遇到 send_voice 异常降级纯文本
    fallback = AsyncMock(return_value=[text_msg])
    assert await deliver_voice_or_text(bot, -1001, "   ", PreparedTTSDelivery(clean_text=""), fallback_sender=fallback) == []
    fallback.assert_not_awaited()

    bot.send_voice.side_effect = RuntimeError("voice forbidden")
    res_fb = await deliver_voice_or_text(
        bot, -1001, "降级正文", PreparedTTSDelivery(clean_text="降级正文", audio=audio_res), fallback_sender=fallback
    )
    assert res_fb == [text_msg]
    fallback.assert_awaited_once()

    # 5. AgentService 仅在传入 tts_config 时注入语音系统提示词
    llm_cfg = ResolvedLLMConfig(model="deepseek-chat", api_key="k", api_base="https://api.example.com/v1")
    msgs_off, _ = await agent_service._build_initial_messages(
        -1001, "群", "Asia/Shanghai", "hi", [], llm_cfg, None, "Alice", 1, None, "Bot", None, tts_config=None
    )
    msgs_on, _ = await agent_service._build_initial_messages(
        -1001, "群", "Asia/Shanghai", "hi", [], llm_cfg, None, "Alice", 1, None, "Bot", None, tts_config=cfg
    )
    assert "<tts" not in msgs_off[0]["content"]
    assert "<tts" in msgs_on[0]["content"]


@pytest.mark.asyncio
async def test_prepare_and_synthesize_tts_logs_skip_reason_when_over_limit(caplog):
    bot = AsyncMock()
    cfg = _make_tts_cfg()  # auto_max_chars=80, explicit_max_chars=300
    long_auto = "哈" * 95
    with caplog.at_level(logging.INFO, logger="memoflow.voice_delivery"):
        res = await prepare_and_synthesize_tts(
            bot,
            -1001,
            f'正文\n<tts mode="auto">[happy] {long_auto}</tts>',
            cfg,
        )
    assert res.audio is None
    assert res.clean_text == "正文"
    assert any(
        "[TTS Skipped]" in rec.message
        and "auto_over_limit" in rec.message
        and "SpokenChars: 95 (auto<=80, explicit<=300)" in rec.message
        for rec in caplog.records
    )
