"""测试原生 httpx 多协议 LLM 客户端（openai_compat / anthropic / gemini）。"""

import json

import httpx
import pytest

from src.services.llm import (
    LLMAuthError,
    LLMCompletionRequest,
    LLMRateLimitError,
    get_llm_protocol,
)


def _mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_openai_compat_complete_preserves_model_with_slash_and_parses_tools():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "deepseek-ai/DeepSeek-V3",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_chat_history",
                                        "arguments": '{"query":"火锅"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 40},
                },
            },
        )

    proto = get_llm_protocol("openai_compat")
    req = LLMCompletionRequest(
        protocol="openai_compat",
        model="deepseek-ai/DeepSeek-V3",
        messages=[{"role": "user", "content": "昨晚吃啥了"}],
        api_base="https://api.siliconflow.cn/v1",
        api_key="sk-test",
        tools=[{"type": "function", "function": {"name": "search_chat_history"}}],
        tool_choice="auto",
    )
    async with _mock_client(handler) as client:
        resp = await proto.complete(client, req)

    assert captured["url"] == "https://api.siliconflow.cn/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["body"]["model"] == "deepseek-ai/DeepSeek-V3"
    assert resp.choices[0].message.tool_calls is not None
    assert resp.choices[0].message.tool_calls[0].function.name == "search_chat_history"
    assert resp.usage is not None
    assert (resp.usage.prompt_tokens, resp.usage.cached_tokens, resp.usage.completion_tokens) == (
        120,
        40,
        30,
    )


@pytest.mark.asyncio
async def test_openai_compat_list_models_and_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == "Bearer bad-key":
            return httpx.Response(401, json={"error": {"message": "invalid api key"}})
        return httpx.Response(
            200,
            json={"data": [{"id": "z-model"}, {"id": "a-model", "name": "Model A"}]},
        )

    proto = get_llm_protocol("openai_compat")
    async with _mock_client(handler) as client:
        models = await proto.list_models(client, "https://example.com/v1", "ok-key")
        assert [m.id for m in models] == ["a-model", "z-model"]
        with pytest.raises(LLMAuthError):
            await proto.list_models(client, "https://example.com/v1", "bad-key")


