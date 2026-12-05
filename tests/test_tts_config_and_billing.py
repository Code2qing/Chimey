"""TTS 三级配置解析（群覆盖 > 人设默认 > 全局默认）、双开关守卫与 Credits 计费单元测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet

from src.config import settings
from src.db.tts_models import ChatTTSConfig, TTSProvider, TTSVoice
from src.services.billing import calculate_tts_credits
from src.services.llm_config import encrypt_api_key
from src.services.tts.config import (
    parse_extra_headers_json,
    resolve_chat_tts_config,
    validate_api_base,
    validate_price_per_m_bytes,
    validate_voice_speed,
)
from src.services.tts.service import tts_service
from src.services.tts.types import TTSAudioResult, TTSValidationError


@pytest.fixture(autouse=True)
def _enc_key(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONFIG_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _make_voice(vid: int, name: str, price: float = 0.0) -> TTSVoice:
    prov = TTSProvider(
        id=1,
        name="Fish Audio",
        protocol="openai_compat",
        api_base="https://api.fish.audio/compat/v1",
        api_key_enc=encrypt_api_key("fish-secret"),
        extra_headers={"X-Fish-Latency": "normal"},
    )
    voice = TTSVoice(
        id=vid,
        provider_id=1,
        display_name=name,
        model_key="fish-audio/s3-pro",
        voice_id=f"ref-{vid}",
        emotion_syntax="fish_s3",
        speed=1.0,
        response_format="opus",
        price_per_m_bytes=price,
    )
    voice.provider = prov
    return voice


@pytest.mark.asyncio
async def test_resolve_chat_tts_config_three_level_priority_and_switches():
    v_global = _make_voice(1, "全局音色")
    v_persona = _make_voice(2, "猫娘音色")
    v_group = _make_voice(3, "群专属音色")

    global_cfg = ChatTTSConfig(chat_id=0, enabled=True, voice_id=1, auto_max_chars=90, explicit_max_chars=350)
    global_cfg.voice = v_global

    chat_cfg_inherit = ChatTTSConfig(chat_id=-1001, enabled=True, voice_id=None, auto_max_chars=None, explicit_max_chars=None)
    chat_cfg_inherit.voice = None

    repo = AsyncMock()
    # 1. 全局关闭 -> 返回 None
    global_off = ChatTTSConfig(chat_id=0, enabled=False, voice_id=1)
    global_off.voice = v_global
    repo.get_effective_configs.return_value = (global_off, chat_cfg_inherit)
    assert await resolve_chat_tts_config(AsyncMock(), -1001, tts_repository=repo) is None

    # 2. 群关闭 -> 返回 None
    chat_off = ChatTTSConfig(chat_id=-1001, enabled=False)
    repo.get_effective_configs.return_value = (global_cfg, chat_off)
    assert await resolve_chat_tts_config(AsyncMock(), -1001, tts_repository=repo) is None

    # 3. 均开启 + 无群覆盖/无人设音色 -> 回退全局音色与全局阈值
    repo.get_effective_configs.return_value = (global_cfg, chat_cfg_inherit)
    resolved_global = await resolve_chat_tts_config(AsyncMock(), -1001, chat_record=None, tts_repository=repo)
    assert resolved_global is not None
    assert resolved_global.voice_db_id == 1
    assert resolved_global.voice_source == "global"
    assert resolved_global.auto_max_chars == 90
    assert resolved_global.explicit_max_chars == 350
    assert resolved_global.api_key == "fish-secret"

    # 4. 群绑定了带音色的预设人设 -> 命中人设音色
    chat_with_persona = SimpleNamespace(persona_preset=SimpleNamespace(tts_voice=v_persona))
    resolved_persona = await resolve_chat_tts_config(
        AsyncMock(), -1001, chat_record=chat_with_persona, tts_repository=repo  # type: ignore[arg-type]
    )
    assert resolved_persona is not None
    assert resolved_persona.voice_db_id == 2
    assert resolved_persona.voice_source == "persona"

    # 5. 群显式覆盖音色与阈值（auto_max_chars=0 仅主动模式）-> 最高优先级
    chat_override = ChatTTSConfig(chat_id=-1001, enabled=True, voice_id=3, auto_max_chars=0, explicit_max_chars=200)
    chat_override.voice = v_group
    repo.get_effective_configs.return_value = (global_cfg, chat_override)
    resolved_group = await resolve_chat_tts_config(
        AsyncMock(), -1001, chat_record=chat_with_persona, tts_repository=repo  # type: ignore[arg-type]
    )
    assert resolved_group is not None
    assert resolved_group.voice_db_id == 3
    assert resolved_group.voice_source == "group"
    assert resolved_group.auto_max_chars == 0
    assert resolved_group.explicit_max_chars == 200


@pytest.mark.asyncio
async def test_tts_billing_credits_and_service_usage_record():
    assert calculate_tts_credits(0, 1500.0) == 0.0
    assert calculate_tts_credits(1_000_000, 15.0) == pytest.approx(15.0)
    assert calculate_tts_credits(500, 1500.0) == pytest.approx(0.75)

    voice = _make_voice(1, "收费音色", price=1500.0)
    global_cfg = ChatTTSConfig(chat_id=0, enabled=True, voice_id=1)
    global_cfg.voice = voice
    chat_cfg = ChatTTSConfig(chat_id=-1001, enabled=True)
    chat_cfg.voice = None
    repo = AsyncMock()
    repo.get_effective_configs.return_value = (global_cfg, chat_cfg)
    cfg = await resolve_chat_tts_config(AsyncMock(), -1001, tts_repository=repo)
    assert cfg is not None

    fake_provider = AsyncMock()
    fake_provider.synthesize.return_value = TTSAudioResult(
        audio_bytes=b"ogg-data",
        mime_type="audio/ogg",
        file_ext="ogg",
        input_bytes=1000,
        elapsed_seconds=0.42,
        generation_id="gen-99",
    )
    with patch("src.services.tts.service.get_tts_provider", return_value=fake_provider):
        audio, usage = await tts_service.synthesize(cfg, "测试", scene="tts", chat_id=-1001)

    assert audio.audio_bytes == b"ogg-data"
    assert usage.scene == "tts"
    assert usage.prompt_tokens == 0
    assert usage.completion_tokens == 0
    assert usage.credits_cost == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_tts_validators_reject_nan_inf_long_url_and_bad_headers():
    for bad_num in ("nan", "NaN", "inf", "-inf", "-1"):
        with pytest.raises(TTSValidationError):
            validate_price_per_m_bytes(bad_num)
    for bad_speed in ("nan", "inf", "0.2", "3.0"):
        with pytest.raises(TTSValidationError):
            validate_voice_speed(bad_speed)
    with pytest.raises(TTSValidationError):
        validate_api_base("https://example.com/" + "a" * 260)
    with pytest.raises(TTSValidationError):
        parse_extra_headers_json('{"Authorization": "Bearer hack"}')
    with pytest.raises(TTSValidationError):
        parse_extra_headers_json('{"X-Test": "line1\\r\\nInjected: 1"}')
    assert parse_extra_headers_json('{"X-Fish-Latency": "normal"}') == {"X-Fish-Latency": "normal"}

    # 解密失败时优雅返回 None，不阻断正常对话
    bad_voice = _make_voice(9, "坏密钥音色")
    bad_voice.provider.api_key_enc = "corrupted-fernet-token"
    global_cfg = ChatTTSConfig(chat_id=0, enabled=True, voice_id=9)
    global_cfg.voice = bad_voice
    chat_cfg = ChatTTSConfig(chat_id=-1001, enabled=True)
    chat_cfg.voice = None
    repo = AsyncMock()
    repo.get_effective_configs.return_value = (global_cfg, chat_cfg)
    assert await resolve_chat_tts_config(AsyncMock(), -1001, tts_repository=repo) is None
