"""TTS 协议注册工厂与 OpenAI 兼容协议驱动单元测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.tts.factory import get_tts_provider
from src.services.tts.providers.openai_compat import OpenAICompatTTSProvider
from src.services.tts.types import (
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


@pytest.mark.asyncio
async def test_openai_compat_synthesize_payload_headers_timeout_and_registry():
    assert isinstance(get_tts_provider("openai_compat"), OpenAICompatTTSProvider)
    with pytest.raises(TTSConfigError):
        get_tts_provider("nonexistent")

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
        timeout=45.0,
    )

    with patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client) as mock_cls:
        result = await provider.synthesize("https://api.fish.audio/compat/v1/", "fish-key", req)

    assert mock_cls.call_args.kwargs["timeout"] == httpx.Timeout(45.0, connect=15.0)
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
async def test_openai_compat_error_status_timeout_and_empty_body():
    provider = OpenAICompatTTSProvider()
    req = TTSRequest(text="测试文本", model_key="fish-audio/s3-pro", timeout=5.0)

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client

    for status_code, expected_exc in [
        (401, TTSAuthError),
        (403, TTSAuthError),
        (402, TTSQuotaError),
        (429, TTSProviderError),
        (502, TTSProviderError),
    ]:
        mock_client.post = AsyncMock(
            return_value=_mock_http_response(
                status_code=status_code,
                content=b"",
                headers={"Retry-After": "3"},
                json_body={"error": {"message": "upstream err"}},
            )
        )
        with (
            patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client),
            pytest.raises(expected_exc),
        ):
            await provider.synthesize("https://api.fish.audio/compat/v1", "k", req)

    mock_client.post = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    with (
        patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(TTSProviderError, match="超时"),
    ):
        await provider.synthesize("https://api.fish.audio/compat/v1", "k", req)

    mock_client.post = AsyncMock(return_value=_mock_http_response(status_code=200, content=b""))
    with (
        patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", return_value=mock_client),
        pytest.raises(TTSProviderError, match="空音频"),
    ):
        await provider.synthesize("https://api.fish.audio/compat/v1", "k", req)
