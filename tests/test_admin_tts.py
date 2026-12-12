"""超管私聊控制台 TTS 面板（供应商/音色 CRUD、试听测试、按群配置与人设音色绑定）单元测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendVoice
from cryptography.fernet import Fernet
from sqlalchemy.exc import IntegrityError

from src.bot.handlers.admin.global_config_keyboards import _build_gcfg_root_keyboard
from src.bot.handlers.admin.keyboards import _build_chat_menu_keyboard, _build_root_keyboard
from src.bot.handlers.admin.persona_keyboards import (
    _build_preset_detail_keyboard,
    _render_preset_detail_text,
)
from src.bot.handlers.admin.tts_chat import cb_chat_tts_toggle, cb_persona_set_tts
from src.bot.handlers.admin.tts_hub import (
    cb_tts_global_voice_picker,
    cb_tts_hub,
    cb_tts_provider_del_confirm,
    cb_tts_toggle_global,
    cb_tts_voice_cycle_format,
    cb_tts_voice_del_confirm,
    cb_tts_voice_preview,
    cb_tts_voice_toggle_syntax,
)
from src.bot.handlers.admin.tts_inputs import handle_tts_text_input
from src.bot.handlers.admin.tts_keyboards import (
    TTS_VOICES_PAGE_SIZE,
    _build_tts_voice_picker_keyboard,
)
from src.config import settings
from src.db.tts_models import ChatTTSConfig, TTSProvider, TTSVoice
from src.services.llm_config import encrypt_api_key
from src.services.tts.types import TTSAudioResult
from tests.conftest import FakeSessionFactory


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _make_callback(data: str) -> MagicMock:
    cb = MagicMock()
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat.id = 90001
    cb.message.edit_text = AsyncMock()
    return cb


def test_root_chat_and_persona_keyboards_expose_tts_entries():
    root_cbs = [b.callback_data for row in _build_root_keyboard().inline_keyboard for b in row]
    assert "adm:ttshub" not in root_cbs
    assert "adm:gcfg" in root_cbs
    gcfg_cbs = [b.callback_data for row in _build_gcfg_root_keyboard().inline_keyboard for b in row]
    assert "adm:ttshub" in gcfg_cbs

    fake_chat = SimpleNamespace(
        chat_id=-1001,
        is_active=True,
        proactive_enabled=False,
        proactive_mode="all",
        system_prompt=None,
        persona_preset=None,
    )
    chat_cbs = [
        b.callback_data
        for row in _build_chat_menu_keyboard(fake_chat, tts_enabled=True).inline_keyboard
        for b in row
    ]
    assert "adm:ttsmenu:-1001" in chat_cbs

    preset = SimpleNamespace(
        id=7,
        name="猫娘",
        description="可爱",
        prompt="喵",
        tts_voice=SimpleNamespace(display_name="甜美 S3"),
    )
    detail_text = _render_preset_detail_text(preset, bound_count=2)
    assert "甜美 S3" in detail_text
    preset_cbs = [b.callback_data for row in _build_preset_detail_keyboard(7).inline_keyboard for b in row]
    assert "adm:persona:tts:7" in preset_cbs


@pytest.mark.asyncio
async def test_tts_hub_toggle_preview_and_syntax_format_cycles():
    prov = TTSProvider(
        id=1,
        name="Fish Audio",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key_enc=encrypt_api_key("fish-k"),
        extra_headers={},
    )
    voice = TTSVoice(
        id=10,
        provider_id=1,
        display_name="温柔女声",
        model_key="fish-audio/s3-pro",
        voice_id="ref-1",
        emotion_syntax="fish_s3",
        speed=1.0,
        response_format="opus",
        price_per_m_bytes=0.0,
    )
    voice.provider = prov
    prov.voices = [voice]
    global_cfg = ChatTTSConfig(chat_id=0, enabled=False, voice_id=10)
    global_cfg.voice = voice

    repo = AsyncMock()
    repo.get_chat_config.return_value = global_cfg
    repo.list_providers.return_value = [prov]
    repo.get_voice.return_value = voice
    sf = FakeSessionFactory(AsyncMock())
    state = AsyncMock()

    # 打开总览
    cb = _make_callback("adm:ttshub")
    await cb_tts_hub(cb, state, sf, tts_repository=repo)
    assert "语音与 TTS 管理中心" in cb.message.edit_text.call_args.args[0]

    # 切换全局开关
    cb_toggle = _make_callback("adm:ttstoggle_global")
    await cb_tts_toggle_global(cb_toggle, sf, tts_repository=repo)
    repo.upsert_chat_config.assert_awaited_with(sf.write_sessions[0], 0, enabled=True)

    # 切换情绪语法 fish_s3 -> none
    cb_syn = _make_callback("adm:ttsvoicesyntax:10")
    await cb_tts_voice_toggle_syntax(cb_syn, sf, tts_repository=repo)
    repo.update_voice.assert_any_await(sf.write_sessions[1], 10, emotion_syntax="none")

    # 切换音频格式 opus -> mp3
    cb_fmt = _make_callback("adm:ttsvoicefmt:10")
    await cb_tts_voice_cycle_format(cb_fmt, sf, tts_repository=repo)
    repo.update_voice.assert_any_await(sf.write_sessions[2], 10, response_format="mp3")

    # 试听测试发送真实 voice 气泡
    cb_test = _make_callback("adm:ttsvoicetest:10")
    fake_audio = TTSAudioResult(b"OggS-preview", "audio/ogg", "ogg", 30, 0.25)
    with patch("src.bot.handlers.admin.tts_voices.tts_service.synthesize_preview", new=AsyncMock(return_value=fake_audio)):
        await cb_tts_voice_preview(cb_test, sf, tts_repository=repo)
    assert cb_test.bot.send_voice.await_count == 1


@pytest.mark.asyncio
async def test_tts_inputs_add_provider_deletes_secret_message_and_saves():
    prov = TTSProvider(
        id=5,
        name="Fish Audio",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key_enc=encrypt_api_key("fish-secret"),
        extra_headers={},
    )
    prov.voices = []

    repo = AsyncMock()
    repo.create_provider.return_value = prov
    repo.get_provider.return_value = prov
    sf = FakeSessionFactory(AsyncMock())

    state = AsyncMock()
    state.get_data.return_value = {"tts_action": "add_provider"}
    msg = MagicMock()
    msg.chat.id = 90001
    msg.text = "Fish Audio\nhttps://api.fish.audio/compat/v1\nfish-secret-key"
    msg.delete = AsyncMock()
    msg.bot = AsyncMock()

    await handle_tts_text_input(msg, state, sf, tts_repository=repo, chat_repo=AsyncMock())
    msg.delete.assert_awaited_once()
    repo.create_provider.assert_awaited_once()
    state.clear.assert_awaited_once()
    assert msg.bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_chat_tts_toggle_and_persona_voice_binding():
    sf = FakeSessionFactory(AsyncMock())
    chat = SimpleNamespace(chat_id=-1001, title="测试群", persona_preset=None)
    c_repo = AsyncMock()
    c_repo.get_chat.return_value = chat
    t_repo = AsyncMock()
    t_repo.get_chat_config.return_value = None
    t_repo.get_effective_configs.return_value = (None, ChatTTSConfig(chat_id=-1001, enabled=True))
    t_repo.get_voice.return_value = SimpleNamespace(id=10, display_name="甜美")

    cb = _make_callback("adm:ttstoggle:-1001")
    await cb_chat_tts_toggle(cb, sf, chat_repo=c_repo, tts_repository=t_repo)
    t_repo.upsert_chat_config.assert_awaited_once_with(sf.write_sessions[0], -1001, enabled=True)

    preset = SimpleNamespace(
        id=3, name="猫娘", description="", prompt="喵", tts_voice_id=10, tts_voice=SimpleNamespace(display_name="甜美")
    )
    p_repo = AsyncMock()
    p_repo.update_preset.return_value = preset
    p_repo.get_preset.return_value = preset
    p_repo.count_bound_chats.return_value = 1

    cb_p = _make_callback("adm:persona:settts:3:10")
    await cb_persona_set_tts(cb_p, sf, persona_repo=p_repo, tts_repository=t_repo)
    p_repo.update_preset.assert_awaited_once_with(sf.write_sessions[1], 3, tts_voice_id=10)


@pytest.mark.asyncio
async def test_tts_delete_confirm_preview_error_pagination_and_integrity_error():
    state = AsyncMock()
    # 1. 删除供应商 / 音色二次确认不再触发 TypeError 且清理 FSM
    cb_pdel = _make_callback("adm:ttsprovdel:1")
    await cb_tts_provider_del_confirm(cb_pdel, state=state)
    kb_p = cb_pdel.message.edit_text.call_args.kwargs["reply_markup"]
    assert kb_p.inline_keyboard[0][0].callback_data == "adm:ttsprovdelok:1"
    assert state.clear.await_count == 1

    cb_vdel = _make_callback("adm:ttsvoicedel:10")
    await cb_tts_voice_del_confirm(cb_vdel, state=state)
    kb_v = cb_vdel.message.edit_text.call_args.kwargs["reply_markup"]
    assert kb_v.inline_keyboard[0][0].callback_data == "adm:ttsvoicedelok:10"
    assert state.clear.await_count == 2

    # 2. 试听发送触发 TelegramBadRequest 时捕获并友好反馈，不崩溃
    voice = SimpleNamespace(id=10, display_name="测试音色", model_key="fish-audio/s3-pro")
    repo = AsyncMock()
    repo.get_voice.return_value = voice
    sf = FakeSessionFactory(AsyncMock())
    cb_test = _make_callback("adm:ttsvoicetest:10")
    cb_test.bot.send_voice.side_effect = TelegramBadRequest(
        method=SendVoice(chat_id=90001, voice="x"), message="Bad Request: VOICE_MESSAGES_FORBIDDEN"
    )
    fake_audio = TTSAudioResult(b"OggS", "audio/ogg", "ogg", 20, 0.2)
    with patch("src.bot.handlers.admin.tts_voices.tts_service.synthesize_preview", new=AsyncMock(return_value=fake_audio)):
        await cb_tts_voice_preview(cb_test, sf, state=state, tts_repository=repo)
    assert cb_test.bot.send_message.await_count == 1
    assert "试听失败" in cb_test.bot.send_message.call_args.kwargs["text"]

    # 3. 音色选择器分页渲染（超过每页 8 条时展示分页按钮）
    voices = [
        SimpleNamespace(id=i, display_name=f"音色{i}", provider=SimpleNamespace(name="Fish"))
        for i in range(1, TTS_VOICES_PAGE_SIZE + 3)
    ]
    kb_page = _build_tts_voice_picker_keyboard(
        voices, "adm:ttsglobal_setv", 1, "adm:ttsglobal_clearv", "adm:ttshub", page=0, page_prefix="adm:ttsglobal_voice"
    )
    all_cbs = [b.callback_data for row in kb_page.inline_keyboard for b in row]
    assert "adm:ttsglobal_voice:1" in all_cbs

    repo.get_chat_config.return_value = None
    repo.list_voices.return_value = voices
    cb_pick = _make_callback("adm:ttsglobal_voice:1")
    await cb_tts_global_voice_picker(cb_pick, sf, state=state, tts_repository=repo)
    assert cb_pick.message.edit_text.await_count == 1

    # 4. _handle_add_voice 并发删父供应商捕获 IntegrityError 并清空 FSM
    repo.create_voice.side_effect = IntegrityError("stmt", {}, Exception("fk"))
    state_add = AsyncMock()
    state_add.get_data.return_value = {"tts_action": "add_voice", "entity_id": 99}
    msg = MagicMock()
    msg.chat.id = 90001
    msg.text = "新音色\nfish-audio/s3-pro\nref-1"
    msg.bot = AsyncMock()
    await handle_tts_text_input(msg, state_add, sf, tts_repository=repo, chat_repo=AsyncMock())
    state_add.clear.assert_awaited_once()
    assert "不存在或已被删除" in msg.bot.send_message.call_args.kwargs["text"]
