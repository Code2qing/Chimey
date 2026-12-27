"""测试纯 httpx Embedding 服务（无 openai/ 前缀、维度校验、未配置/热清空快速失败）与多厂商 Rerank 容错适配。"""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.services.embedding import (
    EmbeddingDimensionMismatchError,
    EmbeddingNotConfiguredError,
    EmbeddingService,
    build_embedding_endpoint,
    clean_embedding_text,
)
from src.services.global_config import global_config_store
from src.services.rerank import (
    build_rerank_request,
    build_standard_rerank_endpoint,
    execute_rerank_request,
    parse_rerank_response,
)


def test_embedding_and_rerank_endpoint_normalization():
    assert build_embedding_endpoint("https://api.siliconflow.cn/v1") == "https://api.siliconflow.cn/v1/embeddings"
    assert build_embedding_endpoint("https://api.siliconflow.cn/v1/embeddings") == "https://api.siliconflow.cn/v1/embeddings"
    assert build_standard_rerank_endpoint("https://api.siliconflow.cn/v1") == "https://api.siliconflow.cn/v1/rerank"
    assert build_standard_rerank_endpoint("https://api.siliconflow.cn/v1/rerank") == "https://api.siliconflow.cn/v1/rerank"
    assert build_standard_rerank_endpoint("https://custom.local/reranks") == "https://custom.local/reranks"

    # Cloudflare api_base 多格式归一化（仅到 /ai 或已含完整模型路径）
    expected_cf = "https://api.cloudflare.com/client/v4/accounts/my-acc/ai/run/@cf/baai/bge-reranker-base"
    for base in (
        "https://api.cloudflare.com/client/v4/accounts/my-acc/ai",
        expected_cf,
    ):
        ep, _, is_cf = build_rerank_request(base, "@cf/baai/bge-reranker-base", "q", ["c"], 1)
        assert is_cf is True and ep == expected_cf


@pytest.mark.asyncio
async def test_embedding_direct_httpx_preserves_cf_model_connect_timeout_and_validates_dimension(monkeypatch):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        captured["timeout"] = dict(request.extensions.get("timeout", {}))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("src.services.embedding.get_shared_http_client", lambda: client)

    svc = EmbeddingService(
        model="@cf/qwen/qwen3-embedding-0.6b",
        api_base="https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1",
        api_key="cf-token",
        dimensions=4,
        timeout=30.0,
        enabled=True,
    )
    vec = await svc.get_embedding("hello world")
    assert captured["url"] == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1/embeddings"
    assert captured["body"]["model"] == "@cf/qwen/qwen3-embedding-0.6b"
    assert captured["timeout"] == {"connect": 15.0, "read": 30.0, "write": 30.0, "pool": 30.0}
    assert vec == [0.1, 0.2, 0.3, 0.4]

    svc_wrong_dim = EmbeddingService(
        model="@cf/qwen/qwen3-embedding-0.6b",
        api_base="https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1",
        api_key="cf-token",
        dimensions=1024,
        enabled=True,
    )
    with pytest.raises(EmbeddingDimensionMismatchError) as exc_info:
        await svc_wrong_dim.get_embedding("hello")
    assert exc_info.value.expected == 1024 and exc_info.value.actual == 4
    await client.aclose()


@pytest.mark.asyncio
async def test_embedding_unconfigured_hot_clear_mid_retry_and_query_instruction():
    """验证未配置/半配置快速失败、重试期间热清空立即中止以及 query_instruction 格式化。"""
    emb = EmbeddingService(max_retries=3)
    assert emb.is_configured is False and emb.is_enabled is False

    mock_http_client = AsyncMock()
    with (
        patch("src.services.embedding.get_shared_http_client", return_value=mock_http_client),
        pytest.raises(EmbeddingNotConfiguredError),
    ):
        await emb.get_embedding("hello world")
    mock_http_client.post.assert_not_awaited()

    # 半配置（仅模型或仅 Base）均视为未配置
    global_config_store.override_for_test(embedding_model="@cf/qwen/qwen3-embedding-0.6b", embedding_api_base=None)
    assert emb.is_configured is False
    global_config_store.override_for_test(embedding_model=None, embedding_api_base="https://api.example.com/v1")
    assert emb.is_configured is False

    # 配齐后恢复 is_configured / is_active；重试期间热清空立刻抛 EmbeddingNotConfiguredError 不再重发
    global_config_store.override_for_test(
        embedding_enabled=True,
        embedding_model="@cf/qwen/qwen3-embedding-0.6b",
        embedding_api_base="https://api.example.com/v1",
    )
    assert emb.is_configured is True and emb.is_active is True

    async def _fail_once_then_clear(*args, **kwargs):
        global_config_store.override_for_test(embedding_api_base=None)
        raise RuntimeError("transient network error")

    mock_http_client.post.side_effect = _fail_once_then_clear
    with (
        patch("src.services.embedding.get_shared_http_client", return_value=mock_http_client),
        patch("src.services.embedding.asyncio.sleep", new=AsyncMock()),
        pytest.raises(EmbeddingNotConfiguredError),
    ):
        await emb.get_embedding("retry test")
    assert mock_http_client.post.await_count == 1

    # query_instruction 格式化与 clean_embedding_text
    custom_svc = EmbeddingService(query_instruction="Instruct: 检索相关对话分块\nQuery: ")
    assert custom_svc.format_query_text("  明天开会时间？  ") == "Instruct: 检索相关对话分块\nQuery: 明天开会时间？"
    assert custom_svc.format_query_text("明天开会时间？", instruction="Custom: ") == "Custom: 明天开会时间？"
    assert EmbeddingService(query_instruction="").format_query_text("明天开会时间？") == "明天开会时间？"
    assert clean_embedding_text("Instruct: xxx\nQuery: yyy\n\n\n") == "Instruct: xxx\nQuery: yyy"
    with patch.object(custom_svc, "get_embedding", new=AsyncMock(return_value=[0.1] * 4)) as mock_get:
        assert await custom_svc.get_query_embedding("测试查询") == [0.1] * 4
        mock_get.assert_called_once_with("Instruct: 检索相关对话分块\nQuery: 测试查询")


