"""OpenAI 兼容协议 TTS 驱动（兼容 Fish Audio /compat/v1、OpenAI、SiliconFlow、Groq 等）。"""

import time
from typing import Any

import httpx

from src.i18n import t
from src.services.llm.base import build_http_timeout
from src.services.tts.base import BaseTTSProvider
from src.services.tts.types import (
    AUDIO_FORMAT_MIME_TYPES,
    TTSAudioResult,
    TTSAuthError,
    TTSProviderError,
    TTSQuotaError,
    TTSRequest,
)

_FORBIDDEN_HEADER_KEYS = frozenset({"authorization", "content-type", "host", "content-length"})


def _build_speech_url(api_base: str) -> str:
    clean = api_base.strip().rstrip("/")
    if clean.endswith("/audio/speech"):
        return clean
    return f"{clean}/audio/speech"


def _build_headers(api_key: str, extra_headers: dict[str, str]) -> dict[str, str]:
    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    for k, v in extra_headers.items():
        key = str(k).strip()
        if not key or key.lower() in _FORBIDDEN_HEADER_KEYS:
            continue
        headers[key] = str(v).strip()
    return headers


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        data: Any = response.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if data.get("message"):
                return str(data["message"])
    except Exception:
        pass
    text = (response.text or "").strip()
    return text[:240] if text else f"HTTP {response.status_code}"


def _raise_for_tts_status(
    response: httpx.Response, *, locale: str | None = None
) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    detail = _extract_error_detail(response)
    if status in (401, 403):
        raise TTSAuthError(
            t("admin_tts.err.http_auth", locale, status=status, detail=detail)
        )
    if status == 402:
        raise TTSQuotaError(t("admin_tts.err.http_quota", locale, detail=detail))
    if status == 429:
        retry_after = response.headers.get("Retry-After")
        suffix = f" (Retry-After: {retry_after}s)" if retry_after else ""
        raise TTSProviderError(
            t("admin_tts.err.http_ratelimit", locale, suffix=suffix, detail=detail)
        )
    raise TTSProviderError(
        t("admin_tts.err.http_upstream", locale, status=status, detail=detail)
    )


class OpenAICompatTTSProvider(BaseTTSProvider):
    """标准 OpenAI `POST /audio/speech` 协议驱动。

    关键兼容保证（已对齐 Fish Audio `/compat/v1/audio/speech`）：
    - 始终显式传入 `response_format`（Fish Audio 缺省会返回 `pcm`）；
    - 不发送 `instructions` 字段（Fish Audio 兼容层对 `instructions` 返回 400）；
    - 支持通过 `extra_headers` 透传厂商原生头（如 `X-Fish-Latency: normal`）。
    """

    protocol = "openai_compat"

    async def synthesize(
        self,
        api_base: str,
        api_key: str,
        request: TTSRequest,
    ) -> TTSAudioResult:
        locale = request.locale
        text = request.text.strip()
        if not text:
            raise TTSProviderError(t("admin_tts.err.empty_text", locale))
        fmt = request.response_format.strip().lower()
        mime_type, file_ext = AUDIO_FORMAT_MIME_TYPES.get(fmt, ("audio/ogg", "ogg"))
        url = _build_speech_url(api_base)
        headers = _build_headers(api_key, request.extra_headers)
        payload: dict[str, Any] = {
            "model": request.model_key,
            "input": text,
            "voice": request.voice_id,
            "response_format": fmt,
            "speed": float(request.speed),
        }

        t_start = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=build_http_timeout(request.timeout)) as client:
                response = await client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise TTSProviderError(
                t("admin_tts.err.timeout", locale, timeout=request.timeout)
            ) from exc
        except httpx.HTTPError as exc:
            raise TTSProviderError(t("admin_tts.err.network", locale, error=exc)) from exc

        _raise_for_tts_status(response, locale=locale)
        audio_bytes = response.content
        if not audio_bytes:
            raise TTSProviderError(t("admin_tts.err.empty_audio", locale))

        return TTSAudioResult(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            file_ext=file_ext,
            input_bytes=len(text.encode("utf-8")),
            elapsed_seconds=time.perf_counter() - t_start,
            generation_id=response.headers.get("X-Generation-Id"),
        )
