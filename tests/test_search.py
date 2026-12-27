from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.embedding import EmbeddingService
from src.services.global_config import global_config_store
from src.services.rerank import execute_rerank_request
from src.services.search import HybridSearchService


@pytest.mark.asyncio
async def test_search_first_stage_and_rerank():
    mock_session = AsyncMock()
    vec_row = MagicMock(
        id=1, chat_id=123, start_message_id=1, end_message_id=5,
        start_time=datetime(2026, 9, 18, 10, 0), end_time=datetime(2026, 9, 18, 10, 5),
    )
    bm25_row = MagicMock(
        id=2, chat_id=123, start_message_id=6, end_message_id=10,
        start_time=datetime(2026, 9, 18, 11, 0), end_time=datetime(2026, 9, 18, 11, 5), bm25_score=-3.2,
    )
    hydrate_rows = [
        MagicMock(
            chunk_id=1, message_id=1, reply_to_message_id=None, user_id=101,
            full_name="Alice", username="alice", current_full_name="Alice", current_username="alice",
            text="Chunk 1 content", created_at=datetime(2026, 9, 18, 10, 0),
        ),
        MagicMock(
            chunk_id=2, message_id=6, reply_to_message_id=None, user_id=102,
            full_name="Bob", username="bob", current_full_name="Bob", current_username="bob",
            text="Chunk 2 content", created_at=datetime(2026, 9, 18, 11, 0),
        ),
    ]
    mock_session.execute.side_effect = [
        MagicMock(),
        MagicMock(fetchall=MagicMock(return_value=[vec_row])),
        MagicMock(fetchall=MagicMock(return_value=[bm25_row])),
        MagicMock(fetchall=MagicMock(return_value=hydrate_rows)),
    ]

    mock_embedding = AsyncMock()
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_base="https://api.siliconflow.cn/v1",
        rerank_api_key="fake-key",
        rerank_model="siliconflow/BAAI/bge-reranker-v2-m3",
        rerank_enabled=True,
    )
    mock_client = AsyncMock()
    mock_client.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(return_value={"results": [{"index": 1, "relevance_score": 0.95}, {"index": 0, "relevance_score": 0.70}]}),
    )

    with patch("src.services.rerank.get_shared_http_client", return_value=mock_client):
        results = await search_service.search(
            session=mock_session, chat_id=123, query="向量库", first_stage_limit=5, final_limit=2
        )

    assert len(results) == 2
    assert results[0]["id"] == 2 and results[0]["relevance_score"] == 0.95
    assert results[1]["id"] == 1