@pytest.mark.asyncio
async def test_anthropic_protocol_converts_system_vision_tools_and_usage():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["x_api_key"] = request.headers.get("x-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-4-5",
                "stop_reason": "tool_use",
                "content": [
                    {"type": "text", "text": "查一下记录"},
                    {"type": "tool_use", "id": "tu_1", "name": "web_search", "input": {"q": "pg18"}},
                ],
                "usage": {
                    "input_tokens": 50,
                    "cache_creation_input_tokens": 20,
                    "cache_read_input_tokens": 100,
                    "output_tokens": 25,
                },
            },
        )

    proto = get_llm_protocol("anthropic")
    req = LLMCompletionRequest(
        protocol="anthropic",
        model="claude-sonnet-4-5",
        messages=[
            {"role": "system", "content": "你是群友"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            },
        ],
        api_base="https://api.anthropic.com/v1",
        api_key="ant-key",
        reasoning_effort="low",
    )
    async with _mock_client(handler) as client:
        resp = await proto.complete(client, req)

    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    assert captured["x_api_key"] == "ant-key"
    assert captured["body"]["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert captured["body"]["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert captured["body"]["messages"][0]["content"][1]["source"]["type"] == "base64"
    assert resp.choices[0].message.content == "查一下记录"
    assert resp.choices[0].message.tool_calls is not None
    assert resp.choices[0].message.tool_calls[0].function.name == "web_search"
    assert resp.usage is not None
    assert (resp.usage.prompt_tokens, resp.usage.cached_tokens, resp.usage.completion_tokens) == (
        170,
        100,
        25,
    )


@pytest.mark.asyncio
async def test_gemini_protocol_converts_messages_tools_and_rate_limit():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if "rate-limit" in str(request.url):
            return httpx.Response(429, json={"error": {"message": "quota exceeded"}})
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": "internal thoughts", "thought": True},
                                {"text": "你好呀"},
                                {"functionCall": {"name": "search_chat_history", "args": {"query": "茶"}}},
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 80,
                    "cachedContentTokenCount": 30,
                    "candidatesTokenCount": 15,
                    "thoughtsTokenCount": 10,
                },
            },
        )

    proto = get_llm_protocol("gemini")
    req = LLMCompletionRequest(
        protocol="gemini",
        model="gemini-2.5-flash",
        messages=[
            {"role": "system", "content": "系统人设"},
            {"role": "user", "content": "嗨"},
        ],
        api_base="https://generativelanguage.googleapis.com/v1beta",
        api_key="gem-key",
        reasoning_effort="medium",
    )
    async with _mock_client(handler) as client:
        resp = await proto.complete(client, req)
        with pytest.raises(LLMRateLimitError):
            req_429 = LLMCompletionRequest(
                protocol="gemini",
                model="rate-limit",
                messages=[{"role": "user", "content": "hi"}],
                api_base="https://generativelanguage.googleapis.com/v1beta",
                api_key="gem-key",
            )
            await proto.complete(client, req_429)

    assert captured["url"].endswith("/v1beta/models/gemini-2.5-flash:generateContent")
    assert captured["api_key"] == "gem-key"
    assert captured["body"]["systemInstruction"]["parts"][0]["text"] == "系统人设"
    assert captured["body"]["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 4096
    assert resp.choices[0].message.content == "你好呀"
    assert resp.choices[0].message.tool_calls is not None
    assert resp.usage is not None
    assert (resp.usage.prompt_tokens, resp.usage.cached_tokens, resp.usage.completion_tokens) == (
        80,
        30,
        25,
    )


@pytest.mark.asyncio
async def test_anthropic_merges_assistants_prepends_user_and_preserves_thinking_blocks():
    """C2 回归：连续 assistant 合并、首条补 user、不发空文本块、多轮工具调用保留签名 thinking 块。"""
    captured_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-4-5",
                "stop_reason": "tool_use",
                "content": [
                    {"type": "thinking", "thinking": "先查下记录", "signature": "sig_abc"},
                    {"type": "tool_use", "id": "tu_9", "name": "search_chat_history", "input": {"q": "a"}},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    proto = get_llm_protocol("anthropic")
    async with _mock_client(handler) as client:
        # Round 1: 首条是连续两条 assistant，验证自动补 user 开头并合并连续 assistant
        req1 = LLMCompletionRequest(
            protocol="anthropic",
            model="claude-sonnet-4-5",
            messages=[
                {"role": "assistant", "content": "历史回复1"},
                {"role": "assistant", "content": "历史回复2"},
                {"role": "user", "content": "继续说"},
            ],
            api_base="https://api.anthropic.com/v1",
            api_key="ant-key",
            reasoning_effort="low",
        )
        resp1 = await proto.complete(client, req1)
        body1 = captured_bodies[0]
        assert body1["messages"][0]["role"] == "user"
        assert body1["messages"][1]["role"] == "assistant"
        assert len(body1["messages"][1]["content"]) == 2

        # Round 2: 将 resp1.choices[0].message.to_dict() 回传，验证带签名 thinking 块被保留在最前
        req2 = LLMCompletionRequest(
            protocol="anthropic",
            model="claude-sonnet-4-5",
            messages=[
                {"role": "user", "content": "帮我查"},
                resp1.choices[0].message.to_dict(),
                {"role": "tool", "tool_call_id": "tu_9", "content": "[]"},
            ],
            api_base="https://api.anthropic.com/v1",
            api_key="ant-key",
            reasoning_effort="low",
        )
        await proto.complete(client, req2)
        asst_blocks = captured_bodies[1]["messages"][1]["content"]
        assert asst_blocks[0] == {"type": "thinking", "thinking": "先查下记录", "signature": "sig_abc"}
        assert asst_blocks[1]["type"] == "tool_use"
        assert all(not (b.get("type") == "text" and b.get("text") == "") for b in asst_blocks)


@pytest.mark.asyncio
async def test_gemini_lifts_max_tokens_above_thinking_budget_and_preserves_signature():
    """H1 回归：Gemini thinkingBudget > max_tokens 自动抬升 maxOutputTokens，首条补 user，透传 thoughtSignature。"""
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert "pageSize=1000" in str(request.url)
            return httpx.Response(200, json={"models": [{"name": "models/gemini-2.5-flash"}]})
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {"name": "search_chat_history", "args": {"q": "x"}},
                                    "thoughtSignature": "gem_sig_1",
                                }
                            ]
                        }
                    }
                ]
            },
        )

    proto = get_llm_protocol("gemini")
    async with _mock_client(handler) as client:
        models = await proto.list_models(client, "https://generativelanguage.googleapis.com/v1beta", "k")
        assert [m.id for m in models] == ["gemini-2.5-flash"]

        req1 = LLMCompletionRequest(
            protocol="gemini",
            model="gemini-2.5-flash",
            messages=[
                {"role": "assistant", "content": "历史Bot发言"},
                {"role": "user", "content": "打分"},
            ],
            api_base="https://generativelanguage.googleapis.com/v1beta",
            api_key="k",
            max_tokens=400,
            reasoning_effort="low",
        )
        resp1 = await proto.complete(client, req1)
        assert captured[0]["contents"][0]["role"] == "user"
        assert captured[0]["generationConfig"]["maxOutputTokens"] > 1024

        # Round 2 回传 thoughtSignature
        req2 = LLMCompletionRequest(
            protocol="gemini",
            model="gemini-2.5-flash",
            messages=[
                {"role": "user", "content": "查一下"},
                resp1.choices[0].message.to_dict(),
                {"role": "tool", "tool_call_id": resp1.choices[0].message.tool_calls[0].id, "content": "ok"},
            ],
            api_base="https://generativelanguage.googleapis.com/v1beta",
            api_key="k",
        )
        await proto.complete(client, req2)
        model_parts = captured[1]["contents"][1]["parts"]
        assert model_parts[0]["thoughtSignature"] == "gem_sig_1"
        tool_resp_part = captured[1]["contents"][2]["parts"][0]["functionResponse"]
        assert tool_resp_part["name"] == "search_chat_history"


