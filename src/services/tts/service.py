"""TTS 核心编排服务：协议调度、结构化日志、积分折算与试听合成。"""

import logging

from src.db.tts_models import TTSVoice
from src.i18n import LOCALE_EN, normalize_locale
from src.services.billing import LLMCallUsage, calculate_tts_credits
from src.services.global_config import get_global_config
from src.services.tts.config import resolve_voice_for_preview
from src.services.tts.factory import get_tts_provider
from src.services.tts.types import ResolvedTTSConfig, TTSAudioResult, TTSRequest
from src.utils import format_duration

logger = logging.getLogger("chimey.tts")

DEFAULT_PREVIEW_TEXT_FISH_S3 = (
    "[warm, cheerful tone] 你好呀！这是一条来自 Chimey 的试听语音，"
    "[playful, chuckling softly] 希望你喜欢我现在的声音哦。"
)
DEFAULT_PREVIEW_TEXT_PLAIN = "你好呀！这是一条来自 Chimey 的试听语音，希望你喜欢我现在的声音。"
DEFAULT_PREVIEW_TEXT_FISH_S3_EN = (
    "[warm, cheerful tone] Hi there! This is a preview voice from Chimey, "
    "[playful, chuckling softly] hope you like how I sound!"
)
DEFAULT_PREVIEW_TEXT_PLAIN_EN = (
    "Hi there! This is a preview voice from Chimey. Hope you like how I sound!"
)


class TTSService:
    """无状态 TTS 调度服务（按次接收 ResolvedTTSConfig）。"""

    async def synthesize(
        self,
        tts_cfg: ResolvedTTSConfig,
        script: str,
        scene: str = "tts",
        chat_id: int | None = None,
        *,
        locale: str | None = None,
    ) -> tuple[TTSAudioResult, LLMCallUsage]:
        """执行语音合成并返回 `(audio_result, billing_usage)`。"""
        provider = get_tts_provider(tts_cfg.protocol)
        request = TTSRequest(
            text=script,
            model_key=tts_cfg.model_key,
            voice_id=tts_cfg.voice_id,
            speed=tts_cfg.speed,
            response_format=tts_cfg.response_format,
            extra_headers=tts_cfg.extra_headers,
            timeout=get_global_config().tts_timeout,
            locale=locale,
        )
        result = await provider.synthesize(
            api_base=tts_cfg.api_base,
            api_key=tts_cfg.api_key,
            request=request,
        )
        credits = calculate_tts_credits(result.input_bytes, tts_cfg.price_per_m_bytes)
        usage = LLMCallUsage(
            provider_name=tts_cfg.provider_name,
            model_key=tts_cfg.model_key,
            prompt_tokens=0,
            cached_tokens=0,
            completion_tokens=0,
            credits_cost=credits,
            scene=scene,
        )
        logger.info(
            "🔊 [TTS Synthesized] Chat: %s | Provider: %s (%s) | Model: %s | Voice: %s | "
            "Input: %d B | Audio: %d B (.%s) | Time: %s | Credits: %.4f%s",
            chat_id,
            tts_cfg.provider_name,
            tts_cfg.protocol,
            tts_cfg.model_key,
            tts_cfg.voice_display_name,
            result.input_bytes,
            len(result.audio_bytes),
            result.file_ext,
            format_duration(result.elapsed_seconds),
            credits,
            f" | GenID: {result.generation_id}" if result.generation_id else "",
        )
        return result, usage

    async def synthesize_preview(
        self,
        voice: TTSVoice,
        sample_text: str | None = None,
        *,
        locale: str | None = None,
    ) -> TTSAudioResult:
        """为管理面板「🔊 试听测试」合成一条示例语音。"""
        cfg = resolve_voice_for_preview(voice, locale=locale)
        is_en = normalize_locale(locale) == LOCALE_EN
        if sample_text:
            text = sample_text
        elif cfg.emotion_syntax == "fish_s3":
            text = DEFAULT_PREVIEW_TEXT_FISH_S3_EN if is_en else DEFAULT_PREVIEW_TEXT_FISH_S3
        else:
            text = DEFAULT_PREVIEW_TEXT_PLAIN_EN if is_en else DEFAULT_PREVIEW_TEXT_PLAIN
        result, _ = await self.synthesize(cfg, text, scene="tts_preview", locale=locale)
        return result


tts_service = TTSService()
