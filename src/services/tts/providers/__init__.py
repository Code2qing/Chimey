"""内置 TTS 协议驱动包。"""

from src.services.tts.providers.openai_compat import OpenAICompatTTSProvider

__all__ = ["OpenAICompatTTSProvider"]
