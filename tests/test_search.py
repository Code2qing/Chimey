from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.search import HybridSearchService


@pytest.mark.asyncio
async def test_search_first_stage_and_rerank():
    mock_session = AsyncMock()

    # 模拟向量检索结果
    vec_row = MagicMock(id=1, raw_content="Chunk 1 content", start_time=datetime(2026, 9, 18, 10, 0), end_time=datetime(2026, 9, 18, 10, 5))
    vec_res = MagicMock()
    vec_res.fetchall.return_value = [vec_row]

    # 模拟文本模糊检索结果
    trgm_row = MagicMock(id=2, raw_content="Chunk 2 content", start_time=datetime(2026, 9, 18, 11, 0), end_time=datetime(2026, 9, 18, 11, 5))
    trgm_res = MagicMock()
    trgm_res.fetchall.return_value = [trgm_row]

    mock_session.execute.side_effect = [vec_res, trgm_res]

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_key="fake-key",
        rerank_enabled=True,
    )

    # 模拟 Rerank HTTP API 返回打分
    fake_rerank_response = {
        "results": [
            {"index": 1, "relevance_score": 0.95},
            {"index": 0, "relevance_score": 0.70},
        ]
    }

    mock_client = AsyncMock()
    mock_client.post.return_value = MagicMock(
        raise_for_status=MagicMock(),
        json=MagicMock(return_value=fake_rerank_response),
    )

    class MockAsyncClientContext:
        async def __aenter__(self):
            return mock_client

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    with patch("httpx.AsyncClient", return_value=MockAsyncClientContext()):
        results = await search_service.search(
            session=mock_session,
            chat_id=123,
            query="向量库",
            first_stage_limit=5,
            final_limit=2,
        )

        assert len(results) == 2
        # 验证 Rerank 之后，相关度最高的 Chunk 2 (index 1) 排在第一位
        assert results[0]["id"] == 2
        assert results[0]["relevance_score"] == 0.95
        assert results[1]["id"] == 1


@pytest.mark.asyncio
async def test_search_rerank_degradation():
    """测试网络或 API 报错时，系统无缝降级回退到 RRF 粗排 Top-N"""
    mock_session = AsyncMock()

    vec_row = MagicMock(id=1, raw_content="Chunk 1 content", start_time=datetime(2026, 9, 18, 10, 0), end_time=datetime(2026, 9, 18, 10, 5))
    vec_res = MagicMock()
    vec_res.fetchall.return_value = [vec_row]

    trgm_res = MagicMock()
    trgm_res.fetchall.return_value = []

    mock_session.execute.side_effect = [vec_res, trgm_res]

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_key="fake-key",
        rerank_enabled=True,
    )

    # 模拟 Rerank API 抛出超时异常
    with patch.object(search_service, "_second_stage_rerank", side_effect=TimeoutError("Connection timed out")):
        results = await search_service.search(
            session=mock_session,
            chat_id=123,
            query="向量库",
            final_limit=1,
        )

        # 降级成功，返回了粗排结果，没有抛出异常崩溃
        assert len(results) == 1
        assert results[0]["id"] == 1