@pytest.mark.asyncio
async def test_openai_compat_retries_multiple_incompatible_params():
    """H2 回归：推理模型依次拒收 max_tokens 与 temperature 时多轮剥离并最终成功。"""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if "max_tokens" in body:
            return httpx.Response(400, json={"error": {"message": "Use 'max_completion_tokens' instead"}})
        if "temperature" in body:
            return httpx.Response(400, json={"error": {"message": "'temperature' does not support 0.2"}})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        )

    proto = get_llm_protocol("openai_compat")
    req = LLMCompletionRequest(
        protocol="openai_compat",
        model="o4-mini",
        messages=[{"role": "user", "content": "hi"}],
        api_base="https://api.openai.com/v1",
        api_key="sk-test",
        temperature=0.2,
        max_tokens=400,
    )
    async with _mock_client(handler) as client:
        resp = await proto.complete(client, req)

    assert resp.choices[0].message.content == "ok"
    assert len(calls) == 3
    assert "max_completion_tokens" in calls[-1]
    assert "temperature" not in calls[-1]


def test_build_http_timeout_preserves_connect_cap():
    """验证 build_http_timeout 保留 15s 建连上限，且在总超时更短时不大于总超时。"""
    from src.services.llm import DEFAULT_LLM_CONNECT_TIMEOUT, build_http_timeout

    t_default = build_http_timeout(120.0)
    assert t_default == httpx.Timeout(120.0, connect=DEFAULT_LLM_CONNECT_TIMEOUT)
    assert t_default.connect == 15.0
    assert t_default.read == 120.0

    t_long = build_http_timeout(300.0)
    assert t_long.connect == 15.0
    assert t_long.read == 300.0
    assert t_long.write == 300.0
    assert t_long.pool == 300.0

    t_short = build_http_timeout(8.0)
    assert t_short.connect == 8.0
    assert t_short.read == 8.0


