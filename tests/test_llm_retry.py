"""测试统一 LLM 层的错误码细分、欠费 429 识别、HTTP 200 内嵌错误与重试退避策略。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import httpx
import pytest

from src.services.llm import (
    DEFAULT_LLM_MAX_RETRIES,
    LLMAuthError,
    LLMCompletionRequest,
    LLMNetworkError,
    LLMRateLimitError,
    LLMRequestError,
    LLMServerError,
    LLMTimeoutError,
    llm_complete,
    llm_list_models,
    llm_test_connection,
)
from src.services.llm.errors import parse_retry_after_header


def _mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _make_req(
    *,
    protocol: str = "openai_compat",
    model: str = "gpt-4o",
    api_base: str = "https://api.example.com/v1",
    max_retries: int | None = None,
    temperature: float | None = None,
) -> LLMCompletionRequest:
    return LLMCompletionRequest(
        protocol=protocol,
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        api_base=api_base,
        api_key="sk-secret-key",
        max_retries=max_retries,
        temperature=temperature,
    )


def _ok_openai_response(text: str = "ok") -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": text}}]},
    )


def test_parse_retry_after_header_supports_seconds_ms_http_date_and_invalid():
    assert parse_retry_after_header({"Retry-After": "3"}) == 3.0
    assert parse_retry_after_header({"retry-after": "1.5"}) == 1.5
    assert parse_retry_after_header({"retry-after-ms": "2500"}) == 2.5
    assert parse_retry_after_header({"Retry-After": "0"}) is None
    assert parse_retry_after_header({"Retry-After": "-5"}) is None
    assert parse_retry_after_header({"Retry-After": "not-a-date"}) is None
    assert parse_retry_after_header({}) is None

    now_ts = 1_800_000_000.0
    future_dt = datetime.fromtimestamp(now_ts, tz=UTC) + timedelta(seconds=12)
    parsed = parse_retry_after_header(
        {"Retry-After": format_datetime(future_dt, usegmt=True)},
        now=now_ts,
    )
    assert parsed is not None
    assert 11.0 <= parsed <= 13.0


@pytest.mark.asyncio
async def test_llm_complete_retries_5xx_up_to_5_times_and_recovers():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= DEFAULT_LLM_MAX_RETRIES:
            return httpx.Response(503, json={"error": {"message": "temporarily unavailable"}})
        return _ok_openai_response("recovered-on-6th")

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=fake_sleep),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            resp = await llm_complete(_make_req())

    assert resp.choices[0].message.content == "recovered-on-6th"
    assert attempts == 6
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0]


@pytest.mark.asyncio
async def test_llm_complete_exhausts_5_retries_and_raises_server_error():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(529, json={"error": {"type": "overloaded_error", "message": "Overloaded"}})

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            with pytest.raises(LLMServerError) as exc_info:
                await llm_complete(_make_req(protocol="anthropic", api_base="https://api.anthropic.com/v1"))

    assert attempts == 6
    assert len(sleeps) == 5
    assert exc_info.value.status_code == 529
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,expected_cls",
    [
        (401, {"error": {"message": "bad key"}}, LLMAuthError),
        (403, {"error": {"message": "forbidden"}}, LLMAuthError),
        (400, {"error": {"message": "bad request"}}, LLMRequestError),
        (404, {"error": {"message": "model not found"}}, LLMRequestError),
        (422, {"error": {"message": "unprocessable"}}, LLMRequestError),
        (429, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}, LLMRateLimitError),
        (429, {"error": {"type": "insufficient_balance", "message": "balance not enough"}}, LLMRateLimitError),
        (429, {"error": {"message": "Your credit balance is too low to access the API"}}, LLMRateLimitError),
        (429, {"error": {"message": "当前账号余额不足，请充值"}}, LLMRateLimitError),
    ],
)
async def test_non_retryable_status_and_quota_429_fail_fast(status, body, expected_cls):
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(status, json=body)

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
        ):
            with pytest.raises(expected_cls) as exc_info:
                await llm_complete(_make_req())

    assert attempts == 1
    assert sleeps == []
    assert exc_info.value.retryable is False
    assert exc_info.value.status_code == status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": "rate_limit_exceeded", "message": "Too many requests"}},
        {"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded for quota metric per minute"}},
        {"error": {"message": "slow down"}},
    ],
)
async def test_normal_429_without_retry_after_falls_back_to_backoff_and_retries(body):
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429, json=body)
        return _ok_openai_response("ok-after-429")

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            resp = await llm_complete(_make_req())

    assert resp.choices[0].message.content == "ok-after-429"
    assert attempts == 3
    assert sleeps == [1.0, 2.0]


@pytest.mark.asyncio
async def test_retry_after_honored_and_caps_enforced():
    # 1. 合法 Retry-After <= 20s 时按其等待并恢复
    attempts = 0
    sleeps: list[float] = []

    def handler_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, json={"error": {"message": "rpm"}})
        return _ok_openai_response("ok")

    async with _mock_client(handler_ok) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            resp = await llm_complete(_make_req())
    assert resp.choices[0].message.content == "ok"
    assert sleeps == [3.0]

    # 2. Retry-After 超过单次上限 20s 时直接快速失败
    attempts = 0
    sleeps.clear()

    def handler_too_long(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "25"}, json={"error": {"message": "rpm"}})

    async with _mock_client(handler_too_long) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
        ):
            with pytest.raises(LLMRateLimitError) as exc_info:
                await llm_complete(_make_req())
    assert attempts == 1
    assert sleeps == []
    assert exc_info.value.retry_after == 25.0

    # 3. 连续 Retry-After: 18s 累计超 45s 上限时在第 3 次失败后立即中止（仅睡 2 次共 36s）
    attempts = 0
    sleeps.clear()

    def handler_total_cap(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "18"}, json={"error": {"message": "rpm"}})

    async with _mock_client(handler_total_cap) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            with pytest.raises(LLMRateLimitError):
                await llm_complete(_make_req())
    assert attempts == 3
    assert sleeps == [18.0, 18.0]


@pytest.mark.asyncio
async def test_read_timeout_fails_fast_while_connect_timeout_and_network_error_retry():
    # 1. ReadTimeout 是硬限制，不重试
    attempts = 0

    def read_timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("read timed out", request=request)

    async with _mock_client(read_timeout_handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep") as mock_sleep,
        ):
            with pytest.raises(LLMTimeoutError) as exc_info:
                await llm_complete(_make_req())
    assert attempts == 1
    assert exc_info.value.timeout_kind == "read"
    assert exc_info.value.retryable is False
    mock_sleep.assert_not_called()

    # 2. ConnectTimeout 与 RemoteProtocolError 重试并恢复
    attempts = 0
    sleeps: list[float] = []

    def transient_net_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectTimeout("connect timed out", request=request)
        if attempts == 2:
            raise httpx.RemoteProtocolError("peer closed connection", request=request)
        return _ok_openai_response("net-ok")

    async with _mock_client(transient_net_handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            resp = await llm_complete(_make_req())
    assert resp.choices[0].message.content == "net-ok"
    assert attempts == 3
    assert sleeps == [1.0, 2.0]

    # 3. 持续 ConnectError 最终抛出 LLMNetworkError
    attempts = 0

    def always_connect_error(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("dns failed", request=request)

    async with _mock_client(always_connect_error) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            with pytest.raises(LLMNetworkError):
                await llm_complete(_make_req(max_retries=1))
    assert attempts == 2


@pytest.mark.asyncio
async def test_openai_compat_400_param_downgrade_persists_across_transient_retries():
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if "temperature" in body:
            return httpx.Response(400, json={"error": {"message": "'temperature' is not supported"}})
        if len(seen_bodies) <= 3:
            return httpx.Response(503, json={"error": {"message": "upstream busy"}})
        return _ok_openai_response("compat-and-retry-ok")

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            resp = await llm_complete(_make_req(temperature=0.3, max_retries=2))

    assert resp.choices[0].message.content == "compat-and-retry-ok"
    # 第 1 次 400 剥离 temperature，随后 2 次 503 重试均不再带回 temperature，第 4 次成功
    assert len(seen_bodies) == 4
    assert "temperature" in seen_bodies[0]
    assert all("temperature" not in b for b in seen_bodies[1:])


@pytest.mark.asyncio
async def test_scene_retry_defaults_for_scorer_list_models_and_test_connection():
    # 1. max_retries=2（如打分器场景）最多尝试 3 次
    attempts = 0

    def always_502(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(502, text="bad gateway")

    async with _mock_client(always_502) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            with pytest.raises(LLMServerError):
                await llm_complete(_make_req(max_retries=2))
            assert attempts == 3

            # 2. llm_test_connection 不重试（仅 1 次）
            attempts = 0
            with pytest.raises(LLMServerError):
                await llm_test_connection("openai_compat", "gpt-4o", "https://api.example.com/v1", "sk-test")
            assert attempts == 1

            # 3. llm_list_models 默认重试 1 次（共 2 次）
            attempts = 0
            with pytest.raises(LLMServerError):
                await llm_list_models("gemini", "https://generativelanguage.googleapis.com/v1beta", "k")
            assert attempts == 2


@pytest.mark.asyncio
async def test_write_pool_timeout_http_408_and_503_retry_after_and_invalid_header():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.WriteTimeout("write timed out", request=request)
        if attempts == 2:
            raise httpx.PoolTimeout("pool timed out", request=request)
        if attempts == 3:
            return httpx.Response(408, headers={"Retry-After": "2"}, json={"error": {"message": "timeout"}})
        if attempts == 4:
            return httpx.Response(503, headers={"Retry-After": "3"}, json={"error": {"message": "busy"}})
        if attempts == 5:
            return httpx.Response(503, headers={"Retry-After": "not-valid"}, json={"error": {"message": "busy"}})
        return _ok_openai_response("all-recovered")

    async with _mock_client(handler) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: sleeps.append(s)),
            patch("src.services.llm.retry.random.uniform", return_value=0.0),
        ):
            resp = await llm_complete(_make_req())

    assert resp.choices[0].message.content == "all-recovered"
    assert attempts == 6
    # 1: WriteTimeout(1s), 2: PoolTimeout(2s), 3: HTTP 408 Retry-After=2s, 4: 503 Retry-After=3s, 5: invalid Retry-After -> 2^4=16s
    assert sleeps == [1.0, 2.0, 2.0, 3.0, 16.0]


@pytest.mark.asyncio
async def test_retry_logs_warning_without_api_key_and_propagates_cancellation(caplog):
    secret = "sk-secret-key"
    attempts = 0

    def always_503(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, json={"error": {"code": "x" * 200, "message": "busy"}})

    caplog.set_level("WARNING", logger="chimey.llm.retry")
    async with _mock_client(always_503) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=lambda s: None),
        ):
            with pytest.raises(LLMServerError) as exc_info:
                await llm_complete(_make_req(max_retries=1))

    assert attempts == 2
    assert exc_info.value.error_code is not None
    assert len(exc_info.value.error_code) == 80
    assert any("[LLMRetry]" in r.getMessage() for r in caplog.records)
    assert all(secret not in r.getMessage() for r in caplog.records)

    # asyncio.CancelledError 在退避 sleep 期间立即向上传播
    async def cancel_sleep(sec: float) -> None:
        raise asyncio.CancelledError

    async with _mock_client(always_503) as client:
        with (
            patch("src.services.llm.factory.get_shared_http_client", return_value=client),
            patch("src.services.llm.retry.asyncio.sleep", side_effect=cancel_sleep),
        ):
            with pytest.raises(asyncio.CancelledError):
                await llm_complete(_make_req(max_retries=3))

