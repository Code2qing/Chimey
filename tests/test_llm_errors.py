"""测试 LLM 错误码分类边界、Gemini 429 RPM、LocalProtocolError 脱敏与多协议 HTTP 200 脏响应。"""

from unittest.mock import patch

import httpx
import pytest

from src.services.llm import (
    LLMCompletionRequest,
    LLMRateLimitError,
    LLMRequestError,
    LLMResponseError,
    LLMServerError,
    llm_complete,
)


def _mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _make_req(
    *,
    protocol: str = "openai_compat",
    model: str = "gpt-4o",
    api_base: str = "https://api.example.com/v1",
    api_key: str = "sk-super-secret-999",
    max_retries: int | None = 2,
) -> LLMCompletionRequest:
    return LLMCompletionRequest(
        protocol=protocol,
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        api_base=api_base,
        api_key=api_key,
        max_retries=max_retries,
    )


@pytest.mark.asyncio
async def test_gemini_rpm_429_with_exceeded_current_quota_message_is_retried():
    """Gemini 官方按分钟限流 429 文案含 'exceeded your current quota'，必须照常重试而非误杀。"""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": (
                            "You exceeded your current quota, please check your plan and billing details. "
                            "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits."
                        ),
                    }
                },
            )
        return httpx.Response(
            200,
            json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "gemini-ok"}]}}]},
        )

    req = _make_req(
        protocol="gemini",
        model="gemini-2.5-flash",
        api_base="https://generativelanguage.googleapis.com/v1beta",
    )
    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(req)

    assert resp.choices[0].message.content == "gemini-ok"
    assert attempts == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol,api_base", [
    ("openai_compat", "https://api.example.com:badport/v1"),
    ("anthropic", "https://api.anthropic.com:badport/v1"),
    ("gemini", "https://generativelanguage.googleapis.com:badport/v1beta"),
])
async def test_invalid_url_maps_to_non_retryable_llm_request_error(protocol, api_base):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should fail during URL validation before transport")

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMRequestError) as exc_info:
                await llm_complete(_make_req(protocol=protocol, api_base=api_base))

    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_local_protocol_error_fails_fast_and_redacts_api_key(caplog):
    attempts = 0
    secret = "sk-ultra-secret-token-xyz"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.LocalProtocolError(f"Illegal header value b'Bearer {secret}\\r\\n'")

    caplog.set_level("WARNING", logger="chimey.llm.retry")
    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMRequestError) as exc_info:
                await llm_complete(_make_req(api_key=secret))

    assert attempts == 1
    assert exc_info.value.retryable is False
    assert secret not in str(exc_info.value)
    assert all(secret not in rec.getMessage() for rec in caplog.records)
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.UnsupportedProtocol("ftp unsupported"),
        lambda req: httpx.TooManyRedirects("redirect loop", request=req),
    ],
)
async def test_non_retryable_httpx_config_errors_fail_fast(exc_factory):
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise exc_factory(request)

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMRequestError) as exc_info:
                await llm_complete(_make_req())

    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_string_error_field_and_status_embedded_errors_are_classified_correctly():
    # 1. HTTP 200 {"error": "rate_limit_exceeded", "code": 429} -> 可重试并恢复
    attempts = 0

    def str_err_429_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, json={"error": "rate_limit_exceeded", "code": 429})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    async with _mock_client(str_err_429_then_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(_make_req())
    assert resp.choices[0].message.content == "ok"
    assert attempts == 2

    # 2. HTTP 200 {"error": {"status": 503, "message": "upstream unavailable"}} -> 识别为 503 并重试
    attempts = 0

    def nested_status_503_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, json={"error": {"status": 503, "message": "upstream unavailable"}})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok-503"}}]})

    async with _mock_client(nested_status_503_then_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(_make_req())
    assert resp.choices[0].message.content == "ok-503"
    assert attempts == 2

    # 3. HTTP 429 {"error": "insufficient_quota"} -> 识别为重试无效类快速失败
    attempts = 0

    def str_err_quota(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, json={"error": "insufficient_quota"})

    async with _mock_client(str_err_quota) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMRateLimitError) as exc_info:
                await llm_complete(_make_req())
    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_anthropic_and_gemini_http_200_malformed_and_embedded_errors():
    # 1. Anthropic HTTP 200 非 JSON 重试并恢复；缺 content 或非 list 快速失败
    attempts = 0

    def ant_html_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, text="<html>bad gateway</html>")
        if attempts == 2:
            return httpx.Response(200, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ant-ok"}]})

    ant_req = _make_req(protocol="anthropic", model="claude-sonnet-4-5", api_base="https://api.anthropic.com/v1")
    async with _mock_client(ant_html_then_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(ant_req)
    assert resp.choices[0].message.content == "ant-ok"
    assert attempts == 3

    attempts = 0

    def ant_bad_content(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json={"id": "msg_1", "content": 123})

    async with _mock_client(ant_bad_content) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMResponseError) as exc_info:
                await llm_complete(ant_req)
    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()

    # 2. Gemini HTTP 200 非 JSON 重试并恢复；缺 candidates 快速失败
    attempts = 0

    def gem_html_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, text="<html>503</html>")
        return httpx.Response(
            200,
            json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "gem-ok"}]}}]},
        )

    gem_req = _make_req(
        protocol="gemini",
        model="gemini-2.5-flash",
        api_base="https://generativelanguage.googleapis.com/v1beta",
    )
    async with _mock_client(gem_html_then_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(gem_req)
    assert resp.choices[0].message.content == "gem-ok"
    assert attempts == 2

    attempts = 0

    def gem_empty_candidates(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}})

    async with _mock_client(gem_empty_candidates) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMResponseError) as exc_info:
                await llm_complete(gem_req)
    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()

    # 3. 持续 HTTP 200 内嵌 overloaded_error 耗尽后抛出 LLMServerError(529)
    def ant_always_overloaded(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})

    async with _mock_client(ant_always_overloaded) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            with pytest.raises(LLMServerError) as exc_info:
                await llm_complete(_make_req(protocol="anthropic", api_base="https://api.anthropic.com/v1", max_retries=1))
    assert exc_info.value.status_code == 529


@pytest.mark.asyncio
async def test_openai_http_200_non_json_retries_and_missing_choices_fails_fast():
    attempts = 0

    def html_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, text="<html>502 Bad Gateway</html>")
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "json-ok"}}]})

    async with _mock_client(html_then_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(_make_req())
    assert resp.choices[0].message.content == "json-ok"
    assert attempts == 2

    attempts = 0

    def missing_choices(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json={"id": "cmpl_1", "choices": []})

    async with _mock_client(missing_choices) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMResponseError) as exc_info:
                await llm_complete(_make_req())
    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_openai_http_200_embedded_error_body_classification_and_retry():
    attempts = 0

    def embedded_429_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, json={"error": {"code": 429, "message": "rate limited"}})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "embedded-ok"}}]})

    async with _mock_client(embedded_429_then_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(_make_req())
    assert resp.choices[0].message.content == "embedded-ok"
    assert attempts == 2

    attempts = 0

    def embedded_quota(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json={"error": {"code": "insufficient_quota", "message": "quota depleted"}})

    async with _mock_client(embedded_quota) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMRateLimitError) as exc_info:
                await llm_complete(_make_req())
    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()

    attempts = 0

    def embedded_unknown(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, json={"error": {"message": "invalid model parameter"}})

    async with _mock_client(embedded_unknown) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMRequestError) as exc_info:
                await llm_complete(_make_req())
    assert attempts == 1
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()

