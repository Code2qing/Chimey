"""TTS 动态配置解析（三级音色回退、双开关守卫、双阈值继承与输入校验）。"""

import json
import logging
import math
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat, ChatTTSConfig, PersonaPreset, TTSVoice
from src.db.repositories.tts import TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.services.llm_config import LLMConfigError, decrypt_api_key
from src.services.tts.types import (
    EMOTION_SYNTAX_LABELS,
    SUPPORTED_AUDIO_FORMATS,
    SUPPORTED_TTS_PROTOCOLS,
    ResolvedTTSConfig,
    TTSConfigError,
    TTSValidationError,
)

logger = logging.getLogger("memoflow.tts.config")

DEFAULT_TTS_AUTO_MAX_CHARS = 80
DEFAULT_TTS_EXPLICIT_MAX_CHARS = 300

MAX_PROVIDER_NAME_LEN = 64
MAX_API_BASE_LEN = 256
MAX_VOICE_FIELD_LEN = 128
PROTECTED_HEADER_KEYS = frozenset({"authorization", "content-type", "host", "content-length"})


def validate_provider_name(name: str) -> str:
    clean = name.strip()
    if not clean or len(clean) > MAX_PROVIDER_NAME_LEN:
        raise TTSValidationError(f"供应商名称不能为空且不超过 {MAX_PROVIDER_NAME_LEN} 字符")
    return clean


def validate_api_base(api_base: str) -> str:
    clean = api_base.strip()
    if not clean.startswith(("http://", "https://")):
        raise TTSValidationError("API Base 必须以 http:// 或 https:// 开头")
    if len(clean) > MAX_API_BASE_LEN:
        raise TTSValidationError(f"API Base 长度不能超过 {MAX_API_BASE_LEN} 字符")
    return clean


def validate_tts_provider_fields(
    name: str, api_base: str, api_key: str, protocol: str = "openai_compat"
) -> None:
    """校验新增 TTS 供应商的基础字段（Single Source of Truth）。"""
    validate_provider_name(name)
    validate_api_base(api_base)
    if not api_key.strip():
        raise TTSValidationError("API Key 不能为空")
    if protocol.strip() not in SUPPORTED_TTS_PROTOCOLS:
        raise TTSValidationError(f"不支持的协议类型：{protocol}")


def validate_voice_text_field(raw: str, label: str) -> str:
    clean = raw.strip()
    if not clean or len(clean) > MAX_VOICE_FIELD_LEN:
        raise TTSValidationError(f"{label}不能为空且不超过 {MAX_VOICE_FIELD_LEN} 字符")
    return clean


def validate_optional_voice_id(raw: str) -> str:
    clean = raw.strip()
    if not clean or clean in ("-", "无"):
        return ""
    if len(clean) > MAX_VOICE_FIELD_LEN:
        raise TTSValidationError(f"Voice ID 长度不能超过 {MAX_VOICE_FIELD_LEN} 字符")
    return clean


def parse_extra_headers_json(raw: str) -> dict[str, str]:
    """解析超管输入的扩展请求头 JSON（拦截 CRLF 注入与保留系统头；支持 '-' 或 '{}' 清空）。"""
    clean = raw.strip()
    if clean in ("-", "无", "{}"):
        return {}
    try:
        parsed = json.loads(clean)
    except Exception as exc:
        raise TTSValidationError(f"JSON 格式无效：{exc}") from exc
    if not isinstance(parsed, dict):
        raise TTSValidationError('扩展请求头必须是 JSON 对象，如 {"X-Fish-Latency": "normal"}')
    headers: dict[str, str] = {}
    for k, v in parsed.items():
        key = str(k).strip()
        val = str(v).strip()
        if not key or not val:
            raise TTSValidationError("请求头键和值均不能为空")
        if any(ch in key or ch in val for ch in ("\r", "\n")):
            raise TTSValidationError("请求头键和值不能包含换行符")
        if key.lower() in PROTECTED_HEADER_KEYS:
            raise TTSValidationError(f"不允许覆写系统保留请求头：{key}")
        headers[key] = val
    return headers


def validate_voice_speed(raw: str) -> float:
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise TTSValidationError("语速必须是数字（如 1.0，范围 0.5 ~ 2.0）") from exc
    if not math.isfinite(val) or not (0.5 <= val <= 2.0):
        raise TTSValidationError("语速需在 0.5 ~ 2.0 之间")
    return round(val, 2)


def validate_price_per_m_bytes(raw: str) -> float:
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise TTSValidationError("单价必须是非负数字（Credits / 1M UTF-8 字节）") from exc
    if not math.isfinite(val) or val < 0:
        raise TTSValidationError("单价必须是有限的非负数字")
    return val


def validate_emotion_syntax(syntax: str) -> str:
    clean = syntax.strip()
    if clean not in EMOTION_SYNTAX_LABELS:
        raise TTSValidationError(f"不支持的情绪控制语法：{syntax}")
    return clean


def validate_audio_format(fmt: str) -> str:
    clean = fmt.strip().lower()
    if clean not in SUPPORTED_AUDIO_FORMATS:
        raise TTSValidationError(
            f"不支持的音频格式：{fmt}（可选：{', '.join(SUPPORTED_AUDIO_FORMATS)}）"
        )
    return clean