def test_rerank_protocols_and_tolerant_response_parsing():
    cands = [{"id": 10, "raw_content": "doc A"}, {"id": 20, "raw_content": "doc B"}]

    # 1. Cloudflare
    ep, payload, is_cf = build_rerank_request(
        "https://api.cloudflare.com/client/v4/accounts/acc/ai/run",
        "@cf/baai/bge-reranker-base", "q", ["doc A", "doc B"], 2,
    )
    assert is_cf is True and ep.endswith("/ai/run/@cf/baai/bge-reranker-base")
    assert payload["contexts"] == [{"text": "doc A"}, {"text": "doc B"}]
    assert "documents" not in payload and "model" not in payload
    parsed_cf = parse_rerank_response(
        {"result": {"response": [{"id": 1, "score": 0.9}, {"id": 0, "score": 0.2}]}}, cands, top_n=1, is_cf=True
    )
    assert [r["id"] for r in parsed_cf] == [20]

    # 2. DashScope native
    ep_ds, payload_ds, is_cf_ds = build_rerank_request(
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        "gte-rerank-v2", "q", ["doc A", "doc B"], 2,
    )
    assert is_cf_ds is False and ep_ds.endswith("/text-rerank")
    assert "input" in payload_ds and "parameters" in payload_ds
    parsed_ds = parse_rerank_response(
        {"output": {"results": [{"index": 1, "relevance_score": 0.85}, {"index": 0, "relevance_score": 0.1}]}},
        cands, top_n=1, is_cf=False,
    )
    assert [r["id"] for r in parsed_ds] == [20]

    # 3. Voyage / TEI tolerant formats
    ep_v, payload_v, _ = build_rerank_request("https://api.voyageai.com/v1", "rerank-2.5", "q", ["doc A", "doc B"], 2)
    assert ep_v == "https://api.voyageai.com/v1/rerank" and "return_documents" not in payload_v
    assert parse_rerank_response({"data": [{"index": 1, "relevance_score": 0.77}]}, cands, top_n=2, is_cf=False)[0]["id"] == 20
    assert parse_rerank_response([{"index": 1, "score": 0.91}, {"index": 0, "score": 0.12}], cands, top_n=1, is_cf=False)[0]["id"] == 20


@pytest.mark.asyncio
async def test_rerank_execute_connect_timeout_compat_retry_and_cf_auth():
    """验证 execute_rerank_request 的 400 兼容重试保留 15s 建连超时上限及 Cloudflare Bearer 鉴权。"""
    rerank_calls: list[tuple[str, str | None, dict[str, float | None]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rerank_calls.append((str(request.url), request.headers.get("Authorization"), dict(request.extensions.get("timeout", {}))))
        if "cloudflare.com" in str(request.url):
            return httpx.Response(200, json={"result": {"response": [{"id": 0, "score": 0.98}]}})
        if len(rerank_calls) == 1:
            return httpx.Response(400, text="unknown field return_documents")
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with patch("src.services.rerank.get_shared_http_client", return_value=client):
            ranked = await execute_rerank_request(
                "https://api.example.com/v1", "sk-k", "rerank-m", "q", [{"id": 1, "raw_content": "doc"}], top_n=1, timeout=25.0
            )
            cf_ranked = await execute_rerank_request(
                "https://api.cloudflare.com/client/v4/accounts/acc/ai/run",
                "cf-token", "@cf/baai/bge-reranker-base", "q", [{"id": 101, "raw_content": "doc"}], top_n=1, timeout=20.0,
            )

    assert len(ranked) == 1 and len(cf_ranked) == 1 and cf_ranked[0]["relevance_score"] == 0.98
    assert len(rerank_calls) == 3
    assert all(t["connect"] == 15.0 for _, _, t in rerank_calls)
    assert rerank_calls[0][2]["read"] == 25.0 and rerank_calls[1][2]["read"] == 25.0
    assert rerank_calls[2][1] == "Bearer cf-token"
