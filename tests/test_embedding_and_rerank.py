"""测试纯 httpx Embedding 服务（无 openai/ 前缀 + 维度校验）与多厂商 Rerank 容错适配。"""

import json

import httpx
import pytest

from src.services.embedding import (
    EmbeddingDimensionMismatchError,
    EmbeddingService,
    build_embedding_endpoint,
)
from src.services.rerank import (
    build_rerank_request,
    build_standard_rerank_endpoint,
    parse_rerank_response,
)


def test_embedding_and_rerank_endpoint_normalization():
    assert build_embedding_endpoint("https://api.siliconflow.cn/v1") == "https://api.siliconflow.cn/v1/embeddings"
    assert build_embedding_endpoint("https://api.siliconflow.cn/v1/embeddings") == "https://api.siliconflow.cn/v1/embeddings"
    assert build_standard_rerank_endpoint("https://api.siliconflow.cn/v1") == "https://api.siliconflow.cn/v1/rerank"
    assert build_standard_rerank_endpoint("https://api.siliconflow.cn/v1/rerank") == "https://api.siliconflow.cn/v1/rerank"
    assert build_standard_rerank_endpoint("https://custom.local/reranks") == "https://custom.local/reranks"


@pytest.mark.asyncio
async def test_embedding_direct_httpx_preserves_cf_model_and_validates_dimension(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("src.services.embedding.get_shared_http_client", lambda: client)

    svc = EmbeddingService(
        model="@cf/qwen/qwen3-embedding-0.6b",
        api_base="https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1",
        api_key="cf-token",
        dimensions=4,
        enabled=True,
    )
    vec = await svc.get_embedding("hello world")
    assert captured["url"] == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1/embeddings"
    assert captured["body"]["model"] == "@cf/qwen/qwen3-embedding-0.6b"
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
    assert exc_info.value.expected == 1024
    assert exc_info.value.actual == 4
    await client.aclose()


def test_rerank_protocols_and_tolerant_response_parsing():
    cands = [
        {"id": 10, "raw_content": "doc A"},
        {"id": 20, "raw_content": "doc B"},
    ]

    # 1. Cloudflare
    ep, payload, is_cf = build_rerank_request(
        "https://api.cloudflare.com/client/v4/accounts/acc/ai/run",
        "@cf/baai/bge-reranker-base",
        "q",
        ["doc A", "doc B"],
        2,
    )
    assert is_cf is True
    assert ep.endswith("/ai/run/@cf/baai/bge-reranker-base")
    assert payload["contexts"] == [{"text": "doc A"}, {"text": "doc B"}]
    parsed_cf = parse_rerank_response(
        {"result": {"response": [{"id": 1, "score": 0.9}, {"id": 0, "score": 0.2}]}},
        cands,
        top_n=1,
        is_cf=True,
    )
    assert [r["id"] for r in parsed_cf] == [20]

    # 2. DashScope native
    ep_ds, payload_ds, is_cf_ds = build_rerank_request(
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        "gte-rerank-v2",
        "q",
        ["doc A", "doc B"],
        2,
    )
    assert is_cf_ds is False
    assert ep_ds.endswith("/text-rerank")
    assert "input" in payload_ds and "parameters" in payload_ds
    parsed_ds = parse_rerank_response(
        {"output": {"results": [{"index": 1, "relevance_score": 0.85}, {"index": 0, "relevance_score": 0.1}]}},
        cands,
        top_n=1,
        is_cf=False,
    )
    assert [r["id"] for r in parsed_ds] == [20]

    # 3. Voyage / TEI tolerant formats (data + score, or top-level list)
    ep_v, payload_v, _ = build_rerank_request(
        "https://api.voyageai.com/v1", "rerank-2.5", "q", ["doc A", "doc B"], 2
    )
    assert ep_v == "https://api.voyageai.com/v1/rerank"
    assert "return_documents" not in payload_v
    parsed_voyage = parse_rerank_response(
        {"data": [{"index": 1, "relevance_score": 0.77}]},
        cands,
        top_n=2,
        is_cf=False,
    )
    assert parsed_voyage[0]["id"] == 20

    parsed_tei = parse_rerank_response(
        [{"index": 1, "score": 0.91}, {"index": 0, "score": 0.12}],
        cands,
        top_n=1,
        is_cf=False,
    )
    assert parsed_tei[0]["id"] == 20