def resolve_effective_thresholds(
    global_cfg: ChatTTSConfig | None,
    chat_cfg: ChatTTSConfig | None,
) -> tuple[int, int]:
    """解析最终生效的 (auto_max_chars, explicit_max_chars)，支持群级继承全局。"""
    g_auto = (
        global_cfg.auto_max_chars
        if global_cfg is not None and global_cfg.auto_max_chars is not None
        else DEFAULT_TTS_AUTO_MAX_CHARS
    )
    g_explicit = (
        global_cfg.explicit_max_chars
        if global_cfg is not None and global_cfg.explicit_max_chars is not None
        else DEFAULT_TTS_EXPLICIT_MAX_CHARS
    )
    eff_auto = (
        chat_cfg.auto_max_chars
        if chat_cfg is not None and chat_cfg.auto_max_chars is not None
        else g_auto
    )
    eff_explicit = (
        chat_cfg.explicit_max_chars
        if chat_cfg is not None and chat_cfg.explicit_max_chars is not None
        else g_explicit
    )
    return max(0, int(eff_auto)), max(1, int(eff_explicit))


def _pick_effective_voice(
    chat_cfg: ChatTTSConfig | None,
    chat_record: Chat | None,
    global_cfg: ChatTTSConfig | None,
) -> tuple[TTSVoice | None, Literal["group", "persona", "global"]]:
    """按 群组覆写 > 预设人设默认 > 全局默认 顺序解析生效音色。"""
    if chat_cfg is not None and chat_cfg.voice is not None:
        return chat_cfg.voice, "group"
    persona: PersonaPreset | None = (
        getattr(chat_record, "persona_preset", None) if chat_record is not None else None
    )
    if persona is not None and getattr(persona, "tts_voice", None) is not None:
        return persona.tts_voice, "persona"
    if global_cfg is not None and global_cfg.voice is not None:
        return global_cfg.voice, "global"
    return None, "global"


def build_resolved_tts_config(
    voice: TTSVoice,
    voice_source: Literal["group", "persona", "global", "preview"],
    auto_max_chars: int,
    explicit_max_chars: int,
) -> ResolvedTTSConfig:
    """将已加载 provider 的 TTSVoice 解密并装配为无状态 ResolvedTTSConfig。"""
    provider = getattr(voice, "provider", None)
    if provider is None or not provider.api_base or not provider.api_key_enc:
        raise TTSConfigError("TTS 音色所属供应商配置缺失或不完整")
    try:
        api_key = decrypt_api_key(provider.api_key_enc)
    except LLMConfigError as exc:
        raise TTSConfigError(f"TTS API Key 解密失败：{exc}") from exc
    raw_headers: Any = getattr(provider, "extra_headers", None) or {}
    extra_headers = (
        {str(k): str(v) for k, v in raw_headers.items()}
        if isinstance(raw_headers, dict)
        else {}
    )
    fmt = (voice.response_format or "opus").lower()
    if fmt not in SUPPORTED_AUDIO_FORMATS:
        fmt = "opus"
    return ResolvedTTSConfig(
        provider_name=provider.name,
        protocol=provider.protocol,
        api_base=provider.api_base,
        api_key=api_key,
        extra_headers=extra_headers,
        voice_db_id=voice.id,
        voice_display_name=voice.display_name,
        voice_source=voice_source,
        model_key=voice.model_key,
        voice_id=voice.voice_id or "",
        emotion_syntax=voice.emotion_syntax or "fish_s3",
        speed=float(voice.speed or 1.0),
        response_format=fmt,
        price_per_m_bytes=float(voice.price_per_m_bytes or 0.0),
        auto_max_chars=max(0, int(auto_max_chars)),
        explicit_max_chars=max(1, int(explicit_max_chars)),
    )


def resolve_voice_for_preview(voice: TTSVoice) -> ResolvedTTSConfig:
    """为超管面板「🔊 试听测试」构造单次合成配置。"""
    return build_resolved_tts_config(
        voice=voice,
        voice_source="preview",
        auto_max_chars=DEFAULT_TTS_AUTO_MAX_CHARS,
        explicit_max_chars=DEFAULT_TTS_EXPLICIT_MAX_CHARS,
    )


async def resolve_chat_tts_config(
    session: AsyncSession,
    chat_id: int,
    chat_record: Chat | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> ResolvedTTSConfig | None:
    """解析某群当前生效的 TTS 配置；未开启或未配置音色或解密失败时优雅返回 None。"""
    global_cfg, chat_cfg = await tts_repository.get_effective_configs(session, chat_id)
    if global_cfg is None or not global_cfg.enabled:
        return None
    if chat_cfg is None or not chat_cfg.enabled:
        return None
    voice, source = _pick_effective_voice(chat_cfg, chat_record, global_cfg)
    if voice is None:
        return None
    auto_max, explicit_max = resolve_effective_thresholds(global_cfg, chat_cfg)
    try:
        return build_resolved_tts_config(voice, source, auto_max, explicit_max)
    except TTSConfigError as exc:
        logger.warning("群组 %s TTS 配置解析失败，本次跳过语音生成：%s", chat_id, exc)
        return None


def describe_effective_voice(
    chat_cfg: ChatTTSConfig | None,
    chat_record: Chat | None,
    global_cfg: ChatTTSConfig | None,
) -> tuple[TTSVoice | None, Literal["group", "persona", "global"]]:
    """供管理面板展示当前生效音色及其继承来源。"""
    return _pick_effective_voice(chat_cfg, chat_record, global_cfg)
