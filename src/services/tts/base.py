"""TTS 协议驱动抽象基类。"""

from abc import ABC, abstractmethod

from src.services.tts.types import TTSAudioResult, TTSRequest


class BaseTTSProvider(ABC):
    """TTS 服务商协议驱动基类，屏蔽不同协议（OpenAI 兼容、原生 REST 等）的请求差异。"""

    protocol: str = "base"

    @abstractmethod
    async def synthesize(
        self,
        api_base: str,
        api_key: str,
        request: TTSRequest,
    ) -> TTSAudioResult:
        """执行异步文本转语音合成，返回音频字节与元数据。"""