@pytest.mark.asyncio
async def test_search_rerank_degradation_and_unconfigured_guards():
    """Rerank 超时或未配置/空白配置时均平滑降级至 RRF 粗排 Top-N，不抛异常且不发无效 HTTP 请求。"""
    mock_session = AsyncMock()
    vec_row = MagicMock(
        id=1, chat_id=123, start_message_id=1, end_message_id=5,
        start_time=datetime(2026, 9, 18, 10, 0), end_time=datetime(2026, 9, 18, 10, 5),
    )
    hydrate_row = MagicMock(
        chunk_id=1, message_id=1, reply_to_message_id=None, user_id=101,
        full_name="Alice", username="alice", current_full_name="Alice", current_username="alice",
        text="Chunk 1 content", created_at=datetime(2026, 9, 18, 10, 0),
    )
    mock_session.execute.side_effect = [
        MagicMock(),
        MagicMock(fetchall=MagicMock(return_value=[vec_row])),
        MagicMock(fetchall=MagicMock(return_value=[])),
        MagicMock(fetchall=MagicMock(return_value=[hydrate_row])),
    ]
    mock_embedding = AsyncMock(get_query_embedding=AsyncMock(return_value=[0.1] * 1024))
    search_service = HybridSearchService(
        embedding_service=mock_embedding, rerank_api_key="fake-key", rerank_enabled=True
    )

    with patch.object(search_service, "_second_stage_rerank", side_effect=TimeoutError("Connection timed out")):
        results = await search_service.search(session=mock_session, chat_id=123, query="向量库", final_limit=1)
    assert len(results) == 1 and results[0]["id"] == 1

    # 缺 Base / 空白 Base / 空白 Key / 空白 Model 均直接截断不发请求
    cands = [{"id": 1, "raw_content": "a"}, {"id": 2, "raw_content": "b"}]
    mock_http_client = AsyncMock()
    global_config_store.override_for_test(rerank_enabled=True, rerank_api_key="sk-rk")
    with patch("src.services.rerank.get_shared_http_client", return_value=mock_http_client):
        for svc in [
            HybridSearchService(embedding_service=EmbeddingService(), chunk_repo=AsyncMock()),
            HybridSearchService(embedding_service=AsyncMock(), rerank_enabled=True, rerank_api_base="   ", rerank_api_key="rk", rerank_model="m"),
            HybridSearchService(embedding_service=AsyncMock(), rerank_enabled=True, rerank_api_base="https://api.example.com/v1", rerank_api_key="   ", rerank_model="m"),
            HybridSearchService(embedding_service=AsyncMock(), rerank_enabled=True, rerank_api_base="https://api.example.com/v1", rerank_api_key="rk", rerank_model="   "),
        ]:
            assert await svc.finalize_rerank(chat_id=-100, query="q", candidates=cands, final_limit=1) == [cands[0]]
        assert await execute_rerank_request(None, "sk-rk", "@cf/baai/bge-reranker-base", "q", cands, top_n=1) == [cands[0]]
        assert await execute_rerank_request("https://api.example.com/v1", "   ", "m", "q", cands, top_n=1) == [cands[0]]
    mock_http_client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_embedding_failure_or_unconfigured_graceful_degradation():
    """Embedding 未配置或接口故障时优雅降级为纯 BM25 检索，不抛出异常。"""
    # 未配置时直接跳过 Embedding 计算
    unconfigured_search = HybridSearchService(embedding_service=EmbeddingService(), chunk_repo=AsyncMock())
    vec, elapsed = await unconfigured_search.compute_query_embedding("测试查询")
    assert vec is None and elapsed == 0.0

    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    mock_embedding = AsyncMock()
    mock_embedding.get_query_embedding.side_effect = RuntimeError("Embedding provider 500 error")

    bm25_chunk = MagicMock(
        id=100, chat_id=123, start_message_id=1, end_message_id=5,
        start_time=datetime(2026, 9, 15, 10, 0), end_time=datetime(2026, 9, 15, 10, 15),
    )
    mock_chunk_repo.bm25_search.return_value = [bm25_chunk]
    mock_chunk_repo.hydrate_chunks.return_value = {100: "PostgreSQL pg_textsearch BM25 正常命中的内容"}

    search_service = HybridSearchService(
        embedding_service=mock_embedding, chunk_repo=mock_chunk_repo, rerank_enabled=False
    )
    results = await search_service.search(session=mock_session, chat_id=123, query="关键词检索测试", final_limit=5)

    assert len(results) == 1 and results[0]["id"] == 100 and "BM25" in results[0]["content"]
    mock_chunk_repo.vector_search.assert_not_called()
    mock_chunk_repo.bm25_search.assert_called_once()


@pytest.mark.asyncio
async def test_search_with_time_range_filter_and_query_embedding():
    """验证混合检索优先调用 get_query_embedding 并正确向向量与 BM25 传递时间范围过滤。"""
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock(vector_search=AsyncMock(return_value=[]), bm25_search=AsyncMock(return_value=[]))
    mock_embedding = AsyncMock(get_query_embedding=AsyncMock(return_value=[0.1] * 1024))

    search_service = HybridSearchService(
        embedding_service=mock_embedding, chunk_repo=mock_chunk_repo, rerank_enabled=False
    )
    st, et = datetime(2026, 9, 1, 0, 0), datetime(2026, 9, 10, 23, 59)

    await search_service.search(session=mock_session, chat_id=999, query="Docker 优化", start_time=st, end_time=et)

    mock_embedding.get_query_embedding.assert_called_once_with("Docker 优化")
    mock_chunk_repo.vector_search.assert_called_once_with(
        session=mock_session, chat_id=999, query_vector=[0.1] * 1024, limit=25,
        participant_user_id=None, start_time=st, end_time=et,
    )
    mock_chunk_repo.bm25_search.assert_called_once_with(
        session=mock_session, chat_id=999, query="Docker 优化", limit=25,
        participant_user_id=None, start_time=st, end_time=et,
    )
