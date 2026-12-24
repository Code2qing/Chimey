"""TTS 领域类型、常量枚举与异常层级。"""

from dataclasses import dataclass, field
from typing import Literal

SUPPORTED_TTS_PROTOCOLS: dict[str, str] = {
    "openai_compat": "OpenAI 兼容协议",
}

EMOTION_SYNTAX_LABELS: dict[str, str] = {
    "fish_s3": "Fish S3 自然语言控制",
    "none": "无情绪标签（纯口语）",
}

# Telegram Bot API sendVoice 原生支持 OGG/OPUS 与 MP3（不支持 WAV）
SUPPORTED_AUDIO_FORMATS: tuple[str, ...] = ("opus", "mp3")

AUDIO_FORMAT_MIME_TYPES: dict[str, tuple[str, str]] = {
    "opus": ("audio/ogg", "ogg"),
    "mp3": ("audio/mpeg", "mp3"),
}

VOICE_SOURCE_LABELS: dict[str, str] = {
    "group": "群组独立覆盖",
    "persona": "预设人设默认",
    "global": "全局默认",
}


class TTSError(Exception):
    """TTS 服务基础异常。"""


class TTSConfigError(TTSError):
    """TTS 配置不完整或解密失败。"""


class TTSValidationError(TTSError):
    """TTS 面板字段输入校验失败。"""


class TTSAuthError(TTSError):
    """TTS 上游鉴权失败 (401 / 403)。"""


class TTSQuotaError(TTSError):
    """TTS 上游余额不足或配额耗尽 (402)。"""


class TTSProviderError(TTSError):
    """TTS 上游服务异常、限流、网络超时或空响应。"""


@dataclass(frozen=True, slots=True)
class TTSRequest:
    """标准化语音合成请求载荷。"""

    text: str
    model_key: str
    voice_id: str = ""
    speed: float = 1.0
    response_format: str = "opus"
    extra_headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 25.0
    locale: str | None = None


@dataclass(frozen=True, slots=True)
class TTSAudioResult:
    """标准化语音合成结果。"""

    audio_bytes: bytes
    mime_type: str
    file_ext: str
    input_bytes: int
    elapsed_seconds: float
    generation_id: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedTTSConfig:
    """已解析并解密的生效 TTS 配置（供运行时零 DB 连接执行）。"""

    provider_name: str
    protocol: str
    api_base: str
    api_key: str
    extra_headers: dict[str, str]
    voice_db_id: int
    voice_display_name: str
    voice_source: Literal["group", "persona", "global", "preview"]
    model_key: str
    voice_id: str
    emotion_syntax: str
    speed: float
    response_format: str
    price_per_m_bytes: float
    auto_max_chars: int
    explicit_max_chars: int


@dataclass(frozen=True, slots=True)
class TTSTriggerDecision:
    """单次回复的 TTS 触发判定结果。"""

    should_synthesize: bool
    mode: Literal["auto", "explicit", "none"] = "none"
    script: str = ""
    spoken_char_count: int = 0
    notice: str | None = None
    skip_reason: str | None = None