@pytest.mark.asyncio
async def test_all_protocols_preserve_connect_timeout_on_requests():
    """验证三个协议的 complete/list_models 请求均不以单 float 覆写 connect=15.0。"""
    captured_timeouts: dict[str, dict[str, float | None]] = {}

    def _make_handler(tag: str, payload: dict):
        def handler(request: httpx.Request) -> httpx.Response:
            captured_timeouts[tag] = dict(request.extensions.get("timeout", {}))
            return httpx.Response(200, json=payload)

        return handler

    cases = [
        (
            "openai_compat",
            "https://api.example.com/v1",
            "gpt-4o",
            {"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            {"data": [{"id": "gpt-4o"}]},
        ),
        (
            "anthropic",
            "https://api.anthropic.com/v1",
            "claude-sonnet-4-5",
            {"model": "claude-sonnet-4-5", "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]},
            {"data": [{"id": "claude-sonnet-4-5"}]},
        ),
        (
            "gemini",
            "https://generativelanguage.googleapis.com/v1beta",
            "gemini-2.5-flash",
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}]},
            {"models": [{"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]}]},
        ),
    ]

    for proto_name, api_base, model, complete_json, models_json in cases:
        proto = get_llm_protocol(proto_name)
        req = LLMCompletionRequest(
            protocol=proto_name,
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            api_base=api_base,
            api_key="sk-test",
            timeout=240.0,
        )
        async with _mock_client(_make_handler(f"{proto_name}:complete", complete_json)) as client:
            await proto.complete(client, req)
        assert captured_timeouts[f"{proto_name}:complete"]["connect"] == 15.0
        assert captured_timeouts[f"{proto_name}:complete"]["read"] == 240.0

        async with _mock_client(_make_handler(f"{proto_name}:models_long", models_json)) as client:
            await proto.list_models(client, api_base, "sk-test", timeout=30.0)
        assert captured_timeouts[f"{proto_name}:models_long"]["connect"] == 15.0
        assert captured_timeouts[f"{proto_name}:models_long"]["read"] == 30.0

        async with _mock_client(_make_handler(f"{proto_name}:models_short", models_json)) as client:
            await proto.list_models(client, api_base, "sk-test", timeout=8.0)
        assert captured_timeouts[f"{proto_name}:models_short"]["connect"] == 8.0
        assert captured_timeouts[f"{proto_name}:models_short"]["read"] == 8.0


@pytest.mark.asyncio
async def test_other_httpx_services_preserve_connect_timeout_cap():
    """验证 Embedding / Rerank(含降级重试) / TTS / SystemOne 均通过 build_http_timeout 保留 15s 建连上限。"""
    from unittest.mock import patch

    from src.services.embedding import EmbeddingService
    from src.services.proactive.system_one import SystemOneClient
    from src.services.rerank import execute_rerank_request
    from src.services.tts.providers.openai_compat import OpenAICompatTTSProvider
    from src.services.tts.types import TTSRequest

    # 1. Embedding (timeout=30.0 -> connect=15.0, read=30.0)
    emb_timeouts: list[dict[str, float | None]] = []

    def emb_handler(request: httpx.Request) -> httpx.Response:
        emb_timeouts.append(dict(request.extensions.get("timeout", {})))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    emb = EmbeddingService(timeout=30.0)
    async with _mock_client(emb_handler) as client:
        with patch("src.services.embedding.get_shared_http_client", return_value=client):
            vecs = await emb._post_embeddings("m", "https://api.example.com/v1", "sk-k", ["hi"])
    assert vecs == [[0.1, 0.2]]
    assert emb_timeouts == [{"connect": 15.0, "read": 30.0, "write": 30.0, "pool": 30.0}]

    # 2. Rerank 400 compat retry (timeout=25.0 -> 两次请求 connect=15.0, read=25.0)
    rerank_timeouts: list[dict[str, float | None]] = []

    def rerank_handler(request: httpx.Request) -> httpx.Response:
        rerank_timeouts.append(dict(request.extensions.get("timeout", {})))
        if len(rerank_timeouts) == 1:
            return httpx.Response(400, text="unknown field return_documents")
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})

    async with _mock_client(rerank_handler) as client:
        with patch("src.services.rerank.get_shared_http_client", return_value=client):
            ranked = await execute_rerank_request(
                "https://api.example.com/v1",
                "sk-k",
                "rerank-m",
                "q",
                [{"id": 1, "raw_content": "doc"}],
                top_n=1,
                timeout=25.0,
            )
    assert len(ranked) == 1
    assert len(rerank_timeouts) == 2
    assert all(t["connect"] == 15.0 and t["read"] == 25.0 for t in rerank_timeouts)

    # 3. TTS (timeout=45.0 -> AsyncClient 收到 Timeout(45.0, connect=15.0))
    tts_client_timeouts: list[httpx.Timeout] = []
    real_async_client = httpx.AsyncClient

    def _tts_client_factory(*args, **kwargs):
        tts_client_timeouts.append(kwargs["timeout"])
        return real_async_client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"OGG")),
            **kwargs,
        )

    tts_provider = OpenAICompatTTSProvider()
    with patch("src.services.tts.providers.openai_compat.httpx.AsyncClient", side_effect=_tts_client_factory):
        res = await tts_provider.synthesize(
            "https://api.example.com/v1",
            "sk-k",
            TTSRequest(text="你好", model_key="m", voice_id="v", timeout=45.0),
        )
    assert res.audio_bytes == b"OGG"
    assert tts_client_timeouts == [httpx.Timeout(45.0, connect=15.0)]

    # 4. SystemOne (timeout=30.0 -> AsyncClient 收到 Timeout(30.0, connect=15.0))
    s1_client_timeouts: list[httpx.Timeout] = []

    def _s1_client_factory(*args, **kwargs):
        s1_client_timeouts.append(kwargs["timeout"])
        return real_async_client(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json={"answers": {"intent": {"choice": "utility", "probabilities": {"utility": 0.9}}}},
                )
            ),
            **kwargs,
        )

    s1 = SystemOneClient(enabled=True, endpoint_url="http://127.0.0.1:8001", timeout=30.0)
    with patch("src.services.proactive.system_one.httpx.AsyncClient", side_effect=_s1_client_factory):
        decision = await s1.evaluate_utility("Alice", "怎么配置？")
    assert decision is not None and decision.matched is True
    assert s1_client_timeouts == [httpx.Timeout(30.0, connect=15.0)]



