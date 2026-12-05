"""TTS 协议驱动注册工厂（便于后续无痛接入非 OpenAI 协议服务商）。"""

from src.services.tts.base import BaseTTSProvider
from src.services.tts.providers.openai_compat import OpenAICompatTTSProvider
from src.services.tts.types import TTSConfigError


class TTSProviderRegistry:
    """按 protocol 标识管理所有已注册的 TTS 驱动实例。"""

    def __init__(self) -> None:
        self._providers: dict[str, BaseTTSProvider] = {}

    def register(self, provider: BaseTTSProvider) -> None:
        key = provider.protocol.strip().lower()
        self._providers[key] = provider

    def get(self, protocol: str) -> BaseTTSProvider:
        key = (protocol or "").strip().lower()
        provider = self._providers.get(key)
        if provider is None:
            raise TTSConfigError(f"未注册的 TTS 协议驱动: {protocol}")
        return provider

    def list_protocols(self) -> list[str]:
        return sorted(self._providers.keys())


tts_provider_registry = TTSProviderRegistry()
tts_provider_registry.register(OpenAICompatTTSProvider())


def register_tts_provider(provider: BaseTTSProvider) -> None:
    tts_provider_registry.register(provider)


def get_tts_provider(protocol: str) -> BaseTTSProvider:
    return tts_provider_registry.get(protocol)
