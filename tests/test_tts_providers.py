"""TTS 协议注册工厂与 OpenAI 兼容协议驱动单元测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.tts.base import BaseTTSProvider
from src.services.tts.factory import TTSProviderRegistry, get_tts_provider
from src.services.tts.providers.openai_compat import OpenAICompatTTSProvider
from src.services.tts.types import (
    TTSAudioResult,
    TTSAuthError,
    TTSConfigError,
    TTSProviderError,
    TTSQuotaError,
    TTSRequest,
)


def _mock_http_response(
    status_code: int = 200,
    content: bytes = b"OggS-fake-opus-bytes",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.content = content
    resp.headers = headers or {}
    resp.text = text
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("not json")
    return resp


def test_provider_registry_registers_and_resolves_custom_protocol():
    class DummyProvider(BaseTTSProvider):
        protocol = "fish_native"

        async def synthesize(self, api_base: str, api_key: str, request: TTSRequest) -> TTSAudioResult:
            return TTSAudioResult(b"x", "audio/ogg", "ogg", 1, 0.01)

    registry = TTSProviderRegistry()
    registry.register(DummyProvider())
    assert isinstance(registry.get("fish_native"), DummyProvider)
    assert "fish_native" in registry.list_protocols()
    with pytest.raises(TTSConfigError):
        registry.get("nonexistent")

    assert isinstance(get_tts_provider("openai_compat"), OpenAICompatTTSProvider)


@pytest.mark.asyncio
async def test_openai_compat_synthesize_sends_fish_compliant_payload_and_headers():
    captured: dict = {}
    mock_resp = _mock_http_response(
        status_code=200,
        content=b"OggS-audio-data",
        headers={"X-Generation-Id": "gen-123"},
    )

    async def fake_post(url, headers=None, json=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return mock_resp

    mock_client = AsyncMock()
    mock_client.post = fake_post
    mock_client.__aenter__.return_value = mock_client

    provider = OpenAICompatTTSProvider()
    req = TTSRequest(
        text="[gentle, warm tone] 晚安呀！",
        model_key="fish-audio/s3-pro",
        voice_id="voice-abc",
        speed=1.05,
        response_format="opus",
        extra_headers={
            "X-Fish-Latency": "normal",
            "Authorization": "Bearer hijacked",  # 应被屏蔽
        },
        timeout=15.0,
    )

    with patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client):
        result = await provider.synthesize("https://api.fish.audio/compat/v1/", "fish-key", req)

    assert captured["url"] == "https://api.fish.audio/compat/v1/audio/speech"
    assert captured["headers"]["Authorization"] == "Bearer fish-key"
    assert captured["headers"]["X-Fish-Latency"] == "normal"
    assert captured["json"] == {
        "model": "fish-audio/s3-pro",
        "input": "[gentle, warm tone] 晚安呀！",
        "voice": "voice-abc",
        "response_format": "opus",
        "speed": 1.05,
    }
    assert "instructions" not in captured["json"]
    assert result.audio_bytes == b"OggS-audio-data"
    assert result.file_ext == "ogg"
    assert result.mime_type == "audio/ogg"
    assert result.input_bytes == len("[gentle, warm tone] 晚安呀！".encode())
    assert result.generation_id == "gen-123"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (401, TTSAuthError),
        (403, TTSAuthError),
        (402, TTSQuotaError),
        (429, TTSProviderError),
        (502, TTSProviderError),
    ],
)
async def test_openai_compat_error_status_mapping(status_code: int, expected_exc: type[Exception]):
    mock_resp = _mock_http_response(
        status_code=status_code,
        content=b"",
        headers={"Retry-After": "3"},
        json_body={"error": {"message": "upstream err"}},
    )
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__.return_value = mock_client

    provider = OpenAICompatTTSProvider()
    req = TTSRequest(text="测试文本", model_key="fish-audio/s3-pro")

    with (
        patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(expected_exc),
    ):
        await provider.synthesize("https://api.fish.audio/compat/v1", "k", req)


@pytest.mark.asyncio
async def test_openai_compat_timeout_and_empty_body_raise_provider_error():
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    mock_client.__aenter__.return_value = mock_client

    provider = OpenAICompatTTSProvider()
    req = TTSRequest(text="你好", model_key="fish-audio/s3-pro", timeout=5.0)
    with (
        patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(TTSProviderError, match="超时"),
    ):
        await provider.synthesize("https://api.fish.audio/compat/v1", "k", req)

    empty_resp = _mock_http_response(status_code=200, content=b"")
    mock_client.post = AsyncMock(return_value=empty_resp)
    with (
        patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(TTSProviderError, match="空音频"),
    ):
        await provider.synthesize("https://api.fish.audio/compat/v1", "k", req)
